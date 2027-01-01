"""Routes for the coming weeks on Garmin Connect, and cleaning up the app's old courses."""

from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

from config import get_settings
from db import Database
from integrations import status
from integrations.garmin import CourseUpload
from models import Preferences, PlannedWorkout
from routing.models import GeneratedRoute
from service import RunCoachService

AID = "runner_b"


def _route(km: float = 8.0) -> GeneratedRoute:
    track = [{"Lat": 52.0, "Lon": 5.0, "Ele": 1.0}, {"Lat": 52.01, "Lon": 5.01, "Ele": 1.0}]
    return GeneratedRoute(
        label="Noord", compass_dir="Noord", bearing_deg=0.0, costing="pedestrian", distance_m=km * 1000,
        target_distance_m=km * 1000, elevation_gain_m=0.0, quality_score=80.0, track=track,
        waypoints=[], encoded_path="", metrics={},
    )


class RouteWindowTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "window.db"
        self.svc = RunCoachService(db=Database(path), settings=replace(get_settings(), db_path=path))
        self.db = self.svc.db
        self.db.upsert_user(AID, AID, "pwB", is_admin=False)
        self.today = date.today()
        with self.db.connect() as conn:
            conn.execute("DELETE FROM planned_workouts")
        self.set_prefs(rungo_auto_push=True, garmin_cleanup_old_courses=True)

        # Fake Garmin account: the courses it holds, by id
        self.courses: dict[str, dict] = {}
        self.next_id = 100
        self.api = MagicMock()
        self.api.get_courses.side_effect = lambda: {"coursesForUser": list(self.courses.values())}
        self.api.delete_course.side_effect = lambda cid: self.courses.pop(str(cid))
        garmin = self.svc.garmin
        token = Path(tmp.name) / "tokens.json"
        token.write_text("{}")
        for name, value in (
            ("push_library_available", MagicMock(return_value=True)),
            ("push_configured", MagicMock(return_value=True)),
            ("_token_file", MagicMock(return_value=token)),
            ("_push_api", MagicMock(return_value=self.api)),
            ("_save_tokens", MagicMock()),
            ("upload_course", MagicMock(side_effect=self._upload)),
        ):
            patcher = patch.object(garmin, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.upload = garmin.upload_course

    def _upload(self, athlete, name, track) -> CourseUpload:
        self.next_id += 1
        cid = self.add_course(str(self.next_id), name)
        return CourseUpload(cid, f"https://x/{cid}")

    def add_course(self, cid: str, name: str, **extra) -> str:
        self.courses[cid] = {"courseId": int(cid), "courseName": name, **extra}
        return cid

    def set_prefs(self, shadow: bool = False, **prefs) -> None:
        athlete = self.db.get_athlete(AID)
        athlete.shadow_mode = shadow
        for key, value in prefs.items():
            setattr(athlete.preferences, key, value)
        self.db.upsert_athlete(athlete)

    def day(self, offset: int) -> date:
        return self.today + timedelta(days=offset)

    def plan(self, offset: int, status: str = "planned") -> None:
        self.db.upsert_planned_workout(PlannedWorkout(
            scheduled_date=self.day(offset), athlete_id=AID, title="Duurloop", workout_type="EASY",
            intensity_bucket="easy", estimated_distance_m=8000.0, status=status, workout_id=f"w{offset}",
            phase="base", total_duration_sec=2700, estimated_load=40.0, steps=[], reasoning="",
        ))

    def stored(self, offset: int, course: str = "", name: str = "", athlete: str = AID) -> str:
        rid = self.db.replace_workout_routes(athlete, self.day(offset), [_route()], 52.0, 5.0, "Start")[0]["route_id"]
        if course:
            self.db.set_workout_route_garmin(rid, course, f"https://x/{course}")
            self.add_course(course, name or f"RC {self.day(offset):%d-%m} 8,0 km")
        return rid

    def run_job(self) -> dict:
        return self.svc.routing.push_route_window()

    def test_only_planned_days_in_the_window_get_a_course(self) -> None:
        for offset in (0, 1, 3, 14, 15):
            self.plan(offset)
            self.stored(offset)
        self.plan(2, status="skipped")
        self.stored(2)
        self.assertEqual(self.run_job(), {AID: [self.day(1), self.day(3), self.day(14)]})
        self.assertEqual(self.upload.call_count, 3)
        self.assertEqual(len(self.courses), 3)
        self.api.get_courses.assert_called_once()  # one clean-up for the whole run

    def test_window_setting(self) -> None:
        for offset in (1, 7, 8):
            self.plan(offset)
            self.stored(offset)
        self.set_prefs(route_push_days=0)
        self.assertEqual(self.run_job(), {AID: [self.day(1)]})
        self.set_prefs(route_push_days=7)
        self.assertEqual(self.run_job(), {AID: [self.day(1), self.day(7)]})

    def test_missing_route_is_made(self) -> None:
        self.plan(2)

        def make(athlete_id, day, **_):
            return self.db.replace_workout_routes(athlete_id, day, [_route()], 52.0, 5.0, "Start")

        with patch.object(self.svc.routing, "generate_for_workout", side_effect=make):
            self.assertEqual(self.run_job(), {AID: [self.day(2)]})

    def test_second_run_uploads_and_deletes_nothing(self) -> None:
        self.plan(1)
        self.stored(1)
        self.run_job()
        self.upload.reset_mock()
        self.api.reset_mock()
        self.run_job()
        self.upload.assert_not_called()
        self.api.delete_course.assert_not_called()
        self.api.get_courses.assert_called_once()

    def test_changed_day_is_replaced_and_cancelled_day_removed(self) -> None:
        self.plan(1)
        self.stored(1, "10")
        self.plan(2)
        self.stored(2, "11")
        longer = self.db.get_workout_for_date(AID, self.day(1))
        longer.estimated_distance_m = 12000.0
        self.db.upsert_planned_workout(longer)
        self.db.update_workout_status(AID, self.day(2), "skipped")

        def make(athlete_id, day, **_):
            self.svc.routing._cleanup_cloud_routes_for_date(self.db.get_athlete(athlete_id), day)
            return self.db.replace_workout_routes(athlete_id, day, [_route(12.0)], 52.0, 5.0, "Start")

        with patch.object(self.svc.routing, "generate_for_workout", side_effect=make), \
             patch.object(self.svc.garmin, "delete_course", side_effect=lambda _a, cid: self.courses.pop(cid)):
            self.run_job()
        self.assertEqual(list(self.courses), ["101"])

    def test_cleanup_keeps_needed_and_favourites_and_leaves_other_names(self) -> None:
        self.plan(0, status="completed")
        self.stored(0, "1")
        self.plan(1)
        self.stored(1, "2")
        old = self.stored(-3, "3")
        self.plan(20)
        beyond = self.stored(20, "4")
        self.plan(21, status="skipped")
        cancelled = self.stored(21, "10")
        fav = self.stored(-5, "5")
        self.db.toggle_workout_route_favorite(fav)
        self.add_course("6", "RC Do 9,9 km Noord")
        self.add_course("7", "RC 01-01 8,0 km", favorite=True)
        self.add_course("8", "Mijn rondje")
        self.add_course("9", "RCA loop")

        self.run_job()

        self.assertEqual(set(self.courses), {"1", "2", "4", "5", "7", "8", "9"})
        self.assertEqual(self.db.get_workout_route(old)["garmin_course_id"], "")
        self.assertEqual(self.db.get_workout_route(beyond)["garmin_course_id"], "4")
        self.assertEqual(self.db.get_workout_route(cancelled)["garmin_course_url"], "")
        self.assertEqual(self.db.get_workout_route(fav)["garmin_course_id"], "5")
        messages = [r["message"] for r in self.db.recent_sync_logs(limit=20)]
        self.assertIn("3 oude koersen opgeruimd", messages)
        self.assertTrue(any("RC Do 9,9 km Noord" in m for m in messages))

    def test_manual_push_beyond_the_window_keeps_the_new_course(self) -> None:
        self.plan(20)
        rid = self.stored(20)
        self.add_course("6", "RC Do 9,9 km Noord")
        self.svc.routing.push_route(AID, self.day(20), exporter_key="garmin", route_id=rid)
        self.assertEqual(list(self.courses), ["101"])

    def test_paused_or_without_auto_push_gets_nothing(self) -> None:
        self.plan(1)
        self.stored(1)
        self.add_course("6", "RC Do 9,9 km Noord")
        for shadow, auto in ((True, True), (False, False)):
            self.set_prefs(shadow=shadow, rungo_auto_push=auto)
            self.assertEqual(self.run_job(), {})
        self.upload.assert_not_called()
        self.assertEqual(self.api.mock_calls, [])

    def test_cleanup_off_only_removes_replaced_courses_of_the_day(self) -> None:
        self.set_prefs(garmin_cleanup_old_courses=False)
        self.plan(1)
        self.stored(1, "2")
        self.stored(-3, "4")
        second = self.db.replace_workout_routes(AID, self.day(3), [_route(), _route()], 52.0, 5.0, "Start")
        self.plan(3)
        self.db.set_workout_route_garmin(second[0]["route_id"], "3", "https://x/3")
        self.add_course("3", f"RC {self.day(3):%d-%m} 8,0 km")
        self.add_course("6", "RC Do 9,9 km Noord")
        with patch.object(self.svc.garmin, "delete_course", side_effect=lambda _a, cid: self.courses.pop(cid)) as by_id:
            self.run_job()
            by_id.assert_not_called()
            self.svc.routing.push_route(AID, self.day(3), exporter_key="garmin", route_id=second[1]["route_id"])
            self.svc.routing.clear_routes_for_date(AID, self.day(1))
        self.assertEqual([c.args[1] for c in by_id.call_args_list], ["3", "2"])
        self.api.delete_course.assert_not_called()
        self.assertTrue({"4", "6"} <= set(self.courses))

    def test_failing_garmin_stops_the_run(self) -> None:
        for offset in (1, 2, 3, 4):
            self.plan(offset)
            self.stored(offset)
        self.upload.side_effect = RuntimeError("offline")
        self.assertEqual(self.run_job(), {})
        self.assertEqual(self.upload.call_count, 2)

    def test_own_courses_with_the_same_prefix_stay(self) -> None:
        own = ("RC Utrecht 10k", "RC Do rondje", "RC 31-12 duurloop", "RC 10,0 km", "RC Do 9,9 kmx")
        for cid, name in enumerate(own, start=1):
            self.add_course(str(cid), name)
        self.add_course("20", "RC Za 12,0 km Oost")
        self.add_course("21", "RC 01-02 8,0 km")
        self.stored(-3, "22", name="Hernoemd")  # stored: the app made it, whatever it is called now
        self.run_job()
        self.assertEqual(set(self.courses), {str(i) for i in range(1, len(own) + 1)})

    def test_replaced_day_keeps_own_course_with_the_date_in_it(self) -> None:
        self.set_prefs(rungo_auto_push=False)
        self.plan(1)
        rid = self.stored(1)
        self.add_course("6", f"RC {self.day(1):%d-%m} met vrienden")
        self.svc.routing.push_route(AID, self.day(1), exporter_key="garmin", route_id=rid)
        self.assertIn("6", self.courses)

    def test_manual_pushes_beyond_the_window_all_stay(self) -> None:
        for offset in (20, 21):
            self.plan(offset)
            self.svc.routing.push_route(AID, self.day(offset), exporter_key="garmin", route_id=self.stored(offset))
        self.run_job()
        self.assertEqual(set(self.courses), {"101", "102"})

    def other(self, shadow: bool, cleanup: bool) -> None:
        athlete = self.db.get_athlete("runner_a")
        athlete.shadow_mode = shadow
        athlete.preferences.rungo_auto_push = True
        athlete.preferences.garmin_cleanup_old_courses = cleanup
        self.db.upsert_athlete(athlete)

    def test_shared_account_respects_the_other_runner(self) -> None:
        self.stored(-3, "50", athlete="runner_a")
        self.add_course("51", "RC Do 9,9 km Noord")  # replaced earlier: may be theirs
        self.stored(-4, "52")  # certainly ours
        for shadow, cleanup in ((False, False), (True, True)):
            self.other(shadow, cleanup)
            self.run_job()
            self.assertEqual(set(self.courses), {"50", "51"})

    def test_shared_account_replaced_day_leaves_the_others_courses(self) -> None:
        self.other(shadow=False, cleanup=False)
        self.set_prefs(rungo_auto_push=False)
        self.stored(-3, "50", athlete="runner_a")
        self.plan(1)
        rid = self.stored(1)
        self.add_course("51", f"RC {self.day(1):%d-%m} 9,9 km Noord")
        self.svc.routing.push_route(AID, self.day(1), exporter_key="garmin", route_id=rid)
        self.assertIn("51", self.courses)

    def test_each_delete_is_recorded_at_once(self) -> None:
        first, second = self.stored(-3, "1"), self.stored(-4, "2")

        def delete(cid):
            if cid == "2":
                raise KeyboardInterrupt  # the job is killed
            self.courses.pop(cid)

        self.api.delete_course.side_effect = delete
        with self.assertRaises(KeyboardInterrupt):
            self.run_job()
        self.assertEqual(self.db.get_workout_route(first)["garmin_course_id"], "")
        self.assertEqual(self.db.get_workout_route(second)["garmin_course_id"], "2")

    def test_paused_garmin_still_sends_to_rungo(self) -> None:
        for offset in (1, 2):
            self.plan(offset)
            self.stored(offset)
        status.fail("garmin_push", AID, "429", db=self.db)
        sent = []

        def push(athlete_id, day, exporter_key, route_id=None, **_):
            sent.append((exporter_key, day))
            self.db.set_workout_route_rungo(route_id, "r1", "https://x/r1")
            return self.db.get_workout_route(route_id)

        with patch.object(self.svc.routing, "is_rungo_enabled_for", return_value=True), \
             patch.object(self.svc.routing, "push_route", side_effect=push):
            self.assertEqual(self.run_job(), {AID: [self.day(1), self.day(2)]})
        self.assertEqual(sent, [("rungo", self.day(1)), ("rungo", self.day(2))])

    def test_cleanup_switched_off_during_the_job(self) -> None:
        self.plan(1)
        self.stored(1)
        self.add_course("6", "RC Do 9,9 km Noord")

        def upload(athlete, name, track):
            self.set_prefs(garmin_cleanup_old_courses=False)
            return self._upload(athlete, name, track)

        self.upload.side_effect = upload
        self.run_job()
        self.api.delete_course.assert_not_called()

    def test_replan_while_paused_sends_and_deletes_nothing(self) -> None:
        self.plan(1)
        self.stored(1, "10")
        self.set_prefs(shadow=True, route_auto_regen=True)

        def make(athlete_id, day, **_):
            self.svc.routing._cleanup_cloud_routes_for_date(self.db.get_athlete(athlete_id), day)
            return self.db.replace_workout_routes(athlete_id, day, [_route(12.0)], 52.0, 5.0, "Start")

        longer = self.db.get_workout_for_date(AID, self.day(1))
        longer.estimated_distance_m = 12000.0
        self.db.upsert_planned_workout(longer)
        with patch.object(self.svc.routing, "generate_for_workout", side_effect=make), \
             patch.object(self.svc.garmin, "delete_course") as by_id:
            self.assertEqual(self.svc.routing.refresh_stale_routes(AID, [self.day(1)]), 1)
        self.upload.assert_not_called()
        by_id.assert_not_called()
        self.api.delete_course.assert_not_called()

    def test_rate_limited_course_list_pauses_garmin(self) -> None:
        self.api.get_courses.side_effect = RuntimeError("429 Too Many Requests")
        self.run_job()
        self.assertIsNotNone(status.paused_until("garmin_push", AID, db=self.db))

    def test_two_failed_deletes_stop_the_cleanup(self) -> None:
        for cid in ("1", "2", "3", "4"):
            self.add_course(cid, "RC Do 9,9 km Noord")
        self.api.delete_course.side_effect = RuntimeError("500")
        self.run_job()
        self.assertEqual(self.api.delete_course.call_count, 2)

    def test_days_without_a_route_do_not_stop_garmin(self) -> None:
        for offset in (1, 2, 3):
            self.plan(offset)
        self.stored(3)
        with patch.object(self.svc.routing, "generate_for_workout", side_effect=RuntimeError("geen route")):
            self.assertEqual(self.run_job(), {AID: [self.day(3)]})

    def test_settings_default(self) -> None:
        defaults = Preferences.from_dict({})
        self.assertEqual((defaults.route_push_days, defaults.garmin_cleanup_old_courses), (14, False))


if __name__ == "__main__":
    unittest.main()
