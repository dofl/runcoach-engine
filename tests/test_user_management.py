"""User management by the admin: a one-time password that must be replaced and expires, sessions, and the migration."""

from __future__ import annotations

import io
import logging
import re
import sqlite3
import time
from contextlib import redirect_stdout
from html import unescape
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import cli
from db import Database
from db.schema import SCHEMA_VERSION
from tests.base import RunCoachTestCase
from web.app import create_app

OWN = "mijn-eigen-woord-1"
ADMIN_PAGE = "/?tab=settings&section=admin"


class UserManagementTests(RunCoachTestCase):
    def setUp(self) -> None:
        super().setUp()
        no_weather = patch("service.fetch_weather_forecast", return_value={})
        no_weather.start()
        self.addCleanup(no_weather.stop)
        self.app = create_app(service=self.service)
        self.admin, self.other = self.login("runner_a"), self.login("runner_b")

    def login(self, username: str, password: str = ""):
        c = self.app.test_client()
        c.post("/login", data={"username": username, "password": password or f"{username.replace('_', '-')}-secret-123"})
        return c

    def logged_in(self, client) -> bool:
        return client.get("/api/push/vapid-key").status_code == 200

    def message(self, resp) -> str:
        self.assertEqual(resp.status_code, 303, resp.data)
        return parse_qs(urlparse(resp.headers["Location"]).query)["msg"][0]

    def give(self, runner: str = "runner_b"):
        resp = self.admin.post("/actions/user_password", data={"runner_id": runner, "section": "admin"})
        self.assertEqual(resp.status_code, 200, resp.headers)
        return re.search(r'id="new-password"[^>]*>([^<]+)<', resp.get_data(as_text=True)).group(1), resp

    def switch(self, active: str) -> str:
        return self.message(self.admin.post("/actions/runner_active", data={"athlete_id": "runner_a", "runner_id": "runner_b", "active": active}))

    def users_card(self) -> str:
        page = unescape(self.admin.get(ADMIN_PAGE).get_data(as_text=True))
        return page.split(">Gebruikers</h2>")[1].split("Controle van het algoritme")[0]

    # --- the card ---

    def test_card_shows_every_user_and_every_username(self) -> None:
        self.db.upsert_user("tweede", "runner_b", "tweede-geheim-1")
        self.switch("0")
        a, b = self.users_card().split("<strong style=")[1:]
        for text in ("Runner A", "Staat aan", "Beheerder", "Jij", "Inloggen met <strong>runner_a</strong>"):
            self.assertIn(text, a)
        self.assertNotIn("Nieuw wachtwoord", a)
        for text in ("Runner B", "Staat uit", "<strong>runner_b</strong> of <strong>tweede</strong>"):
            self.assertIn(text, b)
        self.assertNotIn("Beheerder<", b)
        self.assertEqual(b.count("/actions/user_password"), 1)  # one password for the person
        self.assertNotIn(">Gebruikers</h2>", self.other.get(ADMIN_PAGE).get_data(as_text=True))

    # --- password from the admin ---

    def test_head_does_not_save_a_password(self) -> None:
        password, _ = self.give()
        c = self.login("runner_b", password)
        with patch.object(self.db, "change_password") as change:
            resp = c.head("/new-password", data={"new_password": "lang-genoeg-1", "repeat_password": "lang-genoeg-1"})
        change.assert_not_called()
        self.assertEqual(resp.status_code, 200)

    def test_password_is_shown_once_and_leaks_nowhere(self) -> None:
        records: list[str] = []
        handler = logging.Handler(logging.DEBUG)
        handler.emit = lambda record: records.append(record.getMessage())
        root = logging.getLogger()
        old_level = root.level
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)
        self.addCleanup(root.setLevel, old_level)
        self.addCleanup(root.removeHandler, handler)

        password, resp = self.give()
        self.assertRegex(password, r"^[bcdfghjkmnpqrstvwxyz]{5}(-[bcdfghjkmnpqrstvwxyz]{5}){2}$")
        self.assertNotEqual(password, self.give()[0])
        password, resp = self.give()
        self.assertEqual(resp.headers["Cache-Control"], "no-store")
        self.assertEqual(resp.get_data(as_text=True).count(password), 1)
        self.assertNotIn(password, resp.request.url + str(resp.headers))
        self.assertNotIn(password, "\n".join(records))
        self.assertNotIn(password, self.admin.get(ADMIN_PAGE).get_data(as_text=True))
        for file in self.db_path.parent.iterdir():  # database, WAL file and everything next to it
            self.assertNotIn(password.encode(), file.read_bytes(), file.name)
        self.assertEqual(self.admin.get("/actions/user_password").status_code, 405)

    def test_user_must_choose_an_own_password_first(self) -> None:
        self.db.upsert_user("tweede", "runner_b", "tweede-geheim-1")
        second = self.login("tweede", "tweede-geheim-1")
        password, _ = self.give()
        for client in (self.other, second):  # all sessions of this person ended
            self.assertFalse(self.logged_in(client))
        self.assertTrue(self.logged_in(self.admin))
        self.assertFalse(self.logged_in(self.login("runner_b")))
        self.assertFalse(self.logged_in(self.login("tweede", "tweede-geheim-1")))  # their other username too

        c, elsewhere = self.login("runner_b", password), self.login("runner_b", password)
        for url in ("/", ADMIN_PAGE, "/auth/strava/runner_b", "/tiles/1/1/1.png", "/onbekend"):
            self.assertEqual(c.get(url).headers.get("Location"), "/new-password", url)
        with patch.object(self.service, "recalculate_plan") as recalc:
            for rule in self.app.url_map.iter_rules():  # every action and API route, also future ones
                if rule.rule.startswith(("/actions/", "/api/")):
                    url = re.sub(r"<[^>]*>", "runner_b", rule.rule)
                    resp = c.open(url, method="POST" if "POST" in rule.methods else "GET")
                    if url.startswith("/api/"):
                        self.assertEqual((resp.status_code, resp.json), (403, {"error": "password_change_required"}), url)
                    else:
                        self.assertEqual(resp.headers.get("Location"), "/new-password", url)
        recalc.assert_not_called()

        page = c.get("/new-password")
        self.assertEqual((page.status_code, page.headers["Cache-Control"]), (200, "no-store"))
        for new, repeat, error in (("kort", "kort", "minimaal 8"), (OWN, "anders-dan-dit", "niet gelijk"), (password, password, "dat je kreeg")):
            resp = c.post("/new-password", data={"new_password": new, "repeat_password": repeat})
            self.assertIn(error, resp.get_data(as_text=True))
            self.assertNotIn(new, resp.get_data(as_text=True))
        self.assertFalse(self.logged_in(c))
        resp = c.post("/new-password", data={"new_password": OWN, "repeat_password": OWN})
        self.assertEqual(self.message(resp), "Je eigen wachtwoord is opgeslagen.")
        self.assertNotIn(OWN, str(resp.headers))
        self.assertTrue(self.logged_in(c))
        self.assertEqual(elsewhere.get("/").headers["Location"], "/login")
        self.assertFalse(self.logged_in(self.login("runner_b", password)))
        self.assertTrue(self.logged_in(self.login("runner_b", OWN)))

    def test_logout_and_another_login_work_before_choosing_a_password(self) -> None:
        c = self.login("runner_b", self.give()[0])
        c.post("/login", data={"username": "runner_a", "password": "runner-a-secret-123"})
        self.assertTrue(self.logged_in(c))
        c = self.login("runner_b", self.give()[0])
        self.assertEqual(c.post("/logout").headers["Location"], "/login")
        self.assertEqual(c.get("/login").status_code, 200)

    def test_new_password_page_does_not_skip_the_current_password(self) -> None:
        self.assertEqual(self.app.test_client().post("/new-password", data={"new_password": OWN, "repeat_password": OWN}).headers["Location"], "/login")
        self.assertEqual(self.other.post("/new-password", data={"new_password": OWN, "repeat_password": OWN}).headers["Location"], "/")
        self.assertIsNone(self.db.authenticate_user("runner_b", OWN))

    def test_own_password_form_still_works(self) -> None:
        elsewhere = self.login("runner_b")
        form = {"athlete_id": "runner_b", "current_password": "fout", "new_password": OWN}
        self.assertIn("klopt niet", self.message(self.other.post("/actions/change_password", data=form)))
        form["current_password"] = "runner-b-secret-123"
        self.assertIn("succesvol", self.message(self.other.post("/actions/change_password", data=form)))
        self.assertTrue(self.logged_in(self.other))
        self.assertFalse(self.logged_in(elsewhere))
        self.assertTrue(self.db.authenticate_user("runner_b", OWN))

    def test_switching_on_points_to_the_password_button(self) -> None:
        with self.db.connect() as conn:  # as seeded: a random password nobody was given
            conn.execute("UPDATE users SET password_state = '' WHERE username = 'runner_b'")
        self.assertEqual(self.switch("0"), "Runner B staat uit.")
        self.assertIn("Klik bij deze gebruiker op Nieuw wachtwoord", self.switch("1"))
        self.assertIn("Nog geen wachtwoord gegeven.", self.users_card())
        self.switch("0")
        password, resp = self.give()
        self.assertIn("staat nog uit", resp.get_data(as_text=True))
        self.assertIn("staat+uit", self.app.test_client().post("/login", data={"username": "runner_b", "password": password}).headers["Location"])
        self.assertEqual(self.switch("1"), "Runner B staat aan.")
        self.assertIn("nog een eigen wachtwoord kiezen", self.users_card())
        self.assertEqual(self.login("runner_b", password).get("/new-password").status_code, 200)

    # --- who may do this ---

    def test_only_the_admin(self) -> None:
        before = self.db.get_user("runner_a"), self.db.get_user("runner_b")
        for url in ("/actions/user_password",):
            for target in ("runner_a", "runner_b"):
                form = {"runner_id": target, "athlete_id": "runner_b"}
                self.assertEqual(self.other.post(url, data=form).status_code, 403)
                self.assertEqual(self.app.test_client().post(url, data=form).headers["Location"], "/login")
                evil = self.admin.post(url, data=form, headers={"Origin": "https://evil.example"})
                self.assertEqual((evil.status_code, evil.data), (403, b"CSRF origin mismatch"))
        evil = self.other.post("/new-password", headers={"Origin": "https://evil.example"})
        self.assertEqual(evil.status_code, 403)
        self.assertEqual((self.db.get_user("runner_a"), self.db.get_user("runner_b")), before)

    def test_admin_cannot_lock_himself_out(self) -> None:
        before = self.db.get_user("runner_a")
        self.assertIn("bij Account", self.message(self.admin.post("/actions/user_password", data={"runner_id": "runner_a"})))
        self.assertIn("bestaat niet meer", self.message(self.admin.post("/actions/user_password", data={"runner_id": "nobody"})))
        self.admin.post("/actions/runner_active", data={"athlete_id": "runner_a", "runner_id": "runner_a", "active": "0"})
        self.assertEqual(self.db.get_user("runner_a"), before)
        self.assertTrue(self.db.get_athlete("runner_a").active)

    def test_password_change_with_an_old_page_changes_nothing(self) -> None:
        stale = self.db.authenticate_user("runner_b", "runner-b-secret-123")
        self.give()
        self.assertFalse(self.db.change_password(stale, OWN, keep_session=""))
        self.assertEqual(self.db.create_session("runner_b", password_hash=stale["password_hash"]), "")

    def test_nothing_changed_is_reported(self) -> None:
        self.assertEqual(self.db.give_temporary_password("weg"), "")
        with patch.object(self.db, "give_temporary_password", return_value=""):  # gone just after the page read it
            resp = self.admin.post("/actions/user_password", data={"runner_id": "runner_b"})
        self.assertIn("bestaat niet meer", self.message(resp))

    def test_runner_without_an_account_gets_a_new_one(self) -> None:
        with self.db.connect() as conn:
            conn.execute("DELETE FROM users WHERE username = 'runner_b'")
        password, resp = self.give()
        name = next(u["username"] for u in self.db.list_users() if u["athlete_id"] == "runner_b")
        self.assertIn(name, resp.get_data(as_text=True))
        self.assertEqual(self.login(name, password).get("/new-password").status_code, 200)

    def test_new_password_goes_for_every_username_of_the_person(self) -> None:
        self.db.upsert_user("tweede", "runner_b", "tweede-geheim-1")
        password, resp = self.give()
        for text in ("<code style=\"font-size:16px;overflow-wrap:anywhere\">runner_b</code>", ">tweede</code>", "werkt 7 dagen"):
            self.assertIn(text, resp.get_data(as_text=True))
        for name in ("runner_b", "tweede"):
            self.assertEqual(self.login(name, password).get("/new-password").status_code, 200)
        c = self.login("tweede", password)
        c.post("/new-password", data={"new_password": OWN, "repeat_password": OWN})
        self.assertTrue(self.db.authenticate_user("runner_b", OWN))

    def test_a_plain_account_never_changes_an_admin_password(self) -> None:
        self.db.upsert_user("kijker", "runner_a", "kijker-geheim-1")
        c = self.login("kijker", "kijker-geheim-1")
        c.post("/actions/change_password", data={"current_password": "kijker-geheim-1", "new_password": OWN})
        self.assertIsNone(self.db.authenticate_user("runner_a", OWN))
        self.assertTrue(self.db.authenticate_user("kijker", OWN))

    # --- expiry ---

    def age(self, days: int, username: str = "runner_b") -> None:
        with self.db.connect() as conn:
            conn.execute("UPDATE users SET updated_at = datetime('now', ?) WHERE username = ?", (f"-{days} days", username))

    def test_a_given_password_expires_after_a_week(self) -> None:
        password, _ = self.give()
        self.age(6)
        c = self.login("runner_b", password)
        self.assertEqual(c.get("/new-password").status_code, 200)
        self.age(8)
        self.assertEqual(c.get("/new-password").headers["Location"], "/login")  # also the running session
        fresh = self.app.test_client().post("/login", data={"username": "runner_b", "password": password})
        self.assertIn("verlopen", fresh.headers["Location"])
        wrong = self.app.test_client().post("/login", data={"username": "runner_b", "password": "fout"})
        self.assertIn("Ongeldige", wrong.headers["Location"])

    def test_own_and_random_first_passwords_do_not_expire(self) -> None:
        for state in ("own", ""):
            with self.db.connect() as conn:
                conn.execute("UPDATE users SET password_state = ? WHERE username = 'runner_b'", (state,))
            self.age(400)
            self.assertTrue(self.logged_in(self.login("runner_b")), state)

    def test_login_does_not_tell_which_usernames_exist(self) -> None:
        password, _ = self.give()
        answers = {}
        for name in ("runner_b", "nobody"):
            c = self.app.test_client()
            headers = {"X-Forwarded-For": f"192.0.2.{len(answers) + 1}"}
            with patch("db.auth.hash_password", side_effect=AssertionError) if name == "runner_b" else patch("db.auth.hash_password") as slow:
                answers[name] = [c.post("/login", data={"username": name, "password": "fout"}, headers=headers).headers["Location"] for _ in range(11)]
            if name == "nobody":
                self.assertEqual(slow.call_count, 10)  # the same work as checking a real password
        self.assertEqual(answers["runner_b"], answers["nobody"])
        self.assertIn("Te+veel", answers["nobody"][-1])
        c = self.app.test_client()  # the temporary password is limited just the same
        resp = c.post("/login", data={"username": "runner_b", "password": password}, headers={"X-Forwarded-For": "192.0.2.1"})
        self.assertIn("Te+veel", resp.headers["Location"])

    # --- server command and migration ---

    def test_set_password_on_the_server(self) -> None:
        self.give()
        with patch("cli.RunCoachService", return_value=self.service), patch("sys.argv", ["cli.py", "set-password", "runner_b", OWN]), redirect_stdout(io.StringIO()):
            cli.main()
        self.assertTrue(self.logged_in(self.login("runner_b", OWN)))  # chosen on the server: no forced change

    def old_database(self, version: int):
        """Users and sessions as before this change, stamped with `version`."""
        path = self.db_path.parent / f"old-{version}.db"
        old = sqlite3.connect(path)
        old.executescript(f"""
            CREATE TABLE users (
                username TEXT PRIMARY KEY, athlete_id TEXT NOT NULL, password_hash TEXT NOT NULL,
                is_admin INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (athlete_id) REFERENCES athletes(athlete_id) ON DELETE CASCADE);
            CREATE TABLE sessions (
                session_token TEXT PRIMARY KEY, username TEXT NOT NULL, expires_at INTEGER NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (username) REFERENCES users(username) ON DELETE CASCADE);
            PRAGMA user_version = {version};
        """)
        hashes = {u: self.db.get_user(u)["password_hash"] for u in ("runner_a", "runner_b")}
        old.execute("INSERT INTO users VALUES ('runner_a','runner_a',?,1,'2026-01-01 10:00:00','2026-02-01 10:00:00')", (hashes["runner_a"],))
        old.execute("INSERT INTO users VALUES ('runner_b','runner_b',?,0,'2026-01-01 10:00:00','2026-01-01 10:00:00')", (hashes["runner_b"],))
        old.execute("INSERT INTO sessions (session_token, username, expires_at) VALUES ('tok','runner_a',?)", (int(time.time()) + 999,))
        old.commit()
        old.close()
        return path, hashes

    def test_migration_whatever_the_version_says(self) -> None:
        for version in (4, 5, 8):  # 5: the current release; higher: a database that ran another branch
            path, hashes = self.old_database(version)
            for _ in range(2):  # opening it again changes nothing
                db = Database(path)
                self.assertEqual({u["username"]: u["password_state"] for u in db.list_users()}, {"runner_a": "own", "runner_b": ""})
                self.assertEqual({u: db.get_user(u)["password_hash"] for u in hashes}, hashes)
                self.assertEqual(db.get_session_user("tok"), {
                    "username": "runner_a", "athlete_id": "runner_a", "is_admin": True, "must_change_password": False})
                with db.connect() as conn:
                    self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], max(version, SCHEMA_VERSION))

    def test_a_database_that_has_the_column_keeps_its_states(self) -> None:
        password, _ = self.give()
        with self.db.connect() as conn:  # a changed row that is deliberately not 'own'
            conn.execute("UPDATE users SET password_state = '', updated_at = datetime('now', '+1 day') WHERE username = 'runner_a'")
            conn.execute("PRAGMA user_version = 8")
        db = Database(self.db_path)
        self.assertEqual({u["username"]: u["password_state"] for u in db.list_users()}, {"runner_a": "", "runner_b": "temporary"})
        self.assertTrue(db.authenticate_user("runner_b", password))
        with db.connect() as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
