"""A joint run estimates the mechanical load like a solo run does (synthetic data only)."""

from __future__ import annotations

import unittest
from copy import deepcopy
from datetime import date

from engine.calibration import pace_zones_from_vdot
from engine.joint_run import _recompute_workout_metrics
from engine.workouts import _estimate_mech_load, build_workout
from models import Athlete

TODAY = date(2026, 12, 28)


def _athlete(**kw) -> Athlete:
    base = {"athlete_id": "s", "name": "S", "sex": "male", "watch_platform": "x",
            "watch_model": "x", "hr_max": 190, "hr_rest": 55, "vdot": 40.0}
    return Athlete(**{**base, **kw})


class JointRunMechanicalLoadTest(unittest.TestCase):
    def test_joint_run_uses_the_same_pace_reference_as_solo(self) -> None:
        ath = _athlete()
        solo = build_workout(ath, TODAY, "EASY_RUN", 45, "base", "x")
        paces = pace_zones_from_vdot(ath.vdot)
        mid = round((paces.easy_fast_sec + paces.easy_slow_sec) / 2)
        joint = _recompute_workout_metrics(ath, deepcopy(solo))
        self.assertEqual(
            joint.estimated_mech_load,
            _estimate_mech_load(joint.estimated_distance_m, joint.total_duration_sec, mid),
        )


if __name__ == "__main__":
    unittest.main()
