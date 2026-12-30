"""With a watch, energy and sleep stay empty unless the athlete mentions them; without a watch nothing changes."""

from __future__ import annotations

import sys
from contextlib import redirect_stdout
from io import StringIO
from unittest.mock import patch

import cli
from bot.telegram_coach import TelegramCoachBot
from coach.claude import TOOLS, ClaudeCoach, tools_for
from coach.service import CoachService
from tests.test_web_actions import TODAY, WebTestCase


class NoInventedScoresTests(WebTestCase):
    def link(self) -> None:
        athlete = self.athlete()
        athlete.garmin_api_key = "key"
        self.db.upsert_athlete(athlete)

    def scores(self) -> tuple[int | None, int | None]:
        r = self.db.get_latest_readiness("runner_a", TODAY, max_age_days=0)
        return r.energy, r.sleep_quality

    def say(self, text: str) -> tuple[int | None, int | None]:
        CoachService(self.service).handle_message(self.athlete(), text, use_agy=False)
        return self.scores()

    def rate(self, rpe: int) -> tuple[int | None, int | None]:
        self.web.post("/api/activities/rpe", json={"athlete_id": "runner_a", "activity_id": "r1", "rpe": rpe})
        return self.scores()

    def telegram(self) -> tuple[int | None, int | None]:
        TelegramCoachBot(self.service).handle_callback(f"rpe|runner_a|{TODAY}|9")
        return self.scores()

    def claude(self, **args) -> tuple[int | None, int | None]:
        ClaudeCoach(self.service)._run_tool("runner_a", "log_readiness", args)
        return self.scores()

    def command(self, *args: str) -> tuple[int | None, int | None]:
        with patch.object(sys, "argv", ["cli.py", "readiness", "runner_a", *args]), patch("cli.RunCoachService", return_value=self.service), \
             patch("cli.get_settings", return_value=self.settings), redirect_stdout(StringIO()):
            cli.main()
        return self.scores()

    def test_with_a_watch(self) -> None:
        self.link()
        self.add_run("r1", days_ago=0)
        empty = (None, None)
        self.assertEqual(self.rate(9), empty)
        with self.db.connect() as conn:
            self.assertEqual(tuple(conn.execute("SELECT energy, sleep_quality, soreness FROM readiness_checkins").fetchone()), (0, 0, 1))
        self.assertEqual(self.telegram(), empty)
        for text, expected in {
            "Ik ben ziek": empty, "Mijn knie doet pijn": empty, "Zware benen": empty, "Ik voel me goed": empty,
            "Ik ben moe": (2, None), "Ik heb slecht geslapen": (None, 2), "Ziek en slecht geslapen": (None, 2),
            "Pijn aan mijn kuit en weinig slaap": (None, 2), "Goed geslapen en topfit": (5, 5), "Ik heb niet goed geslapen": empty,
        }.items():
            with self.subTest(text):
                self.assertEqual(self.say(text), expected)
        self.assertEqual(self.claude(soreness=2), empty)
        self.assertEqual(self.claude(soreness=0, energy=None, sleep=2), (None, 2))
        self.assertEqual(self.command("--soreness", "1"), empty)
        self.assertEqual(self.command("--energy", "3"), (3, None))

    def test_without_a_watch_nothing_changes(self) -> None:
        self.add_run("r1", days_ago=0)
        self.assertEqual((self.rate(8), self.rate(9), self.telegram()), ((3, 3), (2, 3), (2, 3)))
        for text, expected in {
            "Ik ben ziek": (1, 2), "Mijn knie doet pijn": (3, 4), "Zware benen": (3, 3), "Ik ben moe": (2, 2),
            "Pijn aan mijn kuit en weinig slaap": (3, 4), "Ik voel me goed": (5, 5),
        }.items():
            with self.subTest(text):
                self.assertEqual(self.say(text), expected)
        self.assertEqual((self.claude(soreness=1), self.command("--sick")), ((4, 4), (4, 4)))

    def test_the_model_is_not_asked_to_guess(self) -> None:
        def required(tools: list) -> list[str]:
            return next(t for t in tools if t["name"] == "log_readiness")["input_schema"]["required"]

        self.assertIs(tools_for(False), TOOLS)
        self.assertEqual((required(tools_for(False)), required(tools_for(True))), (["energy", "soreness", "sleep"], ["soreness"]))
        chat = CoachService(self.service)
        self.assertNotIn("alleen als de atleet zelf", chat.build_agy_prompt(self.athlete(), "hoi"))
        self.link()
        self.assertIn("alleen als de atleet zelf", chat.build_agy_prompt(self.athlete(), "hoi"))
