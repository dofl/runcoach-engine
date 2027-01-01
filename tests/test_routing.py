"""Unit & API integration tests for the modular `routing/` service and pluggable exporters."""

from __future__ import annotations

import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

from config import Settings
from db import Database
from routing import (
    GeneratedRoute,
    RunGoExporter,
    build_gpx_xml,
    build_tcx_xml,
    build_turn_waypoints,
    encode_polyline5,
    offset_latlon,
)
from service import RunCoachService
from web.app import create_app


class RoutingCoreTests(unittest.TestCase):
    def test_polyline5_gpx_and_tcx_serialization(self) -> None:
        pts = [(52.09070, 5.12140), (52.09220, 5.12450), (52.09070, 5.12140)]
        enc = encode_polyline5(pts)
        self.assertIsInstance(enc, str)
        self.assertGreater(len(enc), 5)

        track = [{"Lat": p[0], "Lon": p[1], "Ele": 6.5} for p in pts]
        wps = [
            {"type": "start", "wLat": pts[0][0], "wLon": pts[0][1], "dist": 0, "trackIndex": 0},
            {"type": "turn", "Turn": "left", "Street1": "Maliebaan", "wLat": pts[1][0], "wLon": pts[1][1], "dist": 240, "trackIndex": 1},
            {"type": "end", "wLat": pts[2][0], "wLon": pts[2][1], "dist": 480, "trackIndex": 2},
        ]
        gpx = build_gpx_xml("Test Ronde", track, wps)
        self.assertIn("<gpx ", gpx)
        self.assertIn("left Maliebaan", gpx)
        self.assertIn("<trkpt ", gpx)

        tcx = build_tcx_xml("Test Ronde", track, wps)
        self.assertIn("<TrainingCenterDatabase ", tcx)
        self.assertIn("<CoursePoint>", tcx)
        self.assertIn("<PointType>Left</PointType>", tcx)
        self.assertIn("Linksaf Maliebaan", tcx)

    def test_turn_waypoints_filter_noise_and_smooth_chicanes(self) -> None:
        p0 = (52.09070, 5.12140)
        p1 = offset_latlon(p0[0], p0[1], 200.0, 0.0)
        p2 = offset_latlon(p1[0], p1[1], 200.0, 90.0)
        p3 = offset_latlon(p2[0], p2[1], 200.0, 180.0)
        pts = [
            p0,
            offset_latlon(p0[0], p0[1], 100.0, 0.0),
            p1,
            offset_latlon(p1[0], p1[1], 100.0, 90.0),
            p2,
            offset_latlon(p2[0], p2[1], 100.0, 180.0),
            p3,
        ]
        maneuvers = [
            {"type": 1, "begin_shape_index": 0, "street_names": ["Startstraat"]},
            {"type": 9, "begin_shape_index": 1, "street_names": ["Startstraat"]},
            {"type": 10, "begin_shape_index": 2, "street_names": ["Middenlaan"]},
            {"type": 10, "begin_shape_index": 4, "street_names": ["Zuidweg"]},
            {"type": 4, "begin_shape_index": 6, "street_names": []},
        ]
        wps = build_turn_waypoints(pts, maneuvers)
        self.assertEqual(wps[0]["type"], "start")
        self.assertEqual(wps[-1]["type"], "end")
        turns = [w for w in wps if w["type"] == "turn"]
        self.assertEqual(len(turns), 2)
        self.assertEqual(turns[0]["Turn"], "right")
        self.assertEqual(turns[0]["Street1"], "Middenlaan")
        self.assertGreater(turns[0]["angle"], 0)

        # Split crossing chicane (<55m opposite turns on same street) -> collapsed
        chicane_pts = [
            p0,
            offset_latlon(p0[0], p0[1], 100.0, 0.0),
            offset_latlon(p0[0], p0[1], 130.0, 12.0),
            offset_latlon(p0[0], p0[1], 165.0, 4.0),
            offset_latlon(p0[0], p0[1], 300.0, 2.0),
        ]
        chicane_maneuvers = [
            {"type": 1, "begin_shape_index": 0, "street_names": ["Parklaan"]},
            {"type": 10, "begin_shape_index": 1, "street_names": ["Parklaan"]},
            {"type": 15, "begin_shape_index": 2, "street_names": ["Parklaan"]},
            {"type": 4, "begin_shape_index": 4, "street_names": []},
        ]
        c_wps = build_turn_waypoints(chicane_pts, chicane_maneuvers)
        self.assertEqual(len([w for w in c_wps if w["type"] == "turn"]), 0)

        dense = [
            {"type": "start", "dist": 0},
            {"type": "turn", "Turn": "left", "Street1": "Parkeerhof", "dist": 100},
            {"type": "turn", "Turn": "right", "Street1": "Parkeerhof", "dist": 160},
            {"type": "turn", "Turn": "left", "Street1": "Parkeerhof", "dist": 220},
            {"type": "turn", "Turn": "right", "Street1": "Parkeerhof", "dist": 280},
            {"type": "end", "dist": 1000},
        ]


class RouteServiceAndApiTests(unittest.TestCase):
    def _sample_route(self, label: str = "Noord · 8,2 km", bearing: float = 0.0) -> GeneratedRoute:
        track = [
            {"Lat": 52.0907, "Lon": 5.1214, "Ele": 6.0},
            {"Lat": 52.1007, "Lon": 5.1314, "Ele": 7.0},
            {"Lat": 52.0907, "Lon": 5.1214, "Ele": 6.0},
        ]
        wps = [
            {"type": "start", "dist": 0.0, "trackIndex": 0, "wLat": 52.0907, "wLon": 5.1214, "angle": 0, "heading": 0, "continue": False},
            {"type": "turn", "Turn": "right", "Street1": "Singel", "Street2": "Singel", "dist": 4100.0, "trackIndex": 1, "wLat": 52.1007, "wLon": 5.1314, "angle": 90.0, "heading": 180.0, "continue": False},
            {"type": "end", "dist": 8200.0, "trackIndex": 2, "wLat": 52.0907, "wLon": 5.1214, "angle": 0, "heading": 0, "continue": False},
        ]
        return GeneratedRoute(
            label=label,
            compass_dir="Noord",
            bearing_deg=bearing,
            costing="bicycle",
            distance_m=8200.0,
            target_distance_m=8000.0,
            elevation_gain_m=12.0,
            quality_score=95.2,
            track=track,
            waypoints=wps,
            encoded_path=encode_polyline5([(p["Lat"], p["Lon"]) for p in track]),
            metrics={"diff_pct": 2.5, "busy_road_pct": 0.0, "paved_pct": 98.0, "turns_per_km": 2.8},
        )

    def _make_settings(self, db_path: Path, *, rungo_email: str = "", rungo_password: str = "") -> Settings:
        return Settings(
            db_path=db_path,
            timezone="Europe/Amsterdam",
            web_host="127.0.0.1",
            web_port=8765,
            public_base_url="http://127.0.0.1:8765",
            default_lat=52.0907,
            default_lon=5.1214,
            default_location_name="Utrecht",
            strava_client_id="",
            strava_client_secret="",
            telegram_bot_token="",
            telegram_allowed_chat_ids=(),
            sync_interval_minutes=15,
            agy_enabled=False,
            agy_bin="",
            agy_model="",
            agy_timeout_sec=30,
            rungo_email=rungo_email,
            rungo_password=rungo_password,
        )

    def test_db_workout_routes_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "test.db")
            db.seed_default_athletes()
            aid = db.list_athletes()[0].athlete_id
            d = date(2026, 12, 28)

            saved = db.replace_workout_routes(
                aid,
                d,
                [self._sample_route("Noord · 8,2 km", 0.0), self._sample_route("Oost · 8,3 km", 90.0)],
                52.0907,
                5.1214,
                "Utrecht",
            )
            self.assertEqual(len(saved), 2)
            self.assertTrue(saved[0]["is_selected"])
            self.assertFalse(saved[1]["is_selected"])

            db.select_workout_route(aid, d, saved[1]["route_id"])
            sel = db.get_selected_workout_route(aid, d)
            self.assertIsNotNone(sel)
            self.assertEqual(sel["route_id"], saved[1]["route_id"])

            db.set_workout_route_rungo(saved[1]["route_id"], "abc123", "https://routes.rungoapp.com/route/abc123")
            sel2 = db.get_workout_route(saved[1]["route_id"])
            self.assertEqual(sel2["rungo_route_id"], "abc123")
            self.assertEqual(db.list_recent_route_bearings(aid), [90.0])

    @patch("routing.exporters.requests.request")
    @patch("routing.exporters.requests.post")
    def test_rungo_exporter_push_and_reauth_on_209(self, mock_post: MagicMock, mock_req: MagicMock) -> None:
        login_resp = MagicMock(status_code=200)
        login_resp.json.return_value = {"objectId": "u1", "sessionToken": "tok1"}
        mock_post.return_value = login_resp

        r_209 = MagicMock(status_code=400, text='{"code":209,"error":"invalid session token"}')
        r_jf = MagicMock(status_code=201)
        r_jf.json.return_value = {"name": "a.json", "url": "https://s3/a.json"}
        r_gf = MagicMock(status_code=201)
        r_gf.json.return_value = {"name": "a.gpx", "url": "https://s3/a.gpx"}
        r_cr = MagicMock(status_code=201)
        r_cr.json.return_value = {"objectId": "rtXYZ"}
        mock_req.side_effect = [r_209, r_jf, r_gf, r_cr]

        exporter = RunGoExporter(email="test@example.com", password="secret")
        res = exporter.push(self._sample_route(), name="RC Zo 8,2 km", location="Utrecht")
        self.assertEqual(res.exporter_key, "rungo")
        self.assertEqual(res.external_id, "rtXYZ")
        self.assertEqual(res.url, "https://routes.rungoapp.com/route/rtXYZ")
        self.assertEqual(mock_post.call_count, 2)

    @patch.dict("os.environ", {"RUNCOACH_RUNGO_EMAIL": "", "RUNCOACH_RUNGO_PASSWORD": ""})
    @patch("routing.exporters.requests.post")
    def test_rungo_exporter_per_athlete_credentials_isolation(self, mock_post: MagicMock) -> None:
        r_a = MagicMock(status_code=200)
        r_a.json.return_value = {"objectId": "uidA", "sessionToken": "tokA"}
        r_b = MagicMock(status_code=200)
        r_b.json.return_value = {"objectId": "uidB", "sessionToken": "tokB"}
        mock_post.side_effect = [r_a, r_b]

        exporter = RunGoExporter(
            accounts={
                "runner_a": ("a@example.com", "pwA"),
                "runner_b": ("b@example.com", "pwB"),
            }
        )
        self.assertTrue(exporter.configured_for("runner_a"))
        self.assertTrue(exporter.configured_for("runner_b"))
        self.assertFalse(exporter.configured_for("runner_c"))

        uid_a, tok_a = exporter.login(athlete_id="runner_a")
        uid_b, tok_b = exporter.login(athlete_id="runner_b")
        self.assertEqual((uid_a, tok_a), ("uidA", "tokA"))
        self.assertEqual((uid_b, tok_b), ("uidB", "tokB"))
        # Cached on subsequent calls without extra HTTP login
        self.assertEqual(exporter.login(athlete_id="runner_a"), ("uidA", "tokA"))
        self.assertEqual(mock_post.call_count, 2)

    def test_rungo_is_strictly_optional_per_athlete_and_api_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "web_routes.db"
            settings = self._make_settings(db_path, rungo_email="opt@example.com", rungo_password="pw")
            svc = RunCoachService(db=Database(db_path), settings=settings)
            svc.db.upsert_user("runner_a", "runner_a", "pwA", is_admin=True)
            svc.db.upsert_user("runner_b", "runner_b", "pwB", is_admin=False)

            # runner_b (Garmin) has rungo_enabled=False by default; runner_a (Apple Watch) opts in
            a_ath = svc.db.get_athlete("runner_a")
            b_ath = svc.db.get_athlete("runner_b")
            self.assertFalse(svc.routing.is_rungo_enabled_for(b_ath))
            self.assertEqual([e.key for e in svc.routing.available_exporters(b_ath)], ["gpx", "tcx"])

            a_ath.preferences.rungo_enabled = True
            svc.db.upsert_athlete(a_ath)
            self.assertTrue(svc.routing.is_rungo_enabled_for(a_ath))
            self.assertEqual([e.key for e in svc.routing.available_exporters(a_ath)], ["gpx", "tcx", "rungo"])

            d = date.today()
            svc.db.replace_workout_routes(
                "runner_b",
                d,
                [self._sample_route("Noord · 8,2 km", 0.0), self._sample_route("Oost · 8,3 km", 90.0)],
                52.0907,
                5.1214,
                "Utrecht",
            )
            app = create_app(service=svc)
            c = app.test_client()

            # Unauthenticated -> 401
            self.assertEqual(c.get(f"/api/athletes/runner_b/routes/{d.isoformat()}").status_code, 401)

            # Login as runner_b (Garmin user without RunGo opt-in)
            self.assertEqual(c.post("/login", data={"username": "runner_b", "password": "pwB"}).status_code, 303)

            # Cross-athlete access -> 403
            self.assertEqual(c.get(f"/api/athletes/runner_a/routes/{d.isoformat()}").status_code, 403)

            # Exporters endpoint lists ONLY gpx & tcx (RunGo hidden when not opted in!)
            r_exp = c.get("/api/athletes/runner_b/routes/exporters")
            self.assertEqual(r_exp.status_code, 200)
            self.assertEqual([e["key"] for e in r_exp.get_json()["exporters"]], ["gpx", "tcx"])

            # Pushing to RunGo while opted out returns clean 400
            r_push_denied = c.post(
                "/api/routes/push",
                json={"athlete_id": "runner_b", "date": d.isoformat(), "exporter": "rungo"},
            )
            self.assertEqual(r_push_denied.status_code, 400)

            # Own routes GET -> 200 with rungo_enabled=False
            r_list = c.get(f"/api/athletes/runner_b/routes/{d.isoformat()}")
            self.assertEqual(r_list.status_code, 200)
            payload = r_list.get_json()
            self.assertFalse(payload["rungo_enabled"])
            self.assertEqual(len(payload["routes"]), 2)
            r2_id = payload["routes"][1]["route_id"]

            # Select route #2
            r_sel = c.post(
                "/api/routes/select",
                json={"athlete_id": "runner_b", "date": d.isoformat(), "route_id": r2_id},
            )
            self.assertEqual(r_sel.status_code, 200)
            self.assertTrue(any(r["route_id"] == r2_id and r["is_selected"] for r in r_sel.get_json()["routes"]))

            # Toggle favorite
            r_fav = c.post(
                "/api/routes/favorite",
                json={"athlete_id": "runner_b", "date": d.isoformat(), "route_id": r2_id},
            )
            self.assertEqual(r_fav.status_code, 200)
            self.assertTrue(r_fav.get_json()["is_favorite"])

            # Download GPX & TCX
            r_gpx = c.get(f"/api/athletes/runner_b/routes/{d.isoformat()}/route.gpx")
            self.assertEqual(r_gpx.status_code, 200)
            self.assertIn(b"<gpx ", r_gpx.data)

            r_tcx = c.get(f"/api/athletes/runner_b/routes/{d.isoformat()}/route.tcx")
            self.assertEqual(r_tcx.status_code, 200)
            self.assertIn(b"<CoursePoint>", r_tcx.data)

    def test_generate_rejects_a_malformed_number(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "numbers.db"
            svc = RunCoachService(db=Database(db_path), settings=self._make_settings(db_path))
            svc.db.upsert_user("runner_b", "runner_b", "pwB", is_admin=False)
            c = create_app(service=svc).test_client()
            c.post("/login", data={"username": "runner_b", "password": "pwB"})
            body = {"athlete_id": "runner_b", "date": date.today().isoformat()}
            for key in ("preferred_bearing", "distance_m", "start_lat", "start_lon"):
                for value in ("x", [1]):
                    with self.subTest(key=key, value=value):
                        resp = c.post("/api/routes/generate", json={**body, key: value})
                        self.assertEqual((resp.status_code, resp.get_json()), (400, {"error": "invalid_number"}))

    def test_garmin_course_exporter_push_and_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "garmin_routes.db"
            settings = self._make_settings(db_path)
            svc = RunCoachService(db=Database(db_path), settings=settings)
            svc.db.upsert_user("runner_b", "runner_b", "pwB", is_admin=False)
            ath = svc.db.get_athlete("runner_b")
            self.assertEqual(ath.watch_platform, "garmin")

            # Not available until Garmin Connect push tokens are configured
            self.assertFalse(svc.routing.is_garmin_enabled_for(ath))

            d = date.today()
            saved = svc.db.replace_workout_routes(
                "runner_b",
                d,
                [self._sample_route("Zuid · 8,2 km", 180.0), self._sample_route("West · 8,3 km", 270.0)],
                52.0907,
                5.1214,
                "Utrecht",
            )
            with (
                patch.object(svc.garmin, "push_library_available", return_value=True),
                patch.object(svc.garmin, "push_configured", return_value=True),
                patch.object(
                    svc.garmin,
                    "upload_course",
                    side_effect=[
                        ("9001", "https://connect.garmin.com/modern/course/9001"),
                        ("9002", "https://connect.garmin.com/modern/course/9002"),
                    ],
                ) as mock_up,
                patch.object(svc.garmin, "delete_course", return_value=True) as mock_del,
            ):
                self.assertTrue(svc.routing.is_garmin_enabled_for(ath))
                self.assertEqual([e.key for e in svc.routing.available_exporters(ath)], ["gpx", "tcx", "garmin"])

                # Push route #1 via API
                app = create_app(service=svc)
                c = app.test_client()
                c.post("/login", data={"username": "runner_b", "password": "pwB"})
                r1 = c.post(
                    "/api/routes/push",
                    json={"athlete_id": "runner_b", "date": d.isoformat(), "route_id": saved[0]["route_id"], "exporter": "garmin"},
                )
                self.assertEqual(r1.status_code, 200)
                body1 = r1.get_json()
                self.assertEqual(body1["garmin_course_id"], "9001")
                self.assertEqual(body1["garmin_course_url"], "https://connect.garmin.com/modern/course/9001")
                self.assertTrue(body1["garmin_enabled"])
                self.assertEqual(mock_up.call_count, 1)

                # Idempotent re-push of route #1 does not re-upload
                r1_dup = c.post(
                    "/api/routes/push",
                    json={"athlete_id": "runner_b", "date": d.isoformat(), "route_id": saved[0]["route_id"], "exporter": "garmin"},
                )
                self.assertEqual(r1_dup.status_code, 200)
                self.assertEqual(mock_up.call_count, 1)

                # Pushing route #2 cleans up non-favorite course 9001 and uploads 9002
                r2 = c.post(
                    "/api/routes/push",
                    json={"athlete_id": "runner_b", "date": d.isoformat(), "route_id": saved[1]["route_id"], "exporter": "garmin"},
                )
                self.assertEqual(r2.status_code, 200)
                self.assertEqual(r2.get_json()["garmin_course_id"], "9002")
                mock_del.assert_called_once()
                self.assertEqual(mock_del.call_args[0][1], "9001")

    def test_evening_route_push_is_opt_in_idempotent_and_follows_new_selection(self) -> None:
        from datetime import timedelta

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "evening.db"
            svc = RunCoachService(db=Database(db_path), settings=self._make_settings(db_path))
            svc.db.upsert_user("runner_b", "runner_b", "pwB", is_admin=False)
            svc.recalculate_plan("runner_b", fetch_weather=False, sync_external_calendar=False, push_to_watch=False)
            today = date.today()
            planned = svc.db.list_planned_workouts("runner_b", start_date=today + timedelta(days=1))
            w = next(x for x in planned if x.status == "planned")
            for other in planned:
                if other.scheduled_date != w.scheduled_date:
                    svc.db.update_workout_status("runner_b", other.scheduled_date, "skipped")
            routes = [self._sample_route("Zuid · 8,2 km", 180.0), self._sample_route("West · 8,3 km", 270.0)]
            for r in routes:
                r.target_distance_m = float(w.estimated_distance_m)
            saved = svc.db.replace_workout_routes("runner_b", w.scheduled_date, routes, 52.09, 5.12, "Utrecht")
            old = svc.db.replace_workout_routes("runner_b", today, [self._sample_route("Vandaag · 8,2 km")], 52.09, 5.12, "Utrecht")[0]
            svc.db.set_workout_route_garmin(old["route_id"], "7000", "https://connect.garmin.com/modern/course/7000")
            ids = iter(range(9001, 9010))
            with (
                patch.object(svc.garmin, "push_library_available", return_value=True),
                patch.object(svc.garmin, "push_configured", return_value=True),
                patch.object(svc.garmin, "upload_course", side_effect=lambda *a, **k: (str(n := next(ids)), f"https://x/{n}")) as up,
                patch.object(svc.garmin, "delete_course", return_value=True) as delete,
            ):
                self.assertEqual(svc.routing.push_route_window(), {})  # off by default
                up.assert_not_called()

                ath = svc.db.get_athlete("runner_b")
                ath.preferences.rungo_auto_push = True
                svc.db.upsert_athlete(ath)
                self.assertEqual(svc.routing.push_route_window(), {"runner_b": [w.scheduled_date]})
                svc.routing.push_route_window()
                self.assertEqual(up.call_count, 1)
                delete.assert_not_called()  # today's course is still in use the evening before

                c = create_app(service=svc).test_client()
                c.post("/login", data={"username": "runner_b", "password": "pwB"})
                body = {"athlete_id": "runner_b", "date": w.scheduled_date.isoformat(), "route_id": saved[1]["route_id"]}
                self.assertEqual(c.post("/api/routes/select", json=body).status_code, 200)
                self.assertEqual(delete.call_args[0][1], "9001")
                self.assertEqual(svc.db.get_selected_workout_route("runner_b", w.scheduled_date)["garmin_course_id"], "9002")

                # A Garmin failure is logged and does not stop the job
                svc.db.clear_workout_route_garmin(saved[1]["route_id"])
                up.side_effect = RuntimeError("offline")
                self.assertEqual(svc.routing.push_route_window(), {})
                self.assertEqual(svc.db.last_sync_log("runner_b", "garmin_push")["status"], "error")

    def test_garmin_past_course_cleanup_is_strictly_opt_in_and_preserves_favorites(self) -> None:
        from datetime import timedelta

        from models import PlannedWorkout

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "garmin_cleanup.db"
            settings = self._make_settings(db_path)
            svc = RunCoachService(db=Database(db_path), settings=settings)
            ath = svc.db.get_athlete("runner_b")
            # Default MUST be False so upgrading users never unexpectedly lose courses
            self.assertFalse(ath.preferences.garmin_cleanup_old_courses)

            today = date.today()
            yesterday = today - timedelta(days=1)
            two_days_ago = today - timedelta(days=2)
            tomorrow = today + timedelta(days=1)

            r_old = svc.db.replace_workout_routes("runner_b", yesterday, [self._sample_route("Oud · 6,0 km")], 52.09, 5.12, "Utrecht")[0]
            svc.db.set_workout_route_garmin(r_old["route_id"], "7001", "https://connect.garmin.com/modern/course/7001")

            r_fav = svc.db.replace_workout_routes("runner_b", two_days_ago, [self._sample_route("Fav · 7,0 km")], 52.09, 5.12, "Utrecht")[0]
            svc.db.set_workout_route_garmin(r_fav["route_id"], "7002", "https://connect.garmin.com/modern/course/7002")
            svc.db.toggle_workout_route_favorite(r_fav["route_id"])

            r_fut = svc.db.replace_workout_routes("runner_b", tomorrow, [self._sample_route("Morgen · 8,0 km")], 52.09, 5.12, "Utrecht")[0]
            svc.db.set_workout_route_garmin(r_fut["route_id"], "7003", "https://connect.garmin.com/modern/course/7003")

            r_today = svc.db.replace_workout_routes("runner_b", today, [self._sample_route("Vandaag · 8,2 km")], 52.09, 5.12, "Utrecht")[0]

            with (
                patch.object(svc.garmin, "push_library_available", return_value=True),
                patch.object(svc.garmin, "push_configured", return_value=True),
                patch.object(svc.garmin, "upload_course", return_value=("7004", "https://connect.garmin.com/modern/course/7004")),
                patch.object(svc.garmin, "delete_course", return_value=True) as mock_del,
            ):
                # 1. With default False: pushing today's route MUST NOT delete yesterday's course 7001
                svc.routing.push_route("runner_b", today, exporter_key="garmin", route_id=r_today["route_id"])
                mock_del.assert_not_called()

                # 2. Opt in: cleanup deletes ONLY past non-favorite 7001; preserves favorite 7002 & future 7003
                ath = svc.db.get_athlete("runner_b")
                ath.preferences.garmin_cleanup_old_courses = ath.preferences.rungo_auto_push = True
                svc.db.upsert_athlete(ath)
                svc.db.upsert_planned_workout(PlannedWorkout(
                    workout_id="w-next", athlete_id="runner_b", scheduled_date=tomorrow, workout_type="EASY_RUN",
                    title="Duurloop", total_duration_sec=2700, estimated_distance_m=8000.0, estimated_load=40.0,
                    estimated_mech_load=40.0, intensity_bucket="easy", phase="base", steps=[], reasoning="",
                ))

                def delete_unneeded(athlete, judge, on_deleted) -> int:
                    listed = {"7001", "7002", "7003", "7004"}
                    deletable = judge(listed)
                    gone = [cid for cid in sorted(listed) if deletable(cid, "Koers")]
                    for cid in gone:
                        svc.garmin.delete_course(athlete, cid)
                        on_deleted(cid, "Koers")
                    return len(gone)

                with patch.object(svc.garmin, "delete_unneeded_courses", side_effect=delete_unneeded):
                    removed = svc.routing.cleanup_garmin_courses(ath)
                self.assertEqual(removed, 1)
                mock_del.assert_called_once()
                self.assertEqual(mock_del.call_args[0][1], "7001")
                self.assertEqual(svc.db.get_workout_route(r_old["route_id"])["garmin_course_id"], "")
                self.assertEqual(svc.db.get_workout_route(r_fav["route_id"])["garmin_course_id"], "7002")
                self.assertEqual(svc.db.get_workout_route(r_fut["route_id"])["garmin_course_id"], "7003")

    def test_joint_route_stitching_and_non_overlapping_solo_selection(self) -> None:
        import math

        from routing.geometry import offset_latlon
        from routing.joint import build_joint_route_pair, pick_best_solo_extension

        def _make_loop(bearing: float, dist_m: float, compass: str, street: str) -> GeneratedRoute:
            # Build a realistic 16-point closed loop in direction `bearing`
            start = (52.0907, 5.1214)
            r = dist_m / (2.0 * math.pi)
            center = offset_latlon(start[0], start[1], r, bearing)
            pts: list[tuple[float, float]] = [start]
            for k in range(1, 16):
                ang = (bearing + 180.0 + k * (360.0 / 16.0)) % 360.0
                pts.append(offset_latlon(center[0], center[1], r, ang))
            pts.append(start)
            track = [{"Lat": round(p[0], 6), "Lon": round(p[1], 6), "Ele": 10.0} for p in pts]
            wps = [
                {"type": "start", "dist": 0.0, "trackIndex": 0, "wLat": pts[0][0], "wLon": pts[0][1], "angle": 0, "heading": 0, "continue": False},
                {"type": "turn", "Turn": "right", "Street1": street, "Street2": street, "dist": round(dist_m * 0.25, 1), "trackIndex": 4, "wLat": pts[4][0], "wLon": pts[4][1], "angle": 85.0, "heading": bearing, "continue": False},
                {"type": "turn", "Turn": "right", "Street1": street, "Street2": street, "dist": round(dist_m * 0.75, 1), "trackIndex": 12, "wLat": pts[12][0], "wLon": pts[12][1], "angle": 85.0, "heading": (bearing + 180) % 360, "continue": False},
                {"type": "end", "dist": dist_m, "trackIndex": len(pts) - 1, "wLat": pts[-1][0], "wLon": pts[-1][1], "angle": 0, "heading": 0, "continue": False},
            ]
            return GeneratedRoute(
                label=f"{compass} · {dist_m/1000:.1f} km",
                compass_dir=compass,
                bearing_deg=bearing,
                costing="bicycle",
                distance_m=dist_m,
                target_distance_m=dist_m,
                elevation_gain_m=15.0,
                quality_score=88.0,
                track=track,
                waypoints=wps,
                encoded_path=encode_polyline5(pts),
                metrics={"diff_pct": 1.0, "busy_road_pct": 0.0, "rural_pct": 75.0, "paved_pct": 95.0, "turns_per_km": 1.5},
            )

        shared = _make_loop(225.0, 5200.0, "Zuidwest", "Buitenweg")
        solo_same = _make_loop(225.0, 4100.0, "Zuidwest", "Buitenweg")
        solo_opp = _make_loop(45.0, 4100.0, "Noordoost", "Boslaan")

        chosen = pick_best_solo_extension(shared, [solo_same, solo_opp], target_total_m=9150.0)
        self.assertIsNotNone(chosen)
        self.assertEqual(chosen.compass_dir, "Noordoost")

        short_rt, long_rt = build_joint_route_pair(
            shared,
            chosen,
            short_athlete_name="Partner B",
            long_athlete_name="Runner A",
            long_target_distance_m=9150.0,
        )
        # Shorter runner gets exact shared loop with joint metadata
        self.assertEqual(short_rt.metrics["joint"]["role"], "shared_only")
        self.assertEqual(len(short_rt.track), len(shared.track))

        # Longer runner starts with the EXACT same track points as shorter runner, then continues solo!
        split_idx = long_rt.metrics["joint"]["split_track_index"]
        self.assertEqual(long_rt.metrics["joint"]["role"], "shared_plus_solo")
        self.assertEqual(split_idx, len(short_rt.track) - 1)
        self.assertEqual(long_rt.track[: split_idx + 1], short_rt.track)
        self.assertGreater(long_rt.distance_m, 8800.0)
        self.assertGreater(long_rt.metrics["joint"]["solo_distance_m"], 3500.0)

        # Waypoints must be monotonically ordered and contain a joint_split transition cue
        dists = [float(w["dist"]) for w in long_rt.waypoints]
        self.assertEqual(dists, sorted(dists))
        split_cues = [w for w in long_rt.waypoints if w.get("joint_split")]
        self.assertEqual(len(split_cues), 1)
        self.assertEqual(split_cues[0]["trackIndex"], split_idx)

        # GPX & TCX export cleanly on figure-8 stitched route
        self.assertIn("<gpx ", build_gpx_xml("Joint", long_rt.track, long_rt.waypoints))
        self.assertIn("<CoursePoint>", build_tcx_xml("Joint", long_rt.track, long_rt.waypoints))

    def test_route_service_joint_run_syncs_generation_and_selection(self) -> None:
        from models import PlannedWorkout
        from web.components.route_card import serialize_route_for_ui

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "joint_routes.db"
            settings = self._make_settings(db_path)
            svc = RunCoachService(db=Database(db_path), settings=settings)
            svc.db.upsert_user("runner_a", "runner_a", "pwA", is_admin=True)
            svc.db.upsert_user("runner_b", "runner_b", "pwB", is_admin=False)

            d = date.today()
            svc.db.upsert_planned_workout(
                PlannedWorkout(
                    workout_id="w-a",
                    athlete_id="runner_a",
                    scheduled_date=d,
                    workout_type="LONG_RUN",
                    title="Samenloop met Runner B: Easy Duurloop (57 min · +25m solo)",
                    total_duration_sec=57 * 60,
                    estimated_distance_m=9200.0,
                    estimated_load=65.0,
                    estimated_mech_load=60.0,
                    intensity_bucket="easy",
                    phase="build",
                    steps=[],
                    reasoning="Samenloopdag test",
                )
            )
            svc.db.upsert_planned_workout(
                PlannedWorkout(
                    workout_id="w-b",
                    athlete_id="runner_b",
                    scheduled_date=d,
                    workout_type="EASY_RUN",
                    title="Samenloop met Runner A: Easy Duurloop",
                    total_duration_sec=35 * 60,
                    estimated_distance_m=5000.0,
                    estimated_load=35.0,
                    estimated_mech_load=32.0,
                    intensity_bucket="easy",
                    phase="build",
                    steps=[],
                    reasoning="Samenloopdag test",
                )
            )
            svc.db.set_joint_run_day(d, "runner_a", "runner_b")

            def _fake_gen(target_distance_m, kind, count=3, **kwargs):
                out = []
                bearings = [45.0, 135.0, 225.0, 315.0, 0.0, 180.0]
                compasses = ["Noordoost", "Zuidoost", "Zuidwest", "Noordwest", "Noord", "Zuid"]
                for i in range(count):
                    b = bearings[i % len(bearings)]
                    c = compasses[i % len(compasses)]
                    rt = self._sample_route(f"{c} · {target_distance_m/1000:.1f} km", bearing=b)
                    rt.compass_dir = c
                    rt.distance_m = round(target_distance_m * 1.02, 1)
                    rt.target_distance_m = round(target_distance_m, 1)
                    out.append(rt)
                return out

            session = MagicMock()
            session.loops.side_effect = _fake_gen
            session.branch.return_value = None
            session.dark = False
            with patch.object(svc.routing.planner, "session", return_value=session):
                a_routes = svc.routing.generate_for_workout("runner_a", d, count=3)

            b_routes = svc.db.list_workout_routes("runner_b", d)
            self.assertEqual(len(a_routes), 3)
            self.assertEqual(len(b_routes), 3)
            # Runner A (longer) has figure-8 shared_plus_solo; Runner B (shorter) has shared_only
            self.assertEqual(a_routes[0]["metrics"]["joint"]["role"], "shared_plus_solo")
            self.assertEqual(b_routes[0]["metrics"]["joint"]["role"], "shared_only")
            self.assertEqual(a_routes[0]["metrics"]["joint"]["partner_route_id"], b_routes[0]["route_id"])
            self.assertEqual(b_routes[0]["metrics"]["joint"]["partner_route_id"], a_routes[0]["route_id"])

            # UI serialization preserves split_coord_index cleanly
            ui_a = serialize_route_for_ui(a_routes[0])
            self.assertIsNotNone(ui_a["joint"])
            self.assertIsInstance(ui_a["joint"]["split_coord_index"], int)

            # Selecting option 2 for Runner A automatically selects option 2 for Runner B!
            svc.routing.select_route("runner_a", d, a_routes[1]["route_id"])
            sel_a = svc.db.get_selected_workout_route("runner_a", d)
            sel_b = svc.db.get_selected_workout_route("runner_b", d)
            self.assertEqual(sel_a["route_id"], a_routes[1]["route_id"])
            self.assertEqual(sel_b["route_id"], b_routes[1]["route_id"])

            # ensure_route_for_date for Runner B reuses already-linked joint route without regenerating
            with patch.object(svc.routing.planner, "session") as mock_gen:
                ensured_b = svc.routing.ensure_route_for_date("runner_b", d)
                mock_gen.assert_not_called()
                self.assertEqual(ensured_b["route_id"], b_routes[1]["route_id"])

    def test_joint_branch_out_splits_before_home_without_passing_home_twice(self) -> None:
        import math
        from routing.geometry import haversine_m, offset_latlon
        from routing.joint import build_joint_route_pair, find_branch_split_point

        start = (52.0907, 5.1214)
        r = 5000.0 / (2.0 * math.pi)
        center = offset_latlon(start[0], start[1], r, 225.0)
        pts = [start] + [
            offset_latlon(center[0], center[1], r, (225.0 + 180.0 + k * (360.0 / 24.0)) % 360.0)
            for k in range(1, 24)
        ] + [start]
        sh_track = [{"Lat": round(p[0], 6), "Lon": round(p[1], 6), "Ele": 10.0} for p in pts]
        shared = GeneratedRoute(
            label="Zuidwest · 5,0 km",
            compass_dir="Zuidwest",
            bearing_deg=225.0,
            costing="bicycle",
            distance_m=5000.0,
            target_distance_m=4900.0,
            elevation_gain_m=10.0,
            quality_score=86.0,
            track=sh_track,
            waypoints=[
                {"type": "start", "dist": 0.0, "trackIndex": 0, "wLat": pts[0][0], "wLon": pts[0][1], "angle": 0, "heading": 0, "continue": False},
                {"type": "turn", "Turn": "right", "Street1": "Buitenweg", "dist": 2500.0, "trackIndex": 12, "wLat": pts[12][0], "wLon": pts[12][1], "angle": 80.0, "heading": 180.0, "continue": False},
                {"type": "turn", "Turn": "left", "Street1": "Thuisstraat", "dist": 4700.0, "trackIndex": 23, "wLat": pts[23][0], "wLon": pts[23][1], "angle": -75.0, "heading": 45.0, "continue": False},
                {"type": "end", "dist": 5000.0, "trackIndex": 24, "wLat": pts[-1][0], "wLon": pts[-1][1], "angle": 0, "heading": 0, "continue": False},
            ],
            encoded_path=encode_polyline5(pts),
            metrics={"rural_pct": 70.0, "busy_road_pct": 0.0, "paved_pct": 100.0},
        )
        s_idx, s_pt, s_dist, _ = find_branch_split_point(shared, target_split_m=4200.0)
        self.assertGreaterEqual(haversine_m(s_pt, start), 220.0)
        self.assertLess(s_idx, len(sh_track) - 1)

        # Build branch extension from P_split -> outward NE -> Home
        via1 = offset_latlon(start[0], start[1], 1300.0, 20.0)
        via2 = offset_latlon(start[0], start[1], 1300.0, 80.0)
        ext_pts = [s_pt, via1, via2, start]
        ext = GeneratedRoute(
            label="Noordoost · 4,8 km",
            compass_dir="Noordoost",
            bearing_deg=50.0,
            costing="bicycle",
            distance_m=4800.0,
            target_distance_m=4800.0,
            elevation_gain_m=12.0,
            quality_score=85.0,
            track=[{"Lat": round(p[0], 6), "Lon": round(p[1], 6), "Ele": 10.0} for p in ext_pts],
            waypoints=[
                {"type": "start", "dist": 0.0, "trackIndex": 0, "wLat": ext_pts[0][0], "wLon": ext_pts[0][1], "angle": 0, "heading": 0, "continue": False},
                {"type": "turn", "Turn": "right", "Street1": "Boslaan", "dist": 1800.0, "trackIndex": 1, "wLat": ext_pts[1][0], "wLon": ext_pts[1][1], "angle": 75.0, "heading": 90.0, "continue": False},
                {"type": "end", "dist": 4800.0, "trackIndex": 3, "wLat": ext_pts[-1][0], "wLon": ext_pts[-1][1], "angle": 0, "heading": 0, "continue": False},
            ],
            encoded_path=encode_polyline5(ext_pts),
            metrics={"rural_pct": 75.0, "busy_road_pct": 0.0, "paved_pct": 100.0},
        )
        sh_rt, lg_rt = build_joint_route_pair(
            shared,
            ext,
            short_athlete_name="Partner B",
            long_athlete_name="Runner A",
            long_target_distance_m=9000.0,
            split_index_on_shared=s_idx,
        )
        self.assertEqual(sh_rt.metrics["joint"]["mode"], "branch")
        self.assertEqual(lg_rt.metrics["joint"]["mode"], "branch")
        self.assertEqual(lg_rt.track[: s_idx + 1], sh_track[: s_idx + 1])
        # Cooldown cue after P_split ("Thuisstraat") must NOT appear in Runner A's stitched cues
        streets = [w.get("Street1", "") for w in lg_rt.waypoints if w.get("type") == "turn"]
        self.assertNotIn("Thuisstraat", streets)
        self.assertIn("Boslaan", streets)
        # Shorter runner also receives split_track_index & cooldown_distance_m for their own map!
        self.assertEqual(sh_rt.metrics["joint"]["split_track_index"], s_idx)
        self.assertGreater(sh_rt.metrics["joint"]["cooldown_distance_m"], 0.0)
        self.assertLess(sh_rt.metrics["joint"]["shared_distance_m"], sh_rt.distance_m)

    def test_same_direction_split_turn_collapse_and_favorite_replace_selection(self) -> None:
        from routing.geometry import offset_latlon
        from routing.turns import _smooth_waypoint_chicanes, build_turn_waypoints
        from routing.exporters import build_tcx_xml

        # Two consecutive same-direction left turns 15 m apart on the same street -> merged into 1 cue!
        p0 = (52.0907, 5.1214)
        p1 = offset_latlon(p0[0], p0[1], 120.0, 0.0)
        p2 = offset_latlon(p1[0], p1[1], 15.0, 315.0)
        p3 = offset_latlon(p2[0], p2[1], 160.0, 270.0)
        pts = [p0, p1, p2, p3]
        maneuvers = [
            {"type": 1, "begin_shape_index": 0, "street_names": ["Startstraat"]},
            {"type": 15, "begin_shape_index": 1, "street_names": ["Vloeieindseweg"]},
            {"type": 15, "begin_shape_index": 2, "street_names": ["Vloeieindseweg"]},
            {"type": 4, "begin_shape_index": 3, "street_names": []},
        ]
        wps = build_turn_waypoints(pts, maneuvers)
        turns = [w for w in wps if w.get("type") == "turn"]
        self.assertEqual(len(turns), 1)
        self.assertEqual(turns[0]["Turn"], "left")
        self.assertEqual(turns[0]["Street1"], "Vloeieindseweg")

        # Joint split waypoint is NEVER swallowed by chicane smoothing and gets explicit TCX label
        split_wps = [
            {"type": "start", "dist": 0.0, "trackIndex": 0, "wLat": p0[0], "wLon": p0[1], "angle": 0, "heading": 0},
            {"type": "turn", "Turn": "left", "Street1": "Solo vervolg", "dist": 120.0, "trackIndex": 1, "wLat": p1[0], "wLon": p1[1], "angle": -70.0, "heading": 290.0, "joint_split": True},
            {"type": "turn", "Turn": "right", "Street1": "Solo vervolg", "dist": 135.0, "trackIndex": 2, "wLat": p2[0], "wLon": p2[1], "angle": 70.0, "heading": 0.0},
            {"type": "end", "dist": 295.0, "trackIndex": 3, "wLat": p3[0], "wLon": p3[1], "angle": 0, "heading": 0},
        ]
        cum = [0.0, 120.0, 135.0, 295.0]
        smoothed = _smooth_waypoint_chicanes(split_wps, pts, cum)
        self.assertTrue(any(w.get("joint_split") for w in smoothed))
        tcx = build_tcx_xml("Joint", [{"Lat": p[0], "Lon": p[1], "Ele": 10.0} for p in pts], split_wps)
        self.assertIn("Splitsing samenloop", tcx)

        # Favorite + replace_workout_routes MUST leave exactly one is_selected=True route
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "fav_sel.db")
            db.seed_default_athletes()
            aid = db.list_athletes()[0].athlete_id
            d = date(2026, 12, 30)
            first = db.replace_workout_routes(aid, d, [self._sample_route("Noord · 8,2 km", 0.0)], 52.09, 5.12, "Utrecht")
            db.toggle_workout_route_favorite(first[0]["route_id"])
            second = db.replace_workout_routes(aid, d, [self._sample_route("Oost · 8,3 km", 90.0)], 52.09, 5.12, "Utrecht")
            selected_rows = [r for r in second if r["is_selected"]]
            self.assertEqual(len(selected_rows), 1)
            self.assertEqual(selected_rows[0]["label"], "Oost · 8,3 km")

    def test_day_sheet_preserves_joint_run_and_block_detaches_partner(self) -> None:
        from datetime import timedelta

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "joint_ui.db"
            settings = self._make_settings(db_path)
            svc = RunCoachService(db=Database(db_path), settings=settings)
            svc.db.upsert_user("runner_a", "runner_a", "pwA", is_admin=True)
            svc.db.upsert_user("runner_b", "runner_b", "pwB", is_admin=False)

            d = date.today() + timedelta(days=2)
            svc.set_joint_run_day("runner_a", "runner_b", d, enabled=True, push_to_watch=False)
            self.assertEqual(svc.db.get_joint_partner_for_date("runner_a", d), "runner_b")

            app = create_app(service=svc)
            c = app.test_client()
            c.post("/login", data={"username": "runner_a", "password": "pwA"})

            # 1. Dashboard day_sheet HTML contains joint_run checkbox AND has_joint_toggle
            dash = c.get("/?athlete=runner_a&tab=plan").data.decode("utf-8")
            self.assertIn('name="has_joint_toggle"', dash)
            self.assertIn('name="joint_run"', dash)

            # 2. Submitting save_day_settings WITHOUT has_joint_toggle must NOT silently delete the Joint Run!
            r_save = c.post(
                "/actions/day_quick_edit",
                data={
                    "athlete_id": "runner_a",
                    "target_date": d.isoformat(),
                    "return_tab": "plan",
                    "day_op": "save_day_settings",
                    "run_setting": "preferred",
                    "max_minutes": "45",
                    "workout_focus": "auto",
                },
            )
            self.assertEqual(r_save.status_code, 303)
            self.assertEqual(svc.db.get_joint_partner_for_date("runner_a", d), "runner_b")

            # 3. Blocking the Joint Run day via service cleanly detaches partner so no ghost joint workout remains
            svc.block_day("runner_a", d, reason="Test blokkeren")
            self.assertIsNone(svc.db.get_joint_partner_for_date("runner_a", d))
            self.assertIsNone(svc.db.get_joint_partner_for_date("runner_b", d))

    def test_pace_weighted_split_and_strides_joint_preservation(self) -> None:
        from engine.joint_run import align_joint_workout_pair
        from engine.workouts import build_workout
        from routing.joint import estimate_shared_portion_m

        # Pace-weighted split estimation + STRIDES_EASY preservation on Joint Run
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "j_strides.db")
            db.seed_default_athletes()
            a_fast = db.get_athlete("runner_a")
            a_slow = db.get_athlete("runner_b")
            assert a_fast and a_slow
            a_fast.vdot = 40.0
            a_slow.vdot = 32.0
            d = date(2026, 12, 30)
            w_fast = build_workout(a_fast, d, "STRIDES_EASY", 42, "build", "Strides")
            w_slow = build_workout(a_slow, d, "SUB_THRESHOLD_CRUISE", 35, "base", "SubT")
            wf_j, ws_j = align_joint_workout_pair(a_fast, w_fast, a_slow, w_slow)
            self.assertEqual(wf_j.workout_type, "STRIDES_EASY")
            self.assertTrue(any(s.step_type == "stride" for s in wf_j.steps))

            # Pace-weighted split exceeds naive time ratio when main block is faster than cooldown
            split_m = estimate_shared_portion_m(ws_j, wf_j, 5000.0)
            shared_sec = sum(s.total_duration_sec() for s in wf_j.steps if "solo" not in s.label.lower() and s.step_type != "stride")
            naive_time_m = 5000.0 * (shared_sec / ws_j.total_duration_sec)
            self.assertGreater(split_m, naive_time_m)

    def test_coach_nl_parser_and_claude_tool_toggle_joint_run(self) -> None:
        from coach.claude import ClaudeCoach
        from coach.nl_parser import parse_dutch_message
        from coach.service import CoachService

        base = date(2026, 12, 29)  # Tuesday
        p_on = parse_dutch_message("Zaterdag samen hardlopen", today=base)
        self.assertEqual(p_on.action, "joint_run")
        self.assertTrue(p_on.params["enabled"])
        self.assertEqual(p_on.params["target_date"], date(2027, 1, 2))

        p_off = parse_dutch_message("Zaterdag toch niet samenlopen", today=base)
        self.assertEqual(p_off.action, "joint_run")
        self.assertFalse(p_off.params["enabled"])
        self.assertEqual(p_off.params["target_date"], date(2027, 1, 2))

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "coach_joint.db"
            settings = self._make_settings(db_path)
            svc = RunCoachService(db=Database(db_path), settings=settings)
            coach_svc = CoachService(svc, settings)
            ath = svc.db.get_athlete("runner_a")
            assert ath is not None
            td = date.today() + timedelta(days=3)

            # Local NL parser toggles joint run ON & syncs both athletes
            rep_on = coach_svc.handle_with_local_parser(ath, f"Samenlopen op {td.isoformat()}", today=date.today())
            self.assertIn("Samenloop", rep_on.text)
            self.assertEqual(svc.db.get_joint_partner_for_date("runner_a", td), "runner_b")

            # Claude tool toggles joint run OFF cleanly
            cc = ClaudeCoach(svc, settings)
            out_off = cc._run_tool("runner_a", "set_joint_run", {"date": td.isoformat(), "enabled": False})
            self.assertIn("uitgeschakeld", out_off)
            self.assertIsNone(svc.db.get_joint_partner_for_date("runner_a", td))


if __name__ == "__main__":
    unittest.main()
