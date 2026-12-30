"""A calmer walk must never count for more load than a brisker one (synthetic data only)."""

from __future__ import annotations

import unittest
from datetime import date, datetime

from engine.metrics import compute_activity_loads
from models import Activity, Athlete

TODAY = date(2026, 12, 28)


def _athlete(**kw) -> Athlete:
    base = {"athlete_id": "s", "name": "S", "sex": "male", "watch_platform": "x",
            "watch_model": "x", "hr_max": 190, "hr_rest": 55, "vdot": 40.0}
    return Athlete(**{**base, **kw})


def _activity(d: date, sport: str = "Run", avg_hr: float = 145.0, dist: int = 10000) -> Activity:
    return Activity(
        activity_id=f"{sport}-{d}", athlete_id="s", source="t", external_id=f"{sport}-{d}",
        start_time=datetime(d.year, d.month, d.day, 12), sport_type=sport, distance_m=dist,
        moving_time_sec=3600, elapsed_time_sec=3600, avg_hr=avg_hr, max_hr=avg_hr + 12,
    )


class CrossTrainingLoadTest(unittest.TestCase):
    def test_lower_heart_rate_never_gives_more_load(self) -> None:
        loads = [
            compute_activity_loads(_activity(TODAY, "Walk", avg_hr=hr, dist=4000), _athlete()).training_load
            for hr in (60.0, 70.0, 71.0, 85.0, 100.0)
        ]
        self.assertEqual(loads, sorted(loads))


if __name__ == "__main__":
    unittest.main()
