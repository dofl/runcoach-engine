"""Review fixes for joint runs: a runner's own choice survives, and messages are neither doubled nor lost."""

from __future__ import annotations

import threading
from datetime import timedelta
from unittest.mock import patch

from tests import test_joint_notice as base
from models import WEEKDAY_CODES
from tests.test_web_actions import WebTestCase

DAY, ISO = base.DAY, base.ISO


class JointFixTests(WebTestCase):
    # The same helpers as the joint notice tests, without running those tests a second time
    clear = base.JointNoticeTests.clear
    wait = base.JointNoticeTests.wait
    notices = base.JointNoticeTests.notices
    choice = base.JointNoticeTests.choice
    choose = base.JointNoticeTests.choose
    day_form = base.JointNoticeTests.day_form
    cancel = base.JointNoticeTests.cancel
    plan = base.JointNoticeTests.plan
    joint = base.JointNoticeTests.joint

    def setUp(self) -> None:
        super().setUp()
        self.other = self.login("runner_b")
        self.service.recalculate_plan("runner_b", fetch_weather=False, sync_external_calendar=False, push_to_watch=False)
        self.clear("runner_a")
        self.clear("runner_b")

    def own(self, who: str = "runner_a") -> tuple | None:
        ov = self.choice(who)
        return (ov.min_minutes, ov.max_minutes, ov.requested_workout_type, ov.source) if ov else None

    def football(self, who: str) -> None:
        runner = self.db.get_athlete(who)
        sport = runner.preferences.external_sport
        sport.enabled, sport.match_weekday, sport.default_minutes = True, WEEKDAY_CODES[DAY.weekday()], 90
        self.db.upsert_athlete(runner)

    # --- 1. a change made during a joint run ---

    def test_change_during_joint_run_replaces_the_earlier_choice(self) -> None:
        self.choose("runner_a", preferred=True, min_minutes=90)
        self.plan(by="runner_b", other="runner_a")
        self.day_form(min_minutes="40")
        self.cancel()
        self.assertEqual(self.own(), (40, None, None, "user"))

    def test_first_choice_made_during_joint_run_stays(self) -> None:
        for toggle in (True, False):  # the day sheet with the tick, and a form without it
            with self.subTest(toggle=toggle):
                self.clear("runner_a")
                self.plan(by="runner_b", other="runner_a")
                if toggle:
                    self.day_form(min_minutes="90")
                else:
                    self.act("day_quick_edit", athlete_id="runner_a", target_date=ISO, day_op="save_day_settings",
                             run_setting="preferred", min_minutes="90")
                    self.wait()
                self.cancel()
                self.assertEqual(self.own(), (90, None, None, "user"))

    def test_emptied_choice_stays_empty(self) -> None:
        self.choose("runner_a", preferred=True, min_minutes=90)
        self.plan(by="runner_b", other="runner_a")
        self.day_form()  # minimum taken out
        self.assertIsNone(self.choice("runner_a").min_minutes)
        self.cancel()
        self.assertIsNone(self.choice("runner_a"))

    def test_form_wins_over_a_choice_made_outside_it(self) -> None:
        self.plan(by="runner_b", other="runner_a")
        self.service.set_day_max_minutes("runner_a", DAY, 30)
        self.day_form(max_minutes="50")
        self.cancel()
        self.assertEqual(self.own(), (None, 50, None, "user"))

    # --- 2. erased choices ---

    def test_erased_choice_does_not_come_back(self) -> None:
        self.choose("runner_b", preferred=True, min_minutes=90)
        self.plan()
        self.act("clear_overrides", client=self.other, athlete_id="runner_b")
        self.day_form()
        self.cancel()
        self.assertIsNone(self.choice("runner_b"))

    # --- 3. hidden workout type ---

    def test_unticking_keeps_a_type_the_form_cannot_show(self) -> None:
        self.choose("runner_a", preferred=True, min_minutes=90, requested_workout_type="RECOVERY_RUN")
        self.plan()
        self.day_form(joint=False, min_minutes="90")
        self.assertEqual(self.own(), (90, None, "RECOVERY_RUN", "user"))

    # --- 4. match switched off by the runner ---

    def test_match_switched_off_in_the_same_form_stays_off(self) -> None:
        self.football("runner_a")
        self.day_form(match_setting="0")
        self.assertTrue(self.joint())
        self.cancel()
        self.assertEqual(self.db.get_athlete("runner_a").preferences.external_sport.date_overrides.get(ISO), 0)

    # --- 5. exactly one message ---

    def test_two_saves_at_once_tell_once(self) -> None:
        first_busy, second_looked = threading.Event(), threading.Event()
        look, change = self.service._joint_day, self.service._set_joint_run_day

        def looking(day):
            seen = look(day)
            if threading.current_thread().name == "second":
                second_looked.set()
            return seen

        def changing(*args):
            if threading.current_thread().name == "first":
                first_busy.set()
                second_looked.wait(2)  # only happens when nothing holds the second one back
            return change(*args)

        with patch.object(self.service, "_joint_day", looking), \
                patch.object(self.service, "_set_joint_run_day", changing):
            threads = [threading.Thread(target=self.plan, name=name) for name in ("first", "second")]
            threads[0].start()
            self.assertTrue(first_busy.wait(30))
            threads[1].start()
            for t in threads:
                t.join(60)
        self.wait()
        self.assertEqual(len(self.notices("runner_b")), 1)

    def test_failed_recalculation_still_tells_the_partner(self) -> None:
        for enabled, word in ((True, "plant"), (False, "zegt")):
            with patch.object(self.service, "recalculate_plan", side_effect=RuntimeError("down")):
                with self.assertRaises(RuntimeError):
                    self.service.set_joint_run_day("runner_a", "runner_b", DAY, enabled=enabled)
            self.wait()
            note = self.notices("runner_b")[-1]
            self.assertIn(word, note["title"])
            self.assertIn("Je schema is nog niet bijgewerkt.", note["body"])
        self.assertEqual(len(self.notices("runner_b")), 2)
        self.service.set_day_max_minutes("runner_a", DAY + timedelta(days=1), 30)
        self.assertEqual(len(self.notices("runner_b")), 2)

    # --- 6. one runner ---

    def test_single_runner_sees_no_joint_run_text(self) -> None:
        self.act("runner_active", runner_id="runner_b", active="0")
        msg = self.act("toggle_shadow", athlete_id="runner_a")
        msg += self.act("toggle_shadow", athlete_id="runner_a")
        self.assertIn("Dit staat stil", msg)
        self.assertNotIn("samen hardlopen", msg.lower())
        for _ in range(2):  # paused and not paused
            self.assertNotIn("melding over samen hardlopen", self.web.get("/").get_data(as_text=True))
            self.act("toggle_shadow", athlete_id="runner_a")
