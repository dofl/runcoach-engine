"""Route endpoints, place search, turn cues, route pairing, calendar import, GPS history job and the weekly audit."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests

from engine import audit
from integrations.calendar_ics import _is_safe_calendar_url, fetch_and_parse_external_calendar, parse_external_ics_availability
from integrations.garmin import GarminError
from routing.joint import _classify_transition_turn, estimate_shared_portion_m, pick_best_solo_extension
from routing.local_planner import LocalPlanner
from routing.map_tiles import TileStore
from routing.models import GeneratedRoute
from routing.turns import _classify_turn, build_turn_waypoints
from tests.base import RunCoachTestCase
from tests.test_local_planner import FakeStore
from web.app import create_app

HOME = (52.0, 5.0)
TODAY = date.today()


def loop(north: float, east: float, distance_m: float, quality: float = 80.0, bearing: float = 0.0) -> GeneratedRoute:
    """A rectangle from HOME, `north` / `east` degrees in size."""
    corners = [HOME, (HOME[0] + north, HOME[1]), (HOME[0] + north, HOME[1] + east), (HOME[0], HOME[1] + east), HOME]
    pts = [(a[0] + (b[0] - a[0]) * i / 10, a[1] + (b[1] - a[1]) * i / 10) for a, b in zip(corners, corners[1:]) for i in range(10)] + [HOME]
    return GeneratedRoute(
        label="x", compass_dir="Noord", bearing_deg=bearing, costing="local", distance_m=distance_m, target_distance_m=distance_m,
        elevation_gain_m=0.0, quality_score=quality, track=[{"Lat": a, "Lon": b, "Ele": 1.0} for a, b in pts], waypoints=[], encoded_path="", metrics={})


class RouteEndpointTests(RunCoachTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.service.recalculate_plan("runner_a", fetch_weather=False, sync_external_calendar=False, push_to_watch=False)
        self.day = next(w.scheduled_date for w in self.db.list_planned_workouts("runner_a", start_date=TODAY) if w.status == "planned")
        self.app = create_app(service=self.service)
        self.web, self.other = self.app.test_client(), self.app.test_client()
        self.web.post("/login", data={"username": "runner_a", "password": "runner-a-secret-123"})
        self.other.post("/login", data={"username": "runner_b", "password": "runner-b-secret-123"})

    def post(self, path: str, **body):
        return self.web.post(f"/api/routes/{path}", json={"athlete_id": "runner_a", "date": str(self.day), **body})

    def generate(self) -> list[dict]:
        self.service.routing.planner = LocalPlanner(FakeStore(), budget_s=2, max_tries=40)
        resp = self.post("generate", distance_m=3000, start_lat=52.0, start_lon=5.0, start_name="Park", save_start=True)
        self.assertEqual(resp.status_code, 200, resp.data)
        return resp.get_json()["routes"]

    def test_access_and_bad_input(self) -> None:
        nobody = self.app.test_client()
        for path in ("generate", "select", "favorite", "push"):
            with self.subTest(path):
                self.assertEqual(nobody.post(f"/api/routes/{path}", json={}).status_code, 401)
                self.assertEqual(self.other.post(f"/api/routes/{path}", json={"athlete_id": "runner_a"}).status_code, 403)
                self.assertEqual(self.web.post(f"/api/routes/{path}", data="{x").status_code, 400)
                self.assertEqual(self.web.post(f"/api/routes/{path}", data="[]").status_code, 400)
                self.assertEqual(self.post(path, date="x").status_code, 400)
        for path in ("routes/exporters", f"routes/{self.day}", f"routes/{self.day}/route.gpx"):
            with self.subTest(path):
                self.assertEqual(nobody.get(f"/api/athletes/runner_a/{path}").status_code, 401)
                self.assertEqual(self.other.get(f"/api/athletes/runner_a/{path}").status_code, 403)
        self.assertEqual(nobody.get("/api/routes/geocode?q=park").status_code, 401)
        self.assertEqual(nobody.get("/api/routes/reverse-geocode?lat=1&lon=1").status_code, 401)
        self.assertEqual(self.post("generate", start_lat=99, start_lon=5).status_code, 400)
        self.assertEqual(self.post("generate", date="2020-01-01").status_code, 400)  # no workout that day
        for path in ("select", "favorite"):
            self.assertEqual(self.post(path).status_code, 400)
            self.assertEqual(self.post(path, route_id="unknown").status_code, 404)

    def test_a_route_from_start_to_download(self) -> None:
        routes = self.generate()
        self.assertEqual(len(routes), 3)
        self.assertEqual(self.db.get_athlete("runner_a").preferences.route_presets[-1]["name"], "Park")
        base = f"/api/athletes/runner_a/routes/{self.day}"
        self.assertEqual(len(self.web.get(base).get_json()["routes"]), 3)
        self.assertEqual(self.web.get("/api/athletes/runner_a/routes/x").status_code, 400)
        self.assertEqual({e["key"] for e in self.web.get("/api/athletes/runner_a/routes/exporters").get_json()["exporters"]} & {"gpx", "tcx"},
                         {"gpx", "tcx"})

        second = routes[1]["route_id"]
        with patch.object(self.service.routing, "is_auto_pushed", return_value=True), \
             patch.object(self.service.routing, "replace_pushed_route") as replaced:
            chosen = self.post("select", route_id=second).get_json()["routes"]
            replaced.assert_called_once_with("runner_a", self.day)  # the watch gets the new choice too
        self.assertEqual([r["route_id"] for r in chosen if r["is_selected"]], [second])
        self.assertTrue(self.post("favorite", route_id=second).get_json()["is_favorite"])
        self.assertFalse(self.post("favorite", route_id=second).get_json()["is_favorite"])

        gpx = self.web.get(f"{base}/route.gpx")
        self.assertIn("attachment", gpx.headers["Content-Disposition"])
        self.assertIn(b"<gpx", gpx.data)
        self.assertIn(b"TrainingCenterDatabase", self.web.get(f"{base}/route.tcx").data)
        self.assertEqual(self.web.get(f"{base}/route.exe").status_code, 404)
        self.assertEqual(self.web.get("/api/athletes/runner_a/routes/x/route.gpx").status_code, 400)
        self.assertEqual(self.web.get("/api/athletes/runner_a/routes/2020-01-01/route.gpx").status_code, 404)

    def test_push_to_garmin(self) -> None:
        self.generate()
        self.assertEqual(self.post("push", exporter="garmin").status_code, 400)  # not connected
        athlete = self.db.get_athlete("runner_a")
        athlete.watch_platform = "garmin"
        self.db.upsert_athlete(athlete)
        with patch.object(self.service.garmin, "push_library_available", return_value=True), \
             patch.object(self.service.garmin, "push_configured", return_value=True), \
             patch.object(self.service.garmin, "upload_course", return_value=("9", "https://garmin/9")):
            self.assertEqual(self.post("push", exporter="garmin").get_json()["garmin_course_url"], "https://garmin/9")

    def test_place_search(self) -> None:
        search = lambda q: self.web.get("/api/routes/geocode", query_string={"q": q})  # noqa: E731
        self.assertEqual(search("ab").status_code, 400)
        self.assertEqual(search("52.1, 5.2").get_json()["results"][0]["lat"], 52.1)
        with patch("web.routes.routes_api.requests.get") as get:
            get.return_value.json.return_value = [
                {"lat": "52.1", "lon": "5.1", "name": "Maliebaan", "address": {"road": "Maliebaan", "house_number": "10", "city": "Utrecht"}},
                {"lat": "52.2", "lon": "5.2", "display_name": "Bos, Zeist, Utrecht"}]
            found = search("maliebaan").get_json()["results"]
            self.assertEqual([(r["name"], r["detail"]) for r in found], [("Maliebaan 10", "Utrecht"), ("Bos", "Zeist, Utrecht")])
            self.assertEqual(get.call_args[1]["params"]["viewbox"], "4.25,52.5,5.75,51.5")  # rounded, not the exact home
            get.side_effect = requests.ConnectionError("offline")
            self.assertEqual(search("maliebaan").status_code, 502)

    def test_name_of_the_current_location(self) -> None:
        where = lambda **q: self.web.get("/api/routes/reverse-geocode", query_string=q)  # noqa: E731
        self.assertEqual(where(lat="x", lon="5").status_code, 400)
        self.assertEqual(where(lat="95", lon="5").status_code, 400)
        cases = [({"town": "Zeist", "road": "Laan"}, "Zeist (Laan)"), ({"village": "Bunnik"}, "Bunnik"), ({"road": "Laan"}, "Laan"), ({}, "Huidige locatie")]
        with patch("web.routes.routes_api.requests.get") as get:
            get.return_value.status_code = 200
            for address, name in cases:
                get.return_value.json.return_value = {"address": address}
                self.assertEqual(where(lat="52,1", lon="5,1").get_json()["name"], name)
            get.side_effect = requests.ConnectionError("offline")
            self.assertEqual(where(lat="52.1", lon="5.1").get_json()["name"], "Huidige locatie")


class TurnAndPairingTests(RunCoachTestCase):
    def test_turn_names(self) -> None:
        cases = {(9, 40): "slight right", (9, 60): "right", (10, 30): "slight right", (10, 90): "right", (11, 120): "sharp right",
                 (11, 90): "right", (12, 180): "around", (14, -120): "sharp left", (14, -90): "left", (15, -30): "slight left",
                 (15, -90): "left", (16, -40): "slight left", (16, -60): "left", (10, 10): None, (99, 90): None,
                 (26, 150): "around", (26, -90): "left", (26, 90): "right", (26, -30): "slight left", (26, 30): "slight right", (26, 5): None}
        for (kind, angle), name in cases.items():
            with self.subTest(kind=kind, angle=angle):
                self.assertEqual(_classify_turn(kind, angle), name)
        joins = {0: ("straight", True), 180: ("around", False), -120: ("sharp left", False), -60: ("left", False), -30: ("slight left", False),
                 120: ("sharp right", False), 60: ("right", False), 30: ("slight right", False)}
        for angle, expected in joins.items():
            self.assertEqual(_classify_transition_turn(angle), expected)

    def test_cues_with_a_roundabout(self) -> None:
        pts = [(p["Lat"], p["Lon"]) for p in loop(0.005, 0.008, 2200).track]
        cues = build_turn_waypoints(pts, [
            {"type": 1, "begin_shape_index": 0, "street_names": ["Begin"]},
            {"type": 26, "begin_shape_index": 10, "end_shape_index": 10},
            {"type": 27, "begin_shape_index": 10, "end_shape_index": 10, "street_names": ["Oostweg"]},
            {"type": 10, "begin_shape_index": 20, "street_names": ["Zuidweg"]},
            {"type": 10, "begin_shape_index": 25},  # a straight road: no cue
            {"type": 10, "begin_shape_index": 40},  # at the finish: no cue
        ])
        self.assertEqual([(c["type"], c.get("Turn"), c.get("Street1")) for c in cues],
                         [("start", None, None), ("turn", "right", "Oostweg"), ("turn", "right", "Zuidweg"), ("end", None, None)])
        self.assertEqual(build_turn_waypoints([], []), [])

    def test_second_loop_goes_somewhere_else_with_the_right_distance(self) -> None:
        shared = loop(0.01, 0.01, 5000, bearing=45)
        same, other = loop(0.01, 0.01, 4200, 95, bearing=45), loop(-0.01, -0.01, 4200, bearing=225)
        short, far = loop(-0.01, -0.01, 1500, bearing=225), loop(-0.01, -0.01, 9000, bearing=225)
        self.assertIs(pick_best_solo_extension(shared, [same, short, other, far], 9000), other)
        self.assertIsNone(pick_best_solo_extension(shared, [], 9000))

    def test_where_the_shared_part_ends(self) -> None:
        def step(label: str, sec: int, pace: float | None = 360.0):
            return MagicMock(label=label, substeps=[], repeat=1, pace_fast_sec=pace, pace_slow_sec=None, total_duration_sec=lambda: sec)

        short = MagicMock(steps=[step("Rustig", 1800)], total_duration_sec=1800)
        self.assertEqual(estimate_shared_portion_m(MagicMock(steps=[]), MagicMock(steps=[]), 5000), 4400)
        part = MagicMock(steps=[step("Samen", 1440), step("Solo verder", 1200)])
        self.assertAlmostEqual(estimate_shared_portion_m(short, part, 5000), 4000, delta=1)
        whole = MagicMock(steps=[step("Samen", 1800), step("Solo verder", 1200)])
        self.assertEqual(estimate_shared_portion_m(short, whole, 5000), 5000)


class TileCacheTests(RunCoachTestCase):
    def test_cache_stays_below_its_limit_and_survives_a_full_disk(self) -> None:
        store = TileStore(Path(self._tmp.name) / "tiles", max_bytes=3000)
        store.cache_dir.mkdir()
        for i in range(6):
            (store.cache_dir / f"{i}.png").write_bytes(b"x" * 1000)
        store._prune()
        self.assertEqual(len(list(store.cache_dir.iterdir())), 2)
        png = b"\x89PNG\r\n\x1a\nx"
        store._session = MagicMock()
        store._session.get.return_value = MagicMock(status_code=200, content=png, headers={})
        with patch("pathlib.Path.write_bytes", side_effect=OSError("disk full")):
            self.assertEqual(store.get(1, 0, 0), png)
        store._session.get.side_effect = requests.ConnectionError("offline")
        self.assertIsNone(store.get(2, 0, 0))


class CalendarTests(RunCoachTestCase):
    def test_busy_days_block_or_shorten_a_run(self) -> None:
        a = self.db.get_athlete("runner_a")
        a.preferences.preferred_workout_hour = 18
        monday = TODAY + timedelta(days=7 - TODAY.weekday())
        d = lambda n, t="": f"{monday + timedelta(days=n):%Y%m%d}{t}"  # noqa: E731

        def event(name: str, start: str, end: str = "") -> str:
            return f"BEGIN:VEVENT\r\nSUMMARY:{name}\r\nDTSTART{start}\r\n" + (f"DTEND{end}\r\n" if end else "") + "END:VEVENT\r\n"

        ics = "BEGIN:VCALENDAR\r\n" + "".join([
            event("Weekend weg", f";VALUE=DATE:{d(4)}", f";VALUE=DATE:{d(6)}"),  # the end date itself is free
            event("Etentje", f";TZID=Europe/Amsterdam:{d(0, 'T180000')}", f";TZID=Europe/Amsterdam:{d(0, 'T210000')}"),
            event("Ontbijt", f":{d(1, 'T060000Z')}", f":{d(1, 'T070000Z')}"),
            event("RunCoach training", f":{d(2, 'T170000Z')}", f":{d(2, 'T190000Z')}"),
            event("Kapot", ":x"),
            event("Later", f";VALUE=DATE:{d(90)}", f";VALUE=DATE:{d(95)}"),
        ]) + "END:VCALENDAR"
        got = {o.override_date: (o.blocked, o.max_minutes) for o in parse_external_ics_availability(ics, a, monday, monday + timedelta(days=13))}
        self.assertEqual(got, {monday + timedelta(days=4): (True, None), monday + timedelta(days=5): (True, None), monday: (False, 30)})

    def test_only_public_addresses_are_downloaded(self) -> None:
        a = self.db.get_athlete("runner_a")
        self.assertEqual(fetch_and_parse_external_calendar(a, TODAY, TODAY), [])
        a.external_calendar_ics_url = "webcal://cal.example.com/a.ics"
        with patch("integrations.calendar_ics.socket.getaddrinfo") as dns, patch("integrations.calendar_ics.requests.get") as get:
            for ip in ("10.0.0.1", "127.0.0.1", "169.254.1.1"):
                dns.return_value = [(2, 1, 6, "", (ip, 443))]
                self.assertIsNone(fetch_and_parse_external_calendar(a, TODAY, TODAY))
            get.assert_not_called()
            dns.return_value = [(2, 1, 6, "", ("142.250.1.1", 443))]
            get.return_value.text = "BEGIN:VCALENDAR\r\nEND:VCALENDAR"
            self.assertEqual(fetch_and_parse_external_calendar(a, TODAY, TODAY), [])
            self.assertEqual(get.call_args[0][0], "https://cal.example.com/a.ics")
            get.side_effect = requests.ConnectionError("offline")
            self.assertIsNone(fetch_and_parse_external_calendar(a, TODAY, TODAY))  # None = keep what we had
            self.assertFalse(_is_safe_calendar_url("file:///etc/passwd"))


class HistoryJobTests(RunCoachTestCase):
    def setUp(self) -> None:
        super().setUp()
        a = self.db.get_athlete("runner_a")
        a.garmin_api_key, a.preferences.route_history = "k", True
        self.db.upsert_athlete(a)

    def log(self) -> dict:
        return self.db.last_sync_log("runner_a", "route_history") or {}

    def test_runs_once_at_a_time_and_reports_the_result(self) -> None:
        with patch("service.threading.Thread") as thread:
            self.assertTrue(self.service.start_history_import("runner_a"))
            self.assertFalse(self.service.start_history_import("runner_a"))
            self.assertTrue(self.service.history_import_running("runner_a"))
        with patch.object(self.service.garmin, "import_run_tracks", return_value=(5, 2)) as get:
            thread.call_args[1]["target"](*thread.call_args[1]["args"])
            self.assertFalse(self.service.history_import_running("runner_a"))
            self.assertEqual(self.log()["status"], "partial")
            get.return_value = (2, 0)
            self.service._import_history("runner_a")
            self.assertEqual(self.log()["status"], "ok")
            self.service._import_history("runner_a", limit=10)
            self.assertEqual(get.call_args[1], {"days_back": 45, "limit": 10})  # complete: only look at recent runs
            get.side_effect = GarminError("rate limit")
            self.service._import_history("runner_a")
        self.assertEqual(self.log()["status"], "error")

    def test_intervals_is_used_without_garmin_and_switching_off_wipes(self) -> None:
        a = self.db.get_athlete("runner_a")
        a.garmin_api_key, a.intervals_athlete_id, a.intervals_api_key = "", "i1", "k"
        self.db.upsert_athlete(a)

        def switched_off(*_args, **_kwargs):
            self.db.save_run_track("runner_a", "1", TODAY, "abc")
            a.preferences.route_history = False
            self.db.upsert_athlete(a)
            return 1, 0

        with patch.object(self.service.intervals, "import_run_tracks", side_effect=switched_off) as get:
            self.service._import_history("runner_a")
            self.assertEqual(self.db.list_run_track_ids("runner_a"), set())
            self.service._import_history("runner_a")  # off: does nothing
            self.assertEqual(get.call_count, 1)


class AuditTests(RunCoachTestCase):
    def test_report_is_saved_reviewed_and_sent(self) -> None:
        folder, notify = Path(self._tmp.name) / "audits", Path(self._tmp.name) / "tg"
        notify.touch()
        self.service.settings = replace(self.settings, coach_provider="claude", anthropic_api_key="k")
        with patch.object(audit, "AUDITS_DIR", folder), patch.object(audit, "TG_NOTIFY_BIN", notify), \
             patch("engine.audit.subprocess.run") as send, patch("coach.claude.ClaudeCoach.review", return_value="Prima") as review:
            self.assertIsNone(audit.load_latest_audit())
            rep = audit.run_full_audit(self.service, include_ai=True, notify_max=True)
            self.assertEqual(rep["ai_review"], "Prima")
            self.assertEqual({a["athlete_id"] for a in rep["athletes"]}, {"runner_a", "runner_b"})
            self.assertEqual(audit.load_latest_audit(), json.loads(json.dumps(rep)))
            self.assertIn("Prima", send.call_args[0][0][-1])
            review.side_effect = RuntimeError("down")
            self.assertIn("niet beschikbaar", audit.run_full_audit(self.service, include_ai=True)["ai_review"])
            (folder / "latest.json").write_text("{broken")
            self.assertIsNone(audit.load_latest_audit())

    def test_review_with_antigravity_or_nothing(self) -> None:
        self.assertEqual(audit._run_ai_review(self.service, "x"), "")
        self.service.settings = replace(self.settings, agy_enabled=True, agy_bin=__file__)
        with patch("engine.audit.subprocess.run", return_value=MagicMock(stdout='log\n{"response": " Goed "}')) as run:
            self.assertEqual(audit._run_ai_review(self.service, "x"), "Goed")
            run.side_effect = OSError("kapot")
            self.assertIn("kapot", audit._run_ai_review(self.service, "x"))
