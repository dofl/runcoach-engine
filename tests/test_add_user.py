"""The admin adds a user: a name and a one-time password."""

from __future__ import annotations

import re
from datetime import date, timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from db.auth import name_key
from tests.base import RunCoachTestCase
from web.app import create_app

OWN = "eigen-woord-123"


class AddUserTests(RunCoachTestCase):
    def setUp(self) -> None:
        super().setUp()
        no_weather = patch("service.fetch_weather_forecast", return_value={})
        no_weather.start()
        self.addCleanup(no_weather.stop)
        self.app = create_app(service=self.service)
        self.admin = self.login("runner_a", "runner-a-secret-123")

    def login(self, who: str, password: str):
        c = self.app.test_client()
        c.post("/login", data={"username": who, "password": password})
        return c

    def message(self, resp) -> str:
        self.assertEqual(resp.status_code, 303, resp.data)
        return parse_qs(urlparse(resp.headers["Location"]).query)["msg"][0]

    def add(self, name: str) -> tuple[str, str]:
        resp = self.admin.post("/actions/user_add", data={"name": name})
        self.assertEqual(resp.status_code, 200, resp.headers)
        password = re.search(r'id="new-password"[^>]*>([^<]+)<', resp.get_data(as_text=True)).group(1)
        return next(a.athlete_id for a in self.db.list_athletes() if name_key(a.name) == name_key(name)), password

    def test_a_new_user_chooses_a_password_and_gets_a_plan_page(self) -> None:
        aid, password = self.add("  Kim  de Test ")
        athlete = self.db.get_athlete(aid)
        self.assertEqual((athlete.name, athlete.sex, athlete.active), ("Kim de Test", "unknown", True))
        self.assertRegex(aid, r"^u[0-9a-f]{10}$")
        c = self.login("kim de test", password)
        self.assertEqual(c.get("/").headers["Location"], "/new-password")
        c.post("/new-password", data={"new_password": OWN, "repeat_password": OWN})
        self.assertEqual(c.get(f"/?athlete={aid}").status_code, 200)
        self.assertFalse(self.db.get_user(aid)["is_admin"])
        self.assertEqual(c.get("/?athlete=runner_b&tab=settings").get_data(as_text=True).count("Ingelogd als <strong>Kim de Test</strong>"), 1)

    def test_names_are_unique_and_usable(self) -> None:
        self.add("Zoë")
        for taken in ("ZOË", "runner a", "RUNNER_B"):
            msg = self.message(self.admin.post("/actions/user_add", data={"name": taken}))
            self.assertEqual(msg, "Deze naam is al in gebruik. Kies een andere.", taken)
        for bad in ("", "  ", "x" * 41, "a:b", "a(b)"):
            self.message(self.admin.post("/actions/user_add", data={"name": bad}))
        self.assertEqual(len(self.db.list_athletes()), 3)

    def test_an_internal_id_is_not_a_free_name(self) -> None:
        with self.db.connect() as conn:  # the id is no username any more
            conn.execute("DELETE FROM users WHERE username = 'runner_b'")
        with self.assertRaisesRegex(ValueError, "al in gebruik"):
            self.service.add_runner("RUNNER_B")

    def test_only_the_admin(self) -> None:
        other = self.login("runner_b", "runner-b-secret-123")
        self.assertEqual(other.post("/actions/user_add", data={"name": "X"}).status_code, 403)
        self.assertEqual(self.app.test_client().post("/actions/user_add", data={"name": "X"}).headers["Location"], "/login")
        evil = self.admin.post("/actions/user_add", data={"name": "X"}, headers={"Origin": "https://evil.example"})
        self.assertEqual(evil.status_code, 403)
        self.assertEqual(len(self.db.list_athletes()), 2)

    def test_the_new_user_is_not_shown_an_internal_username(self) -> None:
        aid, _ = self.add("Kim")
        page = self.admin.get("/?tab=settings&section=admin").get_data(as_text=True)
        self.assertNotIn(f"<strong>{aid}</strong>", page)
        self.assertIn("Gebruiker toevoegen", page)

    def test_joint_run_texts_do_not_guess_his_or_her(self) -> None:
        aid, _ = self.add("Kim")
        kim, a = self.db.get_athlete(aid), self.db.get_athlete("runner_a")
        kim.vdot, a.vdot = 30.0, 50.0
        self.db.upsert_athlete(kim)
        self.db.upsert_athlete(a)
        day = date.today() + timedelta(days=2)
        mine, _theirs = self.service.set_joint_run_day("runner_a", aid, day, enabled=True, push_to_watch=False)
        text = f"{mine.reasoning} {mine.physiological_purpose}"
        self.assertRegex(text, r"(op de tempo's|aan de cooling-down|zelf nog door)")  # the last: her own run is the shorter one
        self.assertNotRegex(text, r"\b(zijn|haar) (tempo|cooling)")

    def test_a_new_user_can_be_deleted_and_the_name_used_again(self) -> None:
        aid, _ = self.add("Kim")
        self.assertIn("is verwijderd", self.message(self.admin.post("/actions/user_delete", data={"runner_id": aid})))
        self.assertIsNone(self.db.get_athlete(aid))
        self.assertNotEqual(self.add("Kim")[0], aid)
