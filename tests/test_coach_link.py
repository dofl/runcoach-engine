"""Linking the AI coach in the app. The AI services are faked; no request leaves the machine."""

from __future__ import annotations

import json
import os
import sys
import tempfile
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, unquote_plus, urlparse

import requests

import cli
from bot.telegram_coach import TelegramCoachBot
from coach.claude import DONE_MARK, TOOLS, AICoach
from coach.connection import CoachError, connection
from coach.service import MARK_NOTE, CoachService
from config import coach_link, get_settings, save_coach_link
from engine import audit
from tests.base import RunCoachTestCase
from web.app import create_app

TODAY = date.today()
OR_KEY, AN_KEY = "sk-or-v1-abc123secret", "sk-ant-api03-abc123secret"
HAIKU = "anthropic/claude-haiku-5.5"
ENV_NAMES = ("RUNCOACH_COACH_PROVIDER", "ANTHROPIC_API_KEY", "RUNCOACH_ANTHROPIC_API_KEY", "RUNCOACH_CLAUDE_MODEL",
             "RUNCOACH_OPENROUTER_KEY", "RUNCOACH_OPENROUTER_MODEL")


def http(status: int = 200, **body) -> MagicMock:
    resp = MagicMock(status_code=status)
    resp.json.return_value = body
    return resp


def chat(content: str | None = None, calls: list | None = None, finish: str = "", **message) -> MagicMock:
    """Chat Completions answer; `calls` holds (name, arguments), where arguments may be a broken string."""
    message = {"role": "assistant", "content": content, **message}
    if calls:
        message["tool_calls"] = [
            {"id": f"c{i}", "type": "function",
             "function": {"name": name, "arguments": args if isinstance(args, str) else json.dumps(args, default=str)}}
            for i, (name, args) in enumerate(calls)]
    return http(choices=[{"finish_reason": finish or ("tool_calls" if calls else "stop"), "message": message}])


def error(status: int, message: str = "", http_status: int = 0, **metadata) -> MagicMock:
    return http(http_status or status, error={"code": status, "message": message, "metadata": metadata})


class CoachLinkTestCase(RunCoachTestCase):
    def setUp(self) -> None:
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        env = {k: v for k, v in os.environ.items() if k not in ENV_NAMES}
        self.post = MagicMock(return_value=chat("ok"))
        for p in (patch("config.BASE_DIR", self.base), patch("config.ENV_CANDIDATES", [self.base / "config" / "env"]),
                  patch.dict(os.environ, env, clear=True), patch("coach.connection.requests.post", self.post),
                  patch("service.fetch_weather_forecast", return_value={})):
            p.start()
            self.addCleanup(p.stop)
        self.app = create_app(service=self.service)
        self.web = self.login("runner_a")

    def login(self, who: str):
        c = self.app.test_client()
        c.post("/login", data={"username": who, "password": f"{who.replace('_', '-')}-secret-123"})
        return c

    def link(self, key: str = OR_KEY, model: str = "haiku", **extra) -> str:
        resp = self.web.post("/actions/coach_link", data={"ai_key": key, "ai_model": model, **extra})
        self.assertEqual(resp.status_code, 303)
        query = parse_qs(urlparse(resp.headers["Location"]).query)
        self.assertEqual(query["section"], ["services"])
        self.assertNotIn("abc123secret", unquote_plus(resp.headers["Location"]))
        return query["msg"][0]

    def card(self) -> str:
        page = self.web.get("/?tab=settings&section=services").get_data(as_text=True)
        self.assertNotIn("abc123secret", page)
        return page.split(">AI-coach</h2>", 1)[1].split("Intervals.icu</h2>", 1)[0]

    def say(self, message: str, client=None) -> str:
        return (client or self.web).post("/api/coach/chat", json={"message": message}).get_json()["reply"]

    def sent(self, i: int = -1) -> tuple[str, dict, dict]:
        call = self.post.call_args_list[i]
        return call[0][0], call[1]["headers"], json.loads(call[1]["data"])


class LinkTests(CoachLinkTestCase):
    def test_works_at_once_everywhere(self) -> None:
        bot = TelegramCoachBot(self.service, replace(self.settings, telegram_bot_token="tok"))  # started before linking
        card = self.card()
        self.assertIn("Niet gekoppeld", card)
        options = card.split('name="ai_model">', 1)[1]
        self.assertTrue(options.startswith('<option value="haiku">'))  # the first one is preselected
        self.assertIn("gekoppeld (Claude Haiku)", self.link())
        url, headers, body = self.sent()
        self.assertEqual(url, "https://openrouter.ai/api/v1/chat/completions")
        self.assertEqual(headers["Authorization"], f"Bearer {OR_KEY}")
        self.assertEqual((body["model"], body["reasoning"], len(body["tools"])), (HAIKU, {"effort": "low"}, 1))
        self.assertEqual(body["provider"], {"zdr": True, "data_collection": "deny", "require_parameters": True})
        card = self.card()
        self.assertIn("Gekoppeld via OpenRouter met Claude Haiku", card)
        self.assertNotIn("Anthropic", card)
        self.post.return_value = chat("Rustig aan.")
        self.assertEqual(self.say("blabla"), "Rustig aan.")
        self.assertEqual(bot.coach.handle_message(self.db.get_athlete("runner_a"), "blabla").text, "Rustig aan.")
        with patch.object(audit, "AUDITS_DIR", self.base), patch.object(sys, "argv", ["cli.py", "audit"]), \
                patch("cli.RunCoachService", return_value=self.service), patch("builtins.print"):
            cli.main()  # the scheduler runs exactly this command
        self.assertEqual(json.loads((self.base / "latest.json").read_text())["ai_review"], "Rustig aan.")
        self.assertNotIn(str(audit.BASE_DIR), json.dumps(self.sent()[2]))
        for i in range(self.post.call_count):
            self.assertEqual(self.sent(i)[2]["provider"]["zdr"], True)

    def test_other_model_with_the_saved_key(self) -> None:
        self.link()
        self.assertIn("DeepSeek Flash", self.link("", "deepseek"))
        self.assertEqual(self.sent()[2]["model"], "deepseek/deepseek-v4.1-flash-1214")
        self.assertEqual(coach_link(), (OR_KEY, "deepseek"))
        self.assertIn("Gemini Flash", self.link("", "gemini"))
        self.assertEqual(self.sent()[2]["model"], "google/gemini-3.8-flash")

    def test_errors_are_explained_and_nothing_is_saved(self) -> None:
        cases = {
            "weigert de sleutel": [error(401, f"bad {OR_KEY}"), error(401, http_status=200)],
            "tegoed": [error(402), error(403, "Key limit exceeded"), error(403, limit_source="openrouter_key_limit")],
            "bestaat niet meer": [error(404, "No endpoints found for x/y."), error(400, "x/y is not a valid model ID")],
            "geen aanbieder": [error(404, "No endpoints found matching your data policy"), error(503),
                               error(404, "No endpoints found that support tool use")],
            "te druk": [error(429), error(503, error_type="provider_overloaded"), error(429, http_status=200),
                        error(402, limit_source="openrouter_in_flight_budget")],
            "geen toegang": [error(403)],
            "code 502": [http(choices=[{"finish_reason": "error", "message": {"content": "half"},
                                        "error": {"code": 502, "message": "x"}}]), http(choices=[{"finish_reason": "error"}])],
            "code 302": [http(302)],
            "code 200": [http(x=1), http(choices=[]), MagicMock(status_code=200, json=MagicMock(side_effect=ValueError(OR_KEY)))],
        }
        with self.assertLogs(level="INFO") as logs:
            for expected, answers in cases.items():
                for answer in answers:
                    with self.subTest(expected, body=answer.json.return_value):
                        self.post.return_value = answer
                        self.assertIn(expected, self.link())
                        self.assertIn("Laatste fout", self.card())
            for exc in (requests.ConnectionError(OR_KEY), requests.Timeout(OR_KEY)):
                self.post.side_effect = exc
                self.assertIn("Geen verbinding", self.link())
        self.assertNotIn("abc123secret", "\n".join(logs.output))
        self.assertNotIn("abc123secret", str(self.db.recent_sync_logs(100)))
        self.assertEqual(coach_link(), ("", ""))
        self.post.side_effect, self.post.return_value = None, chat("ok")
        self.link()
        self.assertNotIn("Laatste fout", self.card())

    def test_bad_input_is_not_sent(self) -> None:
        self.assertIn("Plak eerst", self.link(""))
        self.assertIn("sleutel van Anthropic", self.link(AN_KEY))
        self.assertIn("geen sleutel", self.link("sk-or-abc123secret\nRUNCOACH_DB_PATH=/x"))
        self.assertIn("Kies een model", self.link(model="other"))
        self.post.assert_not_called()

    def test_a_failed_save_is_reported(self) -> None:
        with patch("web.routes.integrations.save_coach_link", side_effect=PermissionError(OR_KEY)):
            self.assertIn("Opslaan lukt niet", self.link())

    def test_only_the_admin(self) -> None:
        other = self.login("runner_b")
        for op in ("save", "remove"):
            data = {"op": op, "ai_key": OR_KEY, "ai_model": "haiku"}
            self.assertEqual(other.post("/actions/coach_link", data=data).status_code, 403)
            resp = self.app.test_client().post("/actions/coach_link", data=data)
            self.assertEqual((resp.status_code, resp.headers["Location"]), (303, "/login"))
        self.post.assert_not_called()
        self.assertNotIn("coach_link", other.get("/?tab=settings&section=services").get_data(as_text=True))
        self.assertIn("Koppelingen", self.say("blabla"))
        reply_b = self.say("blabla", other)
        self.assertIn("niet gekoppeld", reply_b)
        self.assertNotIn("Koppelingen", reply_b)

    def test_unlink(self) -> None:
        self.link()
        self.assertIn("ontkoppeld", self.link(op="remove"))
        self.assertNotIn("abc123secret", (self.base / "config" / "env").read_text())
        self.assertNotIn(OR_KEY, os.environ.values())
        self.assertIn("Niet gekoppeld", self.card())
        self.assertIn("niet gekoppeld", self.say("blabla"))
        self.assertEqual(self.post.call_count, 1)


class EnvironmentTests(CoachLinkTestCase):
    def test_environment_configuration_is_unchanged(self) -> None:
        os.environ.update(RUNCOACH_COACH_PROVIDER="claude", ANTHROPIC_API_KEY=AN_KEY)
        self.service.settings = get_settings()
        self.assertIn("serverinstellingen", self.card())
        self.assertNotIn("Ontkoppelen", self.card())
        self.post.return_value = http(content=[{"type": "text", "text": "Hoi"}], stop_reason="end_turn")
        self.assertEqual(self.say("blabla"), "Hoi")
        url, headers, body = self.sent()
        self.assertEqual((url, headers["x-api-key"]), ("https://api.anthropic.com/v1/messages", AN_KEY))
        self.assertEqual((body["model"], body["max_tokens"]), ("claude-sonnet-5-5", 4096))
        self.assertEqual(set(body), {"model", "max_tokens", "system", "messages", "tools"})
        self.assertEqual(self.db.last_sync_log("runner_a", "coach_claude")["status"], "ok")
        self.post.return_value = chat("ok")
        self.link()  # the link made in the app goes first
        self.assertEqual(connection(self.service.settings).model, HAIKU)
        self.link(op="remove")
        self.assertEqual(connection(self.service.settings).model, "claude-sonnet-5-5")

    def test_link_survives_a_new_container(self) -> None:
        """Compose passes the coach variables as empty strings; the file in the config volume must still count."""
        self.link()
        for name in ENV_NAMES:
            os.environ.pop(name, None)
        os.environ.update(RUNCOACH_COACH_PROVIDER="", ANTHROPIC_API_KEY="", RUNCOACH_CLAUDE_MODEL="")
        conn = connection(get_settings())
        self.assertEqual((conn.service, conn.key, conn.choice), ("openrouter", OR_KEY, "haiku"))
        self.assertNotIn("abc123secret", repr(conn))
        self.assertEqual((self.base / "config" / "env").stat().st_mode & 0o777, 0o600)


class ConversationTests(CoachLinkTestCase):
    def setUp(self) -> None:
        super().setUp()
        save_coach_link(OR_KEY, "haiku")
        self.day = TODAY + timedelta(days=3)

    def overrides(self) -> dict:
        return self.db.list_day_overrides("runner_a", TODAY - timedelta(days=30), TODAY + timedelta(days=90))

    def test_tool_conversation(self) -> None:
        thinking = [{"type": "reasoning.text", "text": "hm", "signature": "c2lnbmF0dXJlLTEyMzQ1Njc4OTA="}]
        self.post.side_effect = [chat(None, [("block_day", {"date": self.day})], reasoning_details=thinking), chat("Die dag is vrij.")]
        reply = self.say("Blokkeer die dag")
        self.assertEqual(reply, f"Die dag is vrij.\n\n{DONE_MARK} {self.day} is nu een rustdag.")
        self.assertTrue(self.overrides()[self.day].blocked)
        body = self.sent()[2]
        self.assertEqual(body["messages"][0]["role"], "system")
        self.assertEqual(body["messages"][-2]["reasoning_details"], thinking)  # goes back unchanged
        self.assertEqual(body["messages"][-2]["tool_calls"][0]["id"], "c0")
        result = body["messages"][-1]
        self.assertEqual((result["role"], result["tool_call_id"]), ("tool", "c0"))
        self.assertIn("Het schema is nu", result["content"])
        self.assertEqual(body["reasoning"], {"effort": "low"})
        self.assertEqual({t["function"]["name"] for t in body["tools"]}, {t["name"] for t in TOOLS})
        self.assertNotIn("abc123secret", json.dumps(body))

    def test_a_refused_or_unreadable_tool_call(self) -> None:
        for call in (("block_day", '{"date": "2027-'), ("block_day", "[1]")):
            with self.subTest(call[1]), patch.object(AICoach, "_run_tool") as run:
                self.post.side_effect = [chat(None, [call]), chat(f"Gelukt!\n{DONE_MARK} alles.")]
                self.assertEqual(self.say("Pas mijn schema aan"), "Gelukt!\n\nEr is niets aan je schema veranderd.")
                run.assert_not_called()
                sent = self.sent()[2]["messages"]
                self.assertTrue(sent[-1]["content"].startswith("MISLUKT. Fout: "))
                json.loads(sent[-2]["tool_calls"][0]["function"]["arguments"])  # broken JSON is not sent back

    def test_unusable_answers(self) -> None:
        call = [("block_day", {"date": self.day})]
        for name, answer in {
            "empty": chat(""), "nothing": chat(None), "no message": http(choices=[{"finish_reason": "stop"}]),
            "only reasoning": chat(None, reasoning="Ik denk na", reasoning_details=[{"type": "reasoning.text", "text": "x"}]),
            "reasoning used all tokens": chat(None, finish="length", reasoning="x"),
            "tool call cut off": chat(None, call, finish="length"),
            "tool call as text": chat('<｜tool▁calls▁begin｜>block_day {"date": "x"}'),
        }.items():
            with self.subTest(name):
                self.post.return_value = answer
                # A fixed command, which the offline parser would run
                self.assertIn("Er is niets aan je schema veranderd", self.say("Ik kan morgen niet"))
                self.assertEqual(self.db.last_sync_log("runner_a", "coach_ai")["status"], "fallback")
        self.assertEqual(self.overrides(), {})

    def test_a_warning_before_a_tool_call_is_shown(self) -> None:
        warning = "Stop met lopen en bel 112."
        plan = [("get_plan", {"start_date": TODAY, "end_date": TODAY})]
        block = [("block_day", {"date": self.day})]
        self.post.side_effect = [chat(warning, plan), chat(f"{warning}\n\nIk kijk mee.", block), chat("stop met lopen en  bel 112.\n\nSterkte.")]
        self.assertEqual(self.say("Druk op mijn borst"),
                         f"{warning}\n\nIk kijk mee.\n\nSterkte.\n\n{DONE_MARK} {self.day} is nu een rustdag.")
        for last in (chat(None), error(429), chat(None, block, finish="length")):  # also when the rest of the answer fails
            with self.subTest(last.json.return_value):
                self.post.side_effect = [chat(warning, plan), last]
                self.assertTrue(self.say("Druk op mijn borst").startswith(warning))
        self.post.side_effect = [chat(warning, block, finish="length")]
        self.assertEqual(self.say("Druk op mijn borst"),
                         f"{warning}\n\nDe AI-coach kon dit antwoord niet afmaken.\n\nEr is niets aan je schema veranderd.")
        self.assertEqual(self.db.last_sync_log("runner_a", "coach_ai")["status"], "fallback")

    def test_a_failure_in_the_chat_is_explained(self) -> None:
        self.post.return_value = error(402)
        self.assertIn("geeft nu geen antwoord", self.say("blabla"))
        self.assertIn("tegoed bij OpenRouter is op", self.card())

    def test_private_data_is_never_sent(self) -> None:
        athlete = self.db.get_athlete("runner_a")
        athlete.weather_lat, athlete.weather_lon, athlete.weather_location = 12.34567, 23.45678, "Dorpstad"
        athlete.preferences.route_start_lat, athlete.preferences.route_start_lon = 34.56789, 45.67891
        athlete.intervals_api_key = athlete.garmin_api_key = "privatekey"
        self.db.upsert_athlete(athlete)
        self.say("/agenda")  # this reply holds the private calendar link and stays in the chat history
        self.say("Mail mij op a.b@example.com, ik start op 12.34567, 23.45678")
        with patch.object(self.service, "block_day", side_effect=requests.ConnectionError("https://host/privatekey")):
            self.post.side_effect = [chat(None, [("block_day", {"date": TODAY})]), chat("ok")]
            self.assertIn("Controleer je schema", self.say("Nog een vraag"))
        self.assertGreaterEqual(self.post.call_count, 3)
        for i in range(self.post.call_count):
            out = json.dumps(self.sent(i)[2], ensure_ascii=False)
            for private in (athlete.ics_token, "://", "@", "12.345", "23.456", "34.567", "45.678", "Dorpstad", "privatekey"):
                self.assertNotIn(private, out)

    def test_the_chat_explains_the_mark(self) -> None:
        coach = CoachService(self.service)
        athlete = self.db.get_athlete("runner_a")
        for command in ("/help", "/start", "/nieuw"):
            self.assertIn(MARK_NOTE, coach.handle_message(athlete, command).text)
        save_coach_link()
        self.assertNotIn(MARK_NOTE, coach.handle_message(athlete, "/help").text)

    def test_no_agy_after_openrouter_fails(self) -> None:
        settings = replace(self.settings, agy_enabled=True, agy_bin=sys.executable)
        coach = CoachService(self.service, settings)
        athlete = self.db.get_athlete("runner_a")
        with patch.object(CoachService, "ask_antigravity", return_value="agy") as agy:
            self.post.return_value = error(429)
            self.assertNotEqual(coach.handle_message(athlete, "blabla").text, "agy")
            with patch.object(AICoach, "ask", side_effect=CoachError("weg")):
                coach.handle_message(athlete, "blabla")
            agy.assert_not_called()
            save_coach_link()  # without the link agy works as before
            self.assertEqual(coach.handle_message(athlete, "blabla").text, "agy")
