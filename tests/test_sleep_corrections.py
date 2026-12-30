"""The runner corrects sleep in Garmin Connect only: the next sync takes it over, a partial answer removes nothing (synthetic data)."""

from __future__ import annotations

from datetime import date, timedelta
from unittest.mock import patch

from models import WellnessDay
from tests.test_garmin import GarminTestCase, reply

TODAY = date.today()


class GarminCorrectionTests(GarminTestCase):
    def garmin_nights(self, nights: dict[date, float], hrv: dict[date, float] | None = None) -> None:
        today = date.today()
        days = [today - timedelta(days=i) for i in range(5)]
        hrv = dict.fromkeys(nights, 60.0) if hrv is None else hrv
        self.answer({
            "/activitylist": reply([]),
            "/dailysummaries": reply([
                {"calendarDate": d.isoformat(), "restingHeartRate": 50, "respiration": {"avgValue": 12}} for d in days
            ]),
            "/hrv-service": reply({"hrvSummaries": [{"calendarDate": d.isoformat(), "lastNightAvg": v} for d, v in hrv.items()]}),
            "/sleep-service": reply([{"calendarDate": d.isoformat(), "sleepTimeSeconds": int(h * 3600)} for d, h in nights.items()]),
        })

    def stored(self, d: date) -> WellnessDay:
        return self.db.list_wellness("runner_a", since=d, until=d)[0]

    def test_lower_value_replaces_and_deleted_night_disappears(self) -> None:
        today, yesterday = date.today(), date.today() - timedelta(days=1)
        self.garmin_nights({today: 8.0, yesterday: 8.0})
        self.garmin.pull_wellness(self.athlete, days=14)
        self.garmin_nights({today: 5.0})  # today shortened, yesterday deleted
        before = self.garmin.session.get.call_count
        self.garmin.pull_wellness(self.athlete, days=14)
        self.assertEqual(self.garmin.session.get.call_count - before, 3)  # one request per kind of data
        self.assertEqual(self.stored(today).sleep_secs, 5 * 3600)
        self.assertIsNone(self.stored(yesterday).sleep_secs)
        self.assertIsNone(self.stored(yesterday).hrv_ms)
        self.assertEqual(self.stored(yesterday).resting_hr, 50.0)

    def test_empty_or_failed_answer_keeps_the_nights(self) -> None:
        today = date.today()
        self.garmin_nights({today: 8.0})
        self.garmin.pull_wellness(self.athlete, days=14)
        self.garmin_nights({})
        self.garmin.pull_wellness(self.athlete, days=14)
        self.assertEqual((self.stored(today).sleep_secs, self.stored(today).hrv_ms), (8 * 3600, 60.0))
        summaries = reply([{"calendarDate": today.isoformat(), "restingHeartRate": 51}])
        self.answer({"/dailysummaries": summaries, "/hrv-service": reply(status=504), "/sleep-service": reply(status=504)})
        self.garmin.pull_wellness(self.athlete, days=14)
        self.assertEqual((self.stored(today).sleep_secs, self.stored(today).resting_hr), (8 * 3600, 51.0))

    def test_other_source_only_fills_gaps_on_a_garmin_day(self) -> None:
        d = date.today()
        self.db.upsert_wellness_day(WellnessDay(
            wellness_date=d, athlete_id="runner_a", sleep_secs=5 * 3600, hrv_ms=60.0, hrv_type="rMSSD", source="garmin"))
        self.db.upsert_wellness_day(WellnessDay(
            wellness_date=d, athlete_id="runner_a", sleep_secs=8 * 3600, hrv_ms=80.0, hrv_type="SDNN", steps=9000,
            weight_kg=70.0, source="intervals",
        ))
        w = self.stored(d)
        self.assertEqual((w.sleep_secs, w.hrv_ms, w.hrv_type, w.source), (5 * 3600, 60.0, "rMSSD", "garmin"))
        self.assertEqual((w.steps, w.weight_kg), (9000, 70.0))

    def _sync_keeps_week(self, nights: dict[date, float]) -> bool:
        self.garmin_nights(nights)
        with patch.object(self.service, "recalculate_plan", return_value=([], None, [])) as plan:
            self.service.sync_athlete("runner_a")
        return plan.call_args[1]["preserve_current_week"]

    def test_plan_follows_a_correction_but_not_every_sync(self) -> None:
        today = date.today()
        for i in range(30, 0, -1):
            self.db.upsert_wellness_day(WellnessDay(
                wellness_date=today - timedelta(days=i), athlete_id="runner_a", resting_hr=50.0, hrv_ms=60.0, hrv_type="rMSSD",
                sleep_secs=27000, respiration_rpm=12.0, source="garmin"))
        nights = {today - timedelta(days=i): 7.5 for i in range(1, 5)}
        self.assertTrue(self._sync_keeps_week(nights | {today: 8.0}))  # first arrival: week lock stays
        self.assertTrue(self._sync_keeps_week(nights | {today: 7.8}))  # changed, same advice
        self.assertFalse(self._sync_keeps_week(nights | {today: 5.0}))  # corrected to a short night
        self.assertTrue(self._sync_keeps_week(nights | {today: 5.0}))  # nothing new
        self.assertEqual(self.service.get_snapshot("runner_a").wellness_summary["acute_flags"], ["Korte nacht (5.0u)"])


class PartialAnswerTests(GarminTestCase):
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

    def stored(self) -> dict[date, tuple]:
        return {w.wellness_date: (w.sleep_secs, w.hrv_ms) for w in self.db.list_wellness("runner_a", since=TODAY - timedelta(days=40))}

    def test_incomplete_answer_removes_nothing(self) -> None:
        self.store_history()
        self.nights({i: 7.5 for i in range(15)})
        self.garmin.pull_wellness(self.athlete)
        before = self.stored()
        self.nights({0: 7.5}, hrv={i: 60.0 for i in range(4)})  # HTTP 200, but most nights are missing
        self.garmin.pull_wellness(self.athlete)
        self.assertEqual(self.stored(), before)
        self.assertIn("bewaard", self.db.last_sync_log("runner_a", "garmin")["message"])
        self.nights({i: 7.5 for i in range(15) if i != 3})  # one night deleted
        self.garmin.pull_wellness(self.athlete)
        gone = TODAY - timedelta(days=3)
        self.assertEqual(self.stored(), {**before, gone: (None, None)})
