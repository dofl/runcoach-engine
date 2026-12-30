"""A rating given in the app survives the next sync, and rating a run does not cancel a sick report."""

from __future__ import annotations

from datetime import timedelta

from bot.telegram_coach import TelegramCoachBot
from coach.service import CoachService
from models import ReadinessCheckin
from tests.test_web_actions import TODAY, WebTestCase


class RunRatingTests(WebTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.add_run("r1", days_ago=0)

    def run_again_from_source(self, effort: int | None) -> int | None:
        run = self.db.list_activities("runner_a")[-1]
        run.perceived_effort = effort
        self.db.upsert_activity(run)
        return self.db.list_activities("runner_a")[-1].perceived_effort

    def report(self, note: str = "", day=TODAY) -> None:
        self.db.upsert_readiness(ReadinessCheckin(day, "runner_a", soreness=3, sick=True, note=note))

    def saved(self) -> tuple[bool, int]:
        r = self.db.get_latest_readiness("runner_a", TODAY, max_age_days=0)
        return r.sick, r.soreness

    def rate(self) -> None:
        resp = self.web.post("/api/activities/rpe", json={"athlete_id": "runner_a", "activity_id": "run-r1", "rpe": 9})
        self.assertEqual(resp.status_code, 200)

    def test_sync_keeps_the_rating_given_in_the_app(self) -> None:
        self.assertEqual(self.run_again_from_source(4), 4)  # no rating yet: the source fills it
        self.db.update_activity_rpe("runner_a", "run-r1", 9)
        self.assertEqual(self.run_again_from_source(None), 9)
        self.assertEqual(self.run_again_from_source(2), 9)

    def test_rating_in_the_app_keeps_a_sick_report(self) -> None:
        self.report()
        self.rate()
        self.assertEqual(self.saved(), (True, 3))

    def test_rating_keeps_a_report_of_an_earlier_day(self) -> None:
        self.report(day=TODAY - timedelta(days=1))
        self.rate()
        self.assertEqual(self.saved(), (True, 3))

    def test_rating_in_telegram_keeps_a_sick_report(self) -> None:
        athlete = self.athlete()
        athlete.telegram_chat_id = "1"
        self.db.upsert_athlete(athlete)
        self.report()
        TelegramCoachBot(self.service).handle_callback(f"rpe|runner_a|{TODAY}|9", "1")
        self.assertEqual(self.saved(), (True, 3))

    def test_chat_remark_keeps_a_sick_report_until_the_athlete_feels_fit(self) -> None:
        self.report()
        chat = CoachService(self.service)
        chat.handle_message(self.athlete(), "Ik heb zware benen", use_agy=False)
        self.assertEqual(self.saved(), (True, 3))
        chat.handle_message(self.athlete(), "Ik ben weer topfit", use_agy=False)
        self.assertEqual(self.saved(), (False, 0))

    def test_watch_checkin_is_not_carried_over(self) -> None:
        self.report(note="Auto wellness sync (Intervals.icu)")
        self.rate()
        self.assertEqual(self.saved(), (False, 1))
