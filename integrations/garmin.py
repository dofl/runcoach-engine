"""Direct Garmin Connect integration (no Intervals.icu needed).

Two independent halves, each optional per athlete:

1. **Read (official)** — Garmin Connect *Personal API* (developer.garmin.com/gc-developer-program/personal).
   The athlete creates a personal API key in Garmin Connect (Settings -> Personal API key). The key is
   exchanged for a 24 h bearer token. Read-only: activities (+ original FIT file for 1 Hz streams and
   watch laps), daily summaries (resting HR, steps, SpO2, respiration), HRV and sleep.

2. **Workout push (unofficial)** — structured workouts are uploaded to the Garmin Connect workout
   library and scheduled on the calendar, so they appear on the watch (Workouts / Training calendar)
   after the next sync. Garmin offers no personal write API, so this uses the community library
   ``garminconnect`` (optional dependency, requirements-garmin.txt). The athlete logs in once
   (email/password + optional MFA) from the Settings page; only the resulting OAuth tokens are stored
   (``<data dir>/garmin/<athlete_id>/tokens.json``, mode 600). The password is never stored.

Sync-log components: ``garmin`` (reads) and ``watch_push`` (workout pushes, shared with Intervals.icu).
"""

from __future__ import annotations

import base64
import fcntl
import hashlib
import json
import logging
import os
import re
import shutil
import threading
import time
from datetime import date, datetime, timedelta
from functools import wraps
from pathlib import Path
from typing import Any, Callable

import requests

from db import Database
from integrations import status
from engine.metrics import compute_activity_loads
from integrations.garmin_export import workout_to_garmin_json
from models import Activity, Athlete, PlannedWorkout, WellnessDay

logger = logging.getLogger(__name__)

PERSONAL_API_BASE = os.environ.get("GARMIN_PERSONAL_API_BASE_URL", "https://personal.connectapi.garmin.com").rstrip("/")
TOKEN_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"
PUSH_HORIZON_DAYS = 7  # Garmin calendar window we keep in sync (matches Garmin's own "upcoming workouts")
WORKOUT_NAME_PREFIX = "RunCoach"
# The two name formats the app has given its courses (date, or weekday before that, then the distance)
_APP_COURSE_NAME = re.compile(r"RC ([0-9]{2}-[0-9]{2}|Ma|Di|Wo|Do|Vr|Za|Zo) [0-9]+,[0-9] km( |$)")


def is_app_course_name(name: str) -> bool:
    return bool(_APP_COURSE_NAME.match(name))

_RUN_TYPES = {"running", "trail_running", "treadmill_running", "track_running", "street_running",
              "indoor_running", "virtual_run", "ultra_run", "obstacle_run"}
_SPORT_MAP = {
    "trail_running": "TrailRun",
    "treadmill_running": "VirtualRun",
    "indoor_running": "VirtualRun",
    "virtual_run": "VirtualRun",
    "walking": "Walk",
    "hiking": "Walk",
    "casual_walking": "Walk",
    "speed_walking": "Walk",
    "cycling": "Ride",
    "road_biking": "Ride",
    "mountain_biking": "Ride",
    "gravel_cycling": "Ride",
    "indoor_cycling": "VirtualRide",
    "virtual_ride": "VirtualRide",
    "lap_swimming": "Swim",
    "open_water_swimming": "Swim",
    "strength_training": "WeightTraining",
}


# Short plain Dutch: shown in a toast and in the action log (which cuts a text off at 160 characters)
WATCH_NOT_SENT = (
    "Versturen naar je horloge is mislukt. De route staat wel in Garmin Connect: "
    "open daar de koers en kies Verzenden naar toestel."
)


class CourseUpload(tuple):
    """``(course_id, course_url)`` plus a ``warning`` when sending it to the watch failed."""

    warning: str

    def __new__(cls, course_id: str, url: str, warning: str = "") -> "CourseUpload":
        obj = super().__new__(cls, (course_id, url))
        obj.warning = warning
        return obj


class GarminError(RuntimeError):
    pass


class GarminPaused(GarminError):
    """Garmin limited us a moment ago: nothing was sent."""


def _jwt_exp(token: str) -> float:
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return float(json.loads(base64.urlsafe_b64decode(payload))["exp"])
    except Exception:
        return time.time() + 3600.0


def _f(v: Any) -> float | None:
    try:
        return None if v is None or v == "" else float(v)
    except (TypeError, ValueError):
        return None


# More stored nights than this missing from one answer means the answer is incomplete; then nothing is removed
MAX_DELETED_NIGHTS = 2


def _rows(payload: Any, *keys: str) -> list[dict[str, Any]]:
    """Garmin endpoints return either a bare list or an object wrapping one; unwrap defensively."""
    if isinstance(payload, list):
        return [r for r in payload if isinstance(r, dict)]
    if isinstance(payload, dict):
        for k in keys + ("data", "items", "results"):
            v = payload.get(k)
            if isinstance(v, list):
                return [r for r in v if isinstance(r, dict)]
    return []


def _first(d: dict[str, Any], *keys: str) -> Any:
    for k in keys:
        cur: Any = d
        for part in k.split("."):
            cur = cur.get(part) if isinstance(cur, dict) else None
        if cur not in (None, ""):
            return cur
    return None


def _token_locked(method):
    """One user of an athlete's stored session at a time, over all processes: a token refresh replaces the file,
    and an older copy written back afterwards would end the session."""

    @wraps(method)
    def run(self, athlete, *args, **kwargs):
        path = self._token_file(athlete.athlete_id)
        if not path.is_file():
            return method(self, athlete, *args, **kwargs)
        fd = os.open(path.with_name("tokens.lock"), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            return method(self, athlete, *args, **kwargs)
        finally:
            os.close(fd)

    return run


class GarminClient:
    def __init__(self, db: Database, data_dir: Path):
        self.db = db
        self.token_root = Path(data_dir) / "garmin"
        self.session = requests.Session()
        self._bearer: dict[str, tuple[str, float, str]] = {}  # athlete_id -> (token, exp, key fingerprint)
        self._pending_mfa: dict[str, tuple[Any, float]] = {}  # athlete_id -> ((client, login state), started)
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ status
    def read_configured(self, athlete: Athlete) -> bool:
        return bool(athlete.garmin_api_key)

    def push_configured(self, athlete: Athlete) -> bool:
        return self._token_file(athlete.athlete_id).is_file()

    def is_configured(self, athlete: Athlete) -> bool:
        return self.read_configured(athlete) or self.push_configured(athlete)

    def forget(self, athlete_id: str) -> None:
        """Remove the tokens and everything kept in memory of a deleted runner."""
        shutil.rmtree(self.token_root / athlete_id, ignore_errors=True)
        with self._lock:
            self._bearer.pop(athlete_id, None)
            self._pending_mfa.pop(athlete_id, None)

    @staticmethod
    def push_library_available() -> bool:
        try:
            import garminconnect  # noqa: F401
        except Exception:
            return False
        return True

    def _wait_if_limited(self, service: str, athlete_id: str) -> None:
        until = status.paused_until(service, athlete_id, db=self.db)
        if until:
            raise GarminPaused(f"Overgeslagen: Garmin beperkt ons tijdelijk. Weer proberen na {until.astimezone():%H:%M}.")

    # ------------------------------------------------------------------ read: Personal API
    def _token(self, athlete: Athlete) -> str:
        fp = hashlib.sha256(athlete.garmin_api_key.encode()).hexdigest()[:16]
        cached = self._bearer.get(athlete.athlete_id)
        if cached and cached[2] == fp and cached[1] - time.time() > 600:
            return cached[0]
        self._wait_if_limited("garmin_read", athlete.athlete_id)
        try:
            resp = self.session.post(
                PERSONAL_API_BASE + TOKEN_PATH,
                headers={"Accept": "*/*", "Authorization": f"ApiKey {athlete.garmin_api_key}"},
                timeout=20,
            )
        except requests.RequestException as exc:
            status.fail("garmin_read", athlete.athlete_id, exc, db=self.db)
            raise
        if resp.status_code == 429:
            self._limited(athlete, resp)
        if resp.status_code >= 400 and resp.status_code != 404:
            status.fail("garmin_read", athlete.athlete_id, f"HTTP {resp.status_code}", db=self.db)
        if resp.status_code in (401, 403):
            raise GarminError("Garmin API-key geweigerd (verlopen of ingetrokken). Maak een nieuwe aan in Garmin Connect.")
        resp.raise_for_status()
        token = resp.text.strip()
        self._bearer[athlete.athlete_id] = (token, _jwt_exp(token), fp)
        return token

    def _get(self, athlete: Athlete, path: str, params: dict[str, Any] | None = None, accept: str = "application/json") -> requests.Response:
        for attempt in range(2):
            self._wait_if_limited("garmin_read", athlete.athlete_id)
            token = self._token(athlete)
            try:
                resp = self.session.get(
                    PERSONAL_API_BASE + path,
                    headers={"Authorization": f"Bearer {token}", "Accept": accept},
                    params=params,
                    timeout=30,
                )
            except requests.RequestException as exc:
                status.fail("garmin_read", athlete.athlete_id, exc, db=self.db)
                raise
            if resp.status_code == 401 and attempt == 0:
                self._bearer.pop(athlete.athlete_id, None)
                continue
            if resp.status_code == 429:
                self._limited(athlete, resp)
            if resp.status_code >= 400 and resp.status_code != 404:  # 404: that one item is gone
                status.fail("garmin_read", athlete.athlete_id, f"HTTP {resp.status_code}", db=self.db)
            resp.raise_for_status()
            status.ok("garmin_read", athlete.athlete_id, db=self.db)
            return resp
        status.fail("garmin_read", athlete.athlete_id, "HTTP 401", db=self.db)
        raise GarminError("Garmin authenticatie mislukt.")

    def _limited(self, athlete: Athlete, resp: requests.Response) -> None:
        retry_after = getattr(resp, "headers", {}).get("Retry-After")
        status.fail("garmin_read", athlete.athlete_id, "HTTP 429", db=self.db, retry_after=retry_after)
        raise GarminError("Garmin beperkt ons tijdelijk (rate limit). RunCoach wacht even en probeert het dan opnieuw.")

    def _get_json(self, athlete: Athlete, path: str, params: dict[str, Any] | None = None) -> Any:
        resp = self._get(athlete, path, params)
        return resp.json() if resp.content else None

    def test_read(self, athlete: Athlete) -> str:
        """Validate the key; returns a short human description of the latest activity."""
        # Asked for by hand, one request: the pause only holds back the automatic syncs
        self.db.set_service_status("garmin_read", athlete.athlete_id, paused_until=None)
        acts = _rows(self._get_json(athlete, "/activitylist-service/activities/search/activities", {"start": 0, "limit": 1}))
        if not acts:
            return "verbonden (nog geen activiteiten)"
        a = acts[0]
        return f"verbonden · laatste activiteit: {a.get('activityName') or '?'} ({str(a.get('startTimeLocal') or '')[:10]})"

    def pull_activities(self, athlete: Athlete, days_back: int = 45) -> list[Activity]:
        if not self.read_configured(athlete):
            return []
        start = (date.today() - timedelta(days=days_back)).isoformat()
        end = date.today().isoformat()
        raws: list[dict[str, Any]] = []
        for page in range(20):
            batch = _rows(
                self._get_json(
                    athlete,
                    "/activitylist-service/activities/search/activities",
                    {"start": page * 100, "limit": 100, "startDate": start, "endDate": end},
                ),
                "activityList",
            )
            raws.extend(batch)
            if len(batch) < 100:
                break

        existing = {
            a.external_id: a
            for a in self.db.list_activities(athlete.athlete_id)
            if a.source == "garmin"
        }
        new: list[Activity] = []
        for raw in raws:
            act = self._activity_from_summary(athlete, raw)
            if act is None:
                continue
            prev = existing.get(act.external_id)
            if prev is not None and prev.raw_json.get("_streams_checked"):
                # Keep previously computed stream metrics; summaries don't change after upload
                for k, v in prev.raw_json.items():
                    act.raw_json.setdefault(k, v)
            elif act.sport_type.lower() in ("run", "trailrun", "virtualrun") and act.moving_time_sec >= 900:
                try:
                    act.raw_json.update(self._stream_metrics(athlete, act))
                except Exception as exc:  # stream enrichment is best-effort
                    logger.warning("Garmin FIT analysis failed for %s: %s", act.external_id, exc)
                act.raw_json["_streams_checked"] = True
            compute_activity_loads(act, athlete)
            if self.db.upsert_activity(act):
                new.append(act)
        self.db.log_sync("garmin", "ok", f"Garmin activiteiten-sync: {len(new)} nieuw ({len(raws)} bekeken).", athlete.athlete_id)
        return new

    def _activity_from_summary(self, athlete: Athlete, raw: dict[str, Any]) -> Activity | None:
        ext_id = str(raw.get("activityId") or "")
        start_str = str(raw.get("startTimeLocal") or "")
        if not ext_id or not start_str:
            return None
        try:
            start_dt = datetime.fromisoformat(start_str.replace("Z", "").replace(" ", "T")[:19])
        except ValueError:
            return None
        type_key = str(_first(raw, "activityType.typeKey") or "running")
        sport = "Run" if type_key in _RUN_TYPES else _SPORT_MAP.get(type_key, type_key.replace("_", " ").title().replace(" ", ""))
        if type_key in ("treadmill_running", "indoor_running", "virtual_run"):
            sport = "VirtualRun"
        elif type_key == "trail_running":
            sport = "TrailRun"
        dist = _f(raw.get("distance")) or 0.0
        moving = int(_f(raw.get("movingDuration")) or _f(raw.get("duration")) or 0)
        if moving <= 0:
            return None
        if sport in ("Run", "TrailRun", "VirtualRun") and moving >= 900 and dist > 0 and dist / moving < 1.39:
            sport = "Walk"  # same sanity guard as the Intervals.icu import
        cad = _f(raw.get("averageRunningCadenceInStepsPerMinute"))
        rpe = _f(raw.get("directWorkoutRpe"))
        return Activity(
            activity_id=f"garmin-{athlete.athlete_id}-{ext_id}",
            athlete_id=athlete.athlete_id,
            source="garmin",
            external_id=ext_id,
            start_time=start_dt,
            sport_type=sport,
            distance_m=dist,
            moving_time_sec=moving,
            elapsed_time_sec=int(_f(raw.get("elapsedDuration")) or _f(raw.get("duration")) or moving),
            avg_hr=_f(raw.get("averageHR")),
            max_hr=_f(raw.get("maxHR")),
            elevation_gain_m=_f(raw.get("elevationGain")) or 0.0,
            avg_cadence=cad,
            # Garmin stores RPE as 10..100
            perceived_effort=int(round(rpe / 10)) if rpe and rpe > 10 else (int(rpe) if rpe else None),
            name=str(raw.get("activityName") or sport),
            raw_json={k: raw.get(k) for k in (
                "activityId", "activityName", "startTimeLocal", "startTimeGMT", "distance", "duration",
                "movingDuration", "elapsedDuration", "averageHR", "maxHR", "averageSpeed", "elevationGain",
                "averageRunningCadenceInStepsPerMinute", "vO2MaxValue", "aerobicTrainingEffect",
                "anaerobicTrainingEffect", "activityTrainingLoad", "minTemperature", "maxTemperature",
                "workoutId",
            ) if raw.get(k) is not None} | {"activity_type": type_key},
        )

    def _download_fit(self, athlete: Athlete, activity_id: str) -> bytes:
        return self._get(
            athlete,
            f"/download-service/files/activity/{int(activity_id)}",
            accept="application/zip, application/x-zip-compressed, application/octet-stream",
        ).content

    def import_run_tracks(self, athlete: Athlete, *, days_back: int | None = None, limit: int | None = None) -> tuple[int, int]:
        """Store the GPS tracks of runs that aren't stored yet, newest first. Returns (added, still to do).

        ``days_back=None`` looks at the complete Garmin history.
        """
        from integrations.fit_streams import parse_fit_track
        from routing.geometry import encode_polyline5, resample_track

        params: dict[str, Any] = {"limit": 100}
        if days_back is not None:
            params |= {"startDate": (date.today() - timedelta(days=days_back)).isoformat(), "endDate": date.today().isoformat()}
        have = self.db.list_run_track_ids(athlete.athlete_id)
        todo: list[tuple[str, date]] = []
        for page in range(50):
            batch = _rows(
                self._get_json(athlete, "/activitylist-service/activities/search/activities", {**params, "start": page * 100}),
                "activityList",
            )
            for raw in batch:
                ext_id = str(raw.get("activityId") or "")
                if (
                    ext_id
                    and ext_id not in have
                    and str(_first(raw, "activityType.typeKey") or "") in _RUN_TYPES
                    and raw.get("startLatitude") is not None
                ):
                    todo.append((ext_id, date.fromisoformat(str(raw["startTimeLocal"])[:10])))
            if len(batch) < 100:
                break
        added = 0
        for ext_id, run_date in todo[:limit]:
            try:
                pts = parse_fit_track(self._download_fit(athlete, ext_id))
            except GarminError:
                raise  # rate limit or rejected key: stop, the next sync continues
            except requests.RequestException as exc:
                logger.warning("Garmin GPS track %s not downloaded, will be retried: %s", ext_id, exc)
                continue
            except Exception as exc:
                logger.warning("Garmin GPS track %s could not be read: %s", ext_id, exc)
                pts = []
            path = encode_polyline5(resample_track(pts, 10.0)) if len(pts) >= 60 else ""
            self.db.save_run_track(athlete.athlete_id, ext_id, run_date, path)
            added += 1
            time.sleep(0.3)  # be gentle with the Personal API
        return added, len(todo) - added

    def _stream_metrics(self, athlete: Athlete, act: Activity) -> dict[str, Any]:
        from integrations.intervals_icu import analyze_run_streams  # local import avoids a cycle
        from integrations.fit_streams import parse_fit_streams

        streams = parse_fit_streams(self._download_fit(athlete, act.external_id))
        if not streams:
            return {}
        planned = self.db.get_workout_for_date(athlete.athlete_id, act.run_date)
        return analyze_run_streams(
            streams["time"],
            streams["velocity_smooth"],
            streams.get("heartrate") or [],
            cadences=streams.get("cadence"),
            athlete=athlete,
            planned_workout=planned if planned and planned.steps else None,
            distances=streams.get("distance"),
            watch_intervals=streams.get("laps") or None,
            altitudes=streams.get("fixed_altitude"),
            stance_times=streams.get("stance_time"),
            vertical_oscillations=streams.get("vertical_oscillation"),
            step_lengths=streams.get("step_length"),
        )

    def pull_wellness(self, athlete: Athlete, days: int | None = None) -> int:
        """Resting HR, steps, SpO2, respiration (daily summaries) + HRV (rMSSD) + sleep duration."""
        if not self.read_configured(athlete):
            return 0
        if days is None:
            # Full 180-day backfill until Garmin wellness is complete (also self-heals after a parser fix),
            # then a rolling 14-day window
            with self.db.connect() as conn:
                complete = conn.execute(
                    "SELECT COUNT(*) FROM wellness_daily WHERE athlete_id = ? AND source = 'garmin' "
                    "AND resting_hr IS NOT NULL AND hrv_ms IS NOT NULL",
                    (athlete.athlete_id,),
                ).fetchone()[0]
            days = 180 if complete < 30 else 14
        end = date.today()
        start = end - timedelta(days=days)
        by_day: dict[date, WellnessDay] = {}

        def day(d_raw: Any) -> WellnessDay | None:
            try:
                d = date.fromisoformat(str(d_raw)[:10])
            except ValueError:
                return None
            if d not in by_day:
                by_day[d] = WellnessDay(wellness_date=d, athlete_id=athlete.athlete_id, source="garmin")
            return by_day[d]

        errors: list[str] = []
        # Which nights Garmin answered for: one missing from such an answer was probably deleted in Garmin Connect
        answered: dict[str, set[date]] = {"sleep_secs": set(), "hrv_ms": set()}
        # Garmin caps most ranges; query in 28-day chunks
        chunk_start = start
        while chunk_start <= end:
            chunk_end = min(end, chunk_start + timedelta(days=27))
            s, e = chunk_start.isoformat(), chunk_end.isoformat()
            chunk_days = {chunk_start + timedelta(days=i) for i in range((chunk_end - chunk_start).days + 1)}
            try:
                for r in _rows(self._get_json(athlete, "/usersummary-service/v2/dailysummaries", {"startDate": s, "endDate": e}), "dailySummaries"):
                    w = day(_first(r, "calendarDate", "summaryDate", "date"))
                    if not w:
                        continue
                    # v2 shape (verified live): heartRate.restingValue, movement.steps.value,
                    # respiration.avgValue, pulseOx.avgValue; flat v1 names kept as fallback
                    rhr = _f(_first(r, "heartRate.restingValue", "restingHeartRate", "restingHeartRateValue"))
                    w.resting_hr = rhr if rhr and rhr > 0 else w.resting_hr
                    steps = _f(_first(r, "movement.steps.value", "totalSteps", "steps"))
                    w.steps = int(steps) if steps is not None else w.steps
                    w.spo2_pct = _f(_first(r, "pulseOx.avgValue", "averageSpo2", "avgSpo2")) or w.spo2_pct
                    w.respiration_rpm = _f(_first(r, "respiration.avgValue", "avgWakingRespirationValue", "averageRespirationValue")) or w.respiration_rpm
            except Exception as exc:
                errors.append(f"daily summaries: {exc}")
            try:
                payload = self._get_json(athlete, f"/hrv-service/hrv/daily/{s}/{e}")
                for r in _rows(payload, "hrvSummaries"):
                    w = day(_first(r, "calendarDate"))
                    hrv = _f(_first(r, "lastNightAvg"))
                    if w and hrv:
                        w.hrv_ms, w.hrv_type = hrv, "rMSSD"
                        answered["hrv_ms"] |= chunk_days
            except Exception as exc:
                errors.append(f"HRV: {exc}")
            try:
                payload = self._get_json(athlete, "/sleep-service/sleep/dailySleepSummariesByDate", {"startDate": s, "endDate": e})
                for r in _rows(payload, "dailySleepDTOList", "sleepSummaries", "dailySleepSummaries"):
                    inner = r.get("dailySleepDTO")
                    if isinstance(inner, dict):
                        r = inner
                    w = day(_first(r, "calendarDate", "sleepDate"))
                    secs = _f(_first(r, "sleepTimeSeconds", "totalSleepSeconds", "sleepTimeInSeconds"))
                    if w and secs and secs > 0:
                        w.sleep_secs = int(secs)
                        answered["sleep_secs"] |= chunk_days
            except Exception as exc:
                errors.append(f"sleep: {exc}")
            chunk_start = chunk_end + timedelta(days=1)

        # Only the last 14 days: older gaps may hold history from another source
        recent = end - timedelta(days=14)
        stored = self.db.list_wellness(athlete.athlete_id, since=recent, until=end)
        gone: dict[str, set[date]] = {}
        kept = 0
        for col, days_answered in answered.items():
            missing = {
                w.wellness_date for w in stored
                if getattr(w, col) is not None and w.wellness_date in days_answered
                and getattr(by_day.get(w.wellness_date), col, None) is None
            }
            if len(missing) > MAX_DELETED_NIGHTS:  # an incomplete answer, not somebody deleting nights
                kept += len(missing)
                missing = set()
            gone[col] = missing

        updated = 0
        for w in by_day.values():
            if any(v is not None for v in (w.resting_hr, w.hrv_ms, w.sleep_secs, w.steps)):
                self.db.upsert_wellness_day(w, clear=[c for c, nights in gone.items() if w.wellness_date in nights])
                updated += 1
        if errors and not updated:
            skipped = status.paused_until("garmin_read", athlete.athlete_id, db=self.db) and any("Overgeslagen" in e for e in errors)
            result = "skipped" if skipped else "error"
            self.db.log_sync("garmin", result, "Wellness: " + "; ".join(dict.fromkeys(errors))[:400], athlete.athlete_id)
        else:
            msg = f"Garmin wellness-sync: {updated} dagen."
            if errors:
                msg += " Deels mislukt: " + "; ".join(errors)[:300]
            if kept:
                msg += f" {kept} metingen ontbraken in het antwoord en zijn bewaard."
            self.db.log_sync("garmin", "ok", msg, athlete.athlete_id)
        return updated

    # ------------------------------------------------------------------ push: Garmin Connect (unofficial)
    def _token_file(self, athlete_id: str) -> Path:
        return self.token_root / athlete_id / "tokens.json"

    def _save_tokens(self, athlete_id: str, api: Any) -> None:
        path = self._token_file(athlete_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(path.parent, 0o700)
        tmp = path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(api.client.dumps())
        os.replace(tmp, path)

    @_token_locked
    def connect_push(self, athlete: Athlete, email: str, password: str) -> str:
        """Log in to Garmin Connect. Returns 'ok' or 'needs_mfa' (then call finish_mfa)."""
        from garminconnect import Garmin

        self._wait_if_limited("garmin_push", athlete.athlete_id)
        api = Garmin(email=email, password=password, return_on_mfa=True, retry_attempts=1)
        with status.track("garmin_push", athlete.athlete_id, db=self.db):
            result, state = api.login()
        if result == "needs_mfa":
            with self._lock:
                self._pending_mfa[athlete.athlete_id] = ((api, state), time.time())
            return "needs_mfa"
        self._save_tokens(athlete.athlete_id, api)
        self.db.log_sync("garmin", "ok", "Garmin Connect gekoppeld voor workout-push.", athlete.athlete_id)
        return "ok"

    def mfa_pending(self, athlete_id: str) -> bool:
        with self._lock:
            item = self._pending_mfa.get(athlete_id)
            if item and time.time() - item[1] > 600:
                self._pending_mfa.pop(athlete_id, None)
                return False
            return item is not None

    @_token_locked
    def finish_mfa(self, athlete: Athlete, code: str) -> None:
        with self._lock:
            item = self._pending_mfa.pop(athlete.athlete_id, None)
        if not item or time.time() - item[1] > 600:
            raise GarminError("MFA-sessie verlopen. Log opnieuw in.")
        api, state = item[0]
        self._wait_if_limited("garmin_push", athlete.athlete_id)
        with status.track("garmin_push", athlete.athlete_id, db=self.db):
            api.resume_login(state, code.strip())
        self._save_tokens(athlete.athlete_id, api)
        self.db.log_sync("garmin", "ok", "Garmin Connect gekoppeld voor workout-push (MFA).", athlete.athlete_id)

    @_token_locked
    def heart_rate_settings(self, athlete: Athlete) -> dict[str, Any]:
        """Max and threshold heart rate as set in Garmin Connect (read-only, with the stored push session).
        Running settings go before the default ones."""
        api = self._push_api(athlete)
        try:
            rows = _rows(api.connectapi("/biometric-service/heartRateZones"))
        except Exception as exc:
            if status.is_rate_limit(exc):
                status.fail("garmin_push", athlete.athlete_id, exc, db=self.db)
            raise
        finally:
            self._save_tokens(athlete.athlete_id, api)  # the login may have refreshed them
        by_sport = {str(r.get("sport") or "").upper(): r for r in rows}
        out: dict[str, Any] = {}
        for sport in ("RUNNING", "DEFAULT"):
            row = by_sport.get(sport) or {}
            for key, name in (("max_hr", "maxHeartRateUsed"), ("lthr", "lactateThresholdHeartRateUsed")):
                if out.get(key) is None:
                    out[key] = row.get(name)
        return out

    def disconnect_push(self, athlete_id: str) -> None:
        path = self._token_file(athlete_id)
        if path.exists():
            path.unlink()

    def _push_api(self, athlete: Athlete) -> Any:
        from garminconnect import Garmin

        self._wait_if_limited("garmin_push", athlete.athlete_id)
        path = self._token_file(athlete.athlete_id)
        api = Garmin(retry_attempts=1)
        try:
            api.login(tokenstore=str(path))
        except Exception as exc:
            status.fail("garmin_push", athlete.athlete_id, exc, db=self.db)
            raise
        return api

    @_token_locked
    def check_push(self, athlete: Athlete) -> None:
        """One small read with the stored session. Sends nothing to the watch and never logs in with a password."""
        from garminconnect import Garmin

        self._wait_if_limited("garmin_push", athlete.athlete_id)
        api = Garmin(retry_attempts=0)
        try:
            api.client.load(str(self._token_file(athlete.athlete_id)))  # reads the file, sends nothing
        except Exception:
            raise GarminError("Opgeslagen Garmin-sessie geweigerd: onleesbaar.") from None
        # Not api.login(): that reads the profile and settings, and asks for a password when the session is dead.
        # An expired token is refreshed here, so that a refusal or a rate limit is not mistaken for something else.
        if api.client._token_expires_soon():
            try:
                api.client._refresh_di_token()
            except Exception as exc:
                if getattr(exc, "status_code", None) in (400, 401, 403):
                    raise GarminError("Opgeslagen Garmin-sessie geweigerd.") from None
                raise
            self._save_tokens(athlete.athlete_id, api)
        api.client.connectapi("/userprofile-service/socialProfile")

    @_token_locked
    def push_planned_workouts(self, athlete: Athlete, workouts: list[PlannedWorkout]) -> int:
        """Mirror the next PUSH_HORIZON_DAYS of planned runs into the Garmin Connect calendar.

        Idempotent: each pushed workout is tracked by (date, content hash) in ``garmin_pushes``. Unchanged
        workouts are skipped, changed ones are updated in place (same id, calendar entry stays), and
        workouts that left the plan are unscheduled and deleted.
        """
        if not self.push_configured(athlete):
            return 0
        if athlete.shadow_mode:
            self.db.log_sync("watch_push", "skipped", "Horloge gepauzeerd: workouts niet naar Garmin gestuurd.", athlete.athlete_id)
            return 0
        today = date.today()
        horizon = today + timedelta(days=PUSH_HORIZON_DAYS)
        desired: dict[str, tuple[PlannedWorkout, dict[str, Any], str]] = {}
        for w in workouts:
            if w.status != "planned" or not w.steps or not (today <= w.scheduled_date < horizon):
                continue
            payload = workout_to_garmin_json(w)
            digest = hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()[:20]
            desired[w.scheduled_date.isoformat()] = (w, payload, digest)

        state = self.db.get_garmin_pushes(athlete.athlete_id)
        api = None
        pushed = removed = 0
        try:
            # 1. Workouts that are no longer planned on that date: take them off the calendar + library
            for d_iso, entry in list(state.items()):
                if d_iso in desired:
                    continue
                if d_iso < today.isoformat():
                    self.db.delete_garmin_push(athlete.athlete_id, d_iso)  # history: leave Garmin as-is
                    continue
                api = api or self._push_api(athlete)
                if entry.get("schedule_id"):
                    try:
                        api.unschedule_workout(entry["schedule_id"])
                    except Exception as exc:
                        if status.is_rate_limit(exc):
                            raise
                        logger.info("Garmin unschedule %s failed (already gone?): %s", entry["schedule_id"], exc)
                try:
                    api.delete_workout(entry["workout_id"])
                except Exception as exc:
                    if status.is_rate_limit(exc):
                        raise
                    logger.info("Garmin delete %s failed (already gone?): %s", entry["workout_id"], exc)
                self.db.delete_garmin_push(athlete.athlete_id, d_iso)
                removed += 1
            # 2. New or changed workouts
            for d_iso, (_w, payload, digest) in sorted(desired.items()):
                prev = state.get(d_iso)
                if prev and prev["digest"] == digest:
                    continue
                api = api or self._push_api(athlete)
                if prev:
                    # Changed: replace in place (PUT keeps the id, so the calendar entry stays valid)
                    try:
                        api.update_workout(prev["workout_id"], payload)
                        self.db.set_garmin_push(athlete.athlete_id, d_iso, prev["workout_id"], digest, prev.get("schedule_id", ""))
                        pushed += 1
                        continue
                    except Exception as exc:  # deleted in Garmin by the user: fall through and re-create
                        if status.is_rate_limit(exc):
                            raise
                        logger.info("Garmin update %s failed, re-creating: %s", prev["workout_id"], exc)
                created = api.upload_workout(payload)
                wid = created.get("workoutId") if isinstance(created, dict) else None
                if not wid:
                    raise GarminError(f"Upload gaf geen workoutId terug: {str(created)[:200]}")
                sched = api.schedule_workout(wid, d_iso)
                sid = ""
                if isinstance(sched, dict):
                    sid = str(sched.get("workoutScheduleId") or sched.get("scheduledWorkoutId") or sched.get("id") or "")
                self.db.set_garmin_push(athlete.athlete_id, d_iso, str(wid), digest, sid)
                pushed += 1
            if api is not None:
                if pushed or removed:
                    try:  # nudge Garmin to sync the calendar to the watch now (best effort)
                        api.send_scheduled_workouts_to_devices()
                    except Exception as exc:
                        logger.info("Garmin send-to-devices failed: %s", exc)
                self._save_tokens(athlete.athlete_id, api)  # persist refreshed tokens
        except GarminPaused as exc:
            self.db.log_sync("watch_push", "skipped", str(exc), athlete.athlete_id)
            return 0
        except Exception as exc:
            status.fail("garmin_push", athlete.athlete_id, exc, db=self.db)
            self.db.log_sync("watch_push", "error", f"Garmin push: {exc}"[:500], athlete.athlete_id)
            raise
        if api is not None:
            status.ok("garmin_push", athlete.athlete_id, db=self.db)
        self.db.log_sync(
            "watch_push",
            "ok",
            f"Garmin Connect: {pushed} workout(s) gepusht of bijgewerkt, {removed} verwijderd, {len(desired)} in de komende {PUSH_HORIZON_DAYS} dagen.",
            athlete.athlete_id,
        )
        return pushed

    # ------------------------------------------------------------------ courses: Garmin Connect
    @_token_locked
    def upload_course(
        self,
        athlete: Athlete,
        name: str,
        track: list[dict[str, float]],
    ) -> tuple[str, str]:
        """Upload a running route as a Garmin Connect Course and queue it for the watch.

        Builds Garmin's native CourseDTO (activityTypePk=1 running, rulePK=2 private,
        hasTurnDetectionDisabled=False so Garmin generates native turn-by-turn cues in FIT),
        saves it via ``POST /course-service/course``, and queues it onto the athlete's
        last-used Garmin device via ``devicemessage-service``.
        Returns ``(course_id, course_url)``.
        """
        if not self.push_configured(athlete):
            raise GarminError("Garmin Connect is niet gekoppeld voor dit profiel (Instellingen -> Garmin Connect).")
        if not track or len(track) < 2:
            raise GarminError("Route heeft te weinig GPS-punten voor Garmin Connect.")

        from routing.geometry import cumulative_distances_m

        api = self._push_api(athlete)
        clean_name = (name or "RunCoach Route").strip()[:48]
        pts = [(float(p["Lat"]), float(p["Lon"])) for p in track]
        cum = cumulative_distances_m(pts)
        total_m = round(cum[-1], 2)
        elevs = [float(p.get("Ele", 25.0)) for p in track]
        gain = sum(max(0.0, elevs[i] - elevs[i - 1]) for i in range(1, len(elevs)))
        loss = sum(max(0.0, elevs[i - 1] - elevs[i]) for i in range(1, len(elevs)))

        geo_points = [
            {
                "latitude": round(pts[i][0], 6),
                "longitude": round(pts[i][1], 6),
                "elevation": round(elevs[i], 1),
                "distance": round(cum[i], 2),
                "timestamp": None,
            }
            for i in range(len(pts))
        ]
        payload = {
            "courseName": clean_name,
            "activityTypePk": 1,
            "rulePK": 2,
            "sourceTypeId": 3,
            "elevationSource": 2,
            "distanceMeter": total_m,
            "elevationGainMeter": round(gain, 1),
            "elevationLossMeter": round(loss, 1),
            "openStreetMap": False,
            "matchedToSegments": False,
            "includeLaps": False,
            "hasTurnDetectionDisabled": False,
            "favorite": False,
            "coordinateSystem": "WGS84",
            "startPoint": geo_points[0],
            "courseLines": [
                {
                    "sortOrder": 1,
                    "numberOfPoints": len(geo_points),
                    "distanceInMeters": total_m,
                    "bearing": 0.0,
                    "points": None,
                    "coordinateSystem": None,
                    "originalCoordinateSystem": None,
                }
            ],
            "geoPoints": geo_points,
            "coursePoints": [],
        }
        with status.track("garmin_push", athlete.athlete_id, db=self.db):
            created = api.create_course(payload)
            cid = created.get("courseId") if isinstance(created, dict) else None
            if not cid:
                raise GarminError(f"Garmin koers opslaan gaf geen courseId terug: {str(created)[:200]}")

        cid_str = str(cid)
        warning = self._send_course_to_watch(api, athlete, cid_str, clean_name)

        self._save_tokens(athlete.athlete_id, api)
        url = f"https://connect.garmin.com/modern/course/{cid_str}"
        return CourseUpload(cid_str, url, warning)

    def _send_course_to_watch(self, api: Any, athlete: Athlete, cid: str, name: str) -> str:
        """Queue one course on the last-used device, with one request.

        Returns "" when Garmin accepted it, else a warning for the athlete. Never raises: the course is saved.
        Whether the watch has fetched it is not checked: a fetched message and a lost one look the same.
        garminconnect has no method for courses (``push_workout_to_device`` is workouts only).
        """
        # IMPORTANT: pass the real `dev_id` in the FIT URL path (`/course/fit/{cid}/{dev_id}`)
        # instead of `/0`! With `/0`, Garmin's FIT compiler omits all turn-by-turn `course_point`
        # records (0 arrows/prompts on non-map watches like Forerunner 165); with the real
        # `dev_id`, Garmin automatically compiles native left/right turn-by-turn cues into FIT.
        try:
            dev_id = int((api.get_device_last_used() or {}).get("userDeviceId") or 0)
        except Exception as exc:
            logger.warning("Garmin course %s: no device: %s", cid, status.clean(exc))
            return WATCH_NOT_SENT
        if not dev_id:
            return WATCH_NOT_SENT
        message = {
            "deviceId": dev_id,
            "messageUrl": f"course-service/course/fit/{cid}/{dev_id}?elevation=true",
            "messageType": "courses",
            "groupName": None,
            "messageName": name,
            "priority": 1,
            "fileType": "FIT",
            "metaDataId": int(cid),
        }
        try:
            # Without api=True: an accepted request with an unexpected body is no failure
            api.client.post("connectapi", api.garmin_connect_devicemessage_url, json=[message])
        except Exception as exc:
            logger.warning("Garmin send course %s to device failed: %s", cid, status.clean(exc))
            if status.classify(exc) == "rate":
                status.fail("garmin_push", athlete.athlete_id, exc, db=self.db)
                return WATCH_NOT_SENT
            # After a timeout Garmin can still have queued it
            return "" if self._course_queued(api, cid) else WATCH_NOT_SENT
        return ""

    @staticmethod
    def _course_queued(api: Any, cid: str) -> bool:
        """Is the course in the pending device messages? False says little: the watch may have fetched it."""
        try:
            rows = api.get_device_messages()["messages"]
            # The list holds the id in "metaData", unlike the message that is sent
            return any(m["messageType"] == "courses" and str(m["metaData"]["metaDataId"]) == cid for m in rows)
        except Exception as exc:
            logger.warning("Garmin device messages unreadable: %s", status.clean(exc))
            return False

    @_token_locked
    def delete_stale_courses(
        self, athlete: Athlete, name_prefix: str, keep_ids: set[str], before_id: str, hands_off: set[str] = frozenset()
    ) -> list[str]:
        """Delete courses whose name starts with ``name_prefix`` (the app's own, for one date) that no
        route uses any more. Returns the deleted names.

        Only courses older than ``before_id`` (the one just uploaded), never a Garmin favourite.
        Nothing when the account holds a course of ``hands_off``: it is shared with a runner who keeps theirs.
        """
        if not name_prefix.startswith("RC ") or not self._token_file(athlete.athlete_id).is_file():
            return []
        api = self._push_api(athlete)
        data = api.get_courses()
        rows = data.get("coursesForUser") if isinstance(data, dict) else data
        rows = rows if isinstance(rows, list) else []
        if any(str(c.get("courseId")) in hands_off for c in rows):
            return []
        removed: list[str] = []
        for c in rows:
            cid, name = str(c.get("courseId") or ""), str(c.get("courseName") or "")
            if not name.startswith(name_prefix) or not is_app_course_name(name) or cid in keep_ids or c.get("favorite"):
                continue
            if not (cid.isdigit() and before_id.isdigit() and int(cid) < int(before_id)):
                continue
            try:
                api.delete_course(cid)
                removed.append(name)
            except Exception as exc:
                logger.warning("Garmin delete_course %s failed: %s", cid, status.clean(exc))
        self._save_tokens(athlete.athlete_id, api)
        return removed

    @_token_locked
    def delete_unneeded_courses(
        self,
        athlete: Athlete,
        judge: Callable[[set[str]], Callable[[str, str], bool]],
        on_deleted: Callable[[str, str], None],
    ) -> int:
        """Delete the courses that ``judge(listed ids)(course_id, name)`` says may go. Returns how many.

        ``judge`` is asked after the list was read, so a route stored in the meantime is not lost.
        Never a Garmin favourite. ``on_deleted`` runs right after each delete. Stops at a rate limit
        or after two failed deletes in a row.
        """
        if not self._token_file(athlete.athlete_id).is_file():
            return 0
        api = self._push_api(athlete)
        with status.track("garmin_push", athlete.athlete_id, db=self.db):
            data = api.get_courses()
        rows = data.get("coursesForUser") if isinstance(data, dict) else data
        rows = rows if isinstance(rows, list) else []
        deletable = judge({str(c.get("courseId")) for c in rows})
        removed = failed = 0
        for c in rows:
            cid, name = str(c.get("courseId") or ""), str(c.get("courseName") or "")
            if not cid or c.get("favorite") or not deletable(cid, name):
                continue
            try:
                api.delete_course(cid)
            except Exception as exc:
                logger.warning("Garmin delete_course %s failed: %s", cid, status.clean(exc))
                failed += 1
                if status.is_rate_limit(exc):
                    status.fail("garmin_push", athlete.athlete_id, exc, db=self.db)
                    break
                if failed >= 2:
                    break
                continue
            failed = 0
            removed += 1
            try:
                on_deleted(cid, name)
            except Exception as exc:
                logger.warning("Garmin course %s deleted but not recorded: %s", cid, status.clean(exc))
        self._save_tokens(athlete.athlete_id, api)
        return removed

    @_token_locked
    def delete_course(self, athlete: Athlete, course_id: str) -> bool:
        """Delete a Garmin Connect course by ID (retries once if Garmin still indexes a brand-new course)."""
        if not course_id or not self.push_configured(athlete):
            return False
        api = self._push_api(athlete)
        for attempt in range(3):
            try:
                api.delete_course(course_id)
                self._save_tokens(athlete.athlete_id, api)
                return True
            except Exception as exc:
                msg = str(exc).lower()
                if "404" in msg or "not found" in msg:
                    return True
                if ("429" in msg or "not yet ready" in msg) and attempt < 2:
                    time.sleep(3.5)
                    continue
                logger.info("Garmin delete_course %s failed: %s", course_id, exc)
                return False
        return False
