"""Activities, readiness check-ins and daily wellness repository."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Collection
from datetime import date, datetime, timedelta

from models import Activity, ReadinessCheckin, WellnessDay

_MEASURED = ("resting_hr", "hrv_ms", "sleep_secs", "respiration_rpm", "spo2_pct", "steps")


def _similar_duration(row: sqlite3.Row, act: Activity) -> bool:
    """Sources measure pauses differently, so compare both moving and elapsed time: within 10 % (at least a minute)."""
    return any(
        abs(a - b) <= max(60, 0.1 * max(a, b))
        for a in (int(row["moving_time_sec"]), int(row["elapsed_time_sec"]))
        for b in (act.moving_time_sec, act.elapsed_time_sec)
    )


class ActivitiesMixin:
    def find_same_activity(self, act: Activity, start_utc: datetime) -> str | None:
        """External id of the stored activity that is this same recording, from any source, or None."""
        margin = timedelta(minutes=2)
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM activities WHERE athlete_id = ? AND (
                    (source = ? AND external_id = ?)
                    OR (source != 'strava_archive' AND start_time BETWEEN ? AND ?)
                    OR (source = 'strava_archive' AND start_time BETWEEN ? AND ?)  -- Strava's CSV is in UTC
                )
                """,
                (
                    act.athlete_id, act.source, act.external_id,
                    (act.start_time - margin).isoformat(), (act.start_time + margin).isoformat(),
                    (start_utc - margin).isoformat(), (start_utc + margin).isoformat(),
                ),
            ).fetchall()
        for r in rows:
            if (r["source"], r["external_id"]) == (act.source, act.external_id) or _similar_duration(r, act):
                return str(r["external_id"])
        return None

    def upsert_activity(self, act: Activity) -> bool:
        """Insert or update activity. Returns True if newly inserted.

        Deduplicates cross-source matches (e.g. Strava CSV archive in UTC vs
        Intervals.icu/Garmin in local time) by preferring the richer live record.
        """
        with self.connect() as conn:
            existing = conn.execute(
                """
                SELECT activity_id FROM activities
                WHERE athlete_id = ? AND source = ? AND external_id = ?
                """,
                (act.athlete_id, act.source, act.external_id),
            ).fetchone()
            if existing is None:
                day_lo = (act.start_time - timedelta(hours=3)).isoformat()
                day_hi = (act.start_time + timedelta(hours=3)).isoformat()
                cand_rows = conn.execute(
                    """
                    SELECT activity_id, source, perceived_effort, start_time, distance_m, moving_time_sec, elapsed_time_sec
                    FROM activities
                    WHERE athlete_id = ? AND source != ?
                      AND start_time BETWEEN ? AND ?
                    """,
                    (act.athlete_id, act.source, day_lo, day_hi),
                ).fetchall()
                for cr in cand_rows:
                    d_diff = abs(float(cr["distance_m"]) - float(act.distance_m))
                    d_tol = max(35.0, max(float(cr["distance_m"]), float(act.distance_m)) * 0.03)
                    t_diff = abs(int(cr["moving_time_sec"]) - int(act.moving_time_sec))
                    # Same start: then the moving time may differ more
                    s_diff = abs((datetime.fromisoformat(cr["start_time"]) - act.start_time).total_seconds())
                    if "strava_archive" in (act.source, cr["source"]):
                        # Strava's CSV is in UTC, so whole hours off. Another run can be too: ask for the same
                        # start within seconds and the same total time.
                        s_diff = min(s_diff % 3600, 3600 - s_diff % 3600)
                        aligned = s_diff <= 10 and abs(int(cr["elapsed_time_sec"]) - act.elapsed_time_sec) <= 60
                    else:
                        aligned = s_diff <= 120 and _similar_duration(cr, act)
                    if d_diff <= d_tol and (t_diff <= 20 or aligned):
                        if act.source in ("intervals", "garmin") and cr["source"] in ("strava_archive", "garmin_fit"):
                            if cr["perceived_effort"] is not None:  # the athlete's own rating moves along
                                act.perceived_effort = cr["perceived_effort"]
                            conn.execute(
                                "DELETE FROM activities WHERE activity_id = ?",
                                (cr["activity_id"],),
                            )
                            break
                        return False
            conn.execute(
                """
                INSERT INTO activities (
                    activity_id, athlete_id, source, external_id, start_time,
                    sport_type, distance_m, moving_time_sec, elapsed_time_sec,
                    avg_hr, max_hr, elevation_gain_m, avg_cadence,
                    perceived_effort, trimp, rtss, training_load, mech_load,
                    efficiency_factor, name, raw_json
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(athlete_id, source, external_id) DO UPDATE SET
                    start_time=excluded.start_time,
                    sport_type=excluded.sport_type,
                    distance_m=excluded.distance_m,
                    moving_time_sec=excluded.moving_time_sec,
                    elapsed_time_sec=excluded.elapsed_time_sec,
                    avg_hr=excluded.avg_hr,
                    max_hr=excluded.max_hr,
                    elevation_gain_m=excluded.elevation_gain_m,
                    avg_cadence=excluded.avg_cadence,
                    perceived_effort=COALESCE(activities.perceived_effort, excluded.perceived_effort),
                    trimp=excluded.trimp,
                    rtss=excluded.rtss,
                    training_load=excluded.training_load,
                    mech_load=excluded.mech_load,
                    efficiency_factor=excluded.efficiency_factor,
                    name=excluded.name,
                    raw_json=excluded.raw_json
                """,
                (
                    act.activity_id,
                    act.athlete_id,
                    act.source,
                    act.external_id,
                    act.start_time.isoformat(),
                    act.sport_type,
                    act.distance_m,
                    act.moving_time_sec,
                    act.elapsed_time_sec,
                    act.avg_hr,
                    act.max_hr,
                    act.elevation_gain_m,
                    act.avg_cadence,
                    act.perceived_effort,
                    act.trimp,
                    act.rtss,
                    act.training_load,
                    act.mech_load,
                    act.efficiency_factor,
                    act.name,
                    json.dumps(act.raw_json),
                ),
            )
        return existing is None

    def update_activity_rpe(self, athlete_id: str, activity_id: str, rpe: int) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE activities SET perceived_effort = ? WHERE athlete_id = ? AND activity_id = ?",
                (max(1, min(10, int(rpe))), athlete_id, activity_id),
            )

    def get_earliest_activity_date(self, athlete_id: str) -> date | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT MIN(start_time) AS earliest FROM activities WHERE athlete_id = ?",
                (athlete_id,),
            ).fetchone()
        if not row or not row["earliest"]:
            return None
        try:
            return datetime.fromisoformat(row["earliest"]).date()
        except Exception:
            return None

    def list_activities(
        self,
        athlete_id: str,
        since: date | None = None,
        until: date | None = None,
        running_only: bool = False,
    ) -> list[Activity]:
        clauses = ["athlete_id = ?"]
        params: list[object] = [athlete_id]
        if since:
            clauses.append("start_time >= ?")
            params.append(datetime.combine(since, datetime.min.time()).isoformat())
        if until:
            clauses.append("start_time <= ?")
            params.append(datetime.combine(until, datetime.max.time()).isoformat())
        if running_only:
            clauses.append("LOWER(sport_type) IN ('run', 'trailrun', 'virtualrun', 'treadmill')")
        sql = f"SELECT * FROM activities WHERE {' AND '.join(clauses)} ORDER BY start_time ASC"
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        result: list[Activity] = []
        for r in rows:
            keys = r.keys()
            result.append(
                Activity(
                    activity_id=r["activity_id"],
                    athlete_id=r["athlete_id"],
                    source=r["source"],
                    external_id=r["external_id"],
                    start_time=datetime.fromisoformat(r["start_time"]),
                    sport_type=r["sport_type"],
                    distance_m=float(r["distance_m"]),
                    moving_time_sec=int(r["moving_time_sec"]),
                    elapsed_time_sec=int(r["elapsed_time_sec"]),
                    avg_hr=float(r["avg_hr"]) if r["avg_hr"] is not None else None,
                    max_hr=float(r["max_hr"]) if r["max_hr"] is not None else None,
                    elevation_gain_m=float(r["elevation_gain_m"]),
                    avg_cadence=float(r["avg_cadence"]) if r["avg_cadence"] is not None else None,
                    perceived_effort=r["perceived_effort"],
                    trimp=float(r["trimp"]),
                    rtss=float(r["rtss"]),
                    training_load=float(r["training_load"]),
                    mech_load=float(r["mech_load"]) if "mech_load" in keys else 0.0,
                    efficiency_factor=(
                        float(r["efficiency_factor"]) if r["efficiency_factor"] is not None else None
                    ),
                    name=r["name"],
                    raw_json=json.loads(r["raw_json"] or "{}"),
                )
            )
        return result

    def upsert_readiness(self, checkin: ReadinessCheckin) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO readiness_checkins (
                    athlete_id, checkin_date, energy, soreness, sleep_quality,
                    sick, resting_hr, hrv_ms, note, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)
                ON CONFLICT(athlete_id, checkin_date) DO UPDATE SET
                    energy=excluded.energy,
                    soreness=excluded.soreness,
                    sleep_quality=excluded.sleep_quality,
                    sick=excluded.sick,
                    resting_hr=excluded.resting_hr,
                    hrv_ms=excluded.hrv_ms,
                    note=excluded.note,
                    updated_at=CURRENT_TIMESTAMP
                """,
                (
                    checkin.athlete_id,
                    checkin.checkin_date.isoformat(),
                    checkin.energy or 0,  # 0 = not given (the column is NOT NULL)
                    checkin.soreness,
                    checkin.sleep_quality or 0,
                    int(checkin.sick),
                    checkin.resting_hr,
                    checkin.hrv_ms,
                    checkin.note,
                ),
            )

    def get_latest_readiness(
        self, athlete_id: str, as_of: date, max_age_days: int = 3
    ) -> ReadinessCheckin | None:
        since = as_of - timedelta(days=max_age_days)
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM readiness_checkins
                WHERE athlete_id = ? AND checkin_date BETWEEN ? AND ?
                ORDER BY checkin_date DESC LIMIT 1
                """,
                (athlete_id, since.isoformat(), as_of.isoformat()),
            ).fetchone()
        if not row:
            return None
        return ReadinessCheckin(
            checkin_date=date.fromisoformat(row["checkin_date"]),
            athlete_id=row["athlete_id"],
            energy=int(row["energy"]) or None,
            soreness=int(row["soreness"]),
            sleep_quality=int(row["sleep_quality"]) or None,
            sick=bool(row["sick"]),
            resting_hr=row["resting_hr"],
            hrv_ms=row["hrv_ms"],
            note=row["note"] or "",
        )

    def upsert_wellness_day(self, w: WellnessDay, *, clear: Collection[str] = ()) -> None:
        """Store one day. A newer value (also a lower one) replaces the stored one; a missing value keeps it.

        Values read directly from Garmin win: another source only fills the gaps on such a day.
        ``clear``: "sleep_secs"/"hrv_ms" that Garmin itself no longer has (night deleted in Garmin Connect).
        """

        def merged(col: str) -> str:
            if col in clear:
                return f"{col} = excluded.{col}"
            return (
                f"{col} = CASE WHEN wellness_daily.source = 'garmin' AND excluded.source != 'garmin' "
                f"THEN COALESCE(wellness_daily.{col}, excluded.{col}) ELSE COALESCE(excluded.{col}, wellness_daily.{col}) END"
            )

        measured = ", ".join(merged(c) for c in _MEASURED)
        with self.connect() as conn:
            conn.execute(
                f"""
                INSERT INTO wellness_daily (
                    athlete_id, wellness_date, resting_hr, hrv_ms, hrv_type,
                    sleep_secs, respiration_rpm, spo2_pct, steps, weight_kg, vo2max, source, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)
                ON CONFLICT(athlete_id, wellness_date) DO UPDATE SET
                    {measured},
                    hrv_type = CASE
                        WHEN excluded.hrv_type = '' THEN wellness_daily.hrv_type
                        WHEN wellness_daily.source = 'garmin' AND excluded.source != 'garmin' AND wellness_daily.hrv_ms IS NOT NULL
                            THEN wellness_daily.hrv_type
                        ELSE excluded.hrv_type END,
                    weight_kg = COALESCE(excluded.weight_kg, wellness_daily.weight_kg),
                    vo2max = COALESCE(excluded.vo2max, wellness_daily.vo2max),
                    source = CASE WHEN wellness_daily.source = 'garmin' THEN 'garmin' ELSE excluded.source END,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (
                    w.athlete_id,
                    w.wellness_date.isoformat(),
                    w.resting_hr,
                    w.hrv_ms,
                    w.hrv_type,
                    w.sleep_secs,
                    w.respiration_rpm,
                    w.spo2_pct,
                    w.steps,
                    w.weight_kg,
                    w.vo2max,
                    w.source,
                ),
            )

    def list_wellness(
        self,
        athlete_id: str,
        since: date | None = None,
        until: date | None = None,
    ) -> list[WellnessDay]:
        q = "SELECT * FROM wellness_daily WHERE athlete_id = ?"
        params: list[object] = [athlete_id]
        if since:
            q += " AND wellness_date >= ?"
            params.append(since.isoformat())
        if until:
            q += " AND wellness_date <= ?"
            params.append(until.isoformat())
        q += " ORDER BY wellness_date ASC"
        with self.connect() as conn:
            rows = conn.execute(q, params).fetchall()
        out: list[WellnessDay] = []
        for r in rows:
            out.append(
                WellnessDay(
                    wellness_date=date.fromisoformat(r["wellness_date"]),
                    athlete_id=r["athlete_id"],
                    resting_hr=float(r["resting_hr"]) if r["resting_hr"] is not None else None,
                    hrv_ms=float(r["hrv_ms"]) if r["hrv_ms"] is not None else None,
                    hrv_type=str(r["hrv_type"] or ""),
                    sleep_secs=int(r["sleep_secs"]) if r["sleep_secs"] is not None else None,
                    respiration_rpm=float(r["respiration_rpm"]) if r["respiration_rpm"] is not None else None,
                    spo2_pct=float(r["spo2_pct"]) if r["spo2_pct"] is not None else None,
                    steps=int(r["steps"]) if r["steps"] is not None else None,
                    weight_kg=float(r["weight_kg"]) if r["weight_kg"] is not None else None,
                    vo2max=float(r["vo2max"]) if r["vo2max"] is not None else None,
                    source=str(r["source"] or "intervals"),
                )
            )
        return out

    def count_wellness(self, athlete_id: str) -> int:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM wellness_daily WHERE athlete_id = ?", (athlete_id,)
            ).fetchone()
        return int(row["c"]) if row else 0
