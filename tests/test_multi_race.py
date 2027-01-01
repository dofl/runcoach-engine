"""Several races in one season: the calendar, the plans, the settings page and every other place that sets a goal."""

from __future__ import annotations

import io
import json
import re
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import cli
from coach.claude import ClaudeCoach
from coach.service import CoachService
from engine.optimizer import TYPE_SPECS, TrajectoryOptimizer
from engine.planner import _season_week_minutes, compute_fitness_snapshot, determine_training_phase, generate_adaptive_plan
from engine.season import MAIN, SIDE, Season, day_nl, monday, next_step, parse_clock, priority, season_lines, season_warnings
from models import Activity, Athlete, DayOverride, Goal, Preferences
from routing.models import GeneratedRoute
from tests.test_web_actions import WebTestCase
from web.components.races import races_state

MON = date(2027, 1, 4)
TODAY = date.today()
WEEK = timedelta(days=7)


def sunday(week: int) -> date:
    """Sunday of week `week` (1 = the week of MON)."""
    return MON + timedelta(days=7 * week - 1)


def prefs(*races: tuple[str, date], runs: int = 3, **kw) -> Preferences:
    p = Preferences(runs_per_week=runs, preferred_days=["tue", "thu", "sun"], injury_sensitivity="balanced", enable_assessments=False, **kw)
    p.set_races([Goal(goal_type=t, race_date=d) for t, d in races], MON)
    return p


def athlete(p: Preferences) -> Athlete:
    return Athlete(athlete_id="synth", name="Synth", sex="male", watch_platform="garmin", watch_model="x", hr_max=188, hr_rest=54,
                   lthr=168, vdot=40.0, preferences=p)


def run(day: date, minutes: float) -> Activity:
    return Activity(activity_id=f"{day}", athlete_id="synth", source="sim", external_id=f"{day}",
                    start_time=datetime(day.year, day.month, day.day, 18), sport_type="Run", distance_m=minutes * 160,
                    moving_time_sec=int(minutes * 60), elapsed_time_sec=int(minutes * 60), avg_hr=138, max_hr=150, name="Duurloop")


def regular(until: date, long_run: float = 50, weeks: int = 10) -> list[Activity]:
    start = monday(until)
    return [run(start - w * WEEK + timedelta(days=d), m) for w in range(weeks, 0, -1) for d, m in ((1, 35), (3, 35), (6, long_run))]


def plan(p: Preferences, as_of: date, acts: list[Activity], **kw):
    return generate_adaptive_plan(athlete(p), acts, as_of, horizon_days=21, **kw)[0]


class ModelTests(unittest.TestCase):
    def test_one_goal_is_stored_exactly_as_before(self) -> None:
        old = {"goal_type": "10k", "race_date": "2027-04-11", "target_time_sec": 3000, "race_name": "Loop"}
        p = Preferences.from_dict({"goal": old})
        self.assertEqual((p.races, p.to_dict()["goal"]), ([], old))
        self.assertNotIn("races", p.to_dict())
        self.assertEqual([r.race_name for r in p.all_races()], ["Loop"])  # and it shows up as the first race
        self.assertIsNone(Season.of(p))
        self.assertEqual(Preferences().all_races(), [])

    def test_races_survive_storage_and_the_goal_is_the_next_one(self) -> None:
        p = prefs(("half_marathon", sunday(30)), ("10k", sunday(12)))
        p = Preferences.from_dict(json.loads(json.dumps(p.to_dict())))
        self.assertEqual([r.goal_type for r in p.races], ["10k", "half_marathon"])
        for today, goal in ((MON, "10k"), (sunday(12), "10k"), (sunday(12) + timedelta(days=1), "half_marathon"), (sunday(40), "half_marathon")):
            p.refresh_goal(today)
            self.assertEqual(p.goal.goal_type, goal, today)

    def test_back_to_one_race_and_to_none(self) -> None:
        p = prefs(("10k", sunday(12)), ("half_marathon", sunday(30)))
        p.set_races(p.races[1:], MON)
        self.assertEqual((p.races, p.goal.race_date), ([], sunday(30)))
        p.set_races([], MON)
        self.assertEqual((p.goal.goal_type, p.goal.race_date), ("half_marathon", None))


class SeasonTests(unittest.TestCase):
    def test_priority_is_automatic_unless_chosen(self) -> None:
        def kinds(*races):
            p = prefs(*races)
            return [priority(r, p.races) for r in p.races]
        self.assertEqual(kinds(("10k", sunday(12)), ("half_marathon", sunday(16))), [SIDE, MAIN])
        self.assertEqual(kinds(("half_marathon", sunday(12)), ("10k", sunday(16))), [MAIN, SIDE])
        self.assertEqual(kinds(("10k", sunday(12)), ("half_marathon", sunday(24))), [MAIN, MAIN])
        self.assertEqual(kinds(("10k", sunday(12)), ("10k", sunday(15))), [SIDE, MAIN])
        p = prefs(("10k", sunday(12)), ("half_marathon", sunday(16)))
        p.races[0].priority = MAIN
        self.assertEqual(priority(p.races[0], p.races), MAIN)

    def test_calendar_far_apart_and_close_together(self) -> None:
        far = Season(prefs(("half_marathon", sunday(18)), ("10k", sunday(40))))
        kinds = [far.week(MON + (w - 1) * WEEK).kind for w in (16, 17, 18, 19, 20, 21, 39, 40, 41)]
        self.assertEqual(kinds, ["build", "taper", "race", "after", "after", "build", "taper", "race", "after"])
        near = Season(prefs(("10k", sunday(18)), ("half_marathon", sunday(22))))
        self.assertEqual([near.week(MON + (w - 1) * WEEK).kind for w in range(17, 24)],
                         ["build", "race", "after", "build", "taper", "race", "after"])  # no full taper for the side race
        self.assertIsNone(near.week(sunday(29)))

    def test_no_two_easier_weeks_in_a_row_while_building(self) -> None:
        for gap in range(1, 40):
            for a, b in (("10k", "marathon"), ("marathon", "10k"), ("half_marathon", "half_marathon")):
                s = Season(prefs((a, sunday(20)), (b, sunday(20 + gap))))
                kinds = [s.week(MON + w * WEEK).kind for w in range(20 + gap)]
                for x, y in zip(kinds, kinds[1:], strict=False):
                    self.assertFalse(x == "easier" and y != "build" or y == "easier" and x != "build", (gap, a, b, kinds))

    def test_long_run_is_counted_back_from_the_later_race_too(self) -> None:
        only = Season(prefs(("5k", sunday(18)), ("5k", sunday(60))))
        both = Season(prefs(("5k", sunday(18)), ("half_marathon", sunday(26))))
        week = MON + 12 * WEEK
        self.assertGreater(both.long_run(week, 40), only.long_run(week, 40) + 5)
        self.assertEqual(both.long_run(both.last_long_run_week(both.races[1]), 90), 105)
        self.assertEqual([both.long_run(sunday(w), 90) for w in (18, 25, 26, 27)], [0, 0, 0, 0])

    def test_warnings_are_honest(self) -> None:
        good = prefs(("10k", sunday(16)), ("half_marathon", sunday(34)))
        self.assertEqual(season_warnings(good, MON, 44, {"10k": 3000, "half_marathon": 6900}), [])
        soon = prefs(("half_marathon", sunday(6)), ("10k", sunday(30)))
        text = season_warnings(soon, MON, 30, {})
        self.assertEqual(len(text), 1)
        self.assertIn("te weinig tijd", text[0])
        self.assertIn("datum vanaf ongeveer", text[0])
        good.races[0].target_time_sec = 40 * 60
        text = season_warnings(good, MON, 44, {"10k": 3000})
        self.assertIn("40:00", text[0])
        self.assertIn("te snel", text[0])
        good.races[0].target_time_sec = 49 * 60
        self.assertEqual(season_warnings(good, MON, 44, {"10k": 3000}), [])
        close = prefs(("half_marathon", sunday(20)), ("half_marathon", sunday(21)))
        self.assertTrue(any("herstel je niet genoeg" in x for x in season_warnings(close, MON, 60, {})))

    def test_season_lines(self) -> None:
        lines = season_lines(prefs(("10k", sunday(16)), ("half_marathon", sunday(34))), MON, 44)
        self.assertEqual([("opbouwen" in x, "minder trainen" in x, "herstellen" in x) for x in lines],
                         [(True, False, False), (False, True, False), (False, False, True)] * 2)
        self.assertTrue(lines[0].startswith("Nu t/m"))
        self.assertEqual(season_lines(prefs(("10k", MON - WEEK), ("5k", MON - 2 * WEEK)), MON, 44), [])

    def test_target_times(self) -> None:
        for text, kind, seconds in (("1:55:00", "half_marathon", 6900), ("1:55", "half_marathon", 6900), ("52:30", "10k", 3150),
                                    ("50", "10k", 3000), ("", "10k", None), ("1.55.00", "half_marathon", 6900)):
            self.assertEqual(parse_clock(text, kind), seconds, text)
        for text in ("snel", "9", "1:75:00", "0:10", "1:2:3:4"):
            with self.assertRaises(ValueError):
                parse_clock(text, "half_marathon")


class PlanTests(unittest.TestCase):
    def test_one_race_gives_the_same_plan_with_or_without_the_new_fields(self) -> None:
        old = Preferences(runs_per_week=3, preferred_days=["tue", "thu", "sun"], injury_sensitivity="balanced", enable_assessments=False,
                          goal=Goal(goal_type="half_marathon", race_date=sunday(10)))
        new = prefs(("half_marathon", sunday(10)))
        new.goal.priority = MAIN
        acts = regular(MON)
        a, b = ([replace(w, workout_id="") for w in plan(p, MON, acts)] for p in (old, new))
        self.assertEqual(a, b)

    def test_two_races_within_three_weeks_are_both_planned(self) -> None:
        p = prefs(("half_marathon", sunday(1)), ("10k", sunday(3)))
        p.races[1].race_name = "Zomerloop"
        p.races[1].target_time_sec = 50 * 60
        ws = {w.scheduled_date: w for w in plan(p, MON, regular(MON, 100))}
        self.assertEqual([d for d, w in ws.items() if w.workout_type == "RACE"], [sunday(1), sunday(3)])
        self.assertIn("Zomerloop", ws[sunday(3)].title)
        self.assertEqual(ws[sunday(3)].total_duration_sec // 60, 60)  # 10 minutes warming-up and the target time
        for rest in (sunday(1) - timedelta(days=1), sunday(1) + timedelta(days=1), sunday(1) + timedelta(days=2), sunday(3) - timedelta(days=1)):
            self.assertNotIn(rest, ws)
        between = [w for d, w in ws.items() if sunday(1) < d <= sunday(2)]
        self.assertTrue(between)
        self.assertTrue(all(w.workout_type in ("RECOVERY_RUN", "ECONOMY_RUN", "EASY_RUN") for w in between))

    def test_a_race_on_thursday_still_gives_a_race_week(self) -> None:
        p = prefs(("10k", MON + timedelta(days=3)), ("half_marathon", sunday(20)))
        self.assertEqual(determine_training_phase(athlete(p), MON + timedelta(days=3)), ("taper", 0.44))

    def test_the_long_run_grows_to_the_half_marathon_within_the_safety_rule(self) -> None:
        """Follow the plan for a whole season: 10 km in week 10, half marathon in week 22."""
        p = prefs(("10k", sunday(10)), ("half_marathon", sunday(22)))
        races = {r.race_date for r in p.races}
        a, acts, longest, hard = athlete(p), regular(MON, 45), {}, {}
        for w in range(1, 24):
            as_of = MON + (w - 1) * WEEK
            week = [x for x in generate_adaptive_plan(a, acts, as_of, horizon_days=21)[0] if x.scheduled_date <= sunday(w)]
            train = [x for x in week if x.scheduled_date not in races]
            for x in train:
                before = max((y.moving_time_sec / 60 for y in acts if 1 <= (x.scheduled_date - y.run_date).days <= 30), default=28)
                self.assertLessEqual(x.total_duration_sec / 60, next_step(before, False) + 3, x.scheduled_date)
            acts += [run(x.scheduled_date, x.total_duration_sec / 60) for x in week]
            longest[w] = max(x.total_duration_sec // 60 for x in train)
            hard[w] = sum(not TYPE_SPECS[x.workout_type][3] for x in train)
        self.assertGreaterEqual(max(longest[w] for w in range(17, 21)), 90)
        self.assertLessEqual(max(longest.values()), 112)
        self.assertLess(max(longest[w] for w in (10, 21, 22)), 50)  # race weeks and the taper
        self.assertLess(longest[11], 75)
        self.assertGreaterEqual(sum(hard[w] > 0 for w in range(12, 21)), 5)  # not weeks of only easy running
        self.assertEqual(hard[23], 0)


def optimizer_for(p: Preferences, as_of: date, acts: list[Activity], overrides: dict | None = None, **snap_changes) -> tuple[TrajectoryOptimizer, list]:
    """Plan and hand back the optimizer too; `snap_changes` overrides fields of the fitness snapshot."""
    made, init = [], TrajectoryOptimizer.__init__

    def keep(self, *args, **kw):
        made.append(self)
        init(self, *args, **kw)

    def snapshot(*args, **kw):
        return replace(compute_fitness_snapshot(*args, **kw), **snap_changes)

    with patch.object(TrajectoryOptimizer, "__init__", keep), patch("engine.planner.compute_fitness_snapshot", snapshot):
        workouts = plan(p, as_of, acts, overrides=overrides)
    return made[0], workouts


class ReviewFixTests(unittest.TestCase):
    def test_recovery_after_a_race_beats_the_taper_for_the_next_one(self) -> None:
        for first, second, volume in (("half_marathon", "half_marathon", 0.55), ("half_marathon", "marathon", 0.55),
                                      ("marathon", "marathon", 0.45)):
            p = prefs((first, sunday(20)), (second, sunday(22)))
            week = Season(p).week(MON + 20 * WEEK)
            self.assertEqual((week.phase, week.volume), ("recovery", volume), (first, second))
        side = Season(prefs(("marathon", sunday(20)), ("10k", sunday(22)))).week(MON + 21 * WEEK)
        self.assertEqual((side.kind, side.phase, side.volume), ("race", "recovery", 0.60))
        ws = plan(prefs(("half_marathon", sunday(1)), ("marathon", sunday(3))), MON + WEEK, regular(MON + WEEK, 90))
        between = [w.workout_type for w in ws if w.scheduled_date <= sunday(2)]
        self.assertTrue(between)
        self.assertLessEqual(set(between), {"RECOVERY_RUN", "ECONOMY_RUN", "EASY_RUN"})

    def test_weekly_minutes_are_not_lifted_after_a_break_or_on_yellow(self) -> None:
        p = prefs(("half_marathon", sunday(14)), ("10k", sunday(30)))
        acts = [run(MON - timedelta(days=d), m) for d, m in ((15, 75), (17, 35), (19, 35), (22, 75), (24, 35), (26, 35),
                                                           (29, 75), (31, 35), (33, 35))]
        for band, days in (("green", 15), ("green", 7), ("yellow", 2)):
            snap = SimpleNamespace(risk_band=band, days_since_last_run=days)
            for week in range(3):
                got = _season_week_minutes(Season(p), acts, MON + week * WEEK, week, 100.0, 1.0, p, snap)
                self.assertLessEqual(got, 100.0, (band, days, week))

    def test_long_run_keeps_the_break_and_yellow_limits(self) -> None:
        p = prefs(("half_marathon", sunday(14)), ("10k", sunday(30)))
        early = [run(MON - timedelta(days=d), m) for d, m in ((15, 75), (17, 35), (19, 35), (22, 75), (24, 35), (26, 35))]
        opt, ws = optimizer_for(p, MON, early)
        self.assertLessEqual(opt.week_target_lr_mins[0], 36)  # 14 days off: build on 33, not on 75
        self.assertLessEqual(max(w.total_duration_sec // 60 for w in ws if w.scheduled_date <= sunday(1)), 40)
        longer = [replace(a, start_time=a.start_time - timedelta(days=7)) for a in early]
        opt, _ = optimizer_for(p, MON, longer)
        self.assertEqual(opt.week_target_lr_mins[0], 0)  # 22 days off
        opt, _ = optimizer_for(p, MON, regular(MON, 60), risk_band="yellow")
        self.assertLessEqual(max(opt.week_target_lr_mins), 60)

    def test_extra_load_room_only_when_it_is_safe_and_under_the_ceiling(self) -> None:
        p = prefs(("10k", sunday(12)), ("half_marathon", sunday(24)))
        single = prefs(("10k", sunday(12)))
        acts = regular(MON)

        def caps(pr, as_of=MON, history=acts, **snap):
            opt = optimizer_for(pr, as_of, history, **snap)[0]
            return opt.cv_acwr_cap, opt.mech_acwr_cap

        calm = {"risk_band": "green", "days_since_last_run": 1}
        base, more = caps(single, **calm), caps(p, **calm)
        self.assertGreater(more[0], base[0])
        self.assertLessEqual(more[0], 1.40)
        self.assertLessEqual(more[1], 1.36)
        for unsafe in ({"risk_band": "yellow", "days_since_last_run": 1}, {"risk_band": "green", "days_since_last_run": 8}):
            self.assertEqual(caps(p, **unsafe), caps(single, **unsafe), unsafe)
        past = prefs(("10k", MON - 3 * WEEK), ("5k", MON - 2 * WEEK))
        one_past = prefs(("5k", MON - 2 * WEEK))
        self.assertEqual(caps(past, **calm), caps(one_past, **calm))

    def test_the_season_ends_after_the_last_race(self) -> None:
        p = prefs(("10k", MON - 12 * WEEK), ("5k", MON - 8 * WEEK))
        self.assertIsNone(optimizer_for(p, MON, regular(MON))[0].season)

    def test_a_chosen_day_right_after_a_race_stays_open(self) -> None:
        p = prefs(("half_marathon", sunday(1)), ("10k", sunday(10)))
        day = sunday(1) + timedelta(days=2)  # a fixed running day, two days after the half marathon
        self.assertNotIn(day, optimizer_for(p, MON, regular(MON, 90))[0].day_cap_min)  # the days the planner may use
        for choice in ({"min_minutes": 30}, {"requested_workout_type": "EASY_RUN"}):
            opt = optimizer_for(p, MON, regular(MON, 90), overrides={day: DayOverride(override_date=day, athlete_id="synth", **choice)})[0]
            self.assertIn(day, opt.day_cap_min, choice)


class PageTests(WebTestCase):
    def races(self, *rows: dict, **kw) -> str:
        fields = {f"races_{k}": [str(r.get(k, d)) for r in rows] for k, d in
                  (("date", ""), ("type", "10k"), ("name", ""), ("target", ""), ("priority", ""))}
        kw.setdefault("races_shown", races_state(self.athlete().preferences))
        return self.act("preferences", has_races="1", **fields, **kw)

    def page(self) -> str:
        return self.web.get("/?tab=settings&section=training").get_data(as_text=True)

    def test_add_edit_and_remove(self) -> None:
        a, b = TODAY + timedelta(days=100), TODAY + timedelta(days=230)
        self.assertIn("opgeslagen", self.races({"date": b, "type": "half_marathon", "target": "1:58:00"}, {"date": a, "name": "<b>Loop</b>"}))
        p = self.athlete().preferences
        self.assertEqual([(r.race_date, r.goal_type, r.target_time_sec) for r in p.races], [(a, "10k", None), (b, "half_marathon", 7080)])
        self.assertEqual(p.goal.race_date, a)
        page = self.page()
        for text in ("Zo ziet je seizoen eruit", "2 wedstrijden", "1:58:00", "&lt;b&gt;Loop&lt;/b&gt;", "Auto: hoofddoel"):
            self.assertIn(text, page)
        self.assertNotIn("<b>Loop</b>", page)
        self.assertIn("daarna halve marathon", page)
        self.races({"date": a, "priority": "side", "target": "55:00"}, {"date": b, "type": "marathon"})
        p = self.athlete().preferences
        self.assertEqual([(r.goal_type, r.priority, r.target_time_sec) for r in p.races], [("10k", "side", 3300), ("marathon", "", None)])
        self.races({"date": b, "type": "marathon"})
        p = self.athlete().preferences
        self.assertEqual((p.races, p.goal.race_date), ([], b))
        self.assertNotIn("Zo ziet je seizoen eruit", self.page())
        self.races(goal_type="5k")
        self.assertEqual(self.athlete().preferences.goal, Goal(goal_type="5k"))

    def test_existing_goal_is_the_first_race(self) -> None:
        self.service.set_goal("runner_a", "10k", race_date=TODAY + timedelta(days=90), race_name="Oude loop")
        self.assertIn("Oude loop", self.page())
        self.assertEqual(self.page().count("data-race>"), 2)  # this race and the empty template

    def test_wrong_input_changes_nothing(self) -> None:
        self.races({"date": TODAY + timedelta(days=100)}, {"date": TODAY + timedelta(days=200)})
        before = self.athlete().preferences.to_dict()
        day = TODAY + timedelta(days=50)
        for rows, text in (([{"date": ""}], "datum"), ([{"date": day}, {"date": day}], "twee wedstrijden"),
                           ([{"date": TODAY - timedelta(days=3)}], "al geweest"), ([{"date": day, "target": "snel"}], "streeftijd"),
                           ([{"date": day, "type": "100k"}], "ging iets mis"), ([{"date": day, "priority": "x"}], "ging iets mis")):
            self.assertIn(text, self.races(*rows), rows)
        self.assertEqual(self.athlete().preferences.to_dict(), before)

    def test_a_finished_race_can_stay(self) -> None:
        past = TODAY - timedelta(days=10)
        a = self.athlete()
        a.preferences.goal = Goal(goal_type="10k", race_date=past)
        self.db.upsert_athlete(a)
        self.races({"date": past}, {"date": TODAY + timedelta(days=150), "type": "half_marathon"})
        p = self.athlete().preferences
        self.assertEqual((len(p.races), p.goal.goal_type), (2, "half_marathon"))
        self.assertIn("Geweest", self.page())

    def test_an_undated_goal_keeps_its_name_and_target(self) -> None:
        goal = Goal(goal_type="10k", race_name="Ooit", target_time_sec=3000)
        a = self.athlete()
        a.preferences.goal = goal
        self.db.upsert_athlete(a)
        self.races(goal_type="10k")
        self.assertEqual(self.athlete().preferences.goal, goal)
        self.races(goal_type="5k")
        self.assertEqual(self.athlete().preferences.goal, replace(goal, goal_type="5k"))

    def test_an_old_page_cannot_remove_a_race(self) -> None:
        a, b = TODAY + timedelta(days=100), TODAY + timedelta(days=230)
        self.races({"date": a})
        shown = re.search(r'name="races_shown" value="([^"]*)"', self.page()).group(1)
        self.service.set_goal("runner_a", "half_marathon", race_date=b, extra=True)  # through the chat
        self.assertIn("intussen veranderd", self.races({"date": a}, races_shown=shown))
        self.assertEqual(len(self.athlete().preferences.races), 2)
        shown = re.search(r'name="races_shown" value="([^"]*)"', self.page()).group(1)
        self.assertIn("opgeslagen", self.races({"date": a}, races_shown=shown))
        self.assertEqual(self.athlete().preferences.races, [])

    def test_the_race_calculator_names_the_race_it_changes(self) -> None:
        day = TODAY + timedelta(days=100)
        self.service.set_goal("runner_a", "marathon", race_date=day)
        page = self.web.get("/?tab=analytics").get_data(as_text=True)
        change = f"Verander je marathon op {day_nl(day)} in een"
        self.assertIn(f">{change} 10 km</button>", page)
        self.assertIn(f'data-label-half_marathon="{change} halve marathon"', page)
        self.assertIn("rc-calc-goal-btn", (Path(__file__).parents[1] / "web/static/app.js").read_text())

    def test_other_forms_keep_all_races(self) -> None:
        a, b = TODAY + timedelta(days=100), TODAY + timedelta(days=230)
        self.races({"date": a, "name": "Een", "target": "50:00"}, {"date": b, "type": "half_marathon"})
        self.act("preferences", runs_per_week="3")
        self.assertEqual(len(self.athlete().preferences.races), 2)
        self.act("preferences", goal_type="5k", race_date=a, race_name="Een")  # the race calculator
        p = self.athlete().preferences
        self.assertEqual([(r.goal_type, r.race_name, r.target_time_sec) for r in p.races], [("5k", "Een", None), ("half_marathon", "", None)])

    def test_own_days_and_the_chosen_route_survive(self) -> None:
        day = TODAY + timedelta(days=3)
        self.db.upsert_day_override(DayOverride(override_date=day, athlete_id="runner_a", preferred=True, min_minutes=40))
        self.service.recalculate_plan("runner_a", fetch_weather=False, sync_external_calendar=False, push_to_watch=False)
        route = GeneratedRoute(label="Oost", compass_dir="O", bearing_deg=90, costing="pedestrian", distance_m=6000, target_distance_m=6000,
                               elevation_gain_m=0, quality_score=80, track=[], waypoints=[], encoded_path="")
        self.db.replace_workout_routes("runner_a", day, [route], 52.02, 5.03, "Stadspark")
        self.races({"date": TODAY + timedelta(days=100)}, {"date": TODAY + timedelta(days=230), "type": "half_marathon"})
        self.assertEqual(self.db.get_selected_workout_route("runner_a", day)["start_name"], "Stadspark")
        self.assertEqual(self.override(day).min_minutes, 40)
        self.assertGreaterEqual(self.db.get_workout_for_date("runner_a", day).total_duration_sec, 40 * 60)


class ChatAndToolTests(WebTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.a, self.b = TODAY + timedelta(days=100), TODAY + timedelta(days=230)
        self.service.set_goal("runner_a", "10k", race_date=self.a, race_name="Een")

    def types(self) -> list[str]:
        return [r.goal_type for r in self.athlete().preferences.all_races()]

    def test_set_goal_replaces_one_goal_but_keeps_several(self) -> None:
        self.service.set_goal("runner_a", "5k", race_date=self.b)
        self.assertEqual(self.types(), ["5k"])  # as before
        self.service.set_goal("runner_a", "10k", race_date=self.a, extra=True)
        self.assertEqual(self.types(), ["10k", "5k"])
        self.service.set_goal("runner_a", "half_marathon", race_date=self.b)
        self.assertEqual(self.types(), ["10k", "half_marathon"])
        with self.assertRaisesRegex(ValueError, "meerdere wedstrijden"):
            self.service.set_goal("runner_a", "general_fitness")
        self.assertEqual(self.types(), ["10k", "half_marathon"])

    def test_chat_without_ai(self) -> None:
        text = f"ik heb ook een wedstrijd: halve marathon op {self.b}"
        reply = CoachService(self.service).handle_with_local_parser(self.athlete(), text, TODAY)
        self.assertIn("Al je wedstrijden", reply.text)
        self.assertEqual(self.types(), ["10k", "half_marathon"])
        reply = CoachService(self.service).handle_with_local_parser(self.athlete(), "mijn doel is 5 km", TODAY)
        self.assertIn("niets veranderd", reply.text)
        self.assertEqual(self.types(), ["10k", "half_marathon"])

    def test_command_line(self) -> None:
        with patch("cli.RunCoachService", return_value=self.service), patch("sys.argv", [
            "cli.py", "goal", "runner_a", "half_marathon", "--race-date", str(self.b), "--extra"
        ]), redirect_stdout(io.StringIO()):
            cli.main()
        self.assertEqual(self.types(), ["10k", "half_marathon"])

    def test_ai_tool(self) -> None:
        out = ClaudeCoach(self.service)._run_tool("runner_a", "set_goal", {"goal_type": "marathon", "race_date": str(self.b), "extra": True})
        self.assertIn("Alle wedstrijden", out)
        self.assertEqual(self.types(), ["10k", "marathon"])
