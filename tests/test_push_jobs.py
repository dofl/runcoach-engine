"""The morning reminder and weekly overview reach web push users without a Telegram bot."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import unittest
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from unittest import mock

import cli
from models import PlannedWorkout
from tests.base import RunCoachTestCase

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("docker_scheduler", ROOT / "docker" / "scheduler.py")
scheduler = importlib.util.module_from_spec(spec)
spec.loader.exec_module(scheduler)

PUSH = "https://push.example.com/"
JOBS = (cli.cmd_daily_briefing, cli.cmd_briefing)


class Stop(Exception):
    pass


class SchedulerTest(unittest.TestCase):
    def planned(self, now: datetime, env: dict[str, str] | None = None) -> list[str]:
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return now

        out = io.StringIO()
        with (
            mock.patch.dict(os.environ, env or {}, clear=True),
            mock.patch.object(scheduler, "datetime", Clock),
            mock.patch.object(scheduler.time, "sleep", side_effect=Stop),
            contextlib.redirect_stdout(out),
            self.assertRaises(Stop),
        ):
            scheduler.main()
        return [line.split("next ")[1] for line in out.getvalue().splitlines() if "next " in line]

    def test_briefings_are_scheduled_without_telegram(self) -> None:
        lines = self.planned(datetime(2026, 11, 2, 6, 0))  # a Monday
        self.assertIn("daily-briefing: Mon 2026-11-02 07:00", lines)
        self.assertIn("briefing: Mon 2026-11-02 07:30", lines)

    def test_restart_after_the_run_does_not_repeat_it(self) -> None:
        lines = self.planned(datetime(2026, 11, 2, 7, 30, 5))
        self.assertIn("daily-briefing: Tue 2026-11-03 07:00", lines)
        self.assertIn("briefing: Mon 2026-11-09 07:30", lines)

    def test_a_job_can_still_be_switched_off(self) -> None:
        env = {"RUNCOACH_DAILY_BRIEFING_AT": "off", "RUNCOACH_WEEKLY_BRIEFING_AT": "off"}
        lines = self.planned(datetime(2026, 11, 2, 6, 0), env)
        self.assertFalse([line for line in lines if "briefing" in line])


class BriefingDeliveryTest(RunCoachTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.posts: list[str] = []
        for patcher in (
            mock.patch("requests.post", side_effect=self.fake_post),  # push and Telegram
            mock.patch("integrations.web_push.is_valid_push_endpoint", return_value=True),
            mock.patch.object(cli, "RunCoachService", return_value=self.service),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        for aid in ("runner_a", "runner_b"):
            self.update(aid, shadow_mode=False)
            self.db.upsert_planned_workout(
                PlannedWorkout(f"w-{aid}", aid, date.today(), "easy", "Rustige loop", "base", "easy", 1800, 5000, 20.0, [], "")
            )

    def fake_post(self, url: str, **_kwargs: object) -> mock.Mock:
        self.posts.append(url)
        return mock.Mock(status_code=201, json=lambda: {"ok": True})

    def update(self, athlete_id: str, **fields: object) -> None:
        athlete = self.db.get_athlete(athlete_id)
        for key, value in fields.items():
            setattr(athlete, key, value)
        self.db.upsert_athlete(athlete)

    def use_token(self) -> None:
        self.service.settings = replace(self.settings, telegram_bot_token="test-token")

    def subscribe(self, athlete_id: str) -> None:
        self.db.upsert_push_subscription(athlete_id, PUSH + athlete_id, "p256", "auth", "test")

    def run_jobs(self) -> str:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            for job in JOBS:
                job(None)
        return out.getvalue()

    def kinds(self, athlete_id: str) -> list[str]:
        return sorted(n["kind"] for n in self.db.list_notifications(athlete_id))

    def errors(self) -> list[dict]:
        return [row for row in self.db.recent_sync_logs() if row["status"] == "error"]

    def test_push_without_a_telegram_token(self) -> None:
        self.subscribe("runner_b")
        out = self.run_jobs()
        self.assertEqual(self.posts, [PUSH + "runner_b"] * 2)
        self.assertEqual(self.kinds("runner_b"), ["morning", "weekly"])
        self.assertEqual(self.kinds("runner_a"), [])
        self.assertEqual(out.count(": 1"), 2)

    def test_neither_channel_does_nothing(self) -> None:
        out = self.run_jobs()
        self.assertEqual(self.posts, [])
        self.assertEqual(self.kinds("runner_a") + self.kinds("runner_b"), [])
        self.assertEqual(self.errors(), [])
        self.assertEqual(out.count(": 0"), 2)

    def test_telegram_chat_without_a_token_sends_nothing(self) -> None:
        self.update("runner_b", telegram_chat_id="123")
        out = self.run_jobs()
        self.assertEqual(self.posts, [])
        self.assertEqual(self.errors(), [])
        self.assertEqual(out.count(": 0"), 2)

    def test_both_channels_send_once_by_push(self) -> None:
        self.use_token()
        self.subscribe("runner_b")
        self.update("runner_b", telegram_chat_id="123")
        self.run_jobs()
        self.assertEqual(self.posts, [PUSH + "runner_b"] * 2)
        self.assertEqual(self.kinds("runner_b"), ["morning", "weekly"])

    def test_telegram_only_still_works(self) -> None:
        self.use_token()
        self.update("runner_b", telegram_chat_id="123")
        self.run_jobs()
        self.assertEqual(self.posts, ["https://api.telegram.org/bottest-token/sendMessage"] * 2)

    def test_paused_and_inactive_athletes_get_nothing(self) -> None:
        self.subscribe("runner_a")
        self.subscribe("runner_b")
        self.update("runner_a", shadow_mode=True)
        self.update("runner_b", active=False)
        self.run_jobs()
        self.assertEqual(self.posts, [])
        self.assertEqual(self.kinds("runner_a") + self.kinds("runner_b"), [])

    def test_one_failing_athlete_does_not_stop_the_others(self) -> None:
        self.subscribe("runner_a")  # first in line
        self.subscribe("runner_b")
        original = self.db.add_notification

        def add(athlete_id: str, **kwargs: str) -> int:
            if athlete_id == "runner_a":
                raise RuntimeError("boom")
            return original(athlete_id, **kwargs)

        with mock.patch.object(self.db, "add_notification", side_effect=add):
            self.run_jobs()
        self.assertEqual(self.posts, [PUSH + "runner_b"] * 2)
        self.assertEqual(len(self.errors()), 2)


if __name__ == "__main__":
    unittest.main()
