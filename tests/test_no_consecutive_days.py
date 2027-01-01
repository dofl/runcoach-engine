"""'Nooit 2 dagen achter elkaar rennen', and not the same session twice in a row."""

from __future__ import annotations

from datetime import date, datetime, timedelta

from coach.claude import ClaudeCoach
from engine.spacing import conflicts
from models import Activity, Goal, Preferences, ReadinessCheckin
from tests.test_jump_warning import JumpTestCase
from web.app import create_app

DAY = timedelta(days=1)
MONDAY = date(2027, 3, 1)
TUESDAY, WEDNESDAY, THURSDAY, FRIDAY, SATURDAY, SUNDAY = (MONDAY + n * DAY for n in range(1, 7))
NEXT_MONDAY = MONDAY + 7 * DAY
TODAY = date.today()


def pairs(days) -> list[date]:
    return [d for d in sorted(days) if d - DAY in days]


class SettingTests(JumpTestCase):
    def test_default_follows_runs_per_week_until_chosen(self) -> None:
        for runs, expected in ((1, True), (3, True), (4, False), (6, False)):
            self.assertIs(Preferences.from_dict({"runs_per_week": runs}).no_consecutive_days, expected)
        for runs, choice in ((6, True), (2, False)):
            stored = Preferences(runs_per_week=runs, rest_between_runs=choice).to_dict()
            self.assertIs(Preferences.from_dict(stored).no_consecutive_days, choice)

    def test_conflicts(self) -> None:
        self.assertEqual(conflicts([SATURDAY, SUNDAY], set(), set()), {SUNDAY})
        self.assertEqual(conflicts([SATURDAY, SUNDAY], set(), {SUNDAY}), {SATURDAY})  # the chosen day stays
        self.assertEqual(conflicts([SATURDAY, SUNDAY], set(), {SATURDAY, SUNDAY}), set())
        self.assertEqual(conflicts([SATURDAY], {FRIDAY}, set()), {SATURDAY})

    def test_the_checkbox(self) -> None:
        app = create_app(self.service)
        client = app.test_client()
        client.post("/login", data={"username": "runner_a", "password": "runner-a-secret-123"},
                    headers={"Origin": "http://localhost"})

        def save(runs: int, shown: int, ticked: bool) -> bool | None:
            data = {"athlete_id": "runner_a", "runs_per_week": str(runs), "rest_between_runs_shown": str(shown)}
            client.post("/actions/preferences", data={**data, **({"rest_between_runs": "1"} if ticked else {})},
                        headers={"Origin": "http://localhost"})
            return self.db.get_athlete("runner_a").preferences.rest_between_runs

        self.assertIsNone(save(3, 0, False))  # untouched: keeps following the runs per week
        self.assertTrue(save(5, 0, True))
        page = client.get("/?athlete=runner_a&tab=schedule").get_data(as_text=True)
        self.assertIn("Nooit 2 dagen achter elkaar rennen", page)
        self.assertIn("hooguit om de dag", page)
        self.assertFalse(save(3, 1, False))


class PlanTests(JumpTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.prefer(runs=3)

    def prefer(self, runs: int, **values) -> None:
        athlete = self.db.get_athlete("runner_a")
        athlete.preferences.runs_per_week = athlete.preferences.max_runs_per_week = runs
        athlete.preferences.injury_sensitivity = "balanced"
        for name, value in values.items():
            setattr(athlete.preferences, name, value)
        self.db.upsert_athlete(athlete)

    def live_case(self) -> None:
        """A long run on Thursday, and light soreness on Friday."""
        self.history(THURSDAY)
        self.run_on(THURSDAY, 55)
        self.db.upsert_readiness(ReadinessCheckin(
            checkin_date=FRIDAY, athlete_id="runner_a", energy=3, soreness=1, sleep_quality=3, sick=False, note=""))

    def runs(self, plan: dict) -> set[date]:
        return set(plan) | {a.run_date for a in self.db.list_activities("runner_a", since=MONDAY - 7 * DAY)}

    def test_every_start_day_and_across_weeks(self) -> None:
        for runs, setting in ((2, None), (3, None), (4, True), (7, True)):
            self.prefer(runs, rest_between_runs=setting)
            for i in range(7):
                today = MONDAY + i * DAY
                with self.subTest(runs=runs, today=today.strftime("%a")):
                    with self.db.connect() as conn:
                        for table in ("activities", "planned_workouts"):
                            conn.execute(f"DELETE FROM {table} WHERE athlete_id = 'runner_a'")
                    self.history(today + DAY)  # also a run yesterday
                    plan = self.plan(today)
                    self.assertNotIn(today, plan)
                    self.assertEqual(pairs(self.runs(plan) - {d for d in self.runs({}) if d < today - DAY}), [])
                    self.assertGreaterEqual(len(plan), min(runs, 3) * 2)

    def test_switched_off_with_three_runs(self) -> None:
        self.prefer(3, rest_between_runs=False, unavailable_weekdays=["mon", "tue", "wed", "thu", "fri"])
        self.history(MONDAY)
        self.assertTrue(pairs(self.plan(MONDAY)))

    def test_fewer_runs_rather_than_two_in_a_row(self) -> None:
        self.prefer(3, unavailable_weekdays=["mon", "tue", "wed", "thu", "fri"])
        self.history(MONDAY)
        plan = self.plan(MONDAY)
        self.assertEqual(len([d for d in plan if d <= SUNDAY]), 1)
        self.assertEqual(pairs(plan), [])

    def test_frozen_week_with_two_in_a_row_is_repaired(self) -> None:
        self.prefer(5, rest_between_runs=False, unavailable_weekdays=["mon", "tue", "wed", "thu", "fri"])
        self.live_case()
        self.assertLessEqual({SATURDAY, SUNDAY}, set(self.plan(FRIDAY)))
        self.prefer(3, rest_between_runs=None, unavailable_weekdays=[])  # an athlete who never set it
        plan = self.plan(FRIDAY, locked=True)
        self.assertEqual(pairs(self.runs(plan) - {d for d in self.runs({}) if d < THURSDAY}), [])
        self.assertTrue({SATURDAY, SUNDAY} & set(plan))

    def test_kept_sunday_gives_a_rest_day_on_monday(self) -> None:
        self.prefer(3, unavailable_weekdays=["mon", "tue", "wed", "thu", "fri", "sat"])
        self.history(MONDAY)
        self.assertIn(SUNDAY, self.plan(MONDAY))
        self.prefer(3, unavailable_weekdays=[], preferred_days=["mon"])
        plan = self.plan(FRIDAY, locked=True)
        self.assertIn(SUNDAY, plan)
        self.assertNotIn(NEXT_MONDAY, plan)

    def test_walk_yesterday_does_not_count(self) -> None:
        self.prefer(3, unavailable_weekdays=["mon", "tue", "wed", "thu", "sat", "sun"])
        self.history(MONDAY)
        self.service.add_manual_activity(Activity(
            activity_id="walk", athlete_id="runner_a", source="sim", external_id="walk", sport_type="Walk", distance_m=9000,
            start_time=datetime(2027, 3, 4, 15), moving_time_sec=7200, elapsed_time_sec=7200))
        self.assertIn(FRIDAY, self.plan(FRIDAY))
        self.run_on(THURSDAY, 30)
        self.assertNotIn(FRIDAY, self.plan(FRIDAY))

    def test_chosen_days_and_races_stay(self) -> None:
        self.history(MONDAY)
        self.choose(SATURDAY)
        self.choose(SUNDAY)
        plan = self.plan(MONDAY)
        self.assertLessEqual({SATURDAY, SUNDAY}, set(plan))
        self.assertEqual(pairs(plan), [SUNDAY])
        self.db.delete_day_override("runner_a", SATURDAY)
        self.db.delete_day_override("runner_a", SUNDAY)
        self.prefer(3, goal=Goal(goal_type="5k", race_date=SATURDAY))
        self.run_on(FRIDAY, 20)
        self.assertEqual(self.plan(FRIDAY)[SATURDAY][0], "RACE")

    def test_a_minimum_duration_is_not_pushed_out_by_chosen_days(self) -> None:
        self.prefer(2)
        self.history(MONDAY)
        self.choose(TUESDAY)
        self.choose(THURSDAY)
        self.choose(SATURDAY, preferred=False, min_minutes=40)
        self.assertIn(SATURDAY, self.plan(MONDAY))

    def test_a_race_is_not_pushed_out_by_an_earlier_request(self) -> None:
        self.prefer(1, goal=Goal(goal_type="5k", race_date=SUNDAY))
        self.history(TUESDAY)
        self.run_on(MONDAY, 30)  # one of the two runs of this week is done
        self.choose(WEDNESDAY, preferred=False, requested_workout_type="FILTER:INTERVALS")
        self.assertEqual(self.plan(TUESDAY).get(SUNDAY, ("",))[0], "RACE")

    def test_a_kept_sunday_blocks_monday_also_when_another_day_is_dropped(self) -> None:
        self.prefer(3, unavailable_weekdays=["mon", "tue", "wed", "thu", "fri", "sat"])
        self.history(MONDAY)
        self.plan(MONDAY)
        sunday = self.db.get_workout_for_date("runner_a", SUNDAY)
        for day in (TUESDAY, WEDNESDAY):  # a stored week from before the setting: two days in a row
            sunday.scheduled_date, sunday.workout_id = day, f"old-{day}"
            self.db.upsert_planned_workout(sunday)
        self.prefer(3, unavailable_weekdays=[], preferred_days=["mon"])
        plan = self.plan(MONDAY, locked=True)
        self.assertNotIn(WEDNESDAY, plan)
        self.assertIn(SUNDAY, plan)
        self.assertNotIn(NEXT_MONDAY, plan)


class ToolTests(JumpTestCase):
    """The real date, because moving and the coach tools use it."""

    def setUp(self) -> None:
        super().setUp()
        athlete = self.db.get_athlete("runner_a")
        athlete.preferences.runs_per_week = athlete.preferences.max_runs_per_week = 3
        self.db.upsert_athlete(athlete)
        self.history(TODAY)
        self.service.recalculate_plan("runner_a", fetch_weather=False, sync_external_calendar=False, push_to_watch=False)

    def planned(self) -> dict:
        return {w.scheduled_date: w for w in self.db.list_planned_workouts("runner_a", start_date=TODAY) if w.status == "planned"}

    def test_moved_next_to_a_run_stays_with_a_warning(self) -> None:
        first, second = sorted(d for d in self.planned() if d <= TODAY + timedelta(days=20 - TODAY.weekday()))[1:3]
        self.service.move_workout("runner_a", second, first + DAY)
        plan = self.planned()
        self.assertIn(first + DAY, plan)
        self.assertEqual(pairs(set(plan) - {first + DAY}), [])
        if first in plan:
            self.assertIn("2 dagen achter elkaar", " ".join(self.service.run_warnings("runner_a")[first + DAY]))

    def test_coach_tools(self) -> None:
        coach = ClaudeCoach(self.service)
        self.assertIn("Nooit 2 dagen", coach._system_prompt(self.db.get_athlete("runner_a")))
        self.assertNotIn("om de dag", coach._run_tool("runner_a", "set_runs_per_week", {"count": 2}))
        athlete = self.db.get_athlete("runner_a")
        athlete.preferences.rest_between_runs = True
        self.db.upsert_athlete(athlete)
        self.assertIn("om de dag", coach._run_tool("runner_a", "set_runs_per_week", {"count": 5}))
        self.assertEqual(pairs(set(self.planned())), [])


class VarietyTests(JumpTestCase):
    def test_two_short_runs_on_a_moderate_day_are_not_the_same(self) -> None:
        athlete = self.db.get_athlete("runner_a")
        athlete.preferences.runs_per_week = 3
        athlete.preferences.injury_sensitivity = "balanced"
        athlete.preferences.intensity_mode = "hybrid"
        athlete.preferences.rest_between_runs = False
        self.db.upsert_athlete(athlete)
        for week in range(1, 7):
            start = MONDAY - week * 7 * DAY
            for offset, minutes in ((1, 20), (3, 25), (6, 30)):
                self.run_on(start + offset * DAY, minutes)
        self.run_on(THURSDAY, 65)
        self.db.upsert_readiness(ReadinessCheckin(
            checkin_date=FRIDAY, athlete_id="runner_a", energy=3, soreness=1, sleep_quality=3, sick=False, note=""))
        plan = self.plan(FRIDAY)
        self.assertEqual(self.service.get_snapshot("runner_a", as_of=FRIDAY).risk_band, "yellow")
        self.assertNotEqual(plan[SATURDAY], plan[SUNDAY])
        self.assertIn(plan[SUNDAY][0], ("RECOVERY_RUN", "ECONOMY_RUN"))
        self.assertLessEqual(plan[SUNDAY][1], plan[SATURDAY][1])

    def test_no_identical_sessions_after_each_other(self) -> None:
        athlete = self.db.get_athlete("runner_a")
        athlete.preferences.runs_per_week = 3
        athlete.preferences.injury_sensitivity = "balanced"
        self.db.upsert_athlete(athlete)
        for today in (MONDAY, THURSDAY, FRIDAY):
            with self.subTest(today.strftime("%a")):
                with self.db.connect() as conn:
                    for table in ("activities", "planned_workouts"):
                        conn.execute(f"DELETE FROM {table} WHERE athlete_id = 'runner_a'")
                self.history(today)
                plan = self.plan(today)
                sessions = [plan[d] for d in sorted(plan)]
                self.assertEqual([b for a, b in zip(sessions, sessions[1:]) if a == b], [])
