"""The other runner hears about a joint run, can cancel it, and keeps their own day choice."""

from __future__ import annotations

import threading
import unittest
from dataclasses import replace
from datetime import date, timedelta
from unittest.mock import patch

from bot.telegram_coach import TelegramCoachBot
from models import DayOverride
from tests.test_web_actions import WebTestCase

DAY = date.today() + timedelta(days=3)
ISO = DAY.isoformat()


class JointNoticeTests(WebTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.other = self.login("runner_b")
        self.service.recalculate_plan("runner_b", fetch_weather=False, sync_external_calendar=False, push_to_watch=False)
        self.clear("runner_a")
        self.clear("runner_b")

    def clear(self, who: str) -> None:
        self.db.delete_day_override(who, DAY)

    def wait(self) -> None:
        for t in threading.enumerate():
            if t is not threading.current_thread() and not t.daemon:
                t.join(10)

    def notices(self, who: str) -> list[dict]:
        return [n for n in reversed(self.db.list_notifications(who, limit=50)) if n["kind"] == "joint"]

    def choice(self, who: str) -> DayOverride | None:
        return self.db.list_day_overrides(who, DAY, DAY).get(DAY)

    def choose(self, who: str, **values) -> None:
        self.db.upsert_day_override(DayOverride(override_date=DAY, athlete_id=who, **values))

    def day_form(self, client=None, who: str = "runner_a", joint: bool = True, **values) -> str:
        data = {"athlete_id": who, "target_date": ISO, "day_op": "save_day_settings", "has_joint_toggle": "1",
                "run_setting": "preferred", **values}
        if joint:
            data["joint_run"] = "1"
        msg = self.act("day_quick_edit", client=client, **data)
        self.wait()
        return msg

    def cancel(self, client=None, who: str = "runner_b", day: str = ISO) -> str:
        msg = self.act("cancel_joint", client=client or self.other, athlete_id=who, target_date=day)
        self.wait()
        return msg

    def plan(self, by: str = "runner_a", other: str = "runner_b") -> None:
        self.service.set_joint_run_day(by, other, DAY, enabled=True)
        self.wait()

    def joint(self) -> bool:
        return self.db.get_joint_partner_for_date("runner_a", DAY) is not None

    # --- 1. planning ---

    def test_new_joint_run_tells_only_the_other_runner_once(self) -> None:
        self.day_form()
        self.day_form()  # the same form saved again
        self.assertEqual(self.notices("runner_a"), [])
        (note,) = self.notices("runner_b")
        name = self.db.get_athlete("runner_a").name
        self.assertTrue(note["title"].startswith(f"{name} plant samen hardlopen op "))
        self.assertIn(DAY.strftime("%d-%m"), note["title"])
        w = self.db.get_workout_for_date("runner_b", DAY)
        self.assertIn(f"{w.total_duration_sec // 60} min.", note["body"])
        self.assertIn("Was: ", note["body"])
        self.assertEqual(note["url"], f"/?athlete=runner_b&tab=notifications&joint={ISO}")

    def test_syncs_and_recalculation_send_nothing(self) -> None:
        self.plan()
        for who in ("runner_a", "runner_b"):
            self.service.recalculate_plan(who, fetch_weather=False, sync_external_calendar=False)
        self.act("recalc")
        self.wait()
        self.assertEqual(len(self.notices("runner_b")), 1)
        self.assertEqual(self.notices("runner_a"), [])

    def test_admin_planning_on_the_other_runners_page_tells_that_runner(self) -> None:
        self.day_form(who="runner_b")  # runner_a is the admin
        self.assertEqual(self.notices("runner_a"), [])
        self.assertEqual(len(self.notices("runner_b")), 1)

    def test_coach_and_command_line_tell_the_partner(self) -> None:
        from coach.claude import AICoach

        AICoach(self.service, self.settings)._run_tool("runner_b", "set_joint_run", {"date": ISO, "enabled": True})
        self.wait()
        self.assertEqual(len(self.notices("runner_a")), 1)
        self.assertEqual(self.notices("runner_b"), [])

    def test_paused_watch_still_gets_the_message(self) -> None:
        self.assertTrue(self.db.get_athlete("runner_a").shadow_mode)
        self.db.upsert_push_subscription("runner_a", "https://push.example/a")
        with patch("integrations.web_push.is_valid_push_endpoint", return_value=True), \
                patch("integrations.web_push.requests.post") as post:
            post.return_value.status_code = 201
            self.plan(by="runner_b", other="runner_a")
        self.assertEqual(post.call_count, 1)
        self.assertEqual(len(self.notices("runner_a")), 1)  # stored once, not again by the push

    def test_telegram_message_has_a_cancel_button(self) -> None:
        self.service.settings = replace(self.settings, telegram_bot_token="token")
        runner = self.db.get_athlete("runner_b")
        runner.telegram_chat_id = "42"
        runner.name = "<Bo & co>"
        self.db.upsert_athlete(runner)
        with patch.object(TelegramCoachBot, "_api", return_value={}) as api:
            self.plan()
            (payload,) = [c.args[1] for c in api.call_args_list]
        self.assertEqual(payload["chat_id"], "42")
        button = payload["reply_markup"]["inline_keyboard"][0][0]
        self.assertEqual(button, {"text": "Afzeggen", "callback_data": f"joint_off|runner_b|{ISO}"})
        self.assertEqual(len(self.notices("runner_b")), 1)

        bot = TelegramCoachBot(self.service)
        self.assertIn("Niet geautoriseerd", bot.handle_callback(button["callback_data"], chat_id="999")[0])
        self.assertTrue(self.joint())
        with patch.object(TelegramCoachBot, "_api", return_value={}):
            self.assertIn("is afgezegd", bot.handle_callback(button["callback_data"], chat_id="42")[1])
            self.assertIn("staat geen samen hardlopen", bot.handle_callback(button["callback_data"], chat_id="42")[1])
            self.wait()
        self.assertFalse(self.joint())
        self.assertEqual(len(self.notices("runner_a")), 1)

    def test_failing_delivery_or_storage_never_stops_the_planning(self) -> None:
        self.db.upsert_push_subscription("runner_b", "https://push.example/b")
        with patch("integrations.web_push.WebPushManager.send_to_athlete", side_effect=RuntimeError("down")):
            self.assertIn("ingesteld", self.day_form())
        self.assertTrue(self.joint())
        self.assertEqual(len(self.notices("runner_b")), 1)
        with patch.object(self.db, "add_notification", side_effect=RuntimeError("full")):
            self.assertIn("afgezegd", self.cancel())
        self.assertFalse(self.joint())

    # --- 2. cancelling ---

    def test_button_is_in_the_message_and_in_the_day(self) -> None:
        self.plan()
        page = self.other.get("/?tab=notifications").get_data(as_text=True)
        self.assertIn('action="/actions/cancel_joint"', page)
        self.assertIn(">Afzeggen</button>", page)
        self.assertIn("Samen hardlopen afzeggen", page)  # the day panel in the calendar and the day sheet
        self.cancel()
        page = self.other.get("/?tab=notifications").get_data(as_text=True)
        self.assertNotIn("/actions/cancel_joint", page)

    def test_cancel_ends_it_for_both_and_tells_the_planner_once(self) -> None:
        self.plan()
        self.assertIn("is afgezegd", self.cancel())
        self.assertFalse(self.joint())
        for who in ("runner_a", "runner_b"):
            w = self.db.get_workout_for_date(who, DAY)
            self.assertNotIn("Samenloop", w.title if w else "")
        self.assertIn("Er is niets veranderd", self.cancel())
        (note,) = self.notices("runner_a")
        self.assertIn("zegt samen hardlopen", note["title"])
        self.assertNotIn("joint=", note["url"])
        self.assertEqual(len(self.notices("runner_b")), 1)  # nothing about their own cancelling

    def test_past_day_and_bad_date_give_a_message(self) -> None:
        past = date.today() - timedelta(days=1)
        self.db.set_joint_run_day(past, "runner_a", "runner_b")
        self.assertIn("al voorbij", self.cancel(day=past.isoformat()))
        self.assertIsNotNone(self.db.get_joint_partner_for_date("runner_a", past))
        self.assertIn("Er ging iets mis", self.cancel(day="nope"))

    def test_only_the_runners_themselves_and_the_admin_can_cancel(self) -> None:
        self.plan()
        resp = self.other.post("/actions/cancel_joint", data={"athlete_id": "runner_a", "target_date": ISO})
        self.assertEqual(resp.status_code, 403)
        self.assertTrue(self.joint())
        self.cancel(client=self.web, who="runner_b")  # admin on the other's page
        self.assertFalse(self.joint())
        self.assertEqual(len(self.notices("runner_b")), 2)
        self.assertEqual(self.notices("runner_a"), [])

    # --- 3. changes ---

    def test_changed_and_cancelled_each_tell_once(self) -> None:
        # runner_b is the slower one, so their length is the shared length
        self.day_form(client=self.other, who="runner_b")
        for _ in range(2):
            self.day_form(client=self.other, who="runner_b", min_minutes="20", max_minutes="20")
        notes = self.notices("runner_a")
        self.assertEqual(len(notes), 2)
        self.assertIn("past samen hardlopen", notes[1]["title"])
        was, now = notes[1]["body"].splitlines()
        self.assertNotEqual(was.removeprefix("Was: "), now.removeprefix("Wordt: "))
        self.day_form(client=self.other, who="runner_b", joint=False, min_minutes="20", max_minutes="20")
        notes = self.notices("runner_a")
        self.assertEqual(len(notes), 3)
        self.assertIn("zegt samen hardlopen", notes[2]["title"])
        self.assertEqual(self.notices("runner_b"), [])

    def test_change_that_leaves_the_partners_run_alone_sends_nothing(self) -> None:
        self.day_form()
        self.day_form(min_minutes="70", max_minutes="70")  # only runner_a's solo part gets longer
        self.assertEqual(len(self.notices("runner_b")), 1)

    def test_moving_or_blocking_the_day_tells_the_partner(self) -> None:
        for action in (lambda: self.service.block_day("runner_a", DAY),
                       lambda: self.service.move_workout("runner_a", DAY, DAY + timedelta(days=1))):
            self.clear("runner_a")
            self.plan()
            before = len(self.notices("runner_b"))
            action()
            self.wait()
            self.assertEqual(len(self.notices("runner_b")), before + 1)
            self.assertIn("zegt samen hardlopen", self.notices("runner_b")[-1]["title"])

    # --- 5. the other runner's own choice ---

    def test_not_running_is_said_and_comes_back(self) -> None:
        self.choose("runner_b", blocked=True, reason="Eenmalig niet lopen")
        self.plan()
        self.assertIn("Jij had gekozen: Niet lopen.", self.notices("runner_b")[0]["body"])
        self.cancel()
        self.assertTrue(self.choice("runner_b").blocked)
        self.assertEqual(self.choice("runner_b").source, "user")
        w = self.db.get_workout_for_date("runner_b", DAY)
        self.assertFalse(w and w.status == "planned")

    def test_minimum_duration_comes_back_after_saving_again_and_cancelling_by_form(self) -> None:
        self.choose("runner_b", preferred=True, min_minutes=40, reason="Eenmalig wel lopen")
        self.day_form()
        self.day_form()
        self.assertIn("Wel lopen, minimaal 40 min.", self.notices("runner_b")[0]["body"])
        self.day_form(joint=False)  # runner_a takes the tick away
        self.assertEqual((self.choice("runner_b").min_minutes, self.choice("runner_b").source), (40, "user"))
        self.assertIn("Je eigen keuze geldt weer: Wel lopen, minimaal 40 min.", self.notices("runner_b")[-1]["body"])

    def test_unticking_your_own_day_keeps_your_earlier_choice(self) -> None:
        self.choose("runner_b", blocked=True)
        self.plan()
        self.day_form(client=self.other, who="runner_b", joint=False)  # the form as it was filled in
        self.assertTrue(self.choice("runner_b").blocked)
        self.assertFalse(self.joint())

    def test_a_later_own_choice_or_erased_day_is_not_overwritten(self) -> None:
        self.choose("runner_b", blocked=True)
        self.plan()
        self.service.set_day_max_minutes("runner_b", DAY, 30)
        self.cancel()
        self.assertEqual((self.choice("runner_b").blocked, self.choice("runner_b").max_minutes), (False, 30))
        self.clear("runner_b")
        self.choose("runner_b", blocked=True)
        self.plan()
        self.act("day_quick_edit", client=self.other, athlete_id="runner_b", target_date=ISO, day_op="day_reset")
        self.assertIsNone(self.choice("runner_b"))

    def test_football_match_switched_off_for_the_joint_run_comes_back(self) -> None:
        runner = self.db.get_athlete("runner_b")
        sport = runner.preferences.external_sport
        sport.enabled = True
        sport.date_overrides[ISO] = 90
        self.db.upsert_athlete(runner)
        self.plan()
        self.assertIn("wedstrijd van die dag is uitgezet", self.notices("runner_b")[0]["body"])
        self.cancel()
        self.assertEqual(self.db.get_athlete("runner_b").preferences.external_sport.date_overrides[ISO], 90)

    def test_switching_a_runner_off_sends_them_nothing(self) -> None:
        self.plan()
        self.act("runner_active", runner_id="runner_b", active="0")
        self.wait()
        self.assertFalse(self.joint())
        self.assertEqual(len(self.notices("runner_b")), 1)


if __name__ == "__main__":
    unittest.main()
