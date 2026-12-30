"""Intervals.icu, Strava, weather, Web Push and configuration. No request leaves the machine."""

from __future__ import annotations

import os
import stat
import subprocess
import time
import unittest
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlparse

import requests

import config
from integrations import weather
from integrations.strava import StravaClient
from integrations.web_push import WebPushManager, is_valid_push_endpoint
from tests.base import RunCoachTestCase


def reply(data=None, status: int = 200) -> MagicMock:
    resp = MagicMock(status_code=status, content=b"x", text="")
    resp.json.return_value = data
    if status >= 400:
        resp.raise_for_status.side_effect = requests.HTTPError(f"HTTP {status}")
    return resp


class IntervalsTests(RunCoachTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.icu = self.service.intervals
        self.icu.session = MagicMock()
        no_weather = patch("integrations.weather.fetch_historical_weather", return_value=(None, None))
        no_weather.start()
        self.addCleanup(no_weather.stop)
        self.athlete = self.db.get_athlete("runner_b")
        self.athlete.intervals_athlete_id, self.athlete.intervals_api_key, self.athlete.shadow_mode = "i1", "k", False
        self.db.upsert_athlete(self.athlete)

    def test_activities_with_streams_are_imported_once(self) -> None:
        day = date.today() - timedelta(days=2)
        run = {"id": "r1", "type": "Run", "distance": 4200, "moving_time": 1500, "start_date_local": f"{day}T18:00:00",
               "average_heartrate": 150, "average_cadence": 84, "icu_rpe": 6, "average_weather_temp": 9}
        rows = [run, {**run, "id": "w1", "distance": 1500}, {**run, "id": "h1", "type": "Hike"}, {**run, "id": "x", "moving_time": 0},
                {**run, "id": "y", "start_date_local": "broken"}, "stub"]
        n = 1500
        streams = [{"type": "time", "data": list(range(n))}, {"type": "velocity_smooth", "data": [2.8] * n},
                   {"type": "heartrate", "data": [150] * n}, {"type": "distance", "data": [2.8 * i for i in range(n)]}]
        self.icu.session.get.side_effect = lambda url, **_: reply(rows if url.endswith("/activities") else streams)
        new = self.icu.pull_activities(self.athlete)
        self.assertEqual({a.external_id: a.sport_type for a in new}, {"r1": "Run", "w1": "Walk", "h1": "Walk"})
        saved = next(a for a in self.db.list_activities("runner_b") if a.external_id == "r1")
        self.assertEqual((saved.avg_cadence, saved.perceived_effort), (168.0, 6))
        self.assertTrue(saved.raw_json["_streams_checked"])
        calls = self.icu.session.get.call_count
        self.assertEqual(self.icu.pull_activities(self.athlete), [])
        self.assertEqual(self.icu.session.get.call_count, calls + 1)  # streams are not fetched again

    def test_unavailable_streams_are_skipped(self) -> None:
        for answer in (reply(status=500), reply([]), reply({"time": [1, 2]})):
            self.icu.session.get.side_effect = [answer]
            self.assertEqual(self.icu.pull_activity_streams(self.athlete, "r1"), {})
        self.icu.session.get.side_effect = requests.ConnectionError("offline")
        self.assertEqual(self.icu.pull_activity_streams(self.athlete, "r1"), {})

    def test_wellness_and_automatic_checkin(self) -> None:
        today = date.today().isoformat()
        self.icu.session.get.return_value = reply([
            {"id": today, "restingHR": 47, "hrvSDNN": 55, "sleepSecs": 28800, "steps": 0, "weight": 70, "spO2": 40},
            {"id": "bad"}, {"id": (date.today() - timedelta(days=30)).isoformat(), "restingHR": 50, "hrv": 60}, {"id": today}, None])
        self.assertEqual(self.icu.pull_wellness(self.athlete), 2)
        w = self.db.list_wellness("runner_b", since=date.today())[0]
        self.assertEqual((w.resting_hr, w.hrv_type, w.weight_kg, w.steps, w.spo2_pct), (47.0, "SDNN", 70.0, None, None))
        checkin = self.db.get_latest_readiness("runner_b", date.today(), max_age_days=0)
        self.assertEqual((checkin.sleep_quality, checkin.resting_hr), (5, 47))

        self.service.log_readiness("runner_b", energy=2, soreness=1, sleep_quality=2, note="Zelf ingevuld")
        self.icu.pull_wellness(self.athlete)  # a manual check-in is never overwritten
        self.assertEqual(self.db.get_latest_readiness("runner_b", date.today(), max_age_days=0).energy, 2)

    def test_push_sends_planned_workouts_and_removes_stale_ones(self) -> None:
        self.service.recalculate_plan("runner_b", fetch_weather=False, sync_external_calendar=False, push_to_watch=False)
        workouts = self.db.list_planned_workouts("runner_b", start_date=date.today())
        planned = [w for w in workouts if w.status == "planned"]
        self.icu.session.get.return_value = reply([
            {"id": 1, "external_id": "runcoach-runner_b-2020-01-01"}, {"id": 2, "external_id": "my-own-event"},
            {"id": 3, "external_id": f"runcoach-runner_b-{planned[0].scheduled_date}"}])
        self.icu.session.delete.return_value = reply(status=204)
        self.icu.session.post.return_value = reply([{"id": 500 + i} for i in range(len(planned))])
        self.assertEqual(self.icu.push_planned_workouts(self.athlete, workouts), len(planned))
        self.assertEqual([c[0][0].rsplit("/", 1)[1] for c in self.icu.session.delete.call_args_list], ["1"])
        sent = self.icu.session.post.call_args[1]["json"][0]
        self.assertEqual(sent["external_id"], f"runcoach-runner_b-{planned[0].scheduled_date}")
        self.assertIn(f"T{self.athlete.preferences.preferred_workout_hour:02d}" if planned[0].scheduled_date.weekday() < 5
                      else f"T{self.athlete.preferences.weekend_workout_hour:02d}", sent["start_date_local"])

        self.athlete.shadow_mode = True
        self.assertEqual(self.icu.push_planned_workouts(self.athlete, workouts), 0)
        self.assertEqual(self.icu.session.post.call_count, 1)


class StravaTests(RunCoachTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.strava = StravaClient(self.db, replace(self.settings, strava_client_id="id", strava_client_secret="sec"))
        self.athlete = self.db.get_athlete("runner_b")

    def token(self, access: str, expires_in: int) -> dict:
        return {"access_token": access, "refresh_token": "r", "expires_at": int(time.time()) + expires_in, "athlete": {"id": 5}}

    def test_login_refresh_and_import(self) -> None:
        query = parse_qs(urlparse(self.strava.build_authorize_url("runner_b", "https://x/cb", state="nonce")).query)
        self.assertEqual((query["state"], query["client_id"]), (["nonce"], ["id"]))
        self.assertEqual(self.strava.sync_activities(self.athlete), [])  # not connected yet
        with patch("integrations.strava.requests") as http:
            http.post.return_value = reply(self.token("old", 10))
            self.strava.exchange_code("runner_b", "code")
            http.post.return_value = reply(self.token("new", 9999))
            self.assertEqual(self.strava.ensure_valid_token("runner_b"), "new")
            self.assertEqual(self.strava.ensure_valid_token("runner_b"), "new")
            self.assertEqual(http.post.call_count, 2)
            run = {"id": 1, "sport_type": "Run", "start_date_local": "2026-12-01T18:00:00Z", "distance": 5000, "moving_time": 1700,
                   "elapsed_time": 1750, "average_heartrate": 151, "average_cadence": 85, "name": "Loop"}
            http.get.return_value = reply([run, {**run, "id": None}, {**run, "id": 2, "start_date_local": "broken"}])
            new = self.strava.sync_activities(self.athlete)
            self.assertEqual([(a.external_id, a.avg_cadence, a.avg_hr) for a in new], [("1", 170.0, 151.0)])
            self.assertEqual(self.strava.sync_activities(self.athlete), [])
            self.assertEqual(http.get.call_args[1]["headers"], {"Authorization": "Bearer new"})

    def test_expired_token_without_app_settings(self) -> None:
        self.db.save_oauth_token("runner_b", "strava", "a", "", 1, "", "")
        self.assertIsNone(self.strava.ensure_valid_token("runner_b"))


class WeatherTests(unittest.TestCase):
    def setUp(self) -> None:
        for cache in (weather._WEATHER_CACHE, weather._HIST_WEATHER_CACHE):
            cache.clear()
            self.addCleanup(cache.clear)

    def test_heat_slows_the_pace(self) -> None:
        factors = [weather.compute_heat_pace_factor(t, 70)[0] for t in (10, 18, 24, 40)]
        self.assertEqual(factors, sorted(factors))
        self.assertEqual((factors[0], factors[-1]), (1.0, 1.1))
        self.assertIn("gladheid", weather.compute_heat_pace_factor(-2, 80)[1])

    def test_forecast_is_cached_and_failures_give_nothing(self) -> None:
        daily = {"time": ["2027-01-01", "2027-01-02", "broken"], "temperature_2m_max": [12, None, 1], "temperature_2m_mean": [10],
                 "relative_humidity_2m_mean": [60, 60], "precipitation_sum": [12, 0], "wind_speed_10m_max": [10, 60], "weather_code": [3]}
        with patch("integrations.weather.requests.get") as get:
            get.side_effect = requests.ConnectionError("offline")
            self.assertEqual(weather.fetch_weather_forecast(52, 5), {})
            get.side_effect = [reply({"daily": daily})]
            first = weather.fetch_weather_forecast(52, 5)
            self.assertEqual(weather.fetch_weather_forecast(52, 5), first)
        self.assertEqual(len(first), 2)
        self.assertIn("regen", first[date(2027, 1, 1)].advisory)
        self.assertIn("waaiend", first[date(2027, 1, 2)].advisory)

    def test_weather_of_a_past_run(self) -> None:
        with patch("integrations.weather.requests.get") as get:
            for days, host in ((2, "api.open-meteo.com"), (60, "archive-api.open-meteo.com")):
                start = datetime.now().replace(hour=18, minute=5) - timedelta(days=days)
                get.return_value = reply({"hourly": {"time": [f"{start.date()}T18:00", "2020-01-01T18:00"],
                                                     "temperature_2m": [7.26, 1], "dew_point_2m": [None, 1]}})
                self.assertEqual(weather.fetch_historical_weather(52, 5, start), (7.3, None))
                self.assertEqual(urlparse(get.call_args[0][0]).hostname, host)
            calls = get.call_count
            weather.fetch_historical_weather(52, 5, start)
            weather.fetch_historical_weather(52, 5, datetime.now() + timedelta(days=2))
            self.assertEqual(get.call_count, calls)
            get.side_effect = requests.ConnectionError("offline")
            self.assertEqual(weather.fetch_historical_weather(53, 5, start), (None, None))

    def test_place_names(self) -> None:
        self.assertEqual(weather.resolve_location("52.1; 5.2")[:2], (52.1, 5.2))
        self.assertIsNone(weather.resolve_location(" "))
        rows = [{"name": "Utrecht", "country_code": "ZA", "latitude": -27, "longitude": 30, "population": 9e6},
                {"name": "Utrecht", "admin1": "Provincie Utrecht", "country_code": "NL", "latitude": 52.09, "longitude": 5.12}]
        with patch("integrations.weather.requests.get", return_value=reply({"results": rows})) as get:
            self.assertEqual(weather.resolve_location("Utrecht"), (52.09, 5.12, "Utrecht, Provincie Utrecht, NL"))
            self.assertEqual(weather.resolve_location("Utrecht, ZA")[0], -27.0)
            self.assertEqual(get.call_args[1]["params"]["countryCode"], "ZA")
            get.return_value = reply({})
            self.assertIsNone(weather.resolve_location("Nergens"))
            get.side_effect = requests.ConnectionError("offline")
            with self.assertRaises(requests.ConnectionError):
                weather.resolve_location("Utrecht")


def dns(*ips: str):
    return patch("integrations.web_push.socket.getaddrinfo", return_value=[(2, 1, 6, "", (ip, 443)) for ip in ips])


class WebPushTests(RunCoachTestCase):
    def test_only_public_https_endpoints_are_allowed(self) -> None:
        with dns("142.250.1.1"):
            self.assertTrue(is_valid_push_endpoint("https://push.example.com/x"))
            self.assertFalse(is_valid_push_endpoint("http://push.example.com/x"))
            self.assertFalse(is_valid_push_endpoint("https://"))
        for ip in ("127.0.0.1", "10.0.0.5", "169.254.169.254", "::1"):
            with dns("142.250.1.1", ip):
                self.assertFalse(is_valid_push_endpoint("https://push.example.com/x"), ip)
        with dns():
            self.assertFalse(is_valid_push_endpoint("https://push.example.com/x"))

    def test_delivery_is_signed_and_expired_subscriptions_are_removed(self) -> None:
        data = Path(self._tmp.name) / "push"
        push = WebPushManager(self.db, data)
        self.assertEqual(stat.S_IMODE((data / "vapid_private.pem").stat().st_mode), 0o600)
        self.assertEqual(WebPushManager(self.db, data).public_key_b64url, push.public_key_b64url)  # keys are kept
        for name in ("ok", "gone", "busy", "down"):
            self.db.upsert_push_subscription("runner_b", f"https://push.example.com/{name}", "p", "a", "test")

        def post(url, headers, timeout):
            if url.endswith("down"):
                raise requests.ConnectionError("offline")
            return MagicMock(status_code={"ok": 201, "gone": 410, "busy": 500}[url.rsplit("/", 1)[1]], text="")

        with dns("142.250.1.1"), patch("integrations.web_push.requests.post", side_effect=post) as sent:
            res = push.send_to_athlete("runner_b", "Titel", "Tekst", kind="run")
        self.assertEqual(res, {"subscriptions": 4, "sent": 1, "failed": 3})
        self.assertEqual(len(self.db.list_push_subscriptions("runner_b")), 3)
        self.assertEqual(self.db.list_notifications("runner_b")[0]["title"], "Titel")
        headers = sent.call_args[1]["headers"]
        self.assertEqual(headers["Urgency"], "high")
        self.assertEqual(len(headers["Authorization"].split("t=")[1].split(",")[0].split(".")), 3)
        with dns("10.0.0.1"), patch("integrations.web_push.requests.post") as sent:
            self.assertEqual(push.send_to_athlete("runner_b", "T", "B")["sent"], 0)
            sent.assert_not_called()

    def test_signature_verifies_with_the_public_key(self) -> None:
        import base64

        push = WebPushManager(self.db, Path(self._tmp.name) / "push")
        head, payload, sig = push._build_vapid_jwt("https://push.example.com/x").split(".")
        raw = base64.urlsafe_b64decode(sig + "==")
        self.assertEqual(len(raw), 64)

        def der_int(b: bytes) -> bytes:
            b = b.lstrip(b"\x00") or b"\x00"
            b = b"\x00" + b if b[0] & 0x80 else b
            return b"\x02" + bytes([len(b)]) + b

        body = der_int(raw[:32]) + der_int(raw[32:])
        sig_file, pub_file = push.data_dir / "sig", push.data_dir / "pub.pem"
        sig_file.write_bytes(b"\x30" + bytes([len(body)]) + body)
        subprocess.run(["openssl", "ec", "-in", str(push.priv_pem), "-pubout", "-out", str(pub_file)], check=True, capture_output=True)
        res = subprocess.run(["openssl", "dgst", "-sha256", "-verify", str(pub_file), "-signature", str(sig_file)],
                             input=f"{head}.{payload}".encode(), capture_output=True)
        self.assertEqual(res.returncode, 0, res.stderr)


class ConfigTests(unittest.TestCase):
    def test_values_are_saved_privately_and_read_back(self) -> None:
        with TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=True):
            path = Path(tmp) / "config" / "env"
            path.parent.mkdir()
            path.write_text("# note\nA='quoted'\nbroken line\nB=1\n")
            config.save_env_values({"B": " 2 ", "C": ""}, path)
            self.assertEqual(path.read_text(), "A=quoted\nB=2\n")
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            os.environ["B"] = "from the environment"
            with patch.object(config, "ENV_CANDIDATES", [path]):
                config.load_env()
            self.assertEqual((os.environ["A"], os.environ["B"]), ("quoted", "from the environment"))

    def test_settings_per_athlete(self) -> None:
        env = {
            "RUNCOACH_TELEGRAM_BOT_TOKEN": "main", "RUNCOACH_TELEGRAM_BOT_TOKEN_RUNNER_A": "own",
            "RUNCOACH_RUNGO_EMAIL": "all@example.com", "RUNCOACH_RUNGO_PASSWORD_RUNNER_A": "pw",
            "RUNCOACH_LOGIN_QUICK_USERS": "runner_a:Anna, bob,,", "RUNCOACH_AGY_ENABLED": "0",
            "RUNCOACH_TELEGRAM_ALLOWED_CHAT_IDS": "1, 2", "RUNCOACH_TILE_URL": "", "RUNCOACH_PUBLIC_BASE_URL": "https://runcoach.example.com/",
        }
        with patch.dict(os.environ, env, clear=True), patch.object(config, "ENV_CANDIDATES", []), patch("pathlib.Path.home", return_value=Path("/tmp")):
            s = config.get_settings()
        self.assertEqual((s.token_for_athlete("Runner_A"), s.token_for_athlete("runner_b")), ("own", "main"))
        self.assertEqual(s.rungo_credentials_for_athlete("runner_a"), ("all@example.com", "pw"))
        self.assertEqual(s.rungo_credentials_for_athlete("runner_b"), ("all@example.com", ""))
        self.assertEqual(s.login_quick_users, (("runner_a", "Anna"), ("bob", "Bob")))
        self.assertEqual((s.agy_enabled, s.telegram_allowed_chat_ids, s.public_base_url), (False, ("1", "2"), "https://runcoach.example.com"))
        self.assertIn("openstreetmap", s.tile_url)
