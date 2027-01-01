"""Logging in with your name: one name per user, older usernames keep working."""

from __future__ import annotations

import io
from contextlib import redirect_stdout
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import cli
from bot.telegram_coach import TelegramCoachBot
from tests.base import RunCoachTestCase
from web.app import create_app

NAME = "Zoë de Test"
OWN = "eigen-woord-123"


class NameLoginTests(RunCoachTestCase):
    def setUp(self) -> None:
        super().setUp()
        no_weather = patch("service.fetch_weather_forecast", return_value={})
        no_weather.start()
        self.addCleanup(no_weather.stop)
        self.app = create_app(service=self.service)
        self.admin = self.login("runner_a", "runner-a-secret-123")

    def login(self, who: str, password: str = "runner-b-secret-123"):
        c = self.app.test_client()
        c.post("/login", data={"username": who, "password": password})
        return c

    def logged_in(self, client) -> bool:
        return client.get("/api/push/vapid-key").status_code == 200

    def rename(self, name: str, runner: str = "runner_b") -> str:
        resp = self.admin.post("/actions/runner_name", data={"runner_id": runner, "name": name})
        return parse_qs(urlparse(resp.headers["Location"]).query)["msg"][0]

    def test_log_in_with_the_name_however_it_is_typed(self) -> None:
        self.rename(f"  {NAME}  ")
        for typed in (NAME, "zoë DE test", "  Zoë   de Test ", "Zoe\u0308 de Test", "runner_b"):
            self.assertTrue(self.logged_in(self.login(typed)), typed)
        self.assertFalse(self.logged_in(self.login("Zoe de Test")))

    def test_names_are_unique(self) -> None:
        self.db.upsert_user("oud", "runner_b", "oud-geheim-123")
        for taken in ("runner a", "RUNNER_A"):
            self.assertIn("al in gebruik", self.rename(taken), taken)
        for taken in ("Oud", "runner_b"):  # their username or id is not free for someone else
            self.assertIn("al in gebruik", self.rename(taken, runner="runner_a"), taken)
        self.assertEqual(self.db.get_athlete("runner_a").name, "Runner A")

    def test_renaming_renames_the_login_and_keeps_the_session(self) -> None:
        c = self.login("runner_b")
        self.rename("Kim")
        self.rename("Kim van Test")
        self.assertTrue(self.logged_in(c))
        self.assertTrue(self.logged_in(self.login("kim van test")))
        self.assertFalse(self.logged_in(self.login("Kim")))
        self.assertIn("Ingelogd als <strong>Kim van Test</strong>", c.get("/?tab=settings&section=account").get_data(as_text=True))

    def test_a_new_own_password_goes_for_the_name_and_old_usernames(self) -> None:
        self.db.upsert_user("oud", "runner_b", "oud-geheim-123")
        for login, password in (("Runner B", "runner-b-secret-123"), ("Runner B", "oud-geheim-123")):
            self.assertTrue(self.logged_in(self.login(login, password)), password)
        c = self.login("oud", "oud-geheim-123")
        c.post("/actions/change_password", data={"current_password": "oud-geheim-123", "new_password": OWN})
        for login in ("Runner B", "runner_b", "oud"):
            self.assertTrue(self.logged_in(self.login(login, OWN)), login)
        self.assertFalse(self.logged_in(self.login("Runner B")))

    def test_quick_login_buttons_fill_in_the_name(self) -> None:
        object.__setattr__(self.settings, "login_quick_users", (("runner_b", "Etiket"), ("weg", "Weg")))
        self.rename("Kim")
        page = self.app.test_client().get("/login").get_data(as_text=True)
        self.assertIn('data-quick-user="Kim">Kim</button>', page)
        self.assertNotIn("Weg</button>", page)

    def test_two_users_with_the_same_name_are_pointed_out(self) -> None:
        athlete = self.db.get_athlete("runner_b")
        athlete.name = "Runner A"  # possible in databases from before this change
        self.db.upsert_athlete(athlete)
        self.assertIn("komt twee keer voor", self.admin.get("/?tab=settings&section=admin").get_data(as_text=True))
        self.assertTrue(self.logged_in(self.login("Runner A")))  # the password decides who it is
        with patch("cli.RunCoachService", return_value=self.service), patch(
            "sys.argv", ["cli.py", "set-password", "Runner A", OWN]
        ), self.assertRaisesRegex(SystemExit, "Meer gebruikers"):
            cli.main()

    def test_set_password_by_name(self) -> None:
        self.rename("Kim de Proef")
        self.db.upsert_user("oud", "runner_b", "oud-geheim-123")
        with patch("cli.RunCoachService", return_value=self.service), patch(
            "sys.argv", ["cli.py", "set-password", "kim de proef", OWN]
        ), redirect_stdout(io.StringIO()):
            cli.main()
        for login in ("Kim de Proef", "oud"):
            self.assertTrue(self.logged_in(self.login(login, OWN)), login)

    def test_telegram_links_by_name(self) -> None:
        self.rename("Kim de Proef")
        TelegramCoachBot(self.service).handle_text_message("4242", "/koppel kim de proef")
        self.assertEqual(self.db.get_athlete("runner_b").telegram_chat_id, "4242")

    def test_one_login_count_for_name_and_old_username(self) -> None:
        state = self.app.extensions["runcoach_state"]
        for login in ("Runner B", "runner_b", "  RUNNER   b "):
            self.app.test_client().post("/login", data={"username": login, "password": "fout"})
        self.assertEqual({k: len(v) for k, v in state.failed_usernames.items()}, {"id:runner_b": 3})
