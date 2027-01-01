"""Routes for the coming weeks in RunGo (faked), and cleaning up the app's old routes there."""

from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from config import get_settings
from db import Database
from integrations import status
from models import PlannedWorkout, Preferences
from routing.exporters import RouteExportError, RouteExportResult, RunGoExporter
from routing.models import GeneratedRoute
from service import RunCoachService

AID = "runner_a"


def _route(km: float = 8.0) -> GeneratedRoute:
    track = [{"Lat": 52.0, "Lon": 5.0, "Ele": 1.0}, {"Lat": 52.01, "Lon": 5.01, "Ele": 1.0}]
    return GeneratedRoute(
        label="Noord", compass_dir="Noord", bearing_deg=0.0, costing="pedestrian", distance_m=km * 1000,
        target_distance_m=km * 1000, elevation_gain_m=0.0, quality_score=80.0, track=track,
        waypoints=[], encoded_path="", metrics={},
    )


class RunGoWindowTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "rungo.db"
        settings = replace(get_settings(), db_path=path, rungo_email="a@example.com", rungo_password="pw", rungo_accounts={})
        self.svc = RunCoachService(db=Database(path), settings=settings)
        self.db = self.svc.db
        self.today = date.today()
        with self.db.connect() as conn:
            conn.execute("DELETE FROM planned_workouts")
        self.set_prefs(watch_platform="apple_watch", rungo_enabled=True, rungo_auto_push=True, rungo_cleanup_old_routes=True)

        # Fake RunGo account: id -> name
        self.routes: dict[str, str] = {}
        self.created: dict[str, str] = {}
        self.next_id = 100
        rg = self.svc.routing.rungo
        for name, fake in (("push", self._push), ("delete", self._delete), ("list_routes", self._list)):
            patcher = patch.object(rg, name, side_effect=fake)
            setattr(self, name, patcher.start())
            self.addCleanup(patcher.stop)

    def _push(self, route, name, **_) -> RouteExportResult:
        self.next_id += 1
        self.routes[str(self.next_id)] = name
        return RouteExportResult(exporter_key="rungo", external_id=str(self.next_id), url=f"https://x/{self.next_id}")

    def _delete(self, rid, **_) -> bool:
        self.routes.pop(rid, None)
        return True

    def _list(self, limit: int = 20, skip: int = 0, **_) -> list[dict]:
        rows = []
        for k, v in self.routes.items():
            row = {"objectId": k, "name": v}
            if k in self.created:
                row["createdAt"] = self.created[k]
            rows.append(row)
        return rows[skip : skip + limit]

    def set_prefs(self, athlete_id: str = AID, shadow: bool = False, watch_platform: str = "", **prefs) -> None:
        athlete = self.db.get_athlete(athlete_id)
        athlete.shadow_mode = shadow
        athlete.watch_platform = watch_platform or athlete.watch_platform
        for key, value in prefs.items():
            setattr(athlete.preferences, key, value)
        self.db.upsert_athlete(athlete)

    def day(self, offset: int) -> date:
        return self.today + timedelta(days=offset)

    def plan(self, offset: int, km: float = 8.0, status: str = "planned") -> None:
        self.db.upsert_planned_workout(PlannedWorkout(
            scheduled_date=self.day(offset), athlete_id=AID, title="Duurloop", workout_type="EASY",
            intensity_bucket="easy", estimated_distance_m=km * 1000, status=status, workout_id=f"w{offset}",
            phase="base", total_duration_sec=2700, estimated_load=40.0, steps=[], reasoning="",
        ))

    def stored(self, offset: int, rungo: str = "", athlete: str = AID) -> str:
        rid = self.db.replace_workout_routes(athlete, self.day(offset), [_route()], 52.0, 5.0, "Start")[0]["route_id"]
        if rungo:
            self.db.set_workout_route_rungo(rid, rungo, f"https://x/{rungo}")
            self.routes[rungo] = f"RC {self.day(offset):%d-%m} 8,0 km"
        return rid

    def run_job(self) -> dict:
        return self.svc.routing.push_route_window()

    def test_default(self) -> None:
        for key in ("rungo_cleanup_old_routes", "garmin_cleanup_old_courses"):
            self.assertFalse(getattr(Preferences(), key))
            self.assertFalse(getattr(Preferences.from_dict({"rungo_auto_push": True}), key))  # saved without the key
            on = Preferences.from_dict({key: True})
            self.assertTrue(getattr(Preferences.from_dict(on.to_dict()), key))

    def test_every_planned_day_in_the_window_once(self) -> None:
        for offset in (1, 3, 7, 8):
            self.plan(offset)
            self.stored(offset)
        self.set_prefs(route_push_days=7)
        self.assertEqual(self.run_job(), {AID: [self.day(1), self.day(3), self.day(7)]})
        self.assertEqual(len(self.routes), 3)
        self.run_job()
        self.assertEqual(self.push.call_count, 3)
        self.delete.assert_not_called()

    def test_changed_route_is_replaced_and_cancelled_day_removed(self) -> None:
        for offset in (1, 2):
            self.plan(offset)
            self.stored(offset)
        self.run_job()
        self.plan(1, km=12.0)
        self.db.update_workout_status(AID, self.day(2), "skipped")

        def make(athlete_id, day, **_):
            self.svc.routing._cleanup_cloud_routes_for_date(self.db.get_athlete(athlete_id), day)
            return self.db.replace_workout_routes(athlete_id, day, [_route(12.0)], 52.0, 5.0, "Start")

        with patch.object(self.svc.routing, "generate_for_workout", side_effect=make):
            self.run_job()
        self.assertEqual(list(self.routes), ["103"])
        self.assertEqual(self.db.get_selected_workout_route(AID, self.day(2))["rungo_url"], "")

    def test_cleanup_keeps_needed_favourites_and_own_routes(self) -> None:
        self.stored(0, "1")
        self.plan(1)
        self.stored(1, "2")
        old = self.stored(-3, "3")
        fav = self.stored(-4, "4")
        self.db.toggle_workout_route_favorite(fav)
        self.routes["5"] = "RC Do 9,9 km Noord"  # made by the app, row gone
        self.routes["6"] = "Mijn rondje"
        self.run_job()
        self.assertEqual(set(self.routes), {"1", "2", "4", "6"})
        row = self.db.get_workout_route(old)
        self.assertEqual((row["rungo_route_id"], row["rungo_url"]), ("", ""))
        self.assertIn("2 oude routes in RunGo opgeruimd", [r["message"] for r in self.db.recent_sync_logs(limit=20)])

    def test_cleanup_off_and_paused(self) -> None:
        self.plan(1)
        self.stored(1, "1")
        self.stored(-3, "3")
        self.set_prefs(shadow=True)
        self.assertEqual(self.run_job(), {})
        self.svc.routing.clear_routes_for_date(AID, self.day(1))
        self.push.assert_not_called()
        self.delete.assert_not_called()  # paused
        self.stored(1, "2")
        self.set_prefs(rungo_cleanup_old_routes=False)
        self.run_job()
        self.delete.assert_not_called()  # the past route stays without the clean-up
        self.svc.routing.clear_routes_for_date(AID, self.day(1))
        self.assertEqual(sorted(self.routes), ["1", "3"])  # a cancelled day goes anyway

    def test_shared_account_leaves_the_others_routes(self) -> None:
        self.set_prefs("runner_b", rungo_enabled=True)
        self.stored(-3, "50", athlete="runner_b")
        self.routes["51"] = "RC Do 9,9 km Noord"  # may be theirs
        self.stored(-4, "52")  # certainly ours
        self.run_job()
        self.assertEqual(set(self.routes), {"50", "51"})

    def add_old(self, rid: str) -> None:
        self.routes[rid] = "RC Do 9,9 km Noord"

    def test_errors_are_logged_and_stop_after_two(self) -> None:
        for offset in (1, 2, 3, 4):
            self.plan(offset)
            self.stored(offset)
        self.push.side_effect = RuntimeError("offline")
        self.list_routes.side_effect = RuntimeError("offline")
        self.assertEqual(self.run_job(), {})
        self.assertEqual(self.push.call_count, 2)
        messages = [r["message"] for r in self.db.recent_sync_logs(limit=20)]
        self.assertTrue(any(m.startswith("Routes in RunGo opruimen mislukt") for m in messages))

    def test_route_pushed_during_cleanup_is_kept(self) -> None:
        rid = self.stored(0)
        pushed = []

        def listing(**kw):
            if not pushed:
                pushed.append(True)
                self.db.set_workout_route_rungo(rid, "9", "https://x/9")
                self.routes["9"] = f"RC {self.today:%d-%m} 8,0 km"
            return self._list(**kw)

        self.list_routes.side_effect = listing
        self.run_job()
        self.assertIn("9", self.routes)

    def test_recent_route_without_stored_id_is_kept(self) -> None:
        self.routes["7"] = "RC Do 9,9 km Noord"
        self.created["7"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        self.run_job()
        self.assertIn("7", self.routes)

    def test_unpushed_selection_keeps_stored_route_for_today_and_planned_day(self) -> None:
        for offset in (0, 5):
            if offset:
                self.plan(offset)
            old = self.stored(offset, str(offset + 1))
            self.db.toggle_workout_route_favorite(old)
            self.stored(offset)  # newly selected route, not pushed to RunGo yet
            self.db.toggle_workout_route_favorite(old)
        self.svc.routing.cleanup_rungo_routes(self.db.get_athlete(AID))
        self.assertTrue({"1", "6"} <= set(self.routes))

    def test_selection_replaces_the_rungo_route(self) -> None:
        self.plan(1)
        old = self.stored(1, "1")
        self.db.toggle_workout_route_favorite(old)
        self.stored(1)
        self.db.toggle_workout_route_favorite(old)
        athlete = self.db.get_athlete(AID)
        self.assertTrue(self.svc.routing.is_auto_pushed(athlete, self.day(1)))
        self.svc.routing.replace_pushed_route(AID, self.day(1))
        selected = self.db.get_selected_workout_route(AID, self.day(1))
        self.assertEqual(selected["rungo_route_id"], "101")
        self.assertEqual(set(self.routes), {"101"})

    def test_failed_replacement_keeps_the_old_rungo_route(self) -> None:
        self.plan(1)
        old = self.stored(1, "1")
        self.db.toggle_workout_route_favorite(old)
        self.stored(1)
        self.db.toggle_workout_route_favorite(old)
        self.push.side_effect = RuntimeError("offline")
        self.svc.routing.replace_pushed_route(AID, self.day(1))
        self.svc.routing.cleanup_rungo_routes(self.db.get_athlete(AID))
        self.assertIn("1", self.routes)

    def test_rungo_rate_limit_sets_a_pause(self) -> None:
        status.fail("rungo", AID, "429", db=self.db)
        self.assertIsNotNone(status.paused_until("rungo", AID, db=self.db))

    def test_rungo_delete_raises_on_429(self) -> None:
        rg = RunGoExporter(email="a@example.com", password="pw")
        response = SimpleNamespace(status_code=429, text="too many")
        with patch.object(rg, "_request_with_reauth", return_value=response):
            with self.assertRaises(RouteExportError):
                rg.delete("1", athlete_id=AID)

    def test_rate_limited_route_list_pauses_rungo(self) -> None:
        self.list_routes.side_effect = RuntimeError("429 Too Many Requests")
        self.run_job()
        self.assertIsNotNone(status.paused_until("rungo", AID, db=self.db))

    def test_rate_limited_delete_pauses_and_stops_cleanup(self) -> None:
        for rid in ("1", "2", "3"):
            self.add_old(rid)
        self.delete.side_effect = RouteExportError("RunGo weigert (429)")
        self.run_job()
        self.assertEqual(self.delete.call_count, 1)
        self.assertIsNotNone(status.paused_until("rungo", AID, db=self.db))
        self.assertEqual(set(self.routes), {"1", "2", "3"})

    def test_failed_counter_resets_after_a_successful_delete(self) -> None:
        for rid in ("1", "2", "3", "4"):
            self.add_old(rid)
        calls = []

        def delete(rid, **_):
            calls.append(rid)
            if rid in ("1", "3"):
                return False
            self.routes.pop(rid, None)
            return True

        self.delete.side_effect = delete
        self.run_job()
        self.assertEqual(calls, ["1", "2", "3", "4"])
        self.assertEqual(set(self.routes), {"1", "3"})
        messages = [r["message"] for r in self.db.recent_sync_logs(limit=20)]
        self.assertIn("2 oude routes in RunGo opgeruimd", messages)

    def test_cleanup_lists_every_page(self) -> None:
        for rid in ("1", "2", "3"):
            self.add_old(rid)
        with patch("routing.service.RUNGO_LIST_PAGE", 2):
            self.run_job()
        self.assertEqual(self.routes, {})
        self.assertGreaterEqual(self.list_routes.call_count, 2)


if __name__ == "__main__":
    unittest.main()
