"""Import full running history from a free Strava account archive (activities.csv or export .zip).

Strava's free 'Download Your Archive' export includes `activities.csv` with every
historical activity's date, sport type, distance, moving/elapsed time, avg/max HR,
elevation gain, cadence, and perceived exertion.
Supports both English and Dutch Strava CSV column headers.
"""

from __future__ import annotations

import csv
import io
import zipfile
from datetime import datetime

from db import Database
from engine.metrics import compute_activity_loads
from models import Activity, Athlete


MAX_UNCOMPRESSED_CSV_BYTES = 50 * 1024 * 1024  # 50 MB zip-bomb protection


# Maps normalized header variants (EN & NL) to canonical keys
COLUMN_ALIASES: dict[str, tuple[str, ...]] = {
    "id": ("activity id", "activiteits-id", "activiteit-id"),
    "date": ("activity date", "activiteitsdatum", "datum van activiteit"),
    "name": ("activity name", "naam van activiteit", "activiteitsnaam"),
    "type": ("activity type", "type activiteit", "activiteitstype"),
    "elapsed": ("elapsed time", "verstreken tijd"),
    "moving": ("moving time", "beweegtijd", "tijd in beweging"),
    "distance": ("distance", "afstand"),
    "avg_hr": ("average heart rate", "gemiddelde hartslag"),
    "max_hr": ("max heart rate", "maximale hartslag", "max. hartslag"),
    "elev": ("elevation gain", "hoogtewinst", "totale hoogtewinst"),
    "cadence": ("average cadence", "gemiddelde cadans"),
    "rpe": ("perceived exertion", "waargenomen inspanning"),
}

DATE_FORMATS = (
    "%b %d, %Y, %I:%M:%S %p",  # Oct 12, 2025, 6:15:22 PM
    "%b %d, %Y, %H:%M:%S",
    "%d %b %Y, %H:%M:%S",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%dT%H:%M:%S",
    "%d-%m-%Y %H:%M:%S",
)

SPORT_MAP = {
    "run": "Run",
    "hardlopen": "Run",
    "hardloopsessie": "Run",
    "trail run": "TrailRun",
    "trailrun": "TrailRun",
    "virtual run": "VirtualRun",
    "virtueel hardlopen": "VirtualRun",
    "virtuele hardloopsessie": "VirtualRun",
    "walk": "Walk",
    "wandelen": "Walk",
    "wandeling": "Walk",
    "hike": "Walk",
    "hiken": "Walk",
    "ride": "Ride",
    "fietsen": "Ride",
    "fietsrit": "Ride",
    "virtual ride": "VirtualRide",
    "virtuele fietsrit": "VirtualRide",
    "swim": "Swim",
    "zwemmen": "Swim",
    "zwemactiviteit": "Swim",
}


def _parse_float(val: str | None) -> float | None:
    if not val:
        return None
    s = val.strip().replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def _parse_strava_date(val: str) -> datetime | None:
    clean = val.strip()
    if not clean:
        return None
    # Dutch month abbreviations -> English for strptime
    nl_months = {
        "mrt": "Mar",
        "mei": "May",
        "okt": "Oct",
        "jan.": "Jan",
        "feb.": "Feb",
        "mrt.": "Mar",
        "apr.": "Apr",
        "jun.": "Jun",
        "jul.": "Jul",
        "aug.": "Aug",
        "sep.": "Sep",
        "okt.": "Oct",
        "nov.": "Nov",
        "dec.": "Dec",
    }
    tokens = clean.split()
    norm = " ".join(nl_months.get(t.lower(), t) for t in tokens)
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(norm, fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(clean.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def _resolve_columns(headers: list[str]) -> dict[str, list[int]]:
    """Map canonical keys to column indices (Strava CSV sometimes has duplicate column names)."""
    lowered = [h.strip().lower().lstrip("\ufeff") for h in headers]
    mapping: dict[str, list[int]] = {}
    for canon, aliases in COLUMN_ALIASES.items():
        idxs = [i for i, h in enumerate(lowered) if h in aliases]
        if idxs:
            mapping[canon] = idxs
    return mapping


def _first_non_empty(row: list[str], idxs: list[int] | None, prefer_last: bool = False) -> str:
    if not idxs:
        return ""
    ordered = reversed(idxs) if prefer_last else idxs
    for i in ordered:
        if i < len(row) and row[i].strip():
            return row[i].strip()
    return ""


def parse_strava_activities_csv(csv_text: str, athlete: Athlete) -> list[Activity]:
    """Parse Strava's activities.csv into RunCoach Activity objects."""
    reader = csv.reader(io.StringIO(csv_text))
    headers = next(reader, None)
    if not headers:
        return []
    cols = _resolve_columns(headers)
    if "date" not in cols or "distance" not in cols:
        raise ValueError("Ongeldig Strava CSV-bestand: kolommen 'Activity Date' en 'Distance' niet gevonden.")

    activities: list[Activity] = []
    for row_idx, row in enumerate(reader):
        if not row:
            continue
        dt = _parse_strava_date(_first_non_empty(row, cols.get("date")))
        if not dt:
            continue

        raw_type = _first_non_empty(row, cols.get("type")).lower()
        sport = SPORT_MAP.get(raw_type, raw_type.title() or "Run")

        moving = int(round(_parse_float(_first_non_empty(row, cols.get("moving"), prefer_last=True)) or 0))
        elapsed = int(round(_parse_float(_first_non_empty(row, cols.get("elapsed"), prefer_last=True)) or moving))
        if moving <= 0:
            moving = elapsed
        if moving <= 0:
            continue

        # Note: Strava CSV often has two Distance columns: first in km (e.g. "5.42") and second in meters (e.g. "5420.5")
        dist_idxs = cols.get("distance", [])
        dist_m = 0.0
        if len(dist_idxs) >= 2:
            v_last = _parse_float(_first_non_empty(row, [dist_idxs[-1]]))
            v_first = _parse_float(_first_non_empty(row, [dist_idxs[0]]))
            if v_last and v_last > 50:
                dist_m = v_last
            elif v_first:
                dist_m = v_first * 1000.0 if (v_first < 100 and moving >= 180) else v_first
        else:
            v = _parse_float(_first_non_empty(row, dist_idxs))
            if v:
                dist_m = v * 1000.0 if (v < 100 and moving >= 180) else v

        # Sanity guard: a "Run" >= 15 min slower than 12:00/km (<1.39 m/s) is a walk mislogged as Run
        if sport.lower() in ("run", "trailrun", "virtualrun") and moving >= 900 and dist_m > 0 and (dist_m / moving) < 1.39:
            sport = "Walk"

        avg_hr = _parse_float(_first_non_empty(row, cols.get("avg_hr"), prefer_last=True))
        max_hr = _parse_float(_first_non_empty(row, cols.get("max_hr"), prefer_last=True))
        elev = _parse_float(_first_non_empty(row, cols.get("elev"), prefer_last=True)) or 0.0
        cad = _parse_float(_first_non_empty(row, cols.get("cadence"), prefer_last=True))
        rpe_f = _parse_float(_first_non_empty(row, cols.get("rpe"), prefer_last=True))
        ext_id = _first_non_empty(row, cols.get("id")) or f"csv-{dt.strftime('%Y%m%d%H%M')}-{row_idx}"
        name = _first_non_empty(row, cols.get("name")) or sport

        act = Activity(
            activity_id=f"strava-csv-{athlete.athlete_id}-{ext_id}",
            athlete_id=athlete.athlete_id,
            source="strava_archive",
            external_id=ext_id,
            start_time=dt,
            sport_type=sport,
            distance_m=round(dist_m, 1),
            moving_time_sec=moving,
            elapsed_time_sec=max(moving, elapsed),
            avg_hr=avg_hr if (avg_hr and 60 <= avg_hr <= 225) else None,
            max_hr=max_hr if (max_hr and 80 <= max_hr <= 230) else None,
            elevation_gain_m=max(0.0, elev),
            avg_cadence=(cad * 2.0 if (cad and cad < 120 and "run" in sport.lower()) else cad),
            perceived_effort=int(round(rpe_f)) if rpe_f else None,
            name=name,
        )
        compute_activity_loads(act, athlete)
        activities.append(act)

    return activities


def import_strava_upload(
    db: Database, athlete: Athlete, filename: str, raw_bytes: bytes
) -> tuple[int, int]:
    """Import activities from uploaded activities.csv or Strava export .zip.

    Returns (newly_inserted_count, total_parsed_count).
    """
    csv_text: str | None = None
    fname_l = (filename or "").lower()

    if fname_l.endswith(".zip") or raw_bytes[:4] == b"PK\x03\x04":
        with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
            target = next(
                (n for n in zf.namelist() if n.lower().endswith("activities.csv")),
                None,
            )
            if not target:
                raise ValueError("Geen 'activities.csv' gevonden in het .zip-archief.")
            info = zf.getinfo(target)
            if info.file_size > MAX_UNCOMPRESSED_CSV_BYTES:
                raise ValueError(
                    f"Bestand 'activities.csv' is te groot ({info.file_size // (1024 * 1024)} MB, max 50 MB)."
                )
            with zf.open(target) as member:
                data = member.read(MAX_UNCOMPRESSED_CSV_BYTES + 1)
            if len(data) > MAX_UNCOMPRESSED_CSV_BYTES:
                raise ValueError("Uitgepakte 'activities.csv' overschrijdt limiet van 50 MB.")
            csv_text = data.decode("utf-8-sig", errors="replace")
    else:
        if len(raw_bytes) > MAX_UNCOMPRESSED_CSV_BYTES:
            raise ValueError("CSV-bestand overschrijdt limiet van 50 MB.")
        csv_text = raw_bytes.decode("utf-8-sig", errors="replace")

    acts = parse_strava_activities_csv(csv_text, athlete)
    inserted = 0
    for act in acts:
        if db.upsert_activity(act):
            inserted += 1

    db.log_sync(
        "strava_archive",
        "ok",
        f"Strava archief-import: {inserted} nieuwe van {len(acts)} activiteiten.",
        athlete.athlete_id,
    )
    return inserted, len(acts)
