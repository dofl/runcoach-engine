"""Analytics helpers for TrainAsONE-style visualizations (Fit Scores, Weekly Duration, CTL/ATL & Step Bars)."""

from __future__ import annotations

import math
from datetime import date, timedelta

from engine.external_sport import (
    EXTERNAL_TRACKED_SPORTS,
    estimate_match_loads,
    get_match_minutes_for_date,
)
from models import Activity, Athlete, FitnessSnapshot, PlannedWorkout, WorkoutStep


def compute_tao_fit_scores(athlete: Athlete, snap: FitnessSnapshot) -> dict:
    """Compute TrainAsONE-style Fit Scores (Speed, Goal, Endurance on 0-100 scale)."""
    twin = athlete.twin_profile or {}
    # Speed score calibrated from VDOT (VDOT 30->42, 40->61, 50->78, 60->92)
    speed = max(18.0, min(99.0, round(24.0 + (athlete.vdot - 20.0) * 1.85, 1)))
    # Endurance score from Dual-Load CTL + Digital Twin durability
    durability = float(twin.get("durability_index", 0.78))
    endurance_raw = 18.0 + min(52.0, snap.ctl * 1.45) + max(0.0, (durability - 0.65) * 75.0)
    endurance = max(15.0, min(99.0, round(endurance_raw, 1)))
    # Goal readiness blends Speed, Endurance, and Injury Safety
    safety_factor = max(0.75, 1.0 - max(0.0, snap.injury_risk - 0.15) * 0.6)
    goal = max(15.0, min(99.0, round((speed * 0.48 + endurance * 0.52) * safety_factor, 1)))

    eff = snap.efficiency_trend_pct
    speed_trend = "up" if eff >= 0.5 else ("down" if eff <= -2.5 else "flat")
    endur_trend = "up" if snap.ctl >= 8.0 and snap.tsb >= -12.0 else "flat"
    goal_trend = "up" if (speed_trend == "up" or endur_trend == "up") and snap.injury_risk < 0.35 else "flat"

    return {
        "speed": speed,
        "goal": goal,
        "endurance": endurance,
        "speed_trend": speed_trend,
        "goal_trend": goal_trend,
        "endurance_trend": endur_trend,
    }


def compute_weekly_duration_bars(
    activities: list[Activity],
    planned_workouts: list[PlannedWorkout],
    today: date,
    past_weeks: int = 10,
    future_weeks: int = 3,
) -> list[dict]:
    """Build weekly running duration bars (TAO Weekly Duration chart: orange completed + grey planned)."""
    this_mon = today - timedelta(days=today.weekday())
    bars: list[dict] = []

    run_acts = [
        a for a in activities
        if a.sport_type.lower() in ("run", "trailrun", "virtualrun", "treadmill")
    ]
    active_ws = [w for w in planned_workouts if w.status not in ("skipped", "missed")]

    for offset in range(-past_weeks, future_weeks):
        w_mon = this_mon + timedelta(days=offset * 7)
        w_sun = w_mon + timedelta(days=6)
        done_min = sum(a.moving_time_sec for a in run_acts if w_mon <= a.run_date <= w_sun) // 60
        done_dates = {a.run_date for a in run_acts if w_mon <= a.run_date <= w_sun}
        plan_min = (
            sum(
                w.total_duration_sec
                for w in active_ws
                if w_mon <= w.scheduled_date <= w_sun and w.scheduled_date not in done_dates
            )
            // 60
        )
        bars.append(
            {
                "week_start": w_mon.isoformat(),
                "is_current": offset == 0,
                "is_future": offset > 0,
                "done_min": int(done_min),
                "plan_min": int(plan_min),
                "total_min": int(done_min + plan_min),
            }
        )
    return bars


def compute_fitness_timeseries(
    athlete: Athlete,
    activities: list[Activity],
    planned_workouts: list[PlannedWorkout],
    as_of: date,
    history_days: int = 28,
    future_days: int = 21,
) -> list[dict]:
    """Return daily CTL/ATL/TSB points for history + projected future plan (including football matches)."""
    start_calc = as_of - timedelta(days=120)
    daily_load: dict[date, float] = {}
    tracked_ext_dates: set[date] = set()
    earliest: date | None = None

    for a in activities:
        if start_calc <= a.run_date <= as_of:
            daily_load[a.run_date] = daily_load.get(a.run_date, 0.0) + a.training_load
            if a.sport_type.lower() in EXTERNAL_TRACKED_SPORTS:
                tracked_ext_dates.add(a.run_date)
            if earliest is None or a.run_date < earliest:
                earliest = a.run_date

    planned_map: dict[date, float] = {}
    for w in planned_workouts:
        if w.scheduled_date > as_of and w.status == "planned":
            planned_map[w.scheduled_date] = planned_map.get(w.scheduled_date, 0.0) + w.estimated_load

    # History from before the window means the averages are not starting up (as in engine/metrics.py)
    if any(a.run_date < start_calc for a in activities):
        earliest = start_calc

    end_calc = as_of + timedelta(days=future_days)

    match_mins_by_day: dict[date, int] = {}
    if athlete.preferences.external_sport.enabled:
        lvl = athlete.preferences.external_sport.intensity_level
        c_day = start_calc
        while c_day <= end_calc:
            if c_day not in tracked_ext_dates:
                m_min = get_match_minutes_for_date(athlete.preferences, c_day)
                if m_min > 0:
                    m_cv, _ = estimate_match_loads(m_min, lvl)
                    match_mins_by_day[c_day] = m_min
                    if c_day <= as_of:
                        daily_load[c_day] = daily_load.get(c_day, 0.0) + m_cv
                        if earliest is None or c_day < earliest:
                            earliest = c_day
                    else:
                        planned_map[c_day] = planned_map.get(c_day, 0.0) + m_cv
            c_day += timedelta(days=1)

    ewma_start = min(earliest, as_of - timedelta(days=history_days)) if earliest else (as_of - timedelta(days=history_days))

    k_ctl = 1.0 - math.exp(-1.0 / 42.0)
    k_atl = 1.0 - math.exp(-1.0 / 7.0)
    ctl = 0.0
    atl = 0.0
    days_since_first = 0

    window_start = as_of - timedelta(days=history_days)
    series: list[dict] = []
    cur = ewma_start
    while cur <= end_calc:
        is_future = cur > as_of
        load = planned_map.get(cur, 0.0) if is_future else daily_load.get(cur, 0.0)
        ctl = ctl + k_ctl * (load - ctl)
        atl = atl + k_atl * (load - atl)
        if earliest and cur >= earliest:
            days_since_first += 1

        disp_ctl = ctl
        disp_atl = atl
        if earliest and days_since_first >= 7:
            disp_ctl = ctl / max(0.25, 1.0 - math.exp(-days_since_first / 42.0))
            disp_atl = atl / max(0.50, 1.0 - math.exp(-days_since_first / 7.0))

        if cur >= window_start:
            series.append(
                {
                    "date": cur.isoformat(),
                    "ctl": round(disp_ctl, 1),
                    "atl": round(disp_atl, 1),
                    "tsb": round(disp_ctl - disp_atl, 1),
                    "load": round(load, 1),
                    "future": is_future,
                    "match_min": match_mins_by_day.get(cur, 0),
                }
            )
        cur += timedelta(days=1)

    return series


def flatten_workout_segments(workout: PlannedWorkout) -> list[dict]:
    """Flatten workout steps into authentic TrainAsONE proportional blocks."""
    flat: list[tuple[WorkoutStep, str]] = []
    for step in workout.steps:
        if step.substeps:
            for _ in range(max(1, step.repeat)):
                for sub in step.substeps:
                    flat.append((sub, step.step_type))
        else:
            flat.append((step, step.step_type))

    total = max(1, sum(s.duration_sec for s, _ in flat))
    blocks: list[dict] = []
    for s, parent_type in flat:
        pct = max(2.2, (s.duration_sec / total) * 100.0)
        lbl = s.label.lower()
        # Authentic TrainAsONE step palette (matched from 2026 App Store & Web Showcase):
        # Warmup/Recovery: #6DC26F | Easy/Economy: #43A047 | Tempo/Sub-T: #EB5E28 | Fast/Interval: #E53935
        if s.step_type in ("warmup", "cooldown", "recovery"):
            zone, color, height = "Z1", "#6DC26F", 38
        elif "stride" in lbl or "snel" in lbl or "maximaal" in lbl or parent_type == "stride":
            zone, color, height = "Z5", "#E53935", 100
        elif "sub-threshold" in lbl or "cruise" in lbl or "drempel" in lbl or "z4" in lbl or "wedstrijd" in lbl:
            zone, color, height = "Z4", "#E53935" if "drempel" in lbl else "#EB5E28", 86
        elif "steady" in lbl or "z3" in lbl or "economy-test" in lbl:
            zone, color, height = "Z3", "#F59E0B", 70
        else:
            zone, color, height = "Z2", "#43A047", 60
        blocks.append(
            {
                "label": s.label,
                "duration_sec": s.duration_sec,
                "width_pct": round(pct, 2),
                "height_pct": height,
                "color": color,
                "zone": zone,
            }
        )
    return blocks
