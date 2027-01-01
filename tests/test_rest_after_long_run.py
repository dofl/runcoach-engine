"""No run on the day after a run that was much longer than the athlete is used to."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from unittest.mock import MagicMock, patch

from coach.claude import ClaudeCoach
from coach.service import CoachService
from engine.jump import rest_days
from models import Activity, Goal, WellnessDay
from tests.test_jump_warning import JumpTestCase
from web.app import create_app

DAY = timedelta(days=1)
MONDAY = date(2027, 3, 1)
TUESDAY, WEDNESDAY = MONDAY + DAY, MONDAY + 2 * DAY
TODAY = date.today()


class RuleTests(JumpTestCase):
    def rest(self, *today: float, before: tuple[float, ...] = (40,), planned: float = 0) -> bool:
        """Is the day after TUESDAY a rest day, with these runs on TUESDAY and the week before?"""
        done = [(MONDAY - 7 * DAY, float(m)) for m in before] + [(TUESDAY, float(m)) for m in today]
        return WEDNESDAY in rest_days(done, [(TUESDAY, planned)] if planned else [], since=TUESDAY)

    def test_relative_to_the_own_history(self) -> None:
        for minutes, longest, expected in ((75, 40, True), (52, 40, True), (51, 40, False), (44, 40, False),
                                           (75, 70, False), (30, 15, False), (31, 0, True)):
            with self.subTest(minutes=minutes, longest=longest):
                self.assertEqual(self.rest(minutes, before=(longest,)), expected)
                self.assertEqual(self.rest(planned=minutes, before=(longest,)), expected)

    def test_several_runs_on_one_day(self) -> None:
        self.assertTrue(self.rest(35, 35))  # together 75 min
        self.assertFalse(self.rest(30, 30, before=(30, 30)))  # used to two runs a day
        self.assertTrue(self.rest(50, before=(30, 30)))  # but not to one run of 50 min

    def test_old_runs_do_not_count(self) -> None:
        self.assertEqual(rest_days([(TUESDAY - 31 * DAY, 90.0), (TUESDAY, 75.0)], [], since=TUESDAY), {WEDNESDAY: (75.0, 0.0)})
        self.assertEqual(rest_days([(MONDAY, 75.0)], [], since=TUESDAY), {})


class PlanTests(JumpTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.history(MONDAY)
        self.before = self.plan(MONDAY)
        self.assertIn(WEDNESDAY, self.before)

    def short_night(self, last: date) -> None:
        for days_ago in range(55, -1, -1):
            bad = days_ago == 0
            self.db.upsert_wellness_day(WellnessDay(
                wellness_date=last - timedelta(days=days_ago), athlete_id="runner_a", resting_hr=52.0,
                hrv_ms=40.0 if bad else 55.0 + days_ago % 3, hrv_type="rMSSD", sleep_secs=18000 if bad else 27000))

    def test_the_day_after_70_minutes_with_moderate_recovery(self) -> None:
        self.run_on(TUESDAY, 75)
        self.short_night(WEDNESDAY)
        self.assertEqual(self.service.get_snapshot("runner_a", as_of=WEDNESDAY).wellness_band, "yellow")
        self.assertNotIn(WEDNESDAY, self.plan(WEDNESDAY, locked=True))  # an ordinary sync in a frozen week
        rest = {d: v for d, v in self.before.items() if WEDNESDAY < d <= MONDAY + 6 * DAY}
        after = self.plan(WEDNESDAY, locked=True)
        self.assertEqual({d: after.get(d) for d in rest}, rest)  # the other days stay
        self.assertNotIn(WEDNESDAY, self.plan(WEDNESDAY))

    def test_normal_step_and_walk_keep_the_next_run(self) -> None:
        self.run_on(TUESDAY, 50)
        self.service.add_manual_activity(Activity(
            activity_id="walk", athlete_id="runner_a", source="sim", external_id="walk", sport_type="Walk", distance_m=9000,
            start_time=datetime(2027, 3, 2, 15), moving_time_sec=7200, elapsed_time_sec=7200))
        self.assertIn(WEDNESDAY, self.plan(TUESDAY, locked=True))

    def test_planned_long_run(self) -> None:
        self.choose(TUESDAY, min_minutes=75)
        plan = self.plan(MONDAY)
        self.assertEqual(plan[TUESDAY][1], 75)
        self.assertNotIn(WEDNESDAY, plan)
        self.assertGreaterEqual(len(plan), 6)

    def test_what_the_athlete_chose_and_a_race_stay(self) -> None:
        self.run_on(TUESDAY, 75)
        self.choose(WEDNESDAY)
        self.assertEqual(self.plan(TUESDAY, locked=True)[WEDNESDAY][0], "RECOVERY_RUN")
        self.choose(WEDNESDAY, min_minutes=40)
        self.assertEqual(self.plan(TUESDAY)[WEDNESDAY][1], 40)
        self.db.delete_day_override("runner_a", WEDNESDAY)
        athlete = self.db.get_athlete("runner_a")
        athlete.preferences.goal = Goal(goal_type="5k", race_date=WEDNESDAY)
        self.db.upsert_athlete(athlete)
        self.assertEqual(self.plan(TUESDAY)[WEDNESDAY][0], "RACE")

    def test_after_a_planned_race(self) -> None:
        athlete = self.db.get_athlete("runner_a")
        athlete.preferences.goal = Goal(goal_type="half_marathon", race_date=WEDNESDAY)
        self.db.upsert_athlete(athlete)
        plan = self.plan(MONDAY)
        self.assertEqual(plan[WEDNESDAY][0], "RACE")
        self.assertNotIn(WEDNESDAY + DAY, plan)


class ShownTests(JumpTestCase):
    """Yesterday was a run of 75 min; the real date, because the screens use it."""

    def setUp(self) -> None:
        super().setUp()
        athlete = self.db.get_athlete("runner_a")
        athlete.preferences.runs_per_week = athlete.preferences.max_runs_per_week = 7
        self.db.upsert_athlete(athlete)
        self.history(TODAY - DAY)
        self.plan(TODAY - DAY)
        self.assertEqual(self.db.get_workout_for_date("runner_a", TODAY).status, "planned")

    def sync(self, push: bool = False) -> None:
        self.run_on(TODAY - DAY, 75)
        self.service.recalculate_plan("runner_a", fetch_weather=False, sync_external_calendar=False, push_to_watch=push)

    def test_reason_on_every_screen(self) -> None:
        self.sync()
        web = create_app(service=self.service).test_client()
        web.post("/login", data={"username": "runner_a", "password": "runner-a-secret-123"})
        html = web.get("/").get_data(as_text=True)
        reason = "Rust, want 75 min lopen op de dag ervoor is veel langer dan je gewend bent."
        self.assertIn(reason, html.split(f"id='tpl-day-{TODAY}'")[1].split("</template>")[0])
        self.assertIn(reason, html.split('id="view-schedule"')[1])
        self.assertIn(reason, web.get(f"/api/athletes/runner_a/calendar?start={TODAY}").get_json()["panels_html"])
        self.assertIn(reason, CoachService(self.service).reply_today(self.db.get_athlete("runner_a"), TODAY).text)
        plan = ClaudeCoach(self.service)._run_tool("runner_a", "get_plan", {"start_date": str(TODAY), "end_date": str(TODAY)})
        self.assertIn(reason, plan)
        self.assertIn("was 44 min je langste", plan)

    def test_workout_leaves_the_watch(self) -> None:
        athlete = self.db.get_athlete("runner_a")
        athlete.shadow_mode, athlete.watch_platform = False, "garmin"
        self.db.upsert_athlete(athlete)
        self.db.set_garmin_push("runner_a", TODAY.isoformat(), "41", "digest", "42")
        api = MagicMock()
        api.upload_workout.return_value, api.schedule_workout.return_value = {"workoutId": 77}, {"workoutScheduleId": 78}
        garmin = self.service.garmin
        with patch.object(garmin, "push_configured", return_value=True), patch.object(garmin, "_push_api", return_value=api), \
                patch.object(garmin, "_save_tokens"):
            self.sync(push=True)
        api.unschedule_workout.assert_called_once_with("42")
        api.delete_workout.assert_called_once_with("41")
        self.assertNotIn(TODAY.isoformat(), self.db.get_garmin_pushes("runner_a"))

    def test_moving_a_run_to_this_day_keeps_it_with_a_warning(self) -> None:
        self.sync()
        source = self.db.list_planned_workouts("runner_a", start_date=TODAY + DAY)[0].scheduled_date
        out = ClaudeCoach(self.service)._run_tool("runner_a", "move_workout", {"from_date": str(source), "to_date": str(TODAY)})
        self.assertEqual(self.db.get_workout_for_date("runner_a", TODAY).workout_type, "RECOVERY_RUN")
        self.assertIn("verplaatst", out)
        self.assertIn("de dag ervoor is met 75 min lopen veel langer dan je gewend bent", out)
        self.assertEqual(self.service.rest_reasons("runner_a"), {})

    def test_no_reason_for_rest_after_running_anyway(self) -> None:
        self.sync()
        self.assertEqual(list(self.service.rest_reasons("runner_a")), [TODAY])
        self.run_on(TODAY, 20)
        self.assertEqual(self.service.rest_reasons("runner_a"), {})

    def test_joint_run_stays_with_a_warning(self) -> None:
        self.service.set_joint_run_day("runner_a", "runner_b", TODAY, enabled=True, as_of=TODAY)
        self.run_on(TODAY - DAY, 75)
        self.plan(TODAY, locked=TODAY.weekday() > 0)
        self.assertEqual(self.db.get_workout_for_date("runner_a", TODAY).status, "planned")
        # The training is as planned with the partner, or already easy
        self.assertRegex(self.service.run_warnings("runner_a")[TODAY][0], "de dag na een heel lange run|de dag ervoor is met 75 min")
