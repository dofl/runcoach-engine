"""Local route planner: map extract, loop quality, style preferences, variety, history and fallback."""

from __future__ import annotations

import json
import random
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

from config import Settings
from db import Database
from integrations.garmin import GarminError
from models import Preferences
from routing.geometry import decode_polyline5, encode_polyline5, haversine_m, track_similarity
from routing.joint import find_branch_split_point
from routing.local_planner import LocalPlanner, LoopSearch, is_dark
from routing.models import StartLocation
from routing.osm_area import AreaUnavailable, OsmAreaStore, build_query, compact
from service import RunCoachService
from web.app import create_app

HOME = (52.0, 5.0)
DLAT, DLON = 150 / 111320.0, 150 / 68535.0
N = 24


def grid_area() -> dict:
    """Street grid of 150 m blocks: forest in the west, houses in the east."""
    nodes, ways = {}, []

    def nid(i: int, j: int) -> int:
        return (i + N) * 1000 + j + N

    for i in range(-N, N + 1):
        for j in range(-N, N + 1):
            nodes[str(nid(i, j))] = [HOME[0] + j * DLAT, HOME[1] + i * DLON]
    for k in range(-N, N + 1):
        tags = {"highway": "residential", "lit": "yes"}
        ways.append({"id": 2 * k + 1000, "tags": tags, "hike": False, "nodes": [nid(i, k) for i in range(-N, N + 1)]})
        ways.append({"id": 2 * k + 1001, "tags": tags, "hike": False, "nodes": [nid(k, j) for j in range(-N, N + 1)]})

    def box(i0: float, i1: float) -> list[list[float]]:
        a, b, c, d = HOME[0] - N * DLAT, HOME[0] + N * DLAT, HOME[1] + i0 * DLON, HOME[1] + i1 * DLON
        return [[a, c], [a, d], [b, d], [b, c], [a, c]]

    land = [{"kind": "forest", "rings": [box(-N, -3)]}, {"kind": "residential", "rings": [box(1, N)]}]
    return {"nodes": nodes, "ways": ways, "land": land, "lines": []}


class FakeStore:
    def get(self, lat: float, lon: float, target_m: float) -> dict:
        return grid_area()


def make_service(tmp: str) -> RunCoachService:
    db_path = Path(tmp) / "t.db"
    settings = Settings(
        db_path=db_path, timezone="Europe/Amsterdam", web_host="127.0.0.1", web_port=8765,
        public_base_url="http://127.0.0.1:8765", default_lat=HOME[0], default_lon=HOME[1], default_location_name="Test",
        strava_client_id="", strava_client_secret="", telegram_bot_token="", telegram_allowed_chat_ids=(),
        sync_interval_minutes=15, agy_enabled=False, agy_bin="", agy_model="", agy_timeout_sec=30,
    )
    return RunCoachService(db=Database(db_path), settings=settings)


class PlannerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.planner = LocalPlanner(FakeStore(), budget_s=60, max_tries=50)

    def test_loops_fit_distance_start_at_home_and_differ(self) -> None:
        routes = self.planner.generate(HOME, 5000, kind="easy", style="mixed", seed=1)
        self.assertGreaterEqual(len(routes), 1)
        for r in routes:
            self.assertTrue(4900 <= r.distance_m <= 5400, r.distance_m)
            first, last = r.track[0], r.track[-1]
            self.assertEqual(first, last)
            self.assertLess(haversine_m((first["Lat"], first["Lon"]), HOME), 50)
            self.assertLess(r.metrics["overlap_pct"], 15)
            self.assertGreater(r.metrics["n_turns"], 0)
        self.assertEqual(len({r.encoded_path for r in routes}), len(routes))

    def test_green_style_prefers_the_forest(self) -> None:
        green = self.planner.generate(HOME, 5000, kind="long", style="green", seed=1)[0]
        paved = self.planner.generate(HOME, 5000, kind="long", style="paved", preferred_bearing=90, seed=1)[0]
        self.assertGreater(green.metrics["green_pct"], 40)
        self.assertLess(paved.metrics["green_pct"], 15)
        self.assertGreater(paved.track[len(paved.track) // 2]["Lon"], HOME[1])

    def test_routes_with_a_u_turn_are_skipped_when_there_is_a_clean_one(self) -> None:
        planner = LocalPlanner(FakeStore(), budget_s=30, max_tries=80)
        first = planner.generate(HOME, 5000, kind="easy", style="mixed", seed=3)
        self.assertTrue(all(r.metrics["u_turns"] == 0 and r.metrics["geo_reversals"] == 0 for r in first))
        u_turn = {"wp_reversals": 1, "geo_reversals": 0, "mid_overlap_m": 0}
        clean = {"wp_reversals": 0, "geo_reversals": 0, "mid_overlap_m": 0}
        with patch("routing.local_planner.detect_spurs_and_reversals", side_effect=[u_turn] + [clean] * 200):
            second = planner.generate(HOME, 5000, kind="easy", style="mixed", seed=3)
        self.assertTrue(second and all(r.metrics["u_turns"] == 0 for r in second))
        with patch("routing.local_planner.detect_spurs_and_reversals", return_value=u_turn):
            self.assertEqual(len(planner.generate(HOME, 5000, kind="easy", style="mixed", seed=3)), 3)

    def test_three_suggestions_even_when_the_alternatives_score_much_lower(self) -> None:
        planner = LocalPlanner(FakeStore(), budget_s=30, max_tries=80)
        session = planner.session(HOME, 5000, style="green", seed=2)
        rank = LoopSearch.rank

        def steep(search, loops):
            ranked = rank(search, loops)
            for i, x in enumerate(ranked):
                x.score = 90.0 if i == 0 else 30.0 - i * 0.1
            return ranked

        with patch.object(LoopSearch, "rank", steep):
            routes = session.loops(5000, "easy")
        self.assertEqual(len(routes), 3)
        self.assertEqual(routes[0].quality_score, 90.0)
        tracks = [[(p["Lat"], p["Lon"]) for p in r.track] for r in routes]
        self.assertEqual(len({tuple(x) for x in tracks}), 3)

    def test_high_variety_gives_more_different_suggestions(self) -> None:
        planner = LocalPlanner(FakeStore(), budget_s=30, max_tries=80)
        overlap = {}
        for variety in ("normal", "high"):
            total = 0.0
            for seed in range(3):
                routes = planner.generate(HOME, 5000, kind="easy", style="mixed", seed=seed, variety=variety)
                self.assertEqual(len(routes), 3)
                tracks = [[(p["Lat"], p["Lon"]) for p in r.track] for r in routes]
                total += sum(track_similarity(a, b) for i, a in enumerate(tracks) for b in tracks[:i])
            overlap[variety] = total
        self.assertLess(overlap["high"], overlap["normal"])

    def test_recently_run_streets_lower_the_score(self) -> None:
        planner = LocalPlanner(FakeStore(), budget_s=30, max_tries=80)
        graph = planner.session(HOME, 5000, style="mixed", seed=2).g
        lost = {}
        for variety in ("normal", "high"):
            search = LoopSearch(graph, None, "easy", "mixed", 5000, False, random.Random(1), variety=variety)
            loop = search.candidates(30, 40)[0]
            scores = []
            for recent in (0.0, 50.0, 100.0):
                loop.metrics["recent_pct"] = recent
                scores.append(search.rank([loop])[0].score)
            lost[variety] = [round(scores[0] - s) for s in scores[1:]]
        self.assertEqual(lost, {"normal": [6, 10], "high": [20, 25]})

    def test_loops_stay_inside_a_nature_area_at_the_start(self) -> None:
        area = grid_area()
        box = [[HOME[0] - 12 * DLAT, HOME[1] - 16 * DLON], [HOME[0] - 12 * DLAT, HOME[1]], [HOME[0] + 12 * DLAT, HOME[1]],
               [HOME[0] + 12 * DLAT, HOME[1] - 16 * DLON], [HOME[0] - 12 * DLAT, HOME[1] - 16 * DLON]]
        everywhere = [[HOME[0] - N * DLAT, HOME[1] - N * DLON], [HOME[0] - N * DLAT, HOME[1] + N * DLON],
                      [HOME[0] + N * DLAT, HOME[1] + N * DLON], [HOME[0] + N * DLAT, HOME[1] - N * DLON]]
        area["land"] = [{"kind": "nature_reserve", "rings": [box]},
                        {"kind": "farmland", "rings": [[*everywhere, everywhere[0]]]}]
        store = MagicMock()
        store.get.return_value = area
        planner = LocalPlanner(store, budget_s=60, max_tries=60)
        green = planner.generate(HOME, 7000, kind="long", style="green", seed=1)[0]
        self.assertGreater(green.metrics["nature_pct"], 85)
        self.assertLess(green.metrics["overlap_pct"], 10)

    def test_routes_chosen_for_other_days_are_avoided(self) -> None:
        a = self.planner.generate(HOME, 5000, kind="easy", style="mixed", seed=1)[0]
        track = decode_polyline5(a.encoded_path)
        b = self.planner.generate(HOME, 5000, kind="easy", style="mixed", seed=1, planned=[(3, track)])[0]
        self.assertLess(b.metrics["recent_pct"], 45)

    def test_joint_branch_leads_home_without_repeating_the_shared_part(self) -> None:
        session = self.planner.session(HOME, 6000, style="mixed", seed=1)
        shared = session.loops(5000, "easy")[0]
        pts = [(p["Lat"], p["Lon"]) for p in shared.track]
        i, split, split_m, heading = find_branch_split_point(shared, 4000)
        ext = session.branch(split, heading, pts[: i + 1], 9000 - split_m, "long")
        self.assertIsNotNone(ext)
        self.assertTrue(0.94 * 9000 <= split_m + ext.distance_m <= 1.1 * 9000)
        first, last = ext.track[0], ext.track[-1]
        self.assertLess(haversine_m((first["Lat"], first["Lon"]), split), 60)
        self.assertLess(haversine_m((last["Lat"], last["Lon"]), HOME), 50)
        self.assertLess(track_similarity([(p["Lat"], p["Lon"]) for p in ext.track], pts[: i + 1]), 0.4)

    def test_darkness(self) -> None:
        self.assertTrue(is_dark(date(2026, 12, 30), 18, 52, 5, "Europe/Amsterdam"))
        self.assertFalse(is_dark(date(2026, 12, 30), 11, 52, 5, "Europe/Amsterdam"))
        self.assertFalse(is_dark(date(2026, 6, 20), 19, 52, 5, "Europe/Amsterdam"))


class OsmAreaTests(unittest.TestCase):
    PAYLOAD = {
        "elements": [
            {"type": "node", "id": 1, "lat": 52.0, "lon": 5.0},
            {"type": "node", "id": 2, "lat": 52.001, "lon": 5.0},
            {"type": "way", "id": 9, "nodes": [1, 2], "tags": {"highway": "path", "note": "x"}},
            {"type": "way", "id": 10, "tags": {"leisure": "park"}, "geometry": [{"lat": 52, "lon": 5}]},
            {"type": "relation", "id": 11, "tags": {"route": "hiking"}, "members": [{"type": "way", "ref": 9}]},
        ]
    }

    def test_only_a_rounded_box_is_requested_and_the_result_is_cached(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch("routing.osm_area.requests.post") as post:
            post.return_value = MagicMock(status_code=200, json=lambda: self.PAYLOAD)
            store = OsmAreaStore(Path(tmp))
            first = store.get(52.01234, 5.06789, 5000)
            again = store.get(52.01999, 5.06001, 9000)
            self.assertEqual(post.call_count, 1)
            self.assertEqual(json.loads(json.dumps(first)), again)
            query = post.call_args[1]["data"]["data"]
            self.assertIn("[bbox:51.9200,4.9300,52.0800,5.1700]", query)
            self.assertNotIn("01234", query)
            self.assertEqual(first["ways"], [{"id": 9, "tags": {"highway": "path"}, "nodes": [1, 2], "hike": True}])

    def test_a_map_saved_without_traffic_lights_is_downloaded_again(self) -> None:
        light = {"type": "node", "id": 2, "lat": 52.001, "lon": 5.0}  # second time = from the traffic light query
        payload = {"elements": [*self.PAYLOAD["elements"], light]}
        with tempfile.TemporaryDirectory() as tmp, patch("routing.osm_area.requests.post") as post:
            store = OsmAreaStore(Path(tmp))
            old = {"nodes": {"1": [52.0, 5.0]}, "ways": [{"id": 9, "tags": {}, "nodes": [1], "hike": False}], "land": [], "lines": []}
            store._write(Path(tmp) / "area_52.00_5.00_8.json.gz", old)
            path = next(Path(tmp).glob("area_*"))
            post.side_effect = OSError("offline")
            for _ in range(2):  # the old copy still works, and the server isn't asked again right away
                self.assertEqual(store.get(52, 5, 5000), old)
            self.assertEqual(post.call_count, 1)
            store._retry_at.clear()
            post.side_effect = None
            post.return_value = MagicMock(status_code=200, json=lambda: payload)
            self.assertEqual(store.get(52, 5, 5000)["signals"], [2])
            self.assertEqual(store.get(52, 5, 5000)["signals"], [2])
            self.assertEqual((post.call_count, len(list(Path(tmp).glob("area_*")))), (2, 1), path)

    def test_busy_server_is_retried_and_long_distances_are_fetched_in_parts(self) -> None:
        ok = MagicMock(status_code=200, json=lambda: self.PAYLOAD)
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("routing.osm_area.time.sleep") as sleep,
            patch("routing.osm_area.requests.post", side_effect=[MagicMock(status_code=429), ok, ok, ok, ok]) as post,
        ):
            area = OsmAreaStore(Path(tmp)).get(52, 5, 21100)
            self.assertEqual((post.call_count, sleep.call_count, len(area["ways"])), (5, 1, 1))

    def test_errors_and_long_distances_are_reported(self) -> None:
        self.assertIn("out geom", build_query(1, 2, 3, 4))
        self.assertEqual(compact({"elements": []})["ways"], [])
        with tempfile.TemporaryDirectory() as tmp, patch("routing.osm_area.requests.post", side_effect=OSError("offline")):
            with self.assertRaises(AreaUnavailable):
                OsmAreaStore(Path(tmp)).get(52, 5, 5000)
            with self.assertRaises(AreaUnavailable):
                OsmAreaStore(Path(tmp)).get(52, 5, 60000)


class ServiceTests(unittest.TestCase):
    def test_dark_follows_the_usual_running_hour(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc = make_service(tmp)
            athlete = svc.db.get_athlete("runner_a")
            athlete.preferences.preferred_workout_hour, athlete.preferences.weekend_workout_hour = 18, 11
            start = StartLocation(52.0, 5.0, "Test")
            days = (date(2026, 12, 30), date(2027, 1, 2), date(2027, 6, 23))  # winter weekday, winter weekend, summer
            self.assertEqual(athlete.preferences.route_lighting, "auto")
            self.assertEqual([svc.routing.expects_dark(athlete, d, start) for d in days], [True, False, False])
            athlete.preferences.route_lighting = "daylight"
            self.assertEqual([svc.routing.expects_dark(athlete, d, start) for d in days], [False, False, False])
            athlete.preferences.route_lighting = "dark"
            self.assertEqual([svc.routing.expects_dark(athlete, d, start) for d in days], [True, True, True])

    def test_style_setting_is_used_and_a_failure_keeps_the_existing_route(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc = make_service(tmp)
            svc.recalculate_plan("runner_b", fetch_weather=False, sync_external_calendar=False, push_to_watch=False)
            day = next(w for w in svc.db.list_planned_workouts("runner_b", start_date=date.today()) if w.status == "planned")
            svc.routing.planner = LocalPlanner(FakeStore(), budget_s=30, max_tries=80)
            svc.db.upsert_user("runner_b", "runner_b", "pwB", is_admin=False)
            c = create_app(service=svc).test_client()
            c.post("/login", data={"username": "runner_b", "password": "pwB"})
            self.assertEqual(svc.db.get_athlete("runner_b").preferences.route_style, "mixed")
            form = {
                "athlete_id": "runner_b",
                "op": "style",
                "route_style": "green",
                "route_variety": "high",
                "route_lighting": "daylight",
            }
            self.assertEqual(svc.db.get_athlete("runner_b").preferences.route_variety, "normal")
            self.assertEqual(svc.db.get_athlete("runner_b").preferences.route_lighting, "auto")
            c.post("/actions/route_settings", data=form)
            c.post(
                "/actions/route_settings",
                data={**form, "route_style": "bogus", "route_variety": "bogus", "route_lighting": "bogus"},
            )
            prefs = svc.db.get_athlete("runner_b").preferences
            self.assertEqual((prefs.route_style, prefs.route_variety, prefs.route_lighting), ("green", "high", "daylight"))
            settings_page = c.get("/?tab=settings&athlete=runner_b").get_data(as_text=True)
            self.assertIn("Voorkeur voor routes", settings_page)
            self.assertIn("Daglicht / donker", settings_page)

            with patch.object(svc.routing.planner, "session", wraps=svc.routing.planner.session) as session:
                svc.routing.generate_for_workout("runner_b", day.scheduled_date, distance_override_m=5000, seed=1)
                self.assertEqual((session.call_args[1]["style"], session.call_args[1]["variety"]), ("green", "high"))
                body = {"athlete_id": "runner_b", "date": day.scheduled_date.isoformat(), "distance_m": 5000}
                for dark in (True, False):
                    resp = c.post("/api/routes/generate", json={**body, "dark": dark})
                    self.assertEqual((resp.status_code, session.call_args[1]["dark"]), (200, dark))
                    page = c.get("/?tab=schedule&athlete=runner_b").get_data(as_text=True)
                    self.assertIn("<option value='1' selected>In het donker" if dark else "<option value='0' selected>Overdag", page)
            before = svc.db.get_selected_workout_route("runner_b", day.scheduled_date)
            svc.db.set_workout_route_garmin(before["route_id"], "77", "https://x/77")

            with (
                patch.object(svc.routing.planner, "session", side_effect=AreaUnavailable("Geen kaart")),
                patch.object(svc.garmin, "delete_course") as delete,
            ):
                body = {"athlete_id": "runner_b", "date": day.scheduled_date.isoformat()}
                resp = c.post("/api/routes/generate", json=body)
                self.assertEqual((resp.status_code, resp.get_json()["error"]), (400, "Geen kaart"))
                delete.assert_not_called()
            after = svc.db.get_selected_workout_route("runner_b", day.scheduled_date)
            self.assertEqual((after["route_id"], after["garmin_course_id"]), (before["route_id"], "77"))

    def test_old_classic_preference_becomes_mixed(self) -> None:
        self.assertEqual(Preferences.from_dict({"route_style": "classic"}).route_style, "mixed")

    def test_start_place_can_be_searched_picked_and_kept(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc = make_service(tmp)
            svc.recalculate_plan("runner_b", fetch_weather=False, sync_external_calendar=False, push_to_watch=False)
            day = next(w for w in svc.db.list_planned_workouts("runner_b", start_date=date.today()) if w.status == "planned")
            svc.db.upsert_user("runner_b", "runner_b", "pwB", is_admin=False)
            c = create_app(service=svc).test_client()
            self.assertEqual(c.get("/api/routes/geocode?q=Stadspark").status_code, 401)
            c.post("/login", data={"username": "runner_b", "password": "pwB"})

            row = {"name": "Stadspark", "display_name": "Stadspark, Parkweg, Teststad", "lat": "52.02", "lon": "5.03",
                   "address": {"road": "Parkweg", "city": "Teststad"}}
            with patch("web.routes.routes_api.requests.get") as get:
                get.return_value = MagicMock(json=lambda: [row])
                found = c.get("/api/routes/geocode?q=Stadspark").get_json()["results"]
                self.assertEqual(found, [{"name": "Stadspark", "detail": "Parkweg, Teststad", "lat": 52.02, "lon": 5.03}])
                self.assertEqual(c.get("/api/routes/geocode?q=ab").status_code, 400)
                self.assertEqual(c.get("/api/routes/geocode?q=52.1,5.2").get_json()["results"][0]["lat"], 52.1)
                self.assertEqual(get.call_count, 1)

            route = LocalPlanner(FakeStore(), max_tries=20).generate(HOME, 5000, kind="easy", style="mixed", seed=1)[:1]
            route[0].target_distance_m = float(day.estimated_distance_m)
            session = MagicMock(dark=False)
            session.loops.return_value = route
            with patch.object(svc.routing.planner, "session", return_value=session) as gen:
                body = {"athlete_id": "runner_b", "date": day.scheduled_date.isoformat(), "start_lat": 52.02,
                        "start_lon": 5.03, "start_name": "Stadspark"}
                self.assertEqual(c.post("/api/routes/generate", json=body).status_code, 200)
                self.assertEqual(svc.db.get_athlete("runner_b").preferences.route_presets, [])
                page = c.get("/?tab=schedule&athlete=runner_b").get_data(as_text=True)
                self.assertIn("data-name='Stadspark' selected", page)
                c.post("/api/routes/generate", json={**body, "save_start": True})
                self.assertEqual(svc.db.get_athlete("runner_b").preferences.route_presets[0]["name"], "Stadspark")
                page = c.get("/?tab=schedule&athlete=runner_b").get_data(as_text=True)
                self.assertIn("<option value='Stadspark' selected>", page)

                # A changed workout distance keeps the chosen start
                day.estimated_distance_m = 9000
                svc.db.upsert_planned_workout(day)
                svc.routing.ensure_route_for_date("runner_b", day.scheduled_date)
                self.assertEqual(gen.call_args[0][0], (52.02, 5.03))

    def test_minimum_duration_fixes_an_agreed_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc = make_service(tmp)
            svc.db.upsert_user("runner_b", "runner_b", "pwB", is_admin=False)
            c = create_app(service=svc).test_client()
            c.post("/login", data={"username": "runner_b", "password": "pwB"})
            form = {"athlete_id": "runner_b", "day_op": "save_day_settings", "return_tab": "schedule"}
            for offset, low, high, focus, expected in (
                (2, "50", "50", "auto", (50, 50)),
                (2, "95", "", "FILTER:EASY_ONLY", (95, 180)),
                (3, "70", "60", "FILTER:INTERVALS", (60, 70)),
                (4, "45", "45", "FILTER:INTERVALS", (45, 45)),
            ):
                day = date.today() + timedelta(days=offset)
                resp = c.post("/actions/day_quick_edit", data={
                    **form, "target_date": day.isoformat(), "min_minutes": low, "max_minutes": high, "workout_focus": focus})
                w = svc.db.get_workout_for_date("runner_b", day)
                self.assertIsNotNone(w, (offset, low, high))
                self.assertTrue(expected[0] * 60 <= w.total_duration_sec <= expected[1] * 60, (w.title, w.total_duration_sec))
                self.assertIn("flinke+stap", resp.headers["Location"])
            page = c.get("/?tab=schedule&athlete=runner_b").get_data(as_text=True)
            self.assertIn('name="min_minutes" min="15" max="180" step="1" value="45"', page)
            # "Niet lopen" clears it
            c.post("/actions/day_quick_edit", data={**form, "target_date": day.isoformat(), "min_minutes": "45", "run_setting": "blocked"})
            self.assertIsNone(svc.db.get_workout_for_date("runner_b", day))

    def test_admin_can_switch_the_other_runner_off_and_on(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc = make_service(tmp)
            svc.db.upsert_user("runner_a", "runner_a", "pwA", is_admin=True)
            svc.db.upsert_user("runner_b", "runner_b", "pwB", is_admin=False)
            app = create_app(service=svc)
            a, b = app.test_client(), app.test_client()
            a.post("/login", data={"username": "runner_a", "password": "pwA"})
            b.post("/login", data={"username": "runner_b", "password": "pwB"})
            joint = "Samen hardlopen met Runner B"
            self.assertIn(joint, a.get("/?tab=schedule").get_data(as_text=True))
            day = date.today() + timedelta(days=3)
            svc.set_joint_run_day("runner_a", "runner_b", day, enabled=True)

            form = {"athlete_id": "runner_b", "runner_id": "runner_a", "active": "0"}
            b.post("/actions/runner_active", data=form)  # not an admin
            a.post("/actions/runner_active", data={**form, "athlete_id": "runner_a"})  # yourself
            self.assertTrue(svc.db.get_athlete("runner_a").active)

            form = {"athlete_id": "runner_a", "runner_id": "runner_b"}
            a.post("/actions/runner_active", data={**form, "active": "0"})
            self.assertFalse(svc.db.get_athlete("runner_b").active)
            self.assertIsNone(svc.db.get_joint_partner_for_date("runner_a", day))
            self.assertNotIn("Runner B", a.get("/?tab=schedule").get_data(as_text=True).split("Wie gebruiken deze app?")[0])
            self.assertIn("/login", b.get("/").headers.get("Location", ""))
            self.assertIn("staat+uit", b.post("/login", data={"username": "runner_b", "password": "pwB"}).headers["Location"])

            a.post("/actions/runner_active", data={**form, "active": "1"})
            self.assertIn(joint, a.get("/?tab=schedule").get_data(as_text=True))

    def test_settings_pages_save_only_their_own_fields_and_return_there(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc = make_service(tmp)
            svc.db.upsert_user("runner_a", "runner_a", "pwA", is_admin=True)
            c = create_app(service=svc).test_client()
            c.post("/login", data={"username": "runner_a", "password": "pwA"})
            page = c.get("/?tab=settings&section=watch").get_data(as_text=True)
            self.assertIn('<div class="set-page active" data-set-page="watch">', page)
            for key in ("training", "routes", "watch", "calendar", "weather", "services", "account", "admin"):
                self.assertIn(f'data-set-page="{key}"', page)
                self.assertIn(f"name='section' value='{key}'", page)

            base = {"athlete_id": "runner_a", "return_tab": "settings"}
            c.post("/actions/integrations", data={**base, "section": "services", "telegram_chat_id": "42"})
            resp = c.post("/actions/integrations", data={
                **base, "section": "calendar", "external_calendar_ics_url": "https://example.com/a.ics"})
            self.assertIn("tab=settings&section=calendar", resp.headers["Location"])
            ath = svc.db.get_athlete("runner_a")
            self.assertEqual((ath.telegram_chat_id, ath.external_calendar_ics_url), ("42", "https://example.com/a.ics"))

            # One runner left: the name is no longer needed
            self.assertIn("<span>Runner A</span>", page)
            c.post("/actions/runner_active", data={**base, "section": "admin", "runner_id": "runner_b", "active": "0"})
            self.assertNotIn("<span>Runner A</span>", c.get("/").get_data(as_text=True))

    def test_weekly_minimum_duration_applies_to_planned_days_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc = make_service(tmp)
            svc.db.upsert_user("runner_a", "runner_a", "pwA", is_admin=True)
            c = create_app(service=svc).test_client()
            c.post("/login", data={"username": "runner_a", "password": "pwA"})
            week = {f"min_min_{d}": "50" for d in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")}
            status = {f"day_status_{d}": "available" for d in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")}
            resp = c.post("/actions/preferences", data={
                "athlete_id": "runner_a", "section": "training", "runs_per_week": "2", "goal_type": "10k", **status, **week,
                "max_min_mon": "40"})
            self.assertIn("tab=settings&section=training", resp.headers["Location"])
            prefs = svc.db.get_athlete("runner_a").preferences
            self.assertEqual((prefs.min_minutes_by_day["mon"], prefs.max_minutes_by_day["mon"]), (40, 50))
            prefs_page = c.get("/?tab=settings&section=training").get_data(as_text=True)
            self.assertIn("name='min_min_tue' min='15' max='180' step='1' value='50'", prefs_page)

            overrides = {"w": svc.db.get_athlete("runner_a")}
            from engine.optimizer import TrajectoryOptimizer

            opt = MagicMock(race_date=None, overrides={}, match_map={}, day_cap_min={}, day_to_week={}, returning_from_break=False)
            opt.week_phases, opt.prefs, opt.snap.risk_band = [("base", "")], overrides["w"].preferences, "green"
            day = date(2027, 1, 5)  # Tuesday
            self.assertEqual(TrajectoryOptimizer.requested_min(opt, day), 50)
            opt.snap.risk_band = "red"
            self.assertEqual(TrajectoryOptimizer.requested_min(opt, day), 0)

            start = date.today()
            weeks = {}
            for w in svc.db.list_planned_workouts("runner_a", start_date=start):
                weeks.setdefault(w.scheduled_date.isocalendar()[:2], []).append(w)
            self.assertTrue(weeks)
            self.assertTrue(all(len(x) <= 2 for x in weeks.values()))  # a minimum doesn't add runs

    def test_map_tiles_go_through_our_server_and_are_cached(self) -> None:
        png = b"\x89PNG\r\n\x1a\n" + b"x" * 50
        with tempfile.TemporaryDirectory() as tmp:
            svc = make_service(tmp)
            svc.db.upsert_user("runner_a", "runner_a", "pwA", is_admin=True)
            c = create_app(service=svc).test_client()
            ok = MagicMock(status_code=200, content=png, headers={"Cache-Control": "max-age=1000", "ETag": '"a"'})
            with patch.object(svc.routing.tiles._session, "get", return_value=ok) as get:
                self.assertEqual(c.get("/tiles/13/4200/2700.png").status_code, 401)
                c.post("/login", data={"username": "runner_a", "password": "pwA"})
                for _ in range(2):
                    resp = c.get("/tiles/13/4200/2700.png")
                    self.assertEqual((resp.status_code, resp.data), (200, png))
                self.assertEqual(get.call_count, 1)
                sent = get.call_args[1]["headers"]
                self.assertIn("RunCoach", sent["User-Agent"])
                self.assertEqual(sent["Referer"], "http://127.0.0.1:8765/")
                for bad in ("13/9000/2700", "25/1/1", "0/0/1"):
                    self.assertEqual(c.get(f"/tiles/{bad}.png").status_code, 404)
                self.assertEqual(get.call_count, 1)

                # Expired: ask whether it changed, and keep the old image when the server is unreachable
                meta = next(svc.routing.tiles.cache_dir.glob("*.json"))
                meta.write_text('{"etag": "\\"a\\"", "expires": 0}')
                get.return_value = MagicMock(status_code=403, content=b"", headers={})
                self.assertEqual(c.get("/tiles/13/4200/2700.png").data, png)
                self.assertEqual(get.call_args[1]["headers"]["If-None-Match"], '"a"')
                get.return_value = MagicMock(status_code=304, content=b"", headers={"Cache-Control": "max-age=1000"})
                c.get("/tiles/13/4200/2700.png")
                calls = get.call_count
                c.get("/tiles/13/4200/2700.png")
                self.assertEqual(get.call_count, calls)

    def test_history_import_is_incremental_opt_in_and_can_be_wiped(self) -> None:
        track = [(52.0 + i * 0.0002, 5.0) for i in range(80)]
        runs = [
            {"activityId": i, "activityType": {"typeKey": "running"}, "startLatitude": 52.0,
             "startTimeLocal": f"{date.today() - timedelta(days=i)} 10:00:00"}
            for i in (1, 2, 3)
        ]
        runs.append({**runs[0], "activityId": 4, "activityType": {"typeKey": "cycling"}})
        runs.append({**runs[0], "activityId": 5, "startLatitude": None})
        with tempfile.TemporaryDirectory() as tmp:
            svc = make_service(tmp)
            with (
                patch.object(svc.garmin, "read_configured", return_value=True),
                patch.object(svc.garmin, "_get_json", return_value=runs),
                patch.object(svc.garmin, "_download_fit", return_value=b"fit") as download,
                patch("integrations.fit_streams.parse_fit_track", return_value=track),
                patch("integrations.garmin.time.sleep"),
            ):
                svc._import_history("runner_b")
                download.assert_not_called()  # off by default

                ath = svc.db.get_athlete("runner_b")
                ath.preferences.route_history = True
                svc.db.upsert_athlete(ath)
                svc._import_history("runner_b", limit=2)
                self.assertEqual(svc.db.last_sync_log("runner_b", "route_history")["status"], "partial")
                svc._import_history("runner_b", limit=2)
                self.assertEqual(download.call_count, 3)
                self.assertEqual(svc.db.last_sync_log("runner_b", "route_history")["status"], "ok")
                self.assertEqual(len(svc.db.list_run_tracks("runner_b")), 3)

                download.side_effect = GarminError("rate limit")
                svc.db.delete_run_tracks("runner_b")
                svc._import_history("runner_b")
                self.assertEqual(svc.db.last_sync_log("runner_b", "route_history")["status"], "error")
                self.assertFalse(svc.history_import_running("runner_b"))

            svc.db.save_run_track("runner_b", "7", date.today(), encode_polyline5(track))
            svc.db.upsert_user("runner_b", "runner_b", "pwB", is_admin=False)
            c = create_app(service=svc).test_client()
            c.post("/login", data={"username": "runner_b", "password": "pwB"})
            c.post("/actions/route_settings", data={"athlete_id": "runner_b", "op": "history_delete"})
            self.assertEqual(svc.db.list_run_tracks("runner_b"), [])
            self.assertFalse(svc.db.get_athlete("runner_b").preferences.route_history)


if __name__ == "__main__":
    unittest.main()
