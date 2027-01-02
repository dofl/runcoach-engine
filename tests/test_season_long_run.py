"""A season with little weekly volume: the long run goes before the other runs, and the texts stay honest."""

from __future__ import annotations

import unittest
from dataclasses import replace
from datetime import date, timedelta

from coach.run_data import coming_plan
from engine.optimizer import TYPE_SPECS
from engine.season import Season, expected_long_runs, hold_note, season_overview, time_notes
from models import Goal, Preferences
from tests.base import RunCoachTestCase
from tests.test_multi_race import MON, athlete, optimizer_for, prefs, run

AS_OF = MON - timedelta(days=2)  # a Saturday
LONGEST = 64


def sparse_prefs(name: str = "") -> Preferences:
    p = prefs()
    p.preferred_days = []
    p.min_minutes_by_day = {"wed": 30}
    first = Goal(race_date=AS_OF + timedelta(weeks=14), priority="main", race_name=name)
    first.set_distance(27)
    p.set_races([first, Goal(goal_type="10k", race_date=AS_OF + timedelta(weeks=24), race_name=name)], AS_OF)
    return p


def sparse_runs(today: date = AS_OF) -> list:
    """Few runs with empty weeks in between, and one much longer run a few days ago."""
    return [run(today - timedelta(days=back), minutes) for back, minutes in ((42, 35), (35, 38), (28, 40), (10, 40), (2, LONGEST))]


class SparseSeasonTests(unittest.TestCase):
    def setUp(self) -> None:
        self.optimizer, self.plan = optimizer_for(sparse_prefs(), AS_OF, sparse_runs(), risk_band="yellow")

    def week(self, index: int) -> list:
        start = MON + timedelta(weeks=index)
        return [w for w in self.plan if start <= w.scheduled_date < start + timedelta(weeks=1)]

    def test_both_coming_weeks_have_their_long_run_and_nothing_hard(self) -> None:
        for index in (0, 1):
            week = self.week(index)
            minutes = {w.workout_type: w.total_duration_sec // 60 for w in week}
            self.assertGreaterEqual(minutes.get("LONG_RUN", 0), LONGEST - 4, minutes)
            self.assertLessEqual(max(minutes.values()), LONGEST, minutes)  # yellow: no growth
            self.assertFalse([w.workout_type for w in week if TYPE_SPECS[w.workout_type][2]])
            self.assertEqual(len(week), 2, minutes)
            self.assertIn("zodat de lange duurloop past", next(w for w in week if w.workout_type == "LONG_RUN").reasoning)

    def test_the_week_grows_no_further_than_the_long_run_and_one_other(self) -> None:
        for index in (1, 2):
            self.assertLessEqual(self.optimizer.week_target_mins[index], self.optimizer.week_target_lr_mins[index] + 28)

    def test_no_build_up_on_orange(self) -> None:
        _, workouts = optimizer_for(sparse_prefs(), AS_OF, sparse_runs(), risk_band="orange")
        self.assertLess(max(w.total_duration_sec // 60 for w in workouts), LONGEST - 20)


class HonestTextTests(unittest.TestCase):
    def snap(self, band: str):
        optimizer, _ = optimizer_for(sparse_prefs(), AS_OF, sparse_runs())
        return replace(optimizer.snap, risk_band=band, recent_longest_min_30d=float(LONGEST))

    def test_the_promise_says_when_the_long_run_is_held(self) -> None:
        green, yellow, red = (self.snap(band) for band in ("green", "yellow", "red"))
        self.assertEqual(hold_note(green), "")
        self.assertIn(f"niet langer dan {LONGEST} minuten", time_notes(sparse_prefs(), AS_OF, yellow)[-1])
        self.assertIn("duurloop niet op", time_notes(sparse_prefs(), AS_OF, red)[-1])
        season = Season(sparse_prefs(), green)
        first = [next(iter(expected_long_runs(season, AS_OF, LONGEST, False, s).values())) for s in (green, yellow, red)]
        self.assertGreater(first[0], LONGEST)
        self.assertEqual(first[1:], [LONGEST, 0.0])

    def test_the_promise_says_when_a_week_is_too_small_for_it(self) -> None:
        small, big = (replace(self.snap("green"), chronic_weekly_min_28d=m) for m in (55.0, 400.0))
        for lines in (time_notes, lambda p, d, s: season_overview(p, d, LONGEST, s)):
            self.assertIn("ongeveer 55 minuten per week", "\n".join(lines(sparse_prefs(), AS_OF, small)))
            self.assertNotIn("minuten per week. Een", "\n".join(lines(sparse_prefs(), AS_OF, big)))

    def test_overview_has_the_weeks_and_no_race_names(self) -> None:
        text = "\n".join(season_overview(sparse_prefs("Plaatsnaamloop"), AS_OF, LONGEST, self.snap("yellow")))
        self.assertIn("opbouwen naar je 27 km", text)
        self.assertIn(f"4 jan {LONGEST}, 11 jan", text)
        self.assertNotIn("Plaatsnaamloop", text)
        self.assertEqual(season_overview(Preferences(), AS_OF, LONGEST), [])


class CoachSeasonTests(RunCoachTestCase):
    def test_the_coach_reads_the_season_with_the_plan(self) -> None:
        today = date.today()
        a = self.db.get_athlete("runner_a")
        a.preferences = athlete(prefs()).preferences
        race = Goal(race_date=today + timedelta(weeks=14), race_name="Plaatsnaamloop")
        race.set_distance(27)
        a.preferences.set_races([race], today)
        self.db.upsert_athlete(a)
        text = coming_plan(self.service, a, today)
        self.assertIn("Verwachte lange duurloop", text)
        self.assertNotIn("Plaatsnaamloop", text)


if __name__ == "__main__":
    unittest.main()
