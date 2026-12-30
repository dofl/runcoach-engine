"""Import running history from Garmin's account export ("Export Your Data"), without an API key.

The export is a ZIP with, among much else:

- ``DI_CONNECT/DI-Connect-Fitness/*_summarizedActivities.json`` (several parts): one row per activity, as
  ``[{"summarizedActivitiesExport": [...]}]``. Other units than the API: distance and elevation in centimetres,
  durations in milliseconds, start times in epoch milliseconds (``startTimeLocal`` is the local clock time).
- ``DI_CONNECT/DI-Connect-Uploaded-Files/UploadedFiles_*.zip``: ZIPs of FIT files. Most are all-day monitoring, and
  the file names say nothing about the activity, so a FIT file is linked to its activity by start time.

Accepted: that ZIP, loose summarizedActivities.json files, a FIT file or a ZIP of FIT files. Uploads are untrusted:
entries are only read as a stream, never extracted to a path, and every size and count has a limit.
"""

from __future__ import annotations

import io
import json
import logging
import math
import re
import struct
import tempfile
import zipfile
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import IO, Any, Callable, Iterator

from db import Database
from engine.metrics import compute_activity_loads
from integrations.garmin import _RUN_TYPES, GarminClient
from models import Activity, Athlete

logger = logging.getLogger(__name__)

MB = 1024 * 1024
MAX_UPLOAD_BYTES = 500 * MB
MAX_ENTRY_BYTES = 32 * MB  # one JSON or FIT file; real ones are a few MB at most
MAX_TOTAL_BYTES = 4096 * MB  # everything unpacked from one upload (zip bombs)
MAX_ZIP_ENTRIES = 50_000  # per ZIP; a real part held 8,559 files
MAX_ZIP_DIRECTORY_BYTES = 8 * MB  # the file list, which zipfile loads into memory at once
MAX_ACTIVITIES = 50_000
MAX_JSON_VALUES = 2_000_000  # small JSON can take 50x its size in memory
START_TOLERANCE = timedelta(seconds=120)
RUN_SPORTS = ("Run", "TrailRun", "VirtualRun")

_EPOCH = datetime(1970, 1, 1)
_BROKEN = (zipfile.BadZipFile, zlib.error, struct.error, EOFError, OSError, RuntimeError, NotImplementedError, ValueError)


class ArchiveError(Exception):
    """The upload can't be imported; the message is shown to the runner."""


@dataclass
class ArchiveContent:
    activities: list[tuple[Activity, datetime]] = field(default_factory=list)  # with the start in UTC
    skipped: int = 0
    tracks: list[str] = field(default_factory=list)  # per activity, for loose FIT files only
    has_summary: bool = False
    unreadable: int = 0

    def add(self, found: tuple[Activity, datetime] | None) -> None:
        if found:
            self.activities.append(found)
        else:
            self.skipped += 1
        if len(self.activities) + self.skipped > MAX_ACTIVITIES:
            raise ArchiveError("Het archief bevat te veel activiteiten.")


# --- Reading untrusted files -------------------------------------------------------------------------------------


class _LimitedFile:
    """File for zipfile that refuses one huge read, as zipfile does for the file list of a hostile ZIP."""

    def __init__(self, fh: IO[bytes]) -> None:
        self._fh = fh
        self.seek, self.tell, self.seekable = fh.seek, fh.tell, lambda: True

    def read(self, n: int = -1) -> bytes:
        if n > MAX_ZIP_DIRECTORY_BYTES:
            raise ArchiveError("Het zip-bestand bevat te veel bestanden.")
        data = self._fh.read(MAX_ZIP_DIRECTORY_BYTES + 1 if n < 0 else n)
        if len(data) > MAX_ZIP_DIRECTORY_BYTES:
            raise ArchiveError("Het zip-bestand bevat te veel bestanden.")
        return data


class _Unpacker:
    """Reads ZIP entries in chunks and stops when an entry or the whole upload gets too big."""

    def __init__(self) -> None:
        self.left = MAX_TOTAL_BYTES
        self.unreadable = 0

    def open(self, fh: IO[bytes]) -> zipfile.ZipFile:
        zf = zipfile.ZipFile(_LimitedFile(fh))  # type: ignore[arg-type]
        if len(zf.infolist()) > MAX_ZIP_ENTRIES:
            raise ArchiveError("Het zip-bestand bevat te veel bestanden.")
        return zf

    def chunks(self, zf: zipfile.ZipFile, info: zipfile.ZipInfo, limit: int) -> Iterator[bytes]:
        if info.flag_bits & 1:
            raise ArchiveError("Het zip-bestand heeft een wachtwoord. Kies een zip zonder wachtwoord.")
        if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            raise zipfile.BadZipFile("compression method")
        size = 0
        with zf.open(info) as member:
            while chunk := member.read(MB):
                size += len(chunk)
                self.left -= len(chunk)
                if size > limit or self.left < 0:  # count what really comes out, headers can lie
                    raise ArchiveError("Het archief is uitgepakt te groot. Kies alleen de bestanden die eindigen op summarizedActivities.json.")
                yield chunk

    def read(self, zf: zipfile.ZipFile, info: zipfile.ZipInfo) -> bytes:
        return b"".join(self.chunks(zf, info, MAX_ENTRY_BYTES))


def _kind(fh: IO[bytes]) -> str:
    fh.seek(0)
    head = fh.read(64)
    fh.seek(0)
    if head[:2] == b"PK":
        return "zip"
    if head[8:12] == b".FIT":
        return "fit"
    return "json" if head.lstrip(b"\xef\xbb\xbf \r\n\t")[:1] in (b"[", b"{") else ""


def _read_plain(fh: IO[bytes]) -> bytes:
    data = fh.read(MAX_ENTRY_BYTES + 1)
    if len(data) > MAX_ENTRY_BYTES:
        raise ArchiveError(f"Een los bestand mag niet groter zijn dan {MAX_ENTRY_BYTES // MB} MB.")
    return data


def _fit_files(files: list[IO[bytes]], unpacker: _Unpacker) -> Iterator[bytes]:
    """Every FIT file in the upload, including those in ZIPs inside the ZIP (one level). Broken ones are passed over."""

    def from_zip(zf: zipfile.ZipFile, nested: bool) -> Iterator[bytes]:
        for info in zf.infolist():
            name = info.filename.lower()
            try:
                if name.endswith(".fit") and info.file_size <= MAX_ENTRY_BYTES:
                    data = unpacker.read(zf, info)
                    if data[8:12] == b".FIT":
                        yield data
                elif name.endswith(".zip") and not nested:
                    with tempfile.TemporaryFile() as tmp:  # nameless; a ZIP can only be read from a seekable file
                        for chunk in unpacker.chunks(zf, info, MAX_UPLOAD_BYTES):
                            tmp.write(chunk)
                        yield from from_zip(unpacker.open(tmp), True)
            except _BROKEN as exc:
                unpacker.unreadable += 1
                logger.warning("Garmin archive: entry skipped: %s", type(exc).__name__)

    for fh in files:
        kind = _kind(fh)
        if kind == "fit":
            yield _read_plain(fh)
        elif kind == "zip":
            yield from from_zip(unpacker.open(fh), False)


# --- Activities --------------------------------------------------------------------------------------------------


def _num(v: Any, factor: float = 1.0) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    try:
        out = float(v) * factor
    except OverflowError:
        return None
    return out if math.isfinite(out) else None


def _within(v: float | None, lo: float, hi: float) -> float | None:
    return v if v is not None and lo <= v <= hi else None


def _from_ms(v: Any) -> datetime | None:
    ms = _num(v)
    try:
        return None if ms is None else (_EPOCH + timedelta(milliseconds=ms)).replace(microsecond=0)
    except OverflowError:
        return None


def _to_local(utc: datetime) -> datetime:
    return utc.replace(tzinfo=timezone.utc).astimezone().replace(tzinfo=None)


def _plausible_speed(type_key: str, dist_m: float, secs: float) -> bool:
    if dist_m <= 0:
        return dist_m == 0  # treadmill or strength training without distance
    lo, hi = (0.5, 7.5) if type_key in _RUN_TYPES else (0.0, 30.0)  # m/s; a run between 2:13 and 33:20 per km
    return lo <= dist_m / secs <= hi


def _checked_activity(garmin: GarminClient, athlete: Athlete, api: dict[str, Any], start: datetime | None) -> Activity | None:
    """Activity from values in API units (m, s), or None when distance, duration or date can't be right.

    A wrong unit is at least a factor 10 off, so for a run it always ends up here instead of in the training load.
    """
    type_key = api["activityType"]["typeKey"]
    dist, secs = api["distance"] or 0.0, api["duration"] or 0.0
    if start is None or not datetime(1990, 1, 1) < start < datetime.now() + timedelta(days=1):
        return None
    if not 60 <= secs <= 48 * 3600 or not _plausible_speed(type_key, dist, secs):
        return None
    elapsed = max(secs, _within(api.get("elapsedDuration"), secs, 7 * 86400) or 0.0)
    moving = _within(api.get("movingDuration"), secs * 0.1, elapsed * 1.02)
    if moving and not _plausible_speed(type_key, dist, moving):
        moving = None
    api |= {
        "startTimeLocal": start.isoformat(sep=" "), "elapsedDuration": elapsed, "movingDuration": moving,
        "averageHR": _within(api.get("averageHR"), 60, 225), "maxHR": _within(api.get("maxHR"), 80, 230),
        "elevationGain": _within(api.get("elevationGain"), 0, max(100.0, dist * 0.5)),
        "averageRunningCadenceInStepsPerMinute": _within(api.get("averageRunningCadenceInStepsPerMinute"), 40, 260),
    }
    act = garmin._activity_from_summary(athlete, api)
    if act:
        compute_activity_loads(act, athlete)
    return act


def _summary_rows(data: bytes) -> list[Any]:
    if sum(data.count(c) for c in (b"{", b"[", b",")) > MAX_JSON_VALUES:
        raise ArchiveError("Het bestand met activiteiten is te groot.")
    try:
        parsed = json.loads(data)
    except (ValueError, RecursionError):
        raise ArchiveError("Het bestand met activiteiten is beschadigd. Download het archief opnieuw.") from None
    rows: list[Any] = []
    for part in parsed if isinstance(parsed, list) else [parsed]:
        inner = part.get("summarizedActivitiesExport") if isinstance(part, dict) else None
        if isinstance(inner, list):
            rows.extend(inner)
        elif isinstance(part, dict) and "activityId" in part:
            rows.append(part)
    return rows


def _activity_from_row(garmin: GarminClient, athlete: Athlete, row: Any) -> tuple[Activity, datetime] | None:
    """One row of summarizedActivities.json: cm -> m, ms -> s, epoch ms -> local time."""
    if not isinstance(row, dict) or not re.fullmatch(r"[0-9]{1,20}", str(row.get("activityId"))):
        return None
    utc = _from_ms(row.get("startTimeGmt")) or _from_ms(row.get("beginTimestamp"))
    start = _from_ms(row.get("startTimeLocal")) or (_to_local(utc) if utc and utc.year > 1970 else None)
    cadence = _num(row.get("avgDoubleCadence")) or _num(row.get("avgRunCadence"), 2.0)  # both feet
    act = _checked_activity(garmin, athlete, {
        "activityId": str(row["activityId"]),
        "activityName": str(row.get("name") or "")[:120],
        "activityType": {"typeKey": str(row.get("activityType") or "other")[:40]},
        "distance": _num(row.get("distance"), 0.01),
        "duration": _num(row.get("duration"), 0.001),
        "movingDuration": _num(row.get("movingDuration"), 0.001),
        "elapsedDuration": _num(row.get("elapsedDuration"), 0.001),
        "averageHR": _num(row.get("avgHr")),
        "maxHR": _num(row.get("maxHr")),
        "elevationGain": _num(row.get("elevationGain"), 0.01),
        "averageRunningCadenceInStepsPerMinute": cadence,
        **{k: _num(row.get(k)) for k in ("vO2MaxValue", "aerobicTrainingEffect", "anaerobicTrainingEffect", "activityTrainingLoad")},
    }, start)
    return (act, utc or act.start_time) if act else None


def _frames(data: bytes) -> Iterator[Any]:
    """Data messages of an activity FIT file; nothing for monitoring, sleep and other files."""
    import fitdecode  # optional dependency

    with fitdecode.FitReader(io.BytesIO(data), check_crc=fitdecode.CrcCheck.WARN) as fit:
        for frame in fit:
            if frame.frame_type != fitdecode.FIT_FRAME_DATA:
                continue
            if frame.name == "file_id" and frame.get_value("type", fallback=None) not in ("activity", 4):
                return
            yield frame


def _naive(v: Any) -> datetime | None:
    return v.replace(tzinfo=None, microsecond=0) if isinstance(v, datetime) else None


def _activities_from_fit(garmin: GarminClient, athlete: Athlete, data: bytes) -> list[tuple[Activity, datetime] | None]:
    """The sessions of a FIT file (more than one for a multisport activity); None for one that can't be right."""
    sessions: list[Any] = []
    offset: timedelta | None = None
    for frame in _frames(data):
        if frame.name == "session":
            sessions.append(frame)
        elif frame.name == "activity":
            local, utc = _naive(frame.get_value("local_timestamp", fallback=None)), _naive(frame.get_value("timestamp", fallback=None))
            if local and utc and abs(local - utc) <= timedelta(hours=14):
                offset = local - utc
    out: list[tuple[Activity, datetime] | None] = []
    for s in sessions:
        def val(*names: str) -> Any:
            return next((v for n in names if (v := s.get_value(n, fallback=None)) is not None), None)

        utc = _naive(val("start_time"))
        sport, sub = str(val("sport") or "other"), str(val("sub_sport") or "")
        type_key = {
            ("running", "trail"): "trail_running", ("running", "treadmill"): "treadmill_running",
            ("running", "indoor_running"): "treadmill_running", ("running", "virtual_activity"): "virtual_run",
            ("training", "strength_training"): "strength_training",
        }.get((sport, sub), "lap_swimming" if sport == "swimming" else sport)
        ext_id = f"{(utc - _EPOCH).total_seconds():.0f}" if utc else "0"
        cadence = _num(val("avg_running_cadence", "avg_cadence"))
        act = _checked_activity(garmin, athlete, {
            "activityId": ext_id, "activityType": {"typeKey": type_key},
            "distance": _num(val("total_distance")), "duration": _num(val("total_timer_time")),
            "elapsedDuration": _num(val("total_elapsed_time")),
            "averageHR": _num(val("avg_heart_rate")), "maxHR": _num(val("max_heart_rate")),
            "elevationGain": _num(val("total_ascent")),
            "averageRunningCadenceInStepsPerMinute": cadence * 2 if cadence else None,  # FIT counts one foot
        }, (utc + offset if offset is not None else _to_local(utc)) if utc and utc.year >= 1990 else None)
        if act:
            # No Garmin activity id in the file: its own source, so a later sync replaces it by the full activity
            act.source, act.activity_id = "garmin_fit", f"garmin-fit-{athlete.athlete_id}-{ext_id}"
        out.append((act, utc) if act and utc else None)
    return out


def _has_fitdecode() -> bool:
    try:
        import fitdecode  # noqa: F401
    except ImportError:
        return False
    return True


def read_archive(garmin: GarminClient, athlete: Athlete, files: list[IO[bytes]]) -> ArchiveContent:
    """Read and check all activities; stores nothing. Raises ArchiveError with a message for the runner."""
    out = ArchiveContent()
    unpacker = _Unpacker()
    seen: set[str] = set()

    def add_rows(rows: list[Any]) -> None:
        for row in rows:
            if isinstance(row, dict):
                if row.get("parentId") or str(row.get("activityId")) in seen:
                    continue  # part of a multisport activity, which has its own row; or listed twice
                seen.add(str(row.get("activityId")))
            out.add(_activity_from_row(garmin, athlete, row))

    kinds = [_kind(fh) for fh in files]
    try:
        for fh, kind in zip(files, kinds):
            if kind == "json":
                add_rows(_summary_rows(_read_plain(fh)))
                out.has_summary = True
            elif kind == "zip":
                zf = unpacker.open(fh)
                for info in zf.infolist():
                    if info.filename.lower().endswith("summarizedactivities.json") and "__MACOSX" not in info.filename:
                        add_rows(_summary_rows(unpacker.read(zf, info)))
                        out.has_summary = True
    except _BROKEN:
        raise ArchiveError("Het zip-bestand is beschadigd of niet compleet. Download het opnieuw.") from None

    if not out.has_summary and ("zip" in kinds or "fit" in kinds):
        if not _has_fitdecode():
            raise ArchiveError("Deze server kan geen .fit-bestanden lezen. Kies het bestand dat eindigt op summarizedActivities.json.")
        try:
            for data in _fit_files(files, unpacker):
                try:
                    sessions = _activities_from_fit(garmin, athlete, data)
                    track = _track(data) if athlete.preferences.route_history and len(sessions) == 1 else ""
                except Exception as exc:  # a broken FIT file can fail in many ways
                    logger.warning("Garmin archive: FIT file skipped: %s", type(exc).__name__)
                    unpacker.unreadable += 1
                    continue
                for found in sessions:
                    out.add(found)
                    out.tracks += [track] if found else []
        except _BROKEN:
            raise ArchiveError("Het zip-bestand is beschadigd of niet compleet. Download het opnieuw.") from None

    out.unreadable = unpacker.unreadable
    if out.skipped > len(out.activities):
        raise ArchiveError(
            f"Bij {out.skipped} van de {out.skipped + len(out.activities)} activiteiten klopt de afstand, duur of datum niet. "
            "Er is niets geïmporteerd: het bestand ziet er anders uit dan verwacht."
        )
    if not out.activities:
        raise ArchiveError(
            "Geen activiteiten gevonden. Kies de zip van Garmin, een bestand dat eindigt op summarizedActivities.json, of een .fit-bestand."
        )
    return out


def store_activities(db: Database, content: ArchiveContent) -> tuple[str, list[tuple[datetime, Activity, str]]]:
    """Add what isn't known yet. Existing activities are never changed: they may hold more detail.

    Returns the result as text, and per run (start in UTC, activity, id under which the run is stored).
    """
    new = known = other = 0
    runs: list[tuple[datetime, Activity, str]] = []
    for act, utc in content.activities:
        is_run = act.sport_type in RUN_SPORTS
        existing = db.find_same_activity(act, utc)
        added = existing is None and db.upsert_activity(act)
        new += added and is_run
        known += not added and is_run
        other += added and not is_run
        if is_run:
            runs.append((utc, act, existing or act.external_id))
    text = f"{new} {'nieuwe run' if new == 1 else 'nieuwe runs'}, {known} al bekend, {content.skipped} overgeslagen"
    text += " (afstand, duur of datum klopt niet)." if content.skipped else "."
    if content.unreadable:
        text += f" {content.unreadable} {'bestand was' if content.unreadable == 1 else 'bestanden waren'} niet te lezen."
    if other:
        text += f" Ook {other} andere {'activiteit' if other == 1 else 'activiteiten'} toegevoegd."
    return text, runs


# --- GPS tracks (only with the opt-in route history) --------------------------------------------------------------


def _track(data: bytes) -> str:
    from integrations.fit_streams import parse_fit_track
    from routing.geometry import encode_polyline5, resample_track

    pts = parse_fit_track(data)
    return encode_polyline5(resample_track(pts, 10.0)) if len(pts) >= 60 else ""


def store_tracks(
    db: Database, athlete: Athlete, files: list[IO[bytes]], content: ArchiveContent,
    runs: list[tuple[datetime, Activity, str]], progress: Callable[[str], None],
) -> str:
    """Store the GPS tracks of runs that don't have one yet. Returns the result as text."""
    have = db.list_run_track_ids(athlete.athlete_id)
    todo = {act.external_id: (utc, act) for utc, act, stored_id in runs if not {stored_id, act.external_id} & have}
    if not todo:
        return ""
    if not _has_fitdecode():
        return " GPS-sporen zijn niet gelezen: deze server kan geen .fit-bestanden lezen."
    added = 0

    def save(ext_id: str, act: Activity, path: str) -> None:
        nonlocal added
        db.save_run_track(athlete.athlete_id, ext_id, act.run_date, path)
        added += bool(path)
        progress(f"GPS-sporen lezen: {added} opgeslagen, nog hooguit {len(todo)} te gaan.")

    if not content.has_summary:
        for (act, _utc), path in zip(content.activities, content.tracks):
            if todo.pop(act.external_id, None):
                save(act.external_id, act, path)
    else:
        try:
            for data in _fit_files(files, _Unpacker()):
                if not todo:
                    break
                try:
                    start = next((t for f in _frames(data) if f.name == "record" and (t := _naive(f.get_value("timestamp", fallback=None)))), None)
                    if start is None:
                        continue
                    ext_id = min(todo, key=lambda k: abs(todo[k][0] - start))
                    if abs(todo[ext_id][0] - start) > START_TOLERANCE:
                        continue
                    path = _track(data)
                except Exception as exc:  # a broken FIT file can fail in many ways
                    logger.warning("Garmin archive: GPS track skipped: %s", type(exc).__name__)
                    continue
                _utc, act = todo.pop(ext_id)
                save(ext_id, act, path)
        except (ArchiveError, *_BROKEN) as exc:
            logger.warning("Garmin archive: reading GPS tracks stopped: %s", type(exc).__name__)
            return f" {added} GPS-sporen opgeslagen; een deel van het archief was niet te lezen."
    return f" {added} GPS-sporen opgeslagen." if added else ""
