"""A race with its own distance: what is stored, the long runs, the texts and every place that sets a goal."""

from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from datetime import date, timedelta
from unittest.mock import patch

import cli
from coach.claude import TOOLS, check_arguments
from coach.nl_parser import parse_dutch_message
from coach.service import CoachService
from engine.jump import longest_before
from engine.planner import compute_fitness_snapshot
from engine.season import Season, estimated_seconds, expected_seconds, parse_clock, race_label, season_lines, season_warnings, time_notes
from models import Goal, Preferences
from tests.test_multi_race import MON, athlete, optimizer_for, plan, prefs, regular, run, sunday
from tests.test_web_actions import WebTestCase
from web.components.races import races_state

TODAY = date.today()
SNAP = replace(compute_fitness_snapshot(athlete(prefs()), [], MON), pred_5k_sec=1500, pred_hm_sec=6900)


def race(km: float, week: int = 24, **kw) -> Goal:
    goal = Goal(race_date=sunday(week), **kw)
    goal.set_distance(km)
    return goal


def with_race(goal: Goal, runs: int = 3, **kw) -> Preferences:
    p = prefs(runs=runs, **kw)
    p.set_races([goal], MON)
    return p


class StorageTests(unittest.TestCase):
    def test_an_existing_goal_is_stored_as_before(self) -> None:
        old = {"goal_type": "half_marathon", "race_date": "2027-04-11", "target_time_sec": None, "race_name": ""}
        self.assertEqual(Goal.from_dict(old).to_dict(), old)
        self.assertIsNone(Season.of(Preferences.from_dict({"goal": old})))

    def test_own_distance_survives_storage(self) -> None:
        p = with_race(race(26))
        again = Preferences.from_dict(json.loads(json.dumps(p.to_dict()))).goal
        self.assertEqual((again.goal_type, again.distance_km, again.km), ("half_marathon", 26, 26))
        self.assertIsNotNone(Season.of(p))

    def test_limits_and_standard_distances(self) -> None:
        for km in (2, 101, -5, float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                Goal().set_distance(km)
        self.assertEqual((race(21.1).distance_km, race(21.1).goal_type), (None, "half_marathon"))
        self.assertEqual([race(k).goal_type for k in (5.5, 15, 30, 31)], ["5k", "10k", "half_marathon", "marathon"])
        self.assertIsNone(Goal.from_dict({"distance_km": "veel"}).distance_km)
        self.assertEqual(race_label(race(26.5)), "26,5 km")


class TimeOnFeetTests(unittest.TestCase):
    def test_target_time_goes_before_the_estimate(self) -> None:
        self.assertEqual(expected_seconds(race(26, target_time_sec=12000), SNAP), 12000)
        self.assertAlmostEqual(expected_seconds(race(26), SNAP), estimated_seconds(26, SNAP))
        self.assertAlmostEqual(estimated_seconds(5, SNAP), 1500)
        self.assertAlmostEqual(estimated_seconds(21.0975, SNAP), 6900)

    def test_long_run_peak(self) -> None:
        def peak(goal: Goal, runs: int = 3) -> int:
            return Season(with_race(goal, runs), SNAP).peak_long_run(goal)

        self.assertEqual(peak(race(26)), 115)
        self.assertEqual(peak(race(30)), 135)  # 80% of the estimate
        self.assertEqual(peak(race(26, target_time_sec=14400)), 150)  # the cap
        self.assertEqual(peak(race(50)), 180)
        self.assertEqual(peak(race(30, target_time_sec=14400), runs=2), 135)
        self.assertEqual(peak(race(26, target_time_sec=7800)), 115)  # a fast runner: never below the road distance
        self.assertLess(peak(race(15)), 100)

    def test_the_text_states_where_the_time_comes_from(self) -> None:
        note = time_notes(with_race(race(26)), MON, SNAP)[0]
        for part in ("26 km", "recente trainingen", "vuistregel", "minuten"):
            self.assertIn(part, note)
        self.assertIn("streeftijd", time_notes(with_race(race(26, target_time_sec=11000)), MON, SNAP)[0])

    def test_warns_when_there_is_not_enough_time(self) -> None:
        soon = season_warnings(with_race(race(26, week=6)), MON, 45, {}, SNAP)
        self.assertIn("te weinig tijd", soon[0])
        self.assertEqual(season_warnings(with_race(race(26, week=32)), MON, 60, {}, SNAP), [])
        self.assertIn("26 km", season_lines(with_race(race(26)), MON, 60, SNAP)[0])

    def test_ultra_and_impossible_target(self) -> None:
        self.assertTrue(any("ultra" in x for x in season_warnings(with_race(race(60, week=40)), MON, 60, {}, SNAP)))
        fast = season_warnings(with_race(race(26, week=30, target_time_sec=5400)), MON, 90, {}, SNAP)
        self.assertTrue(any("te snel" in x for x in fast))

    def test_target_time_fits_the_distance(self) -> None:
        self.assertEqual(parse_clock("3:30", "half_marathon", 26), 12600)
        with self.assertRaises(ValueError):
            parse_clock("0:40", "half_marathon", 26)


class PlanTests(unittest.TestCase):
    def test_build_up_within_the_ten_percent_rule(self) -> None:
        goal = race(26, week=16)
        p = with_race(goal)
        acts = regular(MON - timedelta(days=1), long_run=60)
        longest, final = [], []
        for week in range(16):
            monday = MON + timedelta(weeks=week)
            workouts = [w for w in plan(p, monday, acts) if w.scheduled_date < monday + timedelta(weeks=1)]
            training = []
            for w in workouts:
                minutes = w.total_duration_sec / 60
                if w.workout_type != "RACE":
                    before = longest_before([(a.run_date, a.moving_time_sec / 60) for a in acts], w.scheduled_date)
                    self.assertLessEqual(minutes, max(30, before * 1.10 + 1), w.scheduled_date)
                    training.append(minutes)
                else:
                    final.append((w, compute_fitness_snapshot(athlete(p), acts, monday)))
                acts.append(run(w.scheduled_date, minutes))
            longest.append(max(training, default=0))
        self.assertGreaterEqual(max(longest), 105)
        self.assertLess(longest[-1], 60)  # taper
        workout, snap = final[0]
        self.assertEqual(workout.title, "Wedstrijddag: 26 km")
        self.assertAlmostEqual(workout.total_duration_sec / 60, expected_seconds(goal, snap) / 60, delta=15)

    def test_after_a_break_the_long_run_is_not_lifted(self) -> None:
        acts = [run(MON - timedelta(days=30), 60), run(MON - timedelta(days=24), 60)]
        workouts = plan(with_race(race(26, week=12)), MON, acts)
        self.assertLessEqual(max(w.total_duration_sec / 60 for w in workouts if w.scheduled_date < MON + timedelta(weeks=1)), 35)


class LoadRoomTests(unittest.TestCase):
    def test_an_own_distance_gets_the_room_of_several_races_on_good_days(self) -> None:
        own, standard = with_race(race(26)), with_race(race(21.1))
        acts = regular(MON)

        def caps(p: Preferences, **snap) -> tuple[float, float]:
            opt = optimizer_for(p, MON, acts, **snap)[0]
            return opt.cv_acwr_cap, opt.mech_acwr_cap

        calm = {"risk_band": "green", "days_since_last_run": 1}
        base, more = caps(standard, **calm), caps(own, **calm)
        self.assertGreater(more[0], base[0])
        self.assertLessEqual(more[0], 1.40)
        self.assertLessEqual(more[1], 1.36)
        for unsafe in ({"risk_band": "yellow", "days_since_last_run": 1}, {"risk_band": "green", "days_since_last_run": 8}):
            self.assertEqual(caps(own, **unsafe), caps(standard, **unsafe), unsafe)


class EntryPointTests(WebTestCase):
    DAY = TODAY + timedelta(days=120)

    def save(self, **row) -> str:
        fields = {"date": self.DAY.isoformat(), "type": "custom", "name": "", "target": "", "priority": "", "km": "26"}
        fields.update(row)
        return self.act("preferences", has_races="1", races_shown=races_state(self.athlete().preferences),
                        **{f"races_{k}": v for k, v in fields.items()})

    def goal(self) -> Goal:
        return self.athlete().preferences.goal

    def page(self, tab: str, section: str = "") -> str:
        return self.web.get(f"/?athlete=runner_a&tab={tab}&section={section}").get_data(as_text=True)

    def test_settings_page(self) -> None:
        self.assertIn("opgeslagen", self.save(km="26,0", target="3:30"))
        goal = self.goal()
        self.assertEqual((goal.distance_km, goal.target_time_sec), (26, 12600))
        page = self.page("settings", "training")
        for part in ('value="26"', "Eigen afstand", "26 km", "vuistregel"):
            self.assertIn(part, page)
        self.assertIn("26 km", self.page("plan"))
        self.assertIn("Verander je 26 km", self.page("analytics"))
        for km in ("", "x", "500"):
            self.assertIn("Niet opgeslagen", self.save(km=km))
        self.assertEqual(self.goal().distance_km, 26)

    def test_a_page_without_the_new_fields_still_saves(self) -> None:
        msg = self.act("preferences", has_races="1", races_shown=races_state(self.athlete().preferences), races_date=self.DAY.isoformat(),
                       races_type="10k", races_name="", races_target="", races_priority="")
        self.assertIn("opgeslagen", msg)
        self.assertFalse(self.goal().custom)

    def test_race_calculator_replaces_the_own_distance(self) -> None:
        self.save()
        self.act("preferences", goal_type="half_marathon", race_date=self.DAY.isoformat())
        self.assertFalse(self.goal().custom)

    def test_coach_chat_and_cli_goal(self) -> None:
        intent = parse_dutch_message(f"mijn doel is een wedstrijd van 26 km op {self.DAY.isoformat()}", TODAY)
        self.assertEqual((intent.params["goal_type"], intent.params["distance_km"]), ("half_marathon", 26))
        self.assertNotIn("distance_km", parse_dutch_message(f"doel 10 km op {self.DAY.isoformat()}", TODAY).params)
        check_arguments(TOOLS, "set_goal", {"goal_type": "half_marathon", "distance_km": 26.0}, TODAY)
        with self.assertRaises(ValueError):
            check_arguments(TOOLS, "set_goal", {"goal_type": "half_marathon", "distance_km": 500}, TODAY)

        def set_goal(goal_type: str, **kw) -> Goal:
            self.service.set_goal("runner_a", goal_type, race_date=self.DAY, **kw)
            return self.goal()

        self.assertEqual(set_goal("general_fitness", distance_km=26).goal_type, "half_marathon")
        self.assertEqual(set_goal("half_marathon", race_name="Bosloop").km, 26)  # a rename keeps the distance
        self.assertFalse(set_goal("half_marathon", distance_km=21.1).custom)
        with self.assertRaises(ValueError):
            set_goal("general_fitness", distance_km=500)
        with self.assertRaises(ValueError):
            self.service.set_goal("runner_a", "10k", distance_km=26)

    def test_calendar_shows_the_race(self) -> None:
        self.service.set_goal("runner_a", "general_fitness", race_date=TODAY + timedelta(days=5), distance_km=26)
        self.assertIn("26 km", self.web.get(f"/calendar/runner_a/{self.athlete().ics_token}.ics").get_data(as_text=True))


class NamedRaceAndReplyTests(WebTestCase):
    DAY = TODAY + timedelta(days=120)

    def test_a_km_figure_does_not_replace_a_named_race(self) -> None:
        for text, kind in (("doel: halve marathon op 2027-05-12, ik loop nu 10 km", "half_marathon"),
                           ("doel marathon op 2027-05-12, 15 km per week", "marathon"),
                           ("mijn doel is een hm, nu 12 km", "half_marathon")):
            params = parse_dutch_message(text, TODAY).params
            self.assertEqual((params["goal_type"], params.get("distance_km")), (kind, None), text)
        # "21" in the date is not a half marathon
        self.assertEqual(parse_dutch_message("doel 26 km op 2027-05-21", TODAY).params["distance_km"], 26)

    def test_the_reply_names_the_distance_that_stays(self) -> None:
        self.service.set_goal("runner_a", "general_fitness", race_date=self.DAY, distance_km=26)
        athlete = self.db.get_athlete("runner_a")
        reply = CoachService(self.service).handle_message(athlete, f"doel halve marathon op {self.DAY}", use_agy=False, today=TODAY)
        self.assertIn("26 KM", reply.text)
        self.assertNotIn("HALF_MARATHON", reply.text)

    def test_the_command_line_names_the_distance_that_stays(self) -> None:
        out = io.StringIO()
        self.service.set_goal("runner_a", "general_fitness", race_date=self.DAY, distance_km=26)
        with patch("cli.RunCoachService", return_value=self.service), redirect_stdout(out), \
                patch("sys.argv", ["cli.py", "goal", "runner_a", "half_marathon", "--race-date", self.DAY.isoformat()]):
            cli.main()
        self.assertIn("OK: doel 26 km", out.getvalue())

    def test_a_long_trail_target_time_is_accepted(self) -> None:
        self.assertEqual(parse_clock("5:00", "half_marathon", 26), 18000)
        self.assertEqual(parse_clock("52:30", "10k", 12), 3150)  # still minutes and seconds
        with self.assertRaises(ValueError):
            parse_clock("9:00", "half_marathon", 26)


if __name__ == "__main__":
    unittest.main()
