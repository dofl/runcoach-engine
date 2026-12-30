"""A night corrected or deleted in Garmin, as seen on the dashboard and in the plan of a runner who chose a day (synthetic data)."""

from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import patch

from models import Activity, DayOverride, WellnessDay
from tests.test_garmin import GarminTestCase, reply
from tests.test_web_actions import TODAY
from web.app import create_app

TOMORROW = TODAY + timedelta(days=1)


def _runs(service) -> None:
    for days_ago, minutes in ((25, 42), (18, 43), (7, 44)):
        start = datetime.combine(TODAY - timedelta(days=days_ago), datetime.min.time()).replace(hour=7)
        service.add_manual_activity(Activity(
            activity_id=f"h-{days_ago}", athlete_id="runner_a", source="sim", external_id=f"h-{days_ago}", start_time=start,
            sport_type="Run", distance_m=minutes * 155, moving_time_sec=minutes * 60, elapsed_time_sec=minutes * 60, avg_hr=145, max_hr=160))


def _choose_tomorrow(db) -> None:
    db.clear_user_overrides("runner_a", TODAY, TODAY + timedelta(days=20))
    db.upsert_day_override(DayOverride(
        override_date=TOMORROW, athlete_id="runner_a", preferred=True, min_minutes=90, max_minutes=90, requested_workout_type="LONG_RUN"))


class CorrectedNightTests(GarminTestCase):
    def setUp(self) -> None:
        super().setUp()
        no_weather = patch("service.fetch_weather_forecast", return_value={})
        no_weather.start()
        self.addCleanup(no_weather.stop)

    def nights(self, hours: dict[int, float], rhr: float = 50, resp: float = 12, hrv: dict[int, float] | None = None) -> None:
        """Garmin's answer; keys are days ago. Today's resting heart rate and breathing come from `rhr` and `resp`."""
        day = lambda ago: (TODAY - timedelta(days=ago)).isoformat()  # noqa: E731
        hrv = dict.fromkeys(hours, 60.0) if hrv is None else hrv
        self.answer({
            "/activitylist": reply([]),
            "/dailysummaries": reply([
                {"calendarDate": day(i), "restingHeartRate": rhr if i < 2 else 50, "respiration": {"avgValue": resp if i < 2 else 12}}
                for i in range(15)]),
            "/hrv-service": reply({"hrvSummaries": [{"calendarDate": day(i), "lastNightAvg": v} for i, v in hrv.items()]}),
            "/sleep-service": reply([{"calendarDate": day(i), "sleepTimeSeconds": int(h * 3600)} for i, h in hours.items()]),
        })

    def store_history(self) -> None:
        for i in range(40, 0, -1):
            self.db.upsert_wellness_day(WellnessDay(
                wellness_date=TODAY - timedelta(days=i), athlete_id="runner_a", resting_hr=50.0, hrv_ms=60.0, hrv_type="rMSSD",
                sleep_secs=27000, respiration_rpm=12.0, source="garmin"))

    def test_deleted_last_night_is_missing_in_both_blocks(self) -> None:
        self.store_history()
        self.nights({i: 7.5 for i in range(15)})
        self.service.sync_athlete("runner_a")
        web = create_app(service=self.service).test_client()
        web.post("/login", data={"username": "runner_a", "password": "runner-a-secret-123"})
        blocks = lambda: web.get("/?tab=plan").get_data(as_text=True).split("Herstel &amp; Biometrie</h3>")[1]  # noqa: E731
        self.assertIn("slaap 7 u 30", blocks())
        self.nights({i: 7.5 for i in range(1, 15)})
        self.service.sync_athlete("runner_a")
        html = blocks()
        self.assertEqual(html.count("De slaap en HRV van vannacht zijn nog niet binnen."), 2 + html.count("Invloed op jouw trainingsschema vandaag"))
        self.assertNotIn("slaap 7 u 30", html)

    def test_chosen_run_survives_a_corrected_night(self) -> None:
        """A corrected night lifts the week lock for one sync; the run the athlete chose stays, protection or not."""
        self.store_history()
        _runs(self.service)
        _choose_tomorrow(self.db)
        self.nights({i: 7.5 for i in range(15)})
        self.service.sync_athlete("runner_a")
        for hours, rhr, resp in ((4.0, 50, 12), (7.5, 57, 15.5)):  # a correction, then one that comes with the protection
            with self.subTest(rhr=rhr):
                self.nights({0: hours, 1: hours, 2: hours} | {i: 7.5 for i in range(3, 15)}, rhr, resp)
                with patch.object(self.service, "recalculate_plan", wraps=self.service.recalculate_plan) as plan:
                    self.service.sync_athlete("runner_a")
                self.assertFalse(plan.call_args[1]["preserve_current_week"])
                self.assertEqual(self.service.get_snapshot("runner_a").wellness_summary["illness_warning"], rhr == 57)
                w = self.db.get_workout_for_date("runner_a", TOMORROW)
                self.assertEqual((w.workout_type, w.total_duration_sec), ("LONG_RUN", 90 * 60))
