"""What the athlete set for a day survives new run days, a move, a new limit, the calendar and the joint form."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from unittest.mock import patch

from models import WEEKDAY_CODES, Activity, DayOverride
from routing.models import GeneratedRoute
from tests.base import RunCoachTestCase
from tests.test_web_actions import TODAY, WebTestCase

MONDAY = date(2027, 3, 1)


class PlanCase(RunCoachTestCase):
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

    def at(self, today: date):
        """The service sees `today` as the current day."""

        class Today(date):
            @classmethod
            def today(cls) -> date:
                return today

        return patch("service.date", Today)

    def clear(self) -> None:
        with self.db.connect() as conn:
            for table in ("activities", "planned_workouts", "day_overrides", "workout_routes", "joint_run_days"):
                conn.execute(f"DELETE FROM {table}")

    def run_on(self, day: date, minutes: int) -> None:
        self.service.add_manual_activity(Activity(
            activity_id=f"r-{day}", athlete_id="runner_a", source="sim", external_id=f"r-{day}",
            start_time=datetime(day.year, day.month, day.day, 7), sport_type="Run", distance_m=minutes * 155,
            moving_time_sec=minutes * 60, elapsed_time_sec=minutes * 60, avg_hr=145, max_hr=160))

    def history(self, as_of: date) -> None:
        for days_ago in range(2, 40, 2):
            self.run_on(as_of - timedelta(days=days_ago), 44 if days_ago % 8 == 0 else 28)

    def plan(self, as_of: date, locked: bool = False, athlete_id: str = "runner_a") -> None:
        self.service.recalculate_plan(
            athlete_id, as_of=as_of, fetch_weather=False, sync_external_calendar=False, push_to_watch=False,
            preserve_current_week=locked)

    def override(self, day: date) -> DayOverride:
        return self.db.list_day_overrides("runner_a", day, day)[day]

    def settings_of(self, day: date) -> tuple:
        ov = self.override(day)
        return ov.min_minutes, ov.max_minutes, ov.requested_workout_type


class DaySettingsTests(PlanCase):
    def choose(self, day: date, **values) -> None:
        self.db.upsert_day_override(DayOverride(override_date=day, athlete_id="runner_a", **{"preferred": True, **values}))

    def select_route(self, day: date) -> str:
        track = [[52.0, 5.0, 0.0], [52.01, 5.0, 0.0], [52.0, 5.0, 0.0]]
        routes = [
            GeneratedRoute(
                label=label, compass_dir="N", bearing_deg=0, costing="pedestrian", distance_m=14000,
                target_distance_m=14000, elevation_gain_m=0, quality_score=80, track=track, waypoints=[],
                encoded_path="abc", metrics={})
            for label in ("first", "second")
        ]
        chosen = self.db.replace_workout_routes("runner_a", day, routes, 52.0, 5.0)[1]["route_id"]
        self.db.select_workout_route("runner_a", day, chosen)
        return chosen

    def check(self, day: date, route_id: str) -> None:
        self.assertEqual(self.db.get_workout_for_date("runner_a", day).total_duration_sec, 90 * 60)
        self.assertEqual(self.db.get_selected_workout_route("runner_a", day)["route_id"], route_id)

    def test_chosen_90_minutes_and_route_survive_new_run_days_and_recalculations(self) -> None:
        for offset in range(7):
            today = MONDAY + timedelta(days=offset)
            tomorrow = today + timedelta(days=1)
            with self.subTest(today.strftime("%a")), self.at(today):
                self.clear()
                self.history(today)
                self.choose(tomorrow, min_minutes=90)
                self.plan(today)
                route_id = self.select_route(tomorrow)
                self.check(tomorrow, route_id)

                days = [WEEKDAY_CODES[(tomorrow + timedelta(days=i)).weekday()] for i in (0, 2, 4)]
                self.service.set_preferred_weekdays("runner_a", days, permanent=False, as_of=today)
                self.check(tomorrow, route_id)
                self.plan(today, locked=True)
                self.check(tomorrow, route_id)
                self.plan(today)
                self.check(tomorrow, route_id)
                self.assertEqual(self.settings_of(tomorrow), (90, None, None))

    def test_new_run_days_keep_the_settings_of_running_days_only(self) -> None:
        kept, dropped = MONDAY + timedelta(days=1), MONDAY + timedelta(days=2)
        for day in (kept, dropped):
            self.choose(day, min_minutes=40, max_minutes=60, requested_workout_type="LONG_RUN")
        with self.at(MONDAY):
            self.service.set_preferred_weekdays("runner_a", ["tue"], permanent=False, as_of=MONDAY)
        self.assertEqual(self.settings_of(kept), (40, 60, "LONG_RUN"))
        self.assertTrue(self.override(dropped).blocked)
        self.assertEqual(self.settings_of(dropped), (None, None, None))

    def test_move_keeps_the_settings_of_the_target_day(self) -> None:
        source, target = MONDAY + timedelta(days=1), MONDAY + timedelta(days=3)
        self.choose(source, min_minutes=30)
        self.choose(target, min_minutes=90, max_minutes=100, requested_workout_type="LONG_RUN")
        with self.at(MONDAY):
            self.service.move_workout("runner_a", source, target)
        self.assertEqual(self.settings_of(target), (90, 100, "LONG_RUN"))
        self.assertTrue(self.override(source).blocked)

    def test_new_maximum_or_easier_day_keeps_a_minimum_that_fits(self) -> None:
        day = MONDAY + timedelta(days=1)
        with self.at(MONDAY):
            for minimum, expected in ((25, 25), (90, None)):
                with self.subTest(minimum=minimum):
                    self.choose(day, min_minutes=minimum, requested_workout_type="LONG_RUN")
                    self.service.set_day_max_minutes("runner_a", day, 60 if minimum < 60 else 45)
                    self.assertEqual(self.settings_of(day), (expected, 60 if minimum < 60 else 45, "LONG_RUN"))
                    self.choose(day, min_minutes=minimum)
                    self.service.make_day_easier("runner_a", day)
                    self.assertEqual(self.settings_of(day), (expected, 30, "RECOVERY_RUN"))


class SavedDayTests(WebTestCase):
    """A calendar import and the short form of a joint day keep what was saved for that day."""

    TOMORROW = TODAY + timedelta(days=1)

    def setUp(self) -> None:
        super().setUp()
        self.db.clear_user_overrides("runner_a", TODAY, TODAY + timedelta(days=20))

    def save(self, **data) -> None:
        self.act("day_quick_edit", target_date=self.TOMORROW, day_op="save_day_settings", run_setting="preferred", **data)

    def save_90_minutes(self) -> None:
        self.save(min_minutes="90", max_minutes="90", workout_focus="LONG_RUN")

    def test_calendar_does_not_replace_a_saved_day(self) -> None:
        ath = self.athlete()
        ath.external_calendar_ics_url = "https://example.com/a.ics"
        self.db.upsert_athlete(ath)
        self.save_90_minutes()
        busy = [DayOverride(override_date=TODAY + timedelta(days=n), athlete_id="runner_a", blocked=True, source="calendar_ics") for n in (1, 2)]
        with patch("service.fetch_and_parse_external_calendar", return_value=busy):
            self.act("recalc")
        self.assertEqual(self.override(self.TOMORROW).min_minutes, 90)
        self.assertEqual(self.db.get_workout_for_date("runner_a", self.TOMORROW).total_duration_sec, 90 * 60)
        self.assertTrue(self.override(TODAY + timedelta(days=2)).blocked)

    def test_joint_day_keeps_the_minimum(self) -> None:
        self.save(has_joint_toggle="1", joint_run="1")
        self.save_90_minutes()  # the short form without the joint switch
        self.assertEqual(self.override(self.TOMORROW).min_minutes, 90)
        self.assertGreaterEqual(self.db.get_workout_for_date("runner_a", self.TOMORROW).total_duration_sec, 90 * 60)
