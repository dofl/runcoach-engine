"""TrainAsOne-style Post-Workout Adherence Scoring (Planned vs. Executed).

Compares a completed running Activity against the PlannedWorkout scheduled for that date:
- Duration % (actual_moving_time / planned_duration * 100)
- Distance % (actual_distance / planned_distance * 100)
- Pace % (planned_avg_pace / actual_avg_pace * 100; >100% = faster, <100% = slower)
- Composite Adherence % centered around 100.0% (symmetric TAO gauge: under-shooting pulls left,
  over-shooting/over-running pulls right, 92–108% earns the green star sweet spot).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from models import Activity, PlannedWorkout

RUN_SPORTS = {"run", "trailrun", "virtualrun", "treadmill"}


@dataclass
class WorkoutAdherence:
    adherence_pct: float  # Centered on 100.0%
    duration_pct: float
    distance_pct: float
    pace_pct: float
    band: str  # green, lightgreen, yellow, orange, red
    has_star: bool
    label_nl: str
    feedback_nl: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "adherence_pct": round(self.adherence_pct, 1),
            "duration_pct": round(self.duration_pct, 1),
            "distance_pct": round(self.distance_pct, 1),
            "pace_pct": round(self.pace_pct, 1),
            "band": self.band,
            "has_star": self.has_star,
            "label_nl": self.label_nl,
            "feedback_nl": self.feedback_nl,
        }


def adherence_band_for_pct(pct: float) -> tuple[str, bool, str]:
    """Return (band, has_star, Dutch label) for a 100%-centered adherence percentage."""
    dev = abs(pct - 100.0)
    if dev <= 8.0:
        return ("green", True, "Uitstekend")
    if dev <= 15.0:
        return ("lightgreen", True, "Goed")
    if dev <= 25.0:
        return ("yellow", False, "Afwijkend")
    if dev <= 38.0:
        return ("orange", False, "Sterk afwijkend")
    return ("red", False, "Buiten bereik")


def compute_workout_adherence(
    planned: PlannedWorkout, activity: Activity
) -> WorkoutAdherence:
    """Compute TrainAsOne-style Adherence, Duration & Distance percentages."""
    plan_dur = max(60.0, float(planned.total_duration_sec))
    plan_dist = max(200.0, float(planned.estimated_distance_m))
    act_dur = max(1.0, float(activity.moving_time_sec))
    act_dist = max(1.0, float(activity.distance_m))

    duration_pct = (act_dur / plan_dur) * 100.0
    distance_pct = (act_dist / plan_dist) * 100.0

    plan_pace = plan_dur / (plan_dist / 1000.0)
    act_pace = act_dur / (act_dist / 1000.0)
    pace_pct = (plan_pace / max(120.0, act_pace)) * 100.0

    # Weighted composite centered at 100%
    weighted = 0.45 * duration_pct + 0.35 * distance_pct + 0.20 * pace_pct

    # Anti-cancellation guard: if duration & distance deviate strongly in opposite directions,
    # preserve the dominant deviation rather than letting opposite errors cancel to ~100%.
    d_dev = duration_pct - 100.0
    s_dev = distance_pct - 100.0
    p_dev = pace_pct - 100.0
    max_abs = max(abs(d_dev), abs(s_dev), abs(p_dev))
    if max_abs > 16.0 and abs(weighted - 100.0) < max_abs * 0.45:
        dom = max([d_dev, s_dev, p_dev], key=abs)
        adherence_pct = 100.0 + dom * 0.85
    else:
        adherence_pct = weighted

    adherence_pct = round(max(10.0, min(200.0, adherence_pct)), 1)
    duration_pct = round(max(10.0, min(200.0, duration_pct)), 1)
    distance_pct = round(max(10.0, min(200.0, distance_pct)), 1)
    pace_pct = round(max(50.0, min(160.0, pace_pct)), 1)

    band, has_star, label_nl = adherence_band_for_pct(adherence_pct)

    if band == "green":
        feedback = "Uitstekend op schema gelopen — duur, afstand en tempo sluiten nauw aan bij het plan."
    elif band == "lightgreen":
        direction = "iets steviger/langer" if adherence_pct > 100 else "iets korter/rustiger"
        feedback = f"Goed uitgevoerd ({direction} dan gepland); past prima binnen je belastingsruimte."
    elif adherence_pct > 115.0:
        if planned.intensity_bucket == "easy":
            feedback = (
                f"Ruimer/sneller dan gepland ({adherence_pct:.0f}%). "
                "Let op dat rustige runs echt rustig blijven zodat je pezen en herstel op peil blijven."
            )
        else:
            feedback = f"Langer of sneller uitgevoerd dan gepland ({adherence_pct:.0f}%) — je volgende dagen passen zich automatisch aan."
    else:
        feedback = f"Korter of rustiger uitgevoerd dan gepland ({adherence_pct:.0f}%) — geen probleem, het schema herrekent automatisch door."

    return WorkoutAdherence(
        adherence_pct=adherence_pct,
        duration_pct=duration_pct,
        distance_pct=distance_pct,
        pace_pct=pace_pct,
        band=band,
        has_star=has_star,
        label_nl=label_nl,
        feedback_nl=feedback,
    )


def match_activities_to_planned(
    activities: list[Activity],
    planned_workouts: list[PlannedWorkout],
) -> dict[str, tuple[PlannedWorkout, WorkoutAdherence]]:
    """Map activity_id -> (PlannedWorkout, WorkoutAdherence) for same-day completed runs."""
    plan_by_date = {
        w.scheduled_date: w
        for w in planned_workouts
        if w.status != "skipped"
    }
    # Pick the primary (longest) running activity per date
    best_act_by_date: dict = {}
    for a in activities:
        if a.sport_type.lower() not in RUN_SPORTS or a.moving_time_sec < 120:
            continue
        prev = best_act_by_date.get(a.run_date)
        if prev is None or a.moving_time_sec > prev.moving_time_sec:
            best_act_by_date[a.run_date] = a

    matched: dict[str, tuple[PlannedWorkout, WorkoutAdherence]] = {}
    for d, act in best_act_by_date.items():
        pw = plan_by_date.get(d)
        if pw is not None:
            matched[act.activity_id] = (pw, compute_workout_adherence(pw, act))
    return matched
