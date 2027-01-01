"""Route push settings: in the Garmin card on the watch page, saved apart from the start location."""

from __future__ import annotations

import re
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from urllib.parse import unquote_plus

from config import get_settings
from db import Database
from service import RunCoachService
from web.app import create_app

AID = "runner_b"
URL = "/actions/route_push_settings"
FIELDS = ('name="rungo_auto_push"', 'name="route_push_days"', 'name="garmin_cleanup_old_courses"')


class RoutePushSettingsTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "push.db"
        self.svc = RunCoachService(db=Database(path), settings=replace(get_settings(), db_path=path))
        self.db = self.svc.db
        self.db.upsert_user("runner_a", "runner_a", "pwA", is_admin=True)
        self.db.upsert_user(AID, AID, "pwB", is_admin=False)
        athlete = self.db.get_athlete(AID)
        athlete.watch_platform = "garmin"
        athlete.preferences.garmin_cleanup_old_courses = True  # must survive a form without that box
        athlete.preferences.route_start_name = "Start"
        athlete.preferences.route_start_lat = 52.0
        athlete.preferences.route_start_lon = 5.0
        self.db.upsert_athlete(athlete)
        self.connect(garmin=True, rungo=False)
        self.app = create_app(service=self.svc)
        self.web = self.app.test_client()
        self.web.post("/login", data={"username": AID, "password": "pwB"})

    def connect(self, garmin: bool, rungo: bool, rungo_on: bool | None = None) -> None:
        values = (
            ("is_garmin_enabled_for", garmin),
            ("rungo_configured_for", rungo),
            ("is_rungo_enabled_for", rungo if rungo_on is None else rungo_on),
        )
        for name, value in values:
            patcher = patch.object(self.svc.routing, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def prefs(self):
        return self.db.get_athlete(AID).preferences

    def saved(self) -> tuple:
        p = self.prefs()
        return p.rungo_auto_push, p.route_push_days, p.garmin_cleanup_old_courses

    def start(self) -> tuple:
        p = self.prefs()
        return p.route_start_name, p.route_start_lat, p.route_start_lon

    def post(self, url: str = URL, **data):
        return self.web.post(url, data={"athlete_id": AID, **data})

    def pages(self) -> dict[str, str]:
        html = self.web.get("/?tab=settings").get_data(as_text=True)
        parts = re.split(r'<div class="set-page(?: active)?" data-set-page="(\w+)">', html)
        return dict(zip(parts[1::2], parts[2::2]))

    def test_saves_each_value_and_leaves_the_start(self) -> None:
        start = self.start()
        for auto, days, cleanup in ((True, 0, False), (False, 7, True), (True, 21, True), (False, 14, False)):
            data = {"route_push_days": str(days), "route_start_lat": "1", "route_start_lon": "2", "route_start_name": "X"}
            if auto:
                data["rungo_auto_push"] = "1"
            if cleanup:
                data["garmin_cleanup_old_courses"] = "1"
            location = self.post(**data).headers["Location"]
            self.assertIn("section=watch", location)
            self.assertIn("Route-instellingen opgeslagen.", unquote_plus(location))
            self.assertEqual(self.saved(), (auto, days, cleanup))
        self.assertEqual(self.start(), start)

    def test_invalid_days_save_nothing(self) -> None:
        before = self.saved()
        for days in ("999", "-7", "abc", "", "7.0"):
            self.assertIn("Niet opgeslagen", unquote_plus(self.post(route_push_days=days, rungo_auto_push="1").headers["Location"]))
        self.assertEqual(self.saved(), before)

    def test_without_garmin_or_rungo_saves_nothing(self) -> None:
        before = self.saved()
        self.connect(garmin=False, rungo=False)
        self.post(route_push_days="7", rungo_auto_push="1")
        self.assertEqual(self.saved(), before)

    def test_csrf_and_login(self) -> None:
        before = self.saved()
        data = {"athlete_id": AID, "route_push_days": "7", "rungo_auto_push": "1"}
        foreign = self.web.post(URL, data=data, headers={"Origin": "https://evil.example"})
        self.assertEqual(foreign.status_code, 403)
        anonymous = self.app.test_client().post(URL, data=data)
        self.assertIn("/login", anonymous.headers["Location"])
        self.assertEqual(self.saved(), before)

    def test_other_runner_is_forbidden(self) -> None:
        other = self.db.get_athlete("runner_a").preferences.route_push_days
        response = self.web.post(URL, data={"athlete_id": "runner_a", "route_push_days": "7"})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.db.get_athlete("runner_a").preferences.route_push_days, other)

    def test_controls_are_on_the_watch_page_only(self) -> None:
        cases = (
            (False, False, "Garmin Connect"),
            (True, False, "Garmin Connect"),
            (True, True, "Garmin Connect &amp; RunGo"),
        )
        for rungo, rungo_on, target in cases:
            self.connect(garmin=True, rungo=rungo, rungo_on=rungo_on)
            pages = self.pages()
            self.assertIn("3. Routes naar je horloge", pages["watch"])
            self.assertIn(f"elke avond (20:00), in {target}</span>", pages["watch"])
            fields = FIELDS + (('name="rungo_enabled"',) if rungo else ())
            for field in fields:
                self.assertEqual(pages["watch"].count(field), 1)
                self.assertNotIn(field, pages["routes"])
            self.assertIn('name="route_auto_regen"', pages["routes"])
            self.assertIn('name="route_start_lat"', pages["routes"])

    def test_rungo_only_user_gets_the_form_on_the_watch_page(self) -> None:
        self.connect(garmin=False, rungo=True)
        pages = self.pages()
        for field in ("rungo_enabled", "rungo_auto_push", "route_push_days", "rungo_cleanup_old_routes"):
            self.assertEqual(pages["watch"].count(f'name="{field}"'), 1)
            self.assertNotIn(f'name="{field}"', pages["routes"])
        self.post(route_push_days="7", rungo_enabled="1", rungo_auto_push="1", rungo_cleanup_old_routes="1")
        self.assertEqual(self.saved(), (True, 7, True))
        self.assertTrue(self.prefs().rungo_enabled)
        self.post(route_push_days="7")
        self.assertEqual(self.saved(), (False, 7, True))
        self.assertFalse(self.prefs().rungo_enabled)

    def test_garmin_user_with_rungo_can_set_rungo_in_the_watch_form(self) -> None:
        self.connect(garmin=True, rungo=True, rungo_on=False)
        pages = self.pages()
        self.assertEqual(pages["watch"].count('name="rungo_enabled"'), 1)
        self.assertNotIn('name="rungo_enabled"', pages["routes"])
        self.post(
            route_push_days="7", rungo_enabled="1", rungo_auto_push="1",
            rungo_cleanup_old_routes="1", garmin_cleanup_old_courses="1",
        )
        p = self.prefs()
        self.assertEqual((p.rungo_enabled, p.rungo_auto_push, p.route_push_days, p.rungo_cleanup_old_routes), (True, True, 7, True))

    def test_saving_the_start_keeps_the_push_settings(self) -> None:
        for rungo in (False, True):
            self.connect(garmin=True, rungo=rungo)
            self.post(route_push_days="7", rungo_auto_push="1")
            self.post("/actions/route_settings", op="save", route_start_lat="52.1", route_start_lon="5.1")
            self.assertEqual(self.saved(), (True, 7, False))

    def test_apple_watch_block(self) -> None:
        athlete = self.db.get_athlete(AID)
        athlete.watch_platform = "apple_watch"
        self.db.upsert_athlete(athlete)
        self.connect(garmin=False, rungo=True)
        pages = self.pages()
        self.assertIn("Routes vooruit op RunGo", pages["watch"])
        for field in ("rungo_enabled", "rungo_auto_push", "route_push_days", "rungo_cleanup_old_routes"):
            self.assertEqual(pages["watch"].count(f'name="{field}"'), 1)
            self.assertNotIn(f'name="{field}"', pages["routes"])
        self.assertNotIn("garmin_cleanup_old_courses", pages["watch"])
        self.post(route_push_days="7", rungo_auto_push="1", rungo_enabled="1")
        self.post("/actions/route_settings", op="save", route_start_lat="52.0", route_start_lon="5.0")
        p = self.prefs()
        self.assertEqual(
            (p.rungo_enabled, p.rungo_auto_push, p.route_push_days, p.rungo_cleanup_old_routes, p.garmin_cleanup_old_courses),
            (True, True, 7, False, True),
        )


if __name__ == "__main__":
    unittest.main()
