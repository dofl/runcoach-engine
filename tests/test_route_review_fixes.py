"""Review findings on the routes ahead: replacing sent routes, pausing, shared accounts and clean-up."""

from __future__ import annotations

import threading
from datetime import date, timedelta
from unittest.mock import patch

from integrations import status
from integrations.garmin import CourseUpload
from routing.local_planner import LocalPlanner
from tests.base import RunCoachTestCase
from tests.test_local_planner import FakeStore
from web.app import create_app


class ReviewFixTests(RunCoachTestCase):
    """The web endpoints and RouteService unmocked; only the Garmin and RunGo clients are fakes."""

    def setUp(self) -> None:
        super().setUp()
        self.service.recalculate_plan("runner_a", fetch_weather=False, sync_external_calendar=False, push_to_watch=False)
        self.day = next(
            w.scheduled_date for w in self.db.list_planned_workouts("runner_a", start_date=date.today())
            if w.status == "planned"
        )
        self.set_runner("runner_a", rungo_auto_push=True)
        self.routing = self.service.routing
        self.routing.planner = LocalPlanner(FakeStore(), budget_s=2, max_tries=40)
        self.courses: dict[str, str] = {}  # id -> name, one shared account
        self.next_id = 100
        token = self.db_path.parent / "tokens.json"
        token.write_text("{}")
        for name, fake in (
            ("push_library_available", lambda *_: True),
            ("push_configured", lambda *_: True),
            ("upload_course", self.upload),
            ("delete_course", self.delete),
            ("delete_stale_courses", lambda *_: []),
            ("delete_unneeded_courses", self.delete_unneeded),
        ):
            patcher = patch.object(self.service.garmin, name, side_effect=fake)
            setattr(self, "mock_" + name, patcher.start())
            self.addCleanup(patcher.stop)
        self.web = create_app(service=self.service).test_client()
        self.web.post("/login", data={"username": "runner_a", "password": "runner-a-secret-123"})

    def set_runner(self, aid: str, shadow: bool = False, **prefs) -> None:
        athlete = self.db.get_athlete(aid)
        athlete.shadow_mode, athlete.watch_platform = shadow, "garmin"
        for key, value in prefs.items():
            setattr(athlete.preferences, key, value)
        self.db.upsert_athlete(athlete)

    def upload(self, athlete, name, track) -> CourseUpload:
        self.next_id += 1
        cid = str(self.next_id)
        self.courses[cid] = name
        return CourseUpload(cid, f"https://x/{cid}")

    def delete(self, athlete, cid) -> bool:
        self.courses.pop(cid, None)
        return True

    def delete_unneeded(self, athlete, judge, on_deleted) -> int:
        deletable = judge(set(self.courses))
        gone = [(cid, name) for cid, name in self.courses.items() if deletable(cid, name)]
        for cid, name in gone:
            del self.courses[cid]
            on_deleted(cid, name)
        return len(gone)

    def post(self, path: str, **body):
        resp = self.web.post(f"/api/routes/{path}", json={"athlete_id": "runner_a", "date": str(self.day), **body})
        self.assertEqual(resp.status_code, 200, resp.data)
        return resp.get_json()

    def generate(self) -> list[dict]:
        return self.post("generate", distance_m=3000, start_lat=52.0, start_lon=5.0)["routes"]

    def sent(self, aid: str = "runner_a") -> list[str]:
        return [r["garmin_course_id"] for r in self.db.list_workout_routes(aid, self.day) if r["garmin_course_id"]]

    def test_new_routes_send_the_replacement(self) -> None:
        self.generate()
        self.post("push", exporter="garmin")
        self.assertEqual(self.sent(), ["101"])
        self.generate()
        self.assertEqual(self.sent(), ["102"])
        self.assertEqual(list(self.courses), ["102"])  # clean-up is off: the replaced one goes anyway

    def test_new_routes_on_a_joint_day_send_both_replacements(self) -> None:
        self.set_runner("runner_b", rungo_auto_push=True)
        self.service.set_joint_run_day("runner_a", "runner_b", self.day, enabled=True, push_to_watch=False)
        generate = lambda: self.post("generate", start_lat=52.0, start_lon=5.0)  # noqa: E731
        generate()
        for aid in ("runner_a", "runner_b"):
            self.routing.push_route(aid, self.day, exporter_key="garmin")
        before = set(self.courses)
        generate()
        self.assertEqual(set(self.courses), {*self.sent(), *self.sent("runner_b")})
        self.assertEqual(len(self.courses), 2)
        self.assertFalse(before & set(self.courses))

    def test_paused_runner_keeps_the_watch_as_it_is(self) -> None:
        routes = self.generate()
        self.post("push", exporter="garmin")
        self.set_runner("runner_a", shadow=True, garmin_cleanup_old_courses=True)
        self.post("select", route_id=routes[1]["route_id"])
        self.routing.push_route("runner_a", self.day, exporter_key="garmin")  # by hand: sent, nothing removed
        self.mock_delete_course.assert_not_called()
        self.mock_delete_stale_courses.assert_not_called()
        self.assertEqual(list(self.courses), ["101", "102"])

    def test_deleted_course_is_forgotten_at_once(self) -> None:
        rid = self.generate()[0]["route_id"]
        self.post("push", exporter="garmin")
        self.routing._cleanup_cloud_routes_for_date(self.db.get_athlete("runner_a"), self.day)
        row = self.db.get_workout_route(rid)
        self.assertEqual((row["garmin_course_id"], row["garmin_course_url"]), ("", ""))

    def test_cleanup_of_another_runner_waits_for_an_upload(self) -> None:
        self.set_runner("runner_b", rungo_auto_push=True, garmin_cleanup_old_courses=True)
        self.set_runner("runner_a", garmin_cleanup_old_courses=True)
        self.generate()
        other = threading.Thread(target=self.routing.cleanup_garmin_courses, args=(self.db.get_athlete("runner_b"),))

        def upload(athlete, name, track):
            result = self.upload(athlete, f"RC {self.day:%d-%m} 3,0 km", track)
            other.start()
            other.join(timeout=0.5)  # the id is not stored yet
            return result

        self.mock_upload_course.side_effect = upload
        self.routing.push_route("runner_a", self.day, exporter_key="garmin", cleanup=False)
        other.join(timeout=10)
        self.assertEqual(list(self.courses), ["101"])

    def test_cleanup_during_a_rate_limit_pause_is_no_error(self) -> None:
        self.set_runner("runner_a", garmin_cleanup_old_courses=True)
        status.fail("garmin_push", "runner_a", "429 Too Many Requests", db=self.db)
        self.assertEqual(self.routing.cleanup_garmin_courses(self.db.get_athlete("runner_a")), 0)
        self.mock_delete_unneeded_courses.assert_not_called()
        self.assertIsNone(self.db.last_sync_log("runner_a", "garmin_cleanup"))
