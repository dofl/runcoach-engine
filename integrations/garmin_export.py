"""Direct Garmin Connect Workout JSON serializer (optional alternative to Intervals.icu).

Produces Garmin Connect structured workout JSON for any Garmin watch that supports structured
workouts. Uploaded and scheduled by integrations/garmin.py (python-garminconnect).
"""

from __future__ import annotations

from typing import Any

from models import PlannedWorkout, WorkoutStep


STEP_TYPE_MAP = {
    "warmup": {"stepTypeId": 1, "stepTypeKey": "warmup"},
    "cooldown": {"stepTypeId": 2, "stepTypeKey": "cooldown"},
    "active": {"stepTypeId": 3, "stepTypeKey": "interval"},
    "recovery": {"stepTypeId": 4, "stepTypeKey": "recovery"},
    "stride": {"stepTypeId": 3, "stepTypeKey": "interval"},
}


def _garmin_target(step: WorkoutStep) -> dict[str, Any]:
    if step.target_type == "hr_zone" and step.hr_low and step.hr_high:
        return {
            "targetType": {"workoutTargetTypeId": 4, "workoutTargetTypeKey": "heart.rate.zone"},
            "targetValueOne": float(step.hr_low),
            "targetValueTwo": float(step.hr_high),
        }
    if step.target_type == "pace" and step.pace_fast_sec and step.pace_slow_sec:
        # Garmin Connect expects speed in m/s (valueOne = slower, valueTwo = faster)
        slow_mps = round(1000.0 / max(120, step.pace_slow_sec), 3)
        fast_mps = round(1000.0 / max(120, step.pace_fast_sec), 3)
        return {
            "targetType": {"workoutTargetTypeId": 6, "workoutTargetTypeKey": "pace.zone"},
            "targetValueOne": slow_mps,
            "targetValueTwo": fast_mps,
        }
    return {
        "targetType": {"workoutTargetTypeId": 1, "workoutTargetTypeKey": "no.target"},
        "targetValueOne": None,
        "targetValueTwo": None,
    }


def _to_garmin_step(step: WorkoutStep, counter: list[int]) -> dict[str, Any]:
    """Serialize one step. ``counter`` is a shared running stepOrder: Garmin requires every
    stepOrder in a workout (including steps nested in repeat groups) to be unique and sequential."""
    counter[0] += 1
    order = counter[0]
    if step.substeps:
        children = [_to_garmin_step(sub, counter) for sub in step.substeps]
        return {
            "type": "RepeatGroupDTO",
            "stepOrder": order,
            "stepType": {"stepTypeId": 6, "stepTypeKey": "repeat"},
            "numberOfIterations": step.repeat,
            "endCondition": {"conditionTypeId": 7, "conditionTypeKey": "iterations"},
            "endConditionValue": float(step.repeat),
            "smartRepeat": False,
            "workoutSteps": children,
        }

    target = _garmin_target(step)
    return {
        "type": "ExecutableStepDTO",
        "stepOrder": order,
        "stepType": STEP_TYPE_MAP.get(step.step_type, STEP_TYPE_MAP["active"]),
        "description": (step.label + (f" — {step.notes}" if step.notes else ""))[:500],
        "endCondition": {"conditionTypeId": 2, "conditionTypeKey": "time"},
        "endConditionValue": float(step.duration_sec),
        "targetType": target["targetType"],
        "targetValueOne": target["targetValueOne"],
        "targetValueTwo": target["targetValueTwo"],
    }


def workout_to_garmin_json(workout: PlannedWorkout) -> dict[str, Any]:
    """Serialize PlannedWorkout into Garmin Connect workout payload."""
    counter = [0]
    garmin_steps = [_to_garmin_step(s, counter) for s in workout.steps]
    return {
        # Shown on the watch: keep it short (Garmin truncates long names on-device)
        "workoutName": f"RunCoach {workout.scheduled_date.strftime('%d-%m')} {workout.title}"[:80],
        "description": (workout.reasoning or "")[:1000],
        "sportType": {"sportTypeId": 1, "sportTypeKey": "running"},
        "estimatedDurationInSecs": workout.total_duration_sec,
        "estimatedDistanceInMeters": workout.estimated_distance_m,
        "workoutSegments": [
            {
                "segmentOrder": 1,
                "sportType": {"sportTypeId": 1, "sportTypeKey": "running"},
                "workoutSteps": garmin_steps,
            }
        ],
    }
