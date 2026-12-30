"""The long-term load must not drop on the 90th day of history (synthetic data only)."""

from __future__ import annotations

import unittest
from datetime import date, datetime, timedelta

from engine.metrics import compute_activity_loads, compute_fitness_snapshot
from models import Activity, Athlete
from web.analytics import compute_fitness_timeseries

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


class ChronicLoadStartupTest(unittest.TestCase):
    def _snap(self, history_days: int):
        first = TODAY - timedelta(days=history_days - 1)
        ath = _athlete()
        acts = [
            compute_activity_loads(_activity(first + timedelta(days=k)), ath)
            for k in range(history_days)
            if (TODAY - first - timedelta(days=k)).days % 7 in (0, 2, 4)
        ]
        return compute_fitness_snapshot(ath, acts, TODAY)

    def test_no_drop_at_day_90(self) -> None:
        before, after = self._snap(89), self._snap(90)
        self.assertAlmostEqual(after.mech_ctl, before.mech_ctl, delta=0.03 * before.mech_ctl)
        self.assertAlmostEqual(after.ctl, before.ctl, delta=0.03 * before.ctl)
        self.assertAlmostEqual(self._snap(300).mech_ctl, before.mech_ctl, delta=0.03 * before.mech_ctl)

    def test_return_after_long_break_is_not_scaled_up(self) -> None:
        """History older than the 140-day window means the average is not starting up."""
        ath = _athlete()
        recent = [compute_activity_loads(_activity(TODAY - timedelta(days=k)), ath) for k in range(0, 30, 3)]
        old = compute_activity_loads(_activity(TODAY - timedelta(days=200)), ath)
        with_history = compute_fitness_snapshot(ath, [old, *recent], TODAY)
        new_runner = compute_fitness_snapshot(ath, recent, TODAY)
        self.assertLess(with_history.mech_ctl, 0.6 * new_runner.mech_ctl)


class ChartStartupTest(unittest.TestCase):
    """The fitness chart corrects its start-up in the same way as the snapshot."""

    def _today(self, days_ago: range | list[int]) -> float:
        ath = _athlete()
        acts = [compute_activity_loads(_activity(TODAY - timedelta(days=k)), ath) for k in days_ago]
        series = compute_fitness_timeseries(ath, acts, [], TODAY)
        return next(p["ctl"] for p in series if p["date"] == TODAY.isoformat())

    def test_no_drop_at_day_90(self) -> None:
        before = self._today([k for k in range(89) if k % 7 in (0, 2, 4)])
        for days in (90, 300):
            self.assertAlmostEqual(self._today([k for k in range(days) if k % 7 in (0, 2, 4)]), before, delta=0.03 * before)

    def test_return_after_long_break_is_not_scaled_up(self) -> None:
        recent = list(range(0, 30, 3))
        self.assertLess(self._today([*recent, 200]), 0.6 * self._today(recent))


if __name__ == "__main__":
    unittest.main()
