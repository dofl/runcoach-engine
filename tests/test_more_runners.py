"""More than two runners: choosing with whom to run, several pairs a day, and the table for that."""

from __future__ import annotations

import io
import sqlite3
from contextlib import redirect_stdout
from dataclasses import replace
from datetime import date, timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import cli
from db import Database
from db.schema import SCHEMA_VERSION
from tests.base import RunCoachTestCase
from web.app import create_app

TODAY = date.today()
DAY = TODAY + timedelta(days=2)


class MoreRunnersCase(RunCoachTestCase):
    def setUp(self) -> None:
        super().setUp()
        no_weather = patch("service.fetch_weather_forecast", return_value={})
        no_weather.start()
        self.addCleanup(no_weather.stop)
        self.app = create_app(service=self.service)
        self.kim, self.sam = "kim", "sam"
        for athlete_id in (self.kim, self.sam):
            self.db.upsert_athlete(
                replace(self.db.get_athlete("runner_b"), athlete_id=athlete_id, name=athlete_id.title(), ics_token=athlete_id)
            )
            self.db.upsert_user(athlete_id, athlete_id, "eigen-woord-123")
        self.admin = self.login("runner_a", "runner-a-secret-123")
        self.kim_web = self.login(self.kim, "eigen-woord-123")

    def login(self, who: str, password: str):
        c = self.app.test_client()
        c.post("/login", data={"username": who, "password": password})
        return c

    def joint(self, a: str, b: str, day: date = DAY, enabled: bool = True):
        return self.service.set_joint_run_day(a, b, day, enabled=enabled, push_to_watch=False)

    def partner(self, athlete_id: str, day: date = DAY) -> str | None:
        return self.db.get_joint_partner_for_date(athlete_id, day)

    def override(self, athlete_id: str, day: date = DAY):
        return self.db.list_day_overrides(athlete_id, day, day).get(day)

    def save_day(self, client, athlete: str, **form) -> str:
        resp = client.post("/actions/day_quick_edit", data={
            "athlete_id": athlete, "target_date": DAY.isoformat(), "day_op": "save_day_settings",
            "run_setting": "preferred", "has_joint_toggle": "1", **form})
        self.assertEqual(resp.status_code, 303, resp.data)
        return parse_qs(urlparse(resp.headers["Location"]).query)["msg"][0]


class MoreRunnersTests(MoreRunnersCase):
    def test_two_pairs_on_one_day(self) -> None:
        self.joint("runner_a", "runner_b")
        self.joint(self.kim, self.sam)
        self.assertEqual((self.partner("runner_b"), self.partner(self.sam)), ("runner_a", self.kim))
        self.joint(self.kim, self.sam, enabled=False)
        self.assertEqual((self.partner("runner_b"), self.partner(self.sam)), ("runner_a", None))

    def test_a_taken_partner_is_refused_and_nothing_changes(self) -> None:
        self.joint("runner_a", "runner_b")
        before = self.override(self.kim)
        msg = self.save_day(self.kim_web, self.kim, joint_run="1", joint_with="runner_b")
        self.assertIn("Runner B loopt op", msg)
        self.assertIn("al samen met iemand anders", msg)
        self.assertEqual((self.partner(self.kim), self.partner("runner_b")), (None, "runner_a"))
        self.assertEqual(self.override(self.kim), before)
        with self.assertRaises(ValueError):
            self.joint(self.kim, "runner_b")
        with self.assertRaises(ValueError):
            self.db.set_joint_run_day(DAY, self.kim, "runner_b")
        # Cancelling with somebody you don't run with leaves their run alone
        self.joint(self.kim, "runner_b", enabled=False)
        self.assertEqual(self.partner("runner_b"), "runner_a")
        self.assertEqual(self.override("runner_b").source, "joint")

    def test_the_partner_must_be_chosen_with_more_than_two(self) -> None:
        self.assertEqual(self.save_day(self.kim_web, self.kim, joint_run="1", joint_with=""), "Kies met wie je wilt samenlopen.")
        self.assertEqual(self.save_day(self.kim_web, self.kim, joint_run="1", joint_with=self.kim), "Kies met wie je wilt samenlopen.")
        self.assertIn("Samenloopdag met Sam", self.save_day(self.kim_web, self.kim, joint_run="1", joint_with=self.sam))
        self.assertEqual(self.partner(self.kim), self.sam)
        page = self.kim_web.get("/?tab=schedule").get_data(as_text=True)
        self.assertIn("Met wie", page)
        self.assertIn("Jij loopt al met Sam", page)

    def test_changing_partner_frees_the_old_one(self) -> None:
        self.save_day(self.kim_web, self.kim, joint_run="1", joint_with=self.sam)
        self.save_day(self.kim_web, self.kim, joint_run="1", joint_with="runner_b")
        self.assertEqual((self.partner(self.kim), self.partner(self.sam)), ("runner_b", None))
        self.assertIsNone(self.override(self.sam))
        self.assertNotIn("Samenloop", getattr(self.db.get_workout_for_date(self.sam, DAY), "title", ""))

    def test_one_other_runner_needs_no_choice(self) -> None:
        for aid in (self.kim, self.sam):
            self.admin.post("/actions/runner_active", data={"runner_id": aid, "active": "0"})
        page = self.admin.get("/?tab=schedule").get_data(as_text=True)
        self.assertIn("Samen hardlopen met Runner B", page)
        self.assertNotIn("Kies met wie", page)
        self.assertIn("name='joint_with' value='runner_b'", page)

    def test_switching_a_runner_off_leaves_other_pairs(self) -> None:
        self.joint("runner_a", "runner_b")
        self.joint(self.kim, self.sam)
        self.admin.post("/actions/runner_active", data={"runner_id": self.sam, "active": "0"})
        self.assertEqual((self.partner(self.kim), self.partner("runner_b")), (None, "runner_a"))

    def test_chat_asks_with_whom(self) -> None:
        self.assertEqual(self.service.pick_joint_partner(self.kim, DAY, "zaterdag samen")[0], None)
        self.assertEqual(self.service.pick_joint_partner(self.kim, DAY, "zaterdag samen met sam")[0].athlete_id, self.sam)
        self.joint(self.kim, "runner_b")
        self.assertEqual(self.service.pick_joint_partner(self.kim, DAY, "toch niet samen")[0].athlete_id, "runner_b")

    def test_cancelling_with_the_wrong_name_says_nothing_was_cancelled(self) -> None:
        from coach.service import CoachService

        self.joint(self.kim, "runner_b")
        coach = CoachService(service=self.service)
        athlete = self.db.get_athlete(self.kim)
        reply = coach.handle_with_local_parser(athlete, "zaterdag toch niet samenlopen met Sam", TODAY)
        self.assertIn("niets geannuleerd", reply.text)
        self.assertEqual(self.partner(self.kim), "runner_b")
        for day, text in ((DAY, "Sam"), (DAY + timedelta(days=1), "")):
            partner, answer = self.service.pick_joint_partner(self.kim, day, text, enabled=False)
            self.assertIsNone(partner)
            self.assertIn("niets geannuleerd", answer)
        for text in ("", "toch niet samen met Runner B"):
            self.assertEqual(self.service.pick_joint_partner(self.kim, DAY, text, False)[0].athlete_id, "runner_b")

    def test_a_failed_switch_still_leaves_a_complete_new_pair(self) -> None:
        self.save_day(self.kim_web, self.kim, max_minutes="50")  # own choice, not joint
        self.joint(self.kim, self.sam)
        recalculate = self.service.recalculate_plan

        def failing(athlete_id, **kwargs):
            if athlete_id == self.sam:
                raise RuntimeError("kapot")
            return recalculate(athlete_id, **kwargs)

        with patch.object(self.service, "recalculate_plan", failing), self.assertRaises(RuntimeError):
            self.joint(self.kim, "runner_b")
        self.assertEqual((self.partner(self.kim), self.partner(self.sam)), ("runner_b", None))
        for aid, other in ((self.kim, "Runner B"), ("runner_b", "Kim")):
            self.assertEqual(self.override(aid).reason, f"Samenlopen met {other}")
        self.assertIsNone(self.override(self.sam))
        self.service.cancel_joint_run(self.kim, DAY)
        own = self.override(self.kim)
        self.assertEqual((own.source, own.max_minutes), ("user", 50))

    def test_command_line_takes_the_partner(self) -> None:
        argv = ["cli.py", "joint", self.kim, DAY.isoformat()]
        with patch("cli.RunCoachService", return_value=self.service), redirect_stdout(io.StringIO()):
            with patch("sys.argv", argv), self.assertRaisesRegex(SystemExit, "Met wie"):
                cli.main()
            with patch("sys.argv", [*argv, "--with", "Sam"]):
                cli.main()
        self.assertEqual(self.partner(self.kim), self.sam)


class MigrationTests(MoreRunnersCase):
    def primary_key(self, db: Database) -> list[str]:
        with db.connect() as conn:
            return [r["name"] for r in conn.execute("PRAGMA table_info(joint_run_days)") if r["pk"]]

    def test_the_old_table_is_rebuilt_whatever_the_version_says(self) -> None:
        for version in (5, 7, 8):  # 5: the current release; the others: a database that ran another branch
            self.joint("runner_a", "runner_b")
            conn = sqlite3.connect(self.db_path)
            conn.executescript(f"""
                ALTER TABLE joint_run_days RENAME TO new_days;
                CREATE TABLE joint_run_days (run_date TEXT PRIMARY KEY, partner_a TEXT NOT NULL, partner_b TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
                INSERT INTO joint_run_days SELECT * FROM new_days;
                DROP TABLE new_days;
                PRAGMA user_version = {version};
            """)
            conn.close()
            for _ in range(2):  # opening it again changes nothing
                db = Database(self.db_path)
                self.assertEqual(db.get_joint_partner_for_date("runner_b", DAY), "runner_a")
                self.assertEqual(self.primary_key(db), ["run_date", "partner_a"])
                with db.connect() as c:
                    self.assertEqual(c.execute("PRAGMA user_version").fetchone()[0], max(version, SCHEMA_VERSION))

    def test_a_table_that_is_already_per_pair_is_left_alone(self) -> None:
        self.joint("runner_a", "runner_b")
        self.joint(self.kim, self.sam)
        with self.db.connect() as conn:
            conn.execute("ALTER TABLE joint_run_days ADD COLUMN kept TEXT DEFAULT 'x'")  # gone after a rebuild
            conn.execute("PRAGMA user_version = 8")
        db = Database(self.db_path)
        with db.connect() as conn:
            self.assertEqual([tuple(r) for r in conn.execute("SELECT kept FROM joint_run_days")], [("x",), ("x",)])
