"""Garmin Connect: reading runs and wellness, FIT decoding, workout push, login and courses. Garmin itself is faked."""

from __future__ import annotations

import base64
import io
import json
import stat
import sys
import time
import zipfile
from datetime import date, datetime, timedelta
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock, patch

import requests

from integrations.fit_streams import parse_fit_streams, parse_fit_track
from integrations.garmin import GarminError
from tests.base import RunCoachTestCase

SEMICIRCLES = 2**31 / 180.0


def jwt(exp: float) -> str:
    return "h." + base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode()).rstrip(b"=").decode() + ".s"


def reply(data=None, status: int = 200, text: str = "", content: bytes = b"x") -> MagicMock:
    resp = MagicMock(status_code=status, text=text, content=content)
    resp.json.return_value = data
    if status >= 400:
        resp.raise_for_status.side_effect = requests.HTTPError(f"HTTP {status}")
    return resp


class FakeFit:
    """Stands in for the optional `fitdecode` package: every file contains the given (name, values) frames."""

    def __init__(self, frames: list[tuple[str, dict]]) -> None:
        self.payloads: list[bytes] = []
        self.module = ModuleType("fitdecode")
        self.module.FIT_FRAME_DATA = 4
        self.module.CrcCheck = SimpleNamespace(WARN=1)
        rows = [
            SimpleNamespace(
                frame_type=4, name=name, fields=[SimpleNamespace(name=k, value=v) for k, v in values.items()],
                get_value=lambda key, fallback=None, values=values: values.get(key, fallback),
            )
            for name, values in frames
        ]
        rows.insert(0, SimpleNamespace(frame_type=1, name="definition", fields=[]))

        def reader(fh, check_crc=None):
            self.payloads.append(fh.read())
            ctx = MagicMock()
            ctx.__enter__.return_value = iter(rows)
            return ctx

        self.module.FitReader = reader

    def installed(self):
        return patch.dict(sys.modules, {"fitdecode": self.module})


def zipped(name: str = "run.fit", data: bytes = b"FIT") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(name, data)
    return buf.getvalue()


def run_frames(seconds: int = 1500, **extra) -> list[tuple[str, dict]]:
    t0 = datetime(2026, 12, 1, 18, 0)
    frames = [
        ("record", {
            "timestamp": t0 + timedelta(seconds=i), "distance": i * 2.8, "enhanced_speed": 2.8, "heart_rate": 150,
            "cadence": 84, "fractional_cadence": 0.5, "step_length": 1000.0,
            "position_lat": (52 + i * 2.5e-5) * SEMICIRCLES, "position_long": 5 * SEMICIRCLES, **extra,
        })
        for i in range(seconds)
    ]
    frames.append(("lap", {"start_time": t0 + timedelta(seconds=60), "total_elapsed_time": 120.0}))
    frames.append(("lap", {"start_time": None, "total_elapsed_time": 10.0}))
    return frames


class FitTests(RunCoachTestCase):
    def test_streams_laps_and_track_from_a_zip(self) -> None:
        fit = FakeFit(run_frames(100))
        with fit.installed():
            out = parse_fit_streams(zipped())
            track = parse_fit_track(b"raw fit")
        self.assertEqual(fit.payloads, [b"FIT", b"raw fit"])
        self.assertEqual((out["time"][:3], out["heartrate"][0], out["cadence"][0]), ([0.0, 1.0, 2.0], 150.0, 84.5))
        self.assertEqual(out["step_length"][0], 1.0)  # mm -> m
        self.assertNotIn("stance_time", out)  # not recorded by this watch
        self.assertEqual(out["laps"], [{"start_index": 60, "end_index": 100, "elapsed_time": 120.0}])
        self.assertEqual(len(track), 100)
        self.assertAlmostEqual(track[0][0], 52.0)
        self.assertAlmostEqual(track[0][1], 5.0)

    def test_short_or_wrong_files(self) -> None:
        with FakeFit(run_frames(30)).installed():
            self.assertEqual(parse_fit_streams(b"x"), {})
            with self.assertRaises(ValueError):
                parse_fit_streams(zipped("readme.txt"))
        with FakeFit(run_frames(80, heart_rate=None, position_lat=None)).installed():
            self.assertEqual(parse_fit_streams(b"x")["heartrate"], [])
            self.assertEqual(parse_fit_track(b"x"), [])


class GarminTestCase(RunCoachTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.garmin = self.service.garmin
        self.garmin.session = MagicMock()
        self.garmin.session.post.return_value = reply(text=jwt(time.time() + 86400))
        self.athlete = self.db.get_athlete("runner_a")
        self.athlete.garmin_api_key, self.athlete.shadow_mode = "secret-key", False
        self.db.upsert_athlete(self.athlete)

    def answer(self, routes: dict) -> None:
        """Answer GET requests by the first matching part of the path."""

        def get(url, headers=None, params=None, timeout=None):
            for part, value in routes.items():
                if part in url:
                    return value(params) if callable(value) and not isinstance(value, MagicMock) else value
            raise AssertionError(f"unexpected request: {url}")

        self.garmin.session.get.side_effect = get


class GarminReadTests(GarminTestCase):
    RUN = {
        "activityId": 11, "activityName": "Avondloop", "startTimeLocal": "2026-12-01 18:00:00", "distance": 4200.0,
        "duration": 1510.0, "movingDuration": 1500.0, "averageHR": 150, "maxHR": 165, "directWorkoutRpe": 60,
        "activityType": {"typeKey": "running"}, "startLatitude": 52.0,
    }

    def test_token_is_reused_and_renewed_after_a_401(self) -> None:
        self.garmin.session.get.side_effect = [reply([]), reply([self.RUN]), reply(status=401), reply([])]
        self.assertIn("nog geen", self.garmin.test_read(self.athlete))
        self.assertIn("Avondloop", self.garmin.test_read(self.athlete))
        self.assertEqual(self.garmin.session.post.call_count, 1)
        self.garmin.test_read(self.athlete)
        self.assertEqual(self.garmin.session.post.call_count, 2)
        self.assertEqual(self.garmin.session.post.call_args[1]["headers"]["Authorization"], "ApiKey secret-key")

    def test_rejected_key_rate_limit_and_unreadable_token(self) -> None:
        self.garmin.session.get.side_effect = [reply(status=429)]
        with self.assertRaisesRegex(GarminError, "rate limit"):
            self.garmin.test_read(self.athlete)
        self.garmin._bearer.clear()
        self.garmin.session.post.return_value = reply(status=403)
        with self.assertRaisesRegex(GarminError, "geweigerd"):
            self.garmin.test_read(self.athlete)
        self.garmin.session.post.return_value = reply(text="not-a-jwt")
        self.assertEqual(self.garmin._token(self.athlete), "not-a-jwt")

    def test_activities_are_mapped_and_not_analysed_twice(self) -> None:
        rows = [
            self.RUN,
            {**self.RUN, "activityId": 12, "startTimeLocal": "2026-12-02 12:00:00", "distance": 1500.0},  # very slow
            {**self.RUN, "activityId": 13, "startTimeLocal": "2026-12-03 12:00:00", "activityType": {"typeKey": "gravel_cycling"}},
            {**self.RUN, "activityId": 14, "startTimeLocal": "2026-12-04 12:00:00", "activityType": {"typeKey": "treadmill_running"},
             "movingDuration": 600},
            {**self.RUN, "activityId": 15, "startTimeLocal": "broken"},
            {**self.RUN, "activityId": 16, "movingDuration": 0, "duration": 0},
            {**self.RUN, "activityId": None},
        ]
        self.answer({"/activitylist": reply({"activityList": rows}), "/download-service": reply(content=zipped())})
        with FakeFit(run_frames()).installed():
            new = self.garmin.pull_activities(self.athlete, days_back=60)
            self.assertEqual({a.external_id: a.sport_type for a in new},
                             {"11": "Run", "12": "Walk", "13": "Ride", "14": "VirtualRun"})
            run = next(a for a in self.db.list_activities("runner_a") if a.external_id == "11")
            self.assertEqual((run.perceived_effort, run.avg_hr, run.moving_time_sec), (6, 150.0, 1500))
            self.assertTrue(run.raw_json["_streams_checked"])
            self.assertGreater(run.training_load, 0)
            downloads = [c for c in self.garmin.session.get.call_args_list if "/download-service" in c[0][0]]
            self.assertEqual(len(downloads), 1)
            self.assertEqual(self.garmin.pull_activities(self.athlete, days_back=60), [])
        downloads = [c for c in self.garmin.session.get.call_args_list if "/download-service" in c[0][0]]
        self.assertEqual(len(downloads), 1)
        self.assertIn("0 nieuw", self.db.last_sync_log("runner_a", "garmin")["message"])

    def test_a_broken_fit_file_does_not_stop_the_sync(self) -> None:
        self.answer({"/activitylist": reply([self.RUN]), "/download-service": reply(content=zipped("x.txt"))})
        with FakeFit([]).installed(), self.assertLogs("integrations.garmin", "WARNING"):
            self.assertEqual(len(self.garmin.pull_activities(self.athlete)), 1)

    def test_nothing_happens_without_a_key(self) -> None:
        self.athlete.garmin_api_key = ""
        self.assertEqual(self.garmin.pull_activities(self.athlete), [])
        self.assertEqual(self.garmin.pull_wellness(self.athlete), 0)
        self.garmin.session.get.assert_not_called()

    def test_gps_import_retries_failed_downloads_and_stops_at_the_rate_limit(self) -> None:
        rows = [{**self.RUN, "activityId": i} for i in (1, 2, 3)] + [{**self.RUN, "activityId": 4, "startLatitude": None}]
        downloads = {"1": reply(status=500), "2": reply(content=b"fit"), "3": reply(content=zipped("x.txt"))}

        def get(url, **_):
            return reply(rows) if "/activitylist" in url else downloads[url.rsplit("/", 1)[1]]

        self.garmin.session.get.side_effect = get
        with FakeFit(run_frames(300)).installed(), patch("integrations.garmin.time.sleep"):
            self.assertEqual(self.garmin.import_run_tracks(self.athlete, days_back=30), (2, 1))
            self.assertEqual(self.db.list_run_track_ids("runner_a"), {"2", "3"})
            self.assertEqual(len(self.db.list_run_tracks("runner_a")), 1)  # 3 has no usable GPS
            downloads["1"] = reply(status=429)
            with self.assertRaises(GarminError):
                self.garmin.import_run_tracks(self.athlete)

    def test_wellness_combines_three_sources(self) -> None:
        day = date.today().isoformat()
        self.answer({
            "/dailysummaries": reply({"dailySummaries": [
                {"calendarDate": day, "heartRate": {"restingValue": 48}, "movement": {"steps": {"value": 9000}},
                 "pulseOx": {"avgValue": 96}, "respiration": {"avgValue": 14}},
                {"calendarDate": "nonsense"},
            ]}),
            "/hrv-service": reply({"hrvSummaries": [{"calendarDate": day, "lastNightAvg": 62}]}),
            "/sleep-service": reply([{"dailySleepDTO": {"calendarDate": day, "sleepTimeSeconds": 27000}}]),
        })
        self.assertEqual(self.garmin.pull_wellness(self.athlete, days=3), 1)
        w = self.db.list_wellness("runner_a", since=date.today())[0]
        self.assertEqual((w.resting_hr, w.hrv_ms, w.sleep_secs, w.steps, w.spo2_pct), (48.0, 62.0, 27000, 9000, 96.0))

        # One source down: keep the rest. Everything down: report an error.
        self.answer({"/dailysummaries": reply([{"calendarDate": day, "restingHeartRate": 50}]),
                     "/hrv-service": reply(status=500), "/sleep-service": reply(status=500)})
        self.assertEqual(self.garmin.pull_wellness(self.athlete, days=3), 1)
        self.assertIn("Deels mislukt", self.db.last_sync_log("runner_a", "garmin")["message"])
        self.garmin.session.get.side_effect = requests.ConnectionError("offline")
        self.assertEqual(self.garmin.pull_wellness(self.athlete), 0)
        self.assertEqual(self.db.last_sync_log("runner_a", "garmin")["status"], "error")


class GarminPushTests(GarminTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.api = MagicMock()
        self.api.client.dumps.return_value = '{"token": 1}'
        self.api.login.return_value = ("ok", None)
        self.api.upload_workout.return_value = {"workoutId": 77}
        self.api.schedule_workout.return_value = {"workoutScheduleId": 88}
        self.api.create_course.return_value = {"courseId": 99}
        self.api.get_device_last_used.return_value = {"userDeviceId": 5}
        module = ModuleType("garminconnect")
        module.Garmin = MagicMock(return_value=self.api)
        installed = patch.dict(sys.modules, {"garminconnect": module})
        installed.start()
        self.addCleanup(installed.stop)
        self.service.recalculate_plan("runner_a", fetch_weather=False, sync_external_calendar=False, push_to_watch=False)
        self.workout = next(w for w in self.db.list_planned_workouts("runner_a", start_date=date.today()) if w.steps)
        self.workout.scheduled_date = date.today() + timedelta(days=1)

    def connect(self) -> None:
        self.garmin._save_tokens("runner_a", self.api)

    def test_login_stores_only_tokens_and_logout_removes_them(self) -> None:
        self.assertTrue(self.garmin.push_library_available())
        self.assertFalse(self.garmin.push_configured(self.athlete))
        self.assertEqual(self.garmin.connect_push(self.athlete, "a@example.com", "my-password"), "ok")
        path = self.garmin._token_file("runner_a")
        self.assertEqual(path.read_text(), '{"token": 1}')
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        self.garmin.disconnect_push("runner_a")
        self.assertFalse(self.garmin.push_configured(self.athlete))

    def test_login_with_a_code(self) -> None:
        self.api.login.return_value = ("needs_mfa", "state")
        self.assertEqual(self.garmin.connect_push(self.athlete, "a@example.com", "pw"), "needs_mfa")
        self.assertTrue(self.garmin.mfa_pending("runner_a"))
        self.garmin.finish_mfa(self.athlete, " 123456 ")
        self.api.resume_login.assert_called_once_with("state", "123456")
        self.assertTrue(self.garmin.push_configured(self.athlete))
        with self.assertRaisesRegex(GarminError, "verlopen"):
            self.garmin.finish_mfa(self.athlete, "123456")
        self.garmin._pending_mfa["runner_a"] = ((self.api, "s"), time.time() - 700)
        self.assertFalse(self.garmin.mfa_pending("runner_a"))

    def test_push_is_idempotent_updates_changes_and_removes_old_workouts(self) -> None:
        self.assertEqual(self.garmin.push_planned_workouts(self.athlete, [self.workout]), 0)  # not connected
        self.connect()
        self.assertEqual(self.garmin.push_planned_workouts(self.athlete, [self.workout]), 1)
        self.api.schedule_workout.assert_called_once_with(77, self.workout.scheduled_date.isoformat())
        self.assertEqual(self.garmin.push_planned_workouts(self.athlete, [self.workout]), 0)
        self.assertEqual(self.api.upload_workout.call_count, 1)

        self.workout.title = "Andere training"
        self.assertEqual(self.garmin.push_planned_workouts(self.athlete, [self.workout]), 1)
        self.assertEqual((self.api.update_workout.call_args[0][0], self.api.upload_workout.call_count), ("77", 1))

        self.workout.title = "Nog een"
        self.api.update_workout.side_effect = RuntimeError("deleted by the user")
        self.garmin.push_planned_workouts(self.athlete, [self.workout])
        self.assertEqual(self.api.upload_workout.call_count, 2)

        self.api.unschedule_workout.side_effect = RuntimeError("already gone")
        self.assertEqual(self.garmin.push_planned_workouts(self.athlete, []), 0)
        self.api.delete_workout.assert_called_once_with("77")
        self.assertEqual(self.db.get_garmin_pushes("runner_a"), {})

    def test_shadow_mode_far_workouts_and_past_entries_send_nothing(self) -> None:
        self.connect()
        self.athlete.shadow_mode = True
        self.assertEqual(self.garmin.push_planned_workouts(self.athlete, [self.workout]), 0)
        self.assertEqual(self.db.last_sync_log("runner_a", "watch_push")["status"], "skipped")
        self.athlete.shadow_mode = False
        self.workout.scheduled_date = date.today() + timedelta(days=8)
        self.db.set_garmin_push("runner_a", (date.today() - timedelta(days=2)).isoformat(), "1", "d", "2")
        self.assertEqual(self.garmin.push_planned_workouts(self.athlete, [self.workout]), 0)
        self.assertEqual(self.db.get_garmin_pushes("runner_a"), {})
        self.api.delete_workout.assert_not_called()
        self.api.upload_workout.assert_not_called()

    def test_failed_push_is_logged_and_raised(self) -> None:
        self.connect()
        self.api.upload_workout.return_value = {}
        with self.assertRaisesRegex(GarminError, "workoutId"):
            self.garmin.push_planned_workouts(self.athlete, [self.workout])
        self.assertEqual(self.db.last_sync_log("runner_a", "watch_push")["status"], "error")

    def test_course_upload(self) -> None:
        track = [{"Lat": 52.0, "Lon": 5.0, "Ele": 10.0}, {"Lat": 52.01, "Lon": 5.0, "Ele": 25.0}, {"Lat": 52.0, "Lon": 5.0, "Ele": 5.0}]
        with self.assertRaisesRegex(GarminError, "niet gekoppeld"):
            self.garmin.upload_course(self.athlete, "Route", track)
        self.connect()
        with self.assertRaisesRegex(GarminError, "te weinig"):
            self.garmin.upload_course(self.athlete, "Route", track[:1])
        cid, url = self.garmin.upload_course(self.athlete, "R" * 80, track)
        self.assertEqual((cid, url), ("99", "https://connect.garmin.com/modern/course/99"))
        sent = self.api.create_course.call_args[0][0]
        self.assertEqual((len(sent["courseName"]), sent["elevationGainMeter"], sent["elevationLossMeter"]), (48, 15.0, 20.0))
        self.assertEqual(sent["rulePK"], 2)  # private
        self.assertAlmostEqual(sent["distanceMeter"], 2224, delta=5)
        self.assertIn("/99/5?", self.api.client.post.call_args[1]["json"][0]["messageUrl"])

        self.api.get_device_last_used.side_effect = RuntimeError("no watch")  # the course itself is still saved
        self.assertEqual(self.garmin.upload_course(self.athlete, "Route", track)[0], "99")
        self.api.create_course.return_value = None
        with self.assertRaisesRegex(GarminError, "courseId"):
            self.garmin.upload_course(self.athlete, "Route", track)

    def test_course_delete(self) -> None:
        self.assertFalse(self.garmin.delete_course(self.athlete, "99"))  # not connected
        self.connect()
        self.assertTrue(self.garmin.delete_course(self.athlete, "99"))
        with patch("integrations.garmin.time.sleep") as sleep:
            self.api.delete_course.side_effect = [RuntimeError("429 not yet ready"), None]
            self.assertTrue(self.garmin.delete_course(self.athlete, "99"))
            self.assertEqual(sleep.call_count, 1)
        self.api.delete_course.side_effect = RuntimeError("404 not found")
        self.assertTrue(self.garmin.delete_course(self.athlete, "99"))
        self.api.delete_course.side_effect = RuntimeError("500")
        self.assertFalse(self.garmin.delete_course(self.athlete, "99"))
