"""Course names with date and place, sending to the watch and removal of unused courses."""

from __future__ import annotations

import tempfile
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from db.schema import apply_migrations
from integrations.garmin import WATCH_NOT_SENT, CourseUpload, GarminClient
from routing.area_names import route_area_name, short_name
from routing.models import GeneratedRoute
from routing.osm_area import OsmAreaStore, build_query, compact
from routing.service import course_name
from service import RunCoachService
from tests.base import RunCoachTestCase

DAY = date(2026, 12, 31)  # a Thursday
TRACK = [{"Lat": 1.0, "Lon": 1.0}, {"Lat": 1.01, "Lon": 1.0}]


def listed(cid: int = 99, kind: str = "courses") -> dict:
    """The device message list as Garmin returns it: the id is in "metaData", not on the message itself."""
    message = {
        "messageId": 1,
        "messageType": kind,
        "messageStatus": "new",
        "deviceId": 5,
        "deviceName": "Watch",
        "applicationKey": "watch",
        "firmwareVersion": "1.0",
        "wifiSetup": False,
        "deviceXmlDataType": "x",
        "hidden": False,
        "createdTimeStamp": 1700000000000,
        "updatedTimeStamp": None,
        "metaData": {
            "type": kind,
            "fileType": "FIT",
            "messageUrl": f"course-service/course/fit/{cid}/5?elevation=true",
            "absolute": False,
            "messageName": "Route",
            "groupName": None,
            "priority": 1,
            "metaDataId": cid,
            "appDetails": None,
        },
    }
    return {"serviceHost": "https://example.invalid/", "numOfMessages": 1, "messages": [message]}


def at(x: float, y: float) -> tuple[float, float]:
    """Metres east and north of a made-up origin on the equator."""
    return y / 110_540.0, x / 111_320.0


def box(name: str, x0: float, y0: float, x1: float, y1: float, kind: str = "park") -> dict:
    ring = [at(x0, y0), at(x1, y0), at(x1, y1), at(x0, y1), at(x0, y0)]
    return {"kind": kind, "name": name, "rings": [[list(p) for p in ring]]}


def place(name: str, x: float, y: float, kind: str = "neighbourhood") -> dict:
    lat, lon = at(x, y)
    return {"kind": kind, "name": name, "lat": lat, "lon": lon}


def walk(*points: tuple[float, float]) -> list[dict[str, float]]:
    return [{"Lat": at(*p)[0], "Lon": at(*p)[1]} for p in points]


LOOP = walk((0, 0), (2000, 0), (2000, 2000), (0, 2000), (0, 0))  # 8 km


class AreaNameTests(unittest.TestCase):
    def name(self, land: list | None = None, places: list | None = None) -> str:
        return route_area_name({"land": land or [], "places": places or []}, LOOP)

    def test_smallest_park_with_a_fair_part_of_the_route(self) -> None:
        wood = box("Grootbos", -100, -100, 3000, 3000, "forest")
        park = box("Proefpark", 500, -100, 2100, 600)  # 2,1 km of the route
        corner = box("Hoekje", 1900, 1900, 2100, 2100)  # 200 m of the route
        self.assertEqual(self.name([wood, park, corner]), "Proefpark")
        self.assertEqual(self.name([corner], [place("Centrum", 2000, 1900)]), "Centrum")

    def test_only_green_areas_with_a_name(self) -> None:
        self.assertEqual(self.name([box("Fabrieksterrein", -100, -100, 3000, 3000, "industrial")]), "")

    def test_neighbourhood_halfway_then_start(self) -> None:
        both = [place("Beginwijk", 0, 100), place("Verwegwijk", 2000, 2100)]
        self.assertEqual(self.name(places=both), "Verwegwijk")
        self.assertEqual(self.name(places=both[:1]), "Beginwijk")
        self.assertEqual(self.name(places=[place("Ver Weg", 9000, 9000)]), "")

    def test_the_own_village_is_no_name(self) -> None:
        self.assertEqual(self.name(places=[place("Eigendorp", 1000, 1000, "village")]), "")
        other = [place("Eigendorp", 0, 0, "village"), place("Buurdorp", 2000, 2000, "village")]
        self.assertEqual(self.name(places=other), "Buurdorp")

    def test_short_names_without_cut_words(self) -> None:
        self.assertEqual(short_name("Landgoed Voorbeeldhof"), "Voorbeeldhof")
        self.assertEqual(short_name("Proefpark (noord)"), "Proefpark")
        for unusable in ("Voorbeeld aan de Lange Rivier", "Straat 12", "<b>park</b>", ""):
            self.assertEqual(short_name(unusable), "")

    def test_course_name(self) -> None:
        self.assertEqual(course_name(DAY, 9900, "Proefbos", "Noordoost"), "RC 31-12 9,9 km Proefbos")
        self.assertEqual(course_name(DAY, 9900, "", "Noordoost"), "RC 31-12 9,9 km Noordoost")


class MapNamesTests(unittest.TestCase):
    PAYLOAD = {
        "elements": [
            {"type": "node", "id": 1, "lat": 1.0, "lon": 1.0},
            {"type": "node", "id": 2, "lat": 1.001, "lon": 1.0},
            {"type": "way", "id": 9, "nodes": [1, 2], "tags": {"highway": "path"}},
            {"type": "way", "id": 10, "tags": {"leisure": "park", "name": "Proefpark"}, "geometry": [{"lat": 1, "lon": 1}]},
            {"type": "node", "id": 1, "lat": 1.0, "lon": 1.0, "tags": {"place": "neighbourhood", "name": "Centrum"}},
        ]
    }

    def test_names_are_kept_and_a_place_is_no_traffic_light(self) -> None:
        area = compact(self.PAYLOAD)
        self.assertEqual(area["land"][0]["name"], "Proefpark")
        self.assertEqual(area["places"], [{"kind": "neighbourhood", "name": "Centrum", "lat": 1.0, "lon": 1.0}])
        self.assertEqual(area["signals"], [])
        self.assertIn('node["place"', build_query(1, 2, 3, 4))

    def test_a_stored_map_without_names_is_only_downloaded_for_new_routes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, patch("routing.osm_area.requests.post") as post:
            post.return_value = MagicMock(status_code=200, json=lambda: self.PAYLOAD)
            store = OsmAreaStore(Path(tmp))
            self.assertIsNone(store.get_if_cached(1.0, 1.0, 9000))
            old = {"nodes": {}, "ways": [], "land": [], "lines": [], "signals": []}
            store._write(Path(tmp) / "area_1.00_1.00_8.json.gz", old)
            for target in (9000, 21000):  # a map of the other size is used too
                self.assertEqual(store.get_if_cached(1.0, 1.0, target), old)  # naming never waits on a download
            post.assert_not_called()
            self.assertEqual(store.get(1.0, 1.0, 9000)["places"][0]["name"], "Centrum")


class GarminFakeCase(RunCoachTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.api = MagicMock()
        self.api.client.dumps.return_value = '{"token": 1}'
        self.api.create_course.return_value = {"courseId": 99}
        self.api.get_device_last_used.return_value = {"userDeviceId": 5}
        self.api.get_device_messages.return_value = listed()
        module = SimpleNamespace(Garmin=MagicMock(return_value=self.api))
        patcher = patch.dict("sys.modules", {"garminconnect": module})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.garmin = GarminClient(self.db, Path(self._tmp.name))
        self.garmin._save_tokens("runner_a", self.api)
        self.athlete = self.db.get_athlete("runner_a")

    def upload(self) -> CourseUpload:
        return self.garmin.upload_course(self.athlete, "Route", TRACK)


class DeliveryTests(GarminFakeCase):
    def assert_sent_once(self) -> None:
        self.api.client.post.assert_called_once()
        [message] = self.api.client.post.call_args.kwargs["json"]
        self.assertEqual((message["messageType"], message["metaDataId"], message["deviceId"]), ("courses", 99, 5))

    def test_queued_course_gives_no_warning(self) -> None:
        self.assertEqual(self.upload().warning, "")
        self.assert_sent_once()

    def test_course_the_watch_already_fetched_gives_no_warning(self) -> None:
        self.api.get_device_messages.return_value = {"numOfMessages": 0, "messages": []}
        self.assertEqual(self.upload().warning, "")
        self.assert_sent_once()

    def test_failed_request_gives_a_warning(self) -> None:
        self.api.client.post.side_effect = RuntimeError("API Error 500")
        for messages in (listed(98), listed(99, "workouts"), {"messages": []}, None):
            with self.subTest(messages=messages):
                self.api.client.post.reset_mock()
                self.api.get_device_messages.return_value = messages
                result = self.upload()
                self.assertEqual((result[0], result.warning), ("99", WATCH_NOT_SENT))
                self.assert_sent_once()

    def test_timeout_after_garmin_queued_it_gives_no_warning(self) -> None:
        self.api.client.post.side_effect = TimeoutError("Read timed out")
        self.assertEqual(self.upload().warning, "")
        self.assert_sent_once()

    def test_rate_limit_gives_a_warning_and_a_pause(self) -> None:
        self.api.client.post.side_effect = RuntimeError("API Error 429")
        self.assertEqual(self.upload().warning, WATCH_NOT_SENT)
        self.assert_sent_once()
        self.api.get_device_messages.assert_not_called()
        self.assertEqual(self.db.get_service_status("garmin_push", "runner_a")["error"], "rate")

    def test_no_watch(self) -> None:
        self.api.get_device_last_used.return_value = {}
        self.assertEqual(self.upload().warning, WATCH_NOT_SENT)
        self.api.client.post.assert_not_called()

    def test_text_fits_in_the_action_log(self) -> None:
        self.assertLessEqual(len(WATCH_NOT_SENT), 160)


class OldWarningsTests(RunCoachTestCase):
    def test_false_warnings_are_cleared_and_real_ones_stay(self) -> None:
        false = (
            "Route staat in Garmin Connect, maar is niet naar je horloge gestuurd. "
            "Open daar de koers, kies Verzenden naar toestel en synchroniseer.",
            "Route staat in Garmin Connect. Versturen naar je horloge is niet te controleren. "
            "Zie je hem niet: verstuur de koers vanuit Garmin Connect.",
        )
        for text in (*false, WATCH_NOT_SENT):
            self.db.log_sync("garmin_push", "warning", text, "runner_a")
        self.db.log_sync("garmin_push", "error", "Route push: API Error 500", "runner_a")
        for _start in range(2):
            with self.db.connect() as conn:
                apply_migrations(conn)
            rows = [(r["status"], r["message"]) for r in reversed(self.db.list_actions())]
            self.assertEqual(rows, [
                ("ok", "Route staat in Garmin Connect."),
                ("ok", "Route staat in Garmin Connect."),
                ("warning", WATCH_NOT_SENT),
                ("error", "Route push: API Error 500"),
            ])
        self.assertEqual([r["status"] for r in self.db.list_actions(problems_only=True)], ["error", "warning"])


class PushRouteTests(GarminFakeCase):
    def setUp(self) -> None:
        super().setUp()
        self.athlete.watch_platform = "garmin"
        self.db.upsert_athlete(self.athlete)
        self.service = RunCoachService(db=self.db, settings=self.settings)
        self.service.routing.garmin_exporter._garmin = self.garmin
        available = patch.object(self.garmin, "push_library_available", return_value=True)
        available.start()
        self.addCleanup(available.stop)
        self.api.get_courses.return_value = []
        self.route = self.make_route(DAY)

    def make_route(self, day: date) -> dict:
        route = GeneratedRoute(
            label="Noord", compass_dir="Noord", bearing_deg=0.0, costing="pedestrian", distance_m=9900.0,
            target_distance_m=9900.0, elevation_gain_m=0.0, quality_score=80.0, track=TRACK, waypoints=[],
            encoded_path="", metrics={},
        )
        return self.db.replace_workout_routes("runner_a", day, [route], 1.0, 1.0, "Voorbeelddorp (thuis)")[0]

    def push(self) -> dict:
        return self.service.routing.push_route("runner_a", DAY, exporter_key="garmin", route_id=self.route["route_id"])

    def test_name_and_description(self) -> None:
        self.assertNotIn("watch_warning", self.push())
        sent = self.api.create_course.call_args[0][0]
        self.assertEqual(sent["courseName"], "RC 31-12 9,9 km Noord")  # no map: the direction, not the start
        row = self.db.last_sync_log("runner_a", "garmin_push")
        self.assertEqual((row["status"], row["message"]), ("ok", "Route klaargezet; komt na synchroniseren op je horloge."))

    def test_name_from_the_map_of_the_route(self) -> None:
        area = {"land": [], "places": [{"kind": "neighbourhood", "name": "Centrum", "lat": 1.005, "lon": 1.0}]}
        with patch.object(self.service.routing.planner.store, "get_if_cached", return_value=area):
            self.push()
        self.assertEqual(self.api.create_course.call_args[0][0]["courseName"], "RC 31-12 9,9 km Centrum")
        stored = self.db.get_workout_route(self.route["route_id"])
        self.assertEqual(stored["metrics"]["course_name"], "RC 31-12 9,9 km Centrum")

    def test_failed_send_is_logged_as_warning(self) -> None:
        self.api.client.post.side_effect = RuntimeError("API Error 500")
        self.api.get_device_messages.return_value = {"messages": []}
        self.assertEqual(self.push()["watch_warning"], WATCH_NOT_SENT)
        row = self.db.last_sync_log("runner_a", "garmin_push")
        self.assertEqual((row["status"], row["message"]), ("warning", WATCH_NOT_SENT))

    def test_only_unused_courses_of_this_date_are_removed(self) -> None:
        athlete = self.db.get_athlete("runner_a")
        athlete.preferences.garmin_cleanup_old_courses, athlete.shadow_mode = True, False
        self.db.upsert_athlete(athlete)
        other = self.make_route(date(2027, 1, 2))
        self.db.set_workout_route_garmin(other["route_id"], "40", "https://x/40")
        same_day = "RC 31-12 8,0 km Voorbeelddorp"

        def course(cid: int, name: str = same_day, **extra: object) -> dict:
            return {"courseId": cid, "courseName": name, **extra}

        self.api.get_courses.return_value = [
            course(10),  # left behind: removed
            course(40),  # a route still uses it
            course(11, favorite=True),
            course(12, "RC 24-12 8,0 km Voorbeelddorp"),  # another date
            course(13, "RC Do 9,9 km Noord"),  # old name without date
            course(14, "Mijn rondje"),
            course(99, "RC 31-12 9,9 km Voorbeelddorp"),  # the new one
            course(120),  # newer than the one just sent
        ]
        self.push()
        self.api.delete_course.assert_called_once_with("10")
        self.assertIn(same_day, self.db.last_sync_log("runner_a", "garmin_cleanup")["message"])

    def test_failed_cleanup_does_not_fail_the_push(self) -> None:
        self.api.get_courses.side_effect = RuntimeError("offline")
        self.assertEqual(self.push()["garmin_course_id"], "99")


if __name__ == "__main__":
    unittest.main()
