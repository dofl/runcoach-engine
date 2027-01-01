"""The admin deletes a user with all their data."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from db import Database
from db.schema import SCHEMA_VERSION
from tests.base import RunCoachTestCase
from web.app import create_app

TODAY = date.today()
DAY = TODAY + timedelta(days=2)
ADMIN_PAGE = "/?tab=settings&section=admin"


class DeleteUserTests(RunCoachTestCase):
    def setUp(self) -> None:
        super().setUp()
        for target, value in (
            ("service.fetch_weather_forecast", {"return_value": {}}),
            ("engine.audit.AUDITS_DIR", {"new": Path(self._tmp.name) / "audits"}),
            ("config.BASE_DIR", {"new": Path(self._tmp.name)}),
            ("config.ENV_CANDIDATES", {"new": [Path(self._tmp.name) / "home.env"]}),
        ):
            p = patch(target, **value)
            p.start()
            self.addCleanup(p.stop)
        self.app = create_app(service=self.service)
        self.admin = self.login("runner_a", "runner-a-secret-123")
        self.kim, self.sam = "u0123456789", "uabcdefabcd"
        for athlete_id, name in ((self.kim, "Kim Zeldzaam"), (self.sam, "Sam")):
            self.db.upsert_athlete(replace(self.db.get_athlete("runner_b"), athlete_id=athlete_id, name=name, ics_token=athlete_id))
            self.db.upsert_user(athlete_id, athlete_id, "eigen-woord-123")
        self.kim_web = self.login(self.kim, "eigen-woord-123")

    def login(self, who: str, password: str):
        c = self.app.test_client()
        c.post("/login", data={"username": who, "password": password})
        return c

    def logged_in(self, client) -> bool:
        return client.get("/api/push/vapid-key").status_code == 200

    def message(self, resp) -> str:
        self.assertEqual(resp.status_code, 303, resp.data)
        return parse_qs(urlparse(resp.headers["Location"]).query)["msg"][0]

    def partner(self, athlete_id: str, day: date = DAY) -> str | None:
        return self.db.get_joint_partner_for_date(athlete_id, day)

    def database_text(self) -> str:
        out = []
        with self.db.connect() as conn:
            for (table,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
                if table != "deleted_athletes":
                    out += [f"{table}: {tuple(r)}" for r in conn.execute(f"SELECT * FROM {table}")]
        return "\n".join(out)

    def delete(self, runner: str, client=None) -> str:
        return self.message((client or self.admin).post("/actions/user_delete", data={"runner_id": runner}))

    def fill_everything(self) -> Path:
        kim, folder = self.kim, self.db_path.parent
        with self.db.connect() as conn:
            for (table,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
                columns = conn.execute(f"PRAGMA table_info({table})").fetchall()
                if table in ("athletes", "users", "deleted_athletes") or not any(c["name"] == "athlete_id" for c in columns):
                    continue
                # One row per table, also tables added later
                values = {c["name"]: kim if c["name"] == "athlete_id" else 1 if c["type"] in ("INTEGER", "REAL")
                          else "{}" if c["name"].endswith("json") else "2026-01-01"
                          for c in columns if c["name"] == "athlete_id" or c["notnull"] or c["pk"]}
                if values.get("id") == 1:
                    del values["id"]
                conn.execute(f"INSERT OR REPLACE INTO {table} ({','.join(values)}) VALUES ({','.join('?' * len(values))})", list(values.values()))
            conn.execute("INSERT INTO sync_logs (component, status, message) VALUES ('job', 'ok', ?)", (f"[weekly-plan:{kim}]",))
        self.db.create_session(kim)
        (folder / "garmin" / kim).mkdir(parents=True)
        (folder / "garmin" / kim / "tokens.json").write_text("token")
        (folder / "initial_credentials.txt").write_text(f"runner_a: x\n{kim}: y\n")
        (folder / "audits").mkdir()
        report = {"athletes": [{"athlete_id": kim, "name": "Kim Zeldzaam"}, {"athlete_id": "runner_b"}], "ai_review": "Kim Zeldzaam"}
        (folder / "audits" / "latest.json").write_text(json.dumps(report))
        (folder / "config").mkdir()
        (folder / "config" / "env").write_text(f"RUNCOACH_TELEGRAM_BOT_TOKEN_{kim.upper()}=abc\nKEEP=1\n")
        return folder

    def test_delete_removes_everything_and_leaves_the_partner_clean(self) -> None:
        past, later = TODAY - timedelta(days=5), DAY + timedelta(days=1)
        self.service.recalculate_plan("runner_b", fetch_weather=False, sync_external_calendar=False, push_to_watch=False)
        self.service.set_joint_run_day(self.kim, "runner_b", DAY, enabled=True, push_to_watch=False)
        self.db.set_joint_run_day(past, self.kim, "runner_b")
        old = self.db.get_workout_for_date("runner_b", DAY)
        old.workout_id, old.scheduled_date, old.status = "oud", past, "completed"
        old.title = "Samenloop met Kim Zeldzaam: rustig"
        self.db.upsert_planned_workout(old)
        self.db.add_coach_message("runner_b", "coach", "Samenloop met Kim Zeldzaam ingeschakeld")
        self.db.add_notification("runner_b", title="Samen", body="Morgen samen met Kim Zeldzaam")
        for day in (DAY, later):
            self.db.set_joint_run_day(day, "runner_a", self.sam)
        folder = self.fill_everything()

        self.assertEqual(self.delete(self.kim), "Kim Zeldzaam is verwijderd, met alle gegevens.")

        text = self.database_text()
        for trace in (self.kim, "Kim Zeldzaam"):
            self.assertEqual([x[:300] for x in text.splitlines() if trace in x], [])
        for path in folder.rglob("*"):
            self.assertNotIn(self.kim, path.name)
            if path.is_file():
                data = path.read_bytes()
                if path.name != "test.db" and not path.name.startswith("test.db-"):
                    self.assertNotIn(self.kim.encode(), data, path.name)
                self.assertNotIn(b"Kim Zeldzaam", data, path.name)
        self.assertEqual((folder / "config" / "env").read_text(), "KEEP=1\n")
        self.assertFalse(self.logged_in(self.kim_web))
        self.assertIsNone(self.partner("runner_b"))
        for day in (DAY, later):
            self.assertEqual(self.partner("runner_a", day), self.sam)  # other joint runs stay
        self.assertEqual(self.db.get_workout_for_date("runner_b", past).title, "Samenloop met je loopmaatje: rustig")
        self.assertNotIn("Samenloop", getattr(self.db.get_workout_for_date("runner_b", DAY), "title", ""))  # rest day is fine
        titles = [n["title"] for n in self.db.list_notifications("runner_b")]
        self.assertTrue(titles[0].startswith("Je loopmaatje zegt samen hardlopen"), titles)

    def test_no_login_button_for_a_deleted_user(self) -> None:
        object.__setattr__(self.settings, "login_quick_users", (("runner_b", "Etiket B"),))
        self.delete("runner_b")
        self.assertNotIn("Etiket B", self.app.test_client().get("/login").get_data(as_text=True))

    def test_a_short_id_leaves_other_log_rows_alone(self) -> None:
        self.db.upsert_athlete(replace(self.db.get_athlete("runner_b"), athlete_id="an", name="An"))
        self.db.log_sync("job", "ok", "Van alles gedaan")
        self.db.log_sync("job", "ok", "an", "runner_a")
        self.db.log_sync("job", "ok", "[weekly-plan:an]")
        self.db.delete_athlete("an")
        with self.db.connect() as conn:
            left = {r[0] for r in conn.execute("SELECT message FROM sync_logs WHERE component = 'job'")}
        self.assertEqual(left, {"Van alles gedaan", "an"})

    def test_a_damaged_audit_report_does_not_block_deleting(self) -> None:
        folder = Path(self._tmp.name) / "audits"
        folder.mkdir()
        (folder / "latest.json").write_text('{"athletes": [')
        with self.assertLogs("engine.audit", "WARNING"):
            self.assertIn("is verwijderd", self.delete(self.kim))
        self.assertFalse((folder / "latest.json").exists())

    def test_only_their_own_setting_lines_are_removed(self) -> None:
        line = f"RUNCOACH_TELEGRAM_BOT_TOKEN_{self.kim.upper()}=abc\n"
        rest = "# uitleg\n\nRUNCOACH_AUDIT_AT=\nKEEP=1\n"
        paths = [Path(self._tmp.name) / "config" / "env", Path(self._tmp.name) / "home.env"]
        paths[0].parent.mkdir()
        for path in paths:
            path.write_text(rest + line)
        self.delete(self.kim)
        for path in paths:
            self.assertEqual(path.read_text(), rest, path.name)

    def test_the_id_is_gone_for_good(self) -> None:
        stale = self.db.get_athlete(self.kim)
        self.delete(self.kim)
        self.db.upsert_athlete(stale)  # a job that was still running saves late
        self.assertIsNone(self.db.get_athlete(self.kim))
        self.assertNotEqual(self.service.add_runner("Kim Zeldzaam").athlete_id, self.kim)

    def test_who_cannot_be_deleted(self) -> None:
        self.assertEqual(self.delete("runner_a"), "Jezelf kun je niet verwijderen.")
        self.assertIn("bestaat niet meer", self.delete("weg"))
        self.assertEqual(self.kim_web.post("/actions/user_delete", data={"runner_id": self.sam}).status_code, 403)
        self.assertEqual(self.app.test_client().post("/actions/user_delete", data={"runner_id": self.sam}).headers["Location"], "/login")
        evil = self.admin.post("/actions/user_delete", data={"runner_id": self.sam}, headers={"Origin": "https://evil.example"})
        self.assertEqual(evil.status_code, 403)
        with self.assertRaisesRegex(ValueError, "laatste beheerder"):
            self.service.delete_runner("runner_a")
        with self.assertRaisesRegex(ValueError, "laatste beheerder"):
            self.db.delete_athlete("runner_a")
        self.assertEqual(len(self.db.list_athletes()), 4)
        self.assertTrue(self.db.get_athlete("runner_a").active)

    def test_the_confirmation_names_the_person(self) -> None:
        page = self.admin.get(ADMIN_PAGE).get_data(as_text=True)
        self.assertIn("Kim Zeldzaam verwijderen?", page)
        self.assertIn("Dit kun je niet ongedaan maken.", page)


    def test_an_existing_database_gets_the_new_table(self) -> None:
        for version in (5, 8):  # 8: a database that ran another branch and already has a higher number
            with self.db.connect() as conn:
                conn.execute("DROP TABLE deleted_athletes")
                conn.execute(f"PRAGMA user_version = {version}")
            db = Database(self.db_path)
            self.assertEqual(db.deleted_athlete_ids(), set())
            self.assertEqual(len(db.list_athletes()), 4)
            with db.connect() as conn:
                self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], max(version, SCHEMA_VERSION))
