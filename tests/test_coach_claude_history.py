"""The conversation that is sent to Claude. The Claude API is faked."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, timedelta
from unittest.mock import MagicMock, patch

from coach.claude import ClaudeCoach
from tests.base import RunCoachTestCase

TODAY = date.today()


class ClaudeHistoryTests(RunCoachTestCase):
    def setUp(self) -> None:
        super().setUp()
        no_weather = patch("service.fetch_weather_forecast", return_value={})
        no_weather.start()
        self.addCleanup(no_weather.stop)
        self.claude = ClaudeCoach(self.service, replace(self.settings, coach_provider="claude", anthropic_api_key="key"))

    @staticmethod
    def answer(*blocks, stop: str = "end_turn") -> MagicMock:
        resp = MagicMock(status_code=200)
        resp.json.return_value = {"content": list(blocks), "stop_reason": stop}
        return resp

    def test_conversation_with_a_tool(self) -> None:
        day = TODAY + timedelta(days=3)
        for role, text in (("coach", "Hoi"), ("user", "Vraag"), ("coach", "Antwoord"), ("coach", "Meer"), ("user", "Blokkeer die dag")):
            self.db.add_coach_message("runner_a", role, text)
        tools = [{"type": "tool_use", "id": "1", "name": "block_day", "input": {"date": str(day)}},
                 {"type": "tool_use", "id": "2", "name": "block_day", "input": {"date": "x"}}]
        with patch("coach.claude.requests.post") as post:
            post.side_effect = [self.answer(*tools, stop="tool_use"), self.answer({"type": "text", "text": "Gedaan"})]
            self.assertEqual(self.claude.ask(self.db.get_athlete("runner_a"), "Blokkeer die dag"), "Gedaan")
            sent = json.loads(post.call_args[1]["data"])
        self.assertTrue(self.db.list_day_overrides("runner_a", day, day)[day].blocked)
        self.assertEqual([m["role"] for m in sent["messages"]], ["user", "assistant", "user", "assistant", "user"])
        self.assertEqual(sent["messages"][1]["content"], "Antwoord\n\nMeer")
        self.assertEqual([bool(r.get("is_error")) for r in sent["messages"][-1]["content"]], [False, True])
        self.assertEqual(post.call_args[1]["headers"]["x-api-key"], "key")
        self.assertNotIn("key", sent)
