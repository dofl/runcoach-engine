"""A run about twice as long as recent runs: a clear warning that stays, and easy days around it."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from unittest.mock import patch
from urllib.parse import quote_plus

from bot.telegram_coach import TelegramCoachBot
from coach.service import CoachService
from engine.jump import SERIOUS, big_jumps, jump_level, jump_warning, longest_before, planned_references
from models import Activity, DayOverride, WellnessDay
from tests.base import RunCoachTestCase
from web.app import create_app

TODAY = date.today()
TOMORROW = TODAY + timedelta(days=1)
AFTER = TODAY + timedelta(days=2)
EASY = ("RECOVERY_RUN", "ECONOMY_RUN", "EASY_RUN")


class RuleTests(RunCoachTestCase):
    def test_levels(self) -> None:
        for minutes, longest, level in (
            (48, 44, ""), (49, 44, "step"), (83, 44, "step"), (84, 44, "big"), (90, 44, "big"), (90, 90, ""),
            (30, 10, ""), (30, 0, ""), (35, 0, "step"), (38, 0, "big"), (120, 110, ""),
        ):
            with self.subTest(minutes=minutes, longest=longest):
                self.assertEqual(jump_level(minutes, longest), level)
                self.assertEqual(bool(jump_warning(minutes, longest)), bool(level))

    def test_only_the_30_days_before_count(self) -> None:
        d = date(2027, 3, 31)
        runs = [(d, 90.0), (d - timedelta(days=30), 50.0), (d - timedelta(days=31), 80.0)]
        self.assertEqual(longest_before(runs, d), 50.0)

    def test_planned_runs_as_reference(self) -> None:
        d, later = date(2027, 3, 31), date(2027, 4, 9)
        done = [(d - timedelta(days=8), 44.0)]
        self.assertEqual(planned_references(done, [(d, 48.0), (later, 90.0)])[later], 48.0)  # a gradual build-up counts
        self.assertEqual(big_jumps(done, [(d, 90.0), (later, 90.0)], since=d), {d, later})  # a planned jump doesn't
        self.assertEqual(big_jumps([*done, (d, 90.0)], [(later, 90.0)], since=d), {d})  # until it is really run
        self.assertEqual(big_jumps([*done, (d, 90.0)], [], since=later), set())

    def test_texts(self) -> None:
        big = jump_warning(90, 44)
        for part in ("Waarschuwing: 90 min", "ongeveer twee keer zo lang", "(44 min)", "blessure", "praattempo", "terug", "stop bij pijn", "Maximaal 48 min"):
            self.assertIn(part, big)
        self.assertIn("ruim twee keer", jump_warning(105, 44))
        self.assertIn("ongeveer drie keer", jump_warning(130, 44))
        self.assertIn("niet gelopen", jump_warning(90, 0))
        self.assertIn("Maximaal 30 min", jump_warning(90, 0))
        self.assertTrue(jump_warning(60, 44).startswith("Let op: 60 min"))
        self.assertIn("maximaal 48 min", jump_warning(60, 44))


class JumpTestCase(RunCoachTestCase):
    def setUp(self) -> None:
        super().setUp()
        no_weather = patch("service.fetch_weather_forecast", return_value={})
        no_weather.start()
        self.addCleanup(no_weather.stop)
        athlete = self.db.get_athlete("runner_a")
        athlete.preferences.runs_per_week = athlete.preferences.max_runs_per_week = 6
        athlete.preferences.unavailable_weekdays = []
        athlete.preferences.max_minutes_by_day = {}
        athlete.preferences.external_sport.enabled = False
        self.db.upsert_athlete(athlete)
        with self.db.connect() as conn:
            for table in ("activities", "wellness_daily", "planned_workouts", "day_overrides"):
                conn.execute(f"DELETE FROM {table} WHERE athlete_id = 'runner_a'")

    def run_on(self, day: date, minutes: int) -> None:
        self.service.add_manual_activity(Activity(
            activity_id=f"r-{day}", athlete_id="runner_a", source="sim", external_id=f"r-{day}",
            start_time=datetime(day.year, day.month, day.day, 7), sport_type="Run", distance_m=minutes * 155,
            moving_time_sec=minutes * 60, elapsed_time_sec=minutes * 60, avg_hr=145, max_hr=160))

    def history(self, as_of: date) -> None:
        for days_ago in range(2, 40, 2):
            self.run_on(as_of - timedelta(days=days_ago), 44 if days_ago % 8 == 0 else 28)

    def choose(self, day: date, **values) -> None:
        self.db.upsert_day_override(DayOverride(override_date=day, athlete_id="runner_a", **{"preferred": True, **values}))

    def plan(self, as_of: date, locked: bool = False) -> dict[date, tuple[str, int]]:
        self.service.recalculate_plan(
            "runner_a", as_of=as_of, fetch_weather=False, sync_external_calendar=False, push_to_watch=False, preserve_current_week=locked)
        return {w.scheduled_date: (w.workout_type, w.total_duration_sec // 60)
                for w in self.db.list_planned_workouts("runner_a", start_date=as_of) if w.status == "planned"}


class PlannerTests(JumpTestCase):
    def test_easy_days_around_the_jump_on_every_weekday(self) -> None:
        for i in range(7):
            today = date(2027, 3, 1) + timedelta(days=i)
            with self.subTest(today.strftime("%a")):
                with self.db.connect() as conn:
                    for table in ("activities", "planned_workouts", "day_overrides"):
                        conn.execute(f"DELETE FROM {table} WHERE athlete_id = 'runner_a'")
                self.history(today)
                jump = today + timedelta(days=1)
                self.choose(jump, min_minutes=90)
                plan = self.plan(today)
                self.assertEqual(plan[jump][1], 90)
                self.assertNotIn(jump + timedelta(days=1), plan)
                if today in plan:
                    self.assertIn(plan[today][0], EASY)
                    self.assertLessEqual(plan[today][1], 35)
                self.assertGreaterEqual(len(plan), 6)  # the rest of the schedule goes on
                text = self.db.get_workout_for_date("runner_a", jump).reasoning
                self.assertNotIn("veilig", text)
                self.assertIn("90 min", text)

    def test_what_the_athlete_chose_for_the_next_day_stays(self) -> None:
        today = date(2027, 3, 2)
        jump, after = today + timedelta(days=1), today + timedelta(days=2)
        self.history(today)
        self.choose(jump, min_minutes=90)
        for chosen, expected in (
            ({}, ("RECOVERY_RUN", None)),
            ({"requested_workout_type": "FILTER:EASY_ONLY"}, ("RECOVERY_RUN", None)),
            ({"min_minutes": 45}, ("EASY_RUN", 45)),
            ({"requested_workout_type": "THRESHOLD_INTERVALS"}, ("THRESHOLD_INTERVALS", None)),
        ):
            with self.subTest(chosen):
                self.choose(after, **chosen)
                kind, minutes = self.plan(today)[after]
                self.assertEqual(kind, expected[0])
                if expected[1]:
                    self.assertEqual(minutes, expected[1])
                elif kind == "RECOVERY_RUN":
                    self.assertLessEqual(minutes, 28)
        self.choose(after, preferred=False, requested_workout_type="FILTER:NO_LONG")  # no request to run
        self.assertNotIn(after, self.plan(today))

    def test_fixed_weekday_minimum_gives_way_next_day(self) -> None:
        today = date(2027, 3, 2)
        athlete = self.db.get_athlete("runner_a")
        athlete.preferences.min_minutes_by_day = {"thu": 40}
        self.db.upsert_athlete(athlete)
        self.history(today)
        self.choose(today + timedelta(days=1), min_minutes=90)
        self.assertNotIn(today + timedelta(days=2), self.plan(today))
        self.choose(today + timedelta(days=2))
        self.assertLessEqual(self.plan(today)[today + timedelta(days=2)][1], 28)

    def test_finished_jump_also_clears_the_next_day_of_a_frozen_week(self) -> None:
        monday = date(2027, 3, 1)
        self.history(monday)
        tuesday, wednesday = monday + timedelta(days=1), monday + timedelta(days=2)
        self.choose(wednesday, requested_workout_type="THRESHOLD_INTERVALS")
        self.assertEqual(self.plan(monday)[wednesday][0], "THRESHOLD_INTERVALS")
        self.db.delete_day_override("runner_a", wednesday)
        before = self.plan(monday, locked=True)
        self.assertIn(wednesday, before)  # an ordinary sync leaves the week alone
        self.run_on(tuesday, 90)
        for as_of in (tuesday, wednesday):
            after = self.plan(as_of, locked=True)
            self.assertNotIn(wednesday, after)
        rest = {d: v for d, v in before.items() if wednesday < d <= monday + timedelta(days=6)}
        self.assertEqual({d: v for d, v in after.items() if d in rest}, rest)

    def test_no_second_calculation_without_a_jump(self) -> None:
        today = date(2027, 3, 2)
        self.history(today)
        self.choose(today + timedelta(days=1), min_minutes=55)  # a step, but not long enough for a rest day
        from engine.optimizer import TrajectoryOptimizer

        with patch.object(TrajectoryOptimizer, "optimize", autospec=True, side_effect=TrajectoryOptimizer.optimize) as calls:
            self.plan(today)
            self.assertEqual(calls.call_count, 1)
            self.choose(today + timedelta(days=1), min_minutes=90)
            self.plan(today)
            self.assertEqual(calls.call_count, 3)


class JointAfterJumpTests(JumpTestCase):
    def at(self, today: date):
        """The service sees `today` as the current day."""

        class Today(date):
            @classmethod
            def today(cls) -> date:
                return today

        return patch("service.date", Today)

    def test_frozen_week_keeps_the_joint_run_after_a_big_jump(self) -> None:
        monday = date(2027, 3, 1)
        tuesday, wednesday = monday + timedelta(days=1), monday + timedelta(days=2)
        self.history(monday)
        self.db.upsert_day_override(DayOverride(
            override_date=wednesday, athlete_id="runner_b", preferred=True,
            requested_workout_type="THRESHOLD_INTERVALS"))
        with self.at(monday):
            self.service.set_joint_run_day("runner_a", "runner_b", wednesday, enabled=True, as_of=monday)

        def both() -> list[dict]:
            return [self.db.get_workout_for_date(a, wednesday).to_dict() for a in ("runner_a", "runner_b")]

        before = both()
        self.assertNotEqual(before[0]["workout_type"], "RECOVERY_RUN")
        self.run_on(tuesday, 90)
        for as_of in (tuesday, wednesday):
            with self.at(as_of):
                self.plan(as_of, locked=True)
                self.assertEqual(both(), before)
                warnings = self.service.run_warnings("runner_a").get(wednesday, [])
                self.assertTrue(any(w.startswith(SERIOUS) and "samen" in w for w in warnings), warnings)


class WarningTests(JumpTestCase):
    HEADING = "Waarschuwing: 90 min is een heel flinke stap"

    def setUp(self) -> None:
        super().setUp()
        self.history(TODAY)
        self.web = create_app(service=self.service).test_client()
        self.web.post("/login", data={"username": "runner_a", "password": "runner-a-secret-123"})

    def save(self, minutes: int) -> str:
        """Save tomorrow and return the page the runner lands on."""
        resp = self.web.post("/actions/day_quick_edit", data={
            "athlete_id": "runner_a", "target_date": TOMORROW, "day_op": "save_day_settings", "run_setting": "preferred",
            "min_minutes": minutes, "return_tab": "plan"})
        self.assertEqual(resp.status_code, 303)
        return self.web.get(resp.headers["Location"]).get_data(as_text=True)

    def page(self) -> str:
        return self.web.get("/").get_data(as_text=True)

    def test_after_saving_and_on_the_day(self) -> None:
        html = self.save(90)
        top = html.split('id="view-plan"')[0]
        self.assertIn("is-serious", top)
        self.assertIn(self.HEADING, top)
        self.assertNotIn("Waarschuwing", top.split('class="flash"')[1].split("</div>")[0])  # not in the green message
        html = self.page()
        self.assertNotIn('class="flash"', html)
        sheet = html.split(f"id='tpl-day-{TOMORROW}'")[1].split("</template>")[0]
        self.assertIn(self.HEADING, sheet)
        self.assertNotIn("fundering", sheet)
        self.assertIn(self.HEADING, html.split('id="view-schedule"')[1])
        self.assertIn(self.HEADING, self.web.get(f"/api/athletes/runner_a/calendar?start={TOMORROW}").get_json()["panels_html"])

    def test_dashboard_card(self) -> None:
        self.save(90)
        self.db.replace_future_plan("runner_a", TODAY, TODAY, [])  # so tomorrow is the next run
        card = self.page().split('id="view-plan"')[1].split('id="view-schedule"')[0]
        self.assertIn(self.HEADING, card)
        self.run_on(TODAY, 24)  # the card now shows today's finished run and announces tomorrow
        card = self.page().split('id="view-plan"')[1].split('id="view-schedule"')[0]
        self.assertIn(self.HEADING, card)

    def test_step_is_milder_and_a_normal_run_has_no_warning(self) -> None:
        html = self.save(60)
        self.assertIn("Let op: 60 min is een flinke stap", html)
        self.assertNotIn("is-serious", html)
        self.assertNotIn("run-warning", self.save(45))
        self.assertNotIn("run-warning", self.page())

    def test_poor_recovery_comes_first(self) -> None:
        for days_ago in range(55, -1, -1):
            ill = days_ago <= 2
            self.db.upsert_wellness_day(WellnessDay(
                wellness_date=TODAY - timedelta(days=days_ago), athlete_id="runner_a", resting_hr=66.0 if ill else 56.0,
                hrv_ms=30.0 if ill else 46.0, hrv_type="SDNN", sleep_secs=19000 if ill else 26500, respiration_rpm=13.0 if ill else 10.8))
        top = self.save(90).split('id="view-plan"')[0]
        self.assertEqual(top.count("run-warning"), 1)  # one box
        self.assertLess(top.index("onvoldoende herstel"), top.index(self.HEADING))
        self.assertEqual(len(self.service.run_warnings("runner_a")[TOMORROW]), 2)

    def test_message_is_escaped(self) -> None:
        html = self.web.get("/?msg=" + quote_plus("ok\n<b>x</b>. <i>y</i>")).get_data(as_text=True)
        self.assertNotIn("<b>x</b>", html)
        self.assertIn("&lt;b&gt;x&lt;/b&gt;", html)

    def test_morning_message_and_chat(self) -> None:
        self.choose(TODAY, min_minutes=90)
        self.plan(TODAY)
        athlete = self.db.get_athlete("runner_a")
        athlete.shadow_mode, athlete.telegram_chat_id = False, "123"
        self.db.upsert_athlete(athlete)
        bot = TelegramCoachBot(self.service)
        with patch.object(bot, "_deliver_notification", return_value=True) as deliver:
            self.assertEqual(bot.send_daily_morning_reminders(), 1)
        sent = deliver.call_args.kwargs
        self.assertTrue(sent["push_body"].startswith(f"⚠️ {self.HEADING}"))
        self.assertIn(self.HEADING, sent["tg_text"])
        self.assertIn(self.HEADING, CoachService(self.service).reply_today(athlete, TODAY).text)
