"""Systeemstatus: the active checks, what the admin sees, and how a rate-limited service is left alone."""

from __future__ import annotations

import io
import sqlite3
import sys
import threading
from contextlib import redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock, patch

import requests

import checks
import cli
from coach.connection import Connection
from db import Database
from db.schema import SCHEMA_VERSION
from integrations import status
from integrations.garmin import GarminError
from integrations.web_push import WebPushManager
from tests.test_web_actions import TODAY, WebTestCase

PAGE = "/?athlete=runner_a&tab=settings&section=admin"


def answer(code: int = 200, headers: dict | None = None, text: str = "") -> MagicMock:
    resp = MagicMock(status_code=code, headers=headers or {}, text=text, content=b"[]")
    resp.json.return_value = []
    if code >= 400:
        resp.raise_for_status.side_effect = requests.HTTPError(f"{code} Error", response=resp)
    return resp


class Net:
    """Stands in for every HTTP request of the checks: answers 200 unless a part of the URL says otherwise."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.answers: dict[str, object] = {}

    def __call__(self, method: str, url: str, **kwargs) -> MagicMock:
        self.calls.append((method, url))
        found = next((a for part, a in self.answers.items() if part in url), None)
        if isinstance(found, BaseException):
            raise found
        resp = found or answer()
        resp.__enter__.return_value = resp
        return resp

    def count(self, part: str) -> int:
        return sum(part in url for _m, url in self.calls)


class StatusTestCase(WebTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.net = Net()
        for name, fake in (("requests.request", self.net), ("connection", lambda _s: None)):
            patcher = patch(f"checks.{name}", fake)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.garmin = self.service.garmin
        self.garmin.session = MagicMock()
        self.garmin.session.post.return_value = answer(text="bearer-token")
        self.garmin.session.get.return_value = answer()

    def link_garmin(self) -> None:
        runner = self.athlete()
        runner.garmin_api_key = "key-abc123secret"
        self.db.upsert_athlete(runner)

    def fake_garminconnect(self) -> MagicMock:
        token = self.garmin._token_file("runner_a")
        token.parent.mkdir(parents=True, exist_ok=True)
        token.write_text("{}")
        api = MagicMock()
        api.client.dumps.return_value = "{}"
        api.client._token_expires_soon.return_value = False
        module = ModuleType("garminconnect")
        module.Garmin = MagicMock(return_value=api)
        installed = patch.dict(sys.modules, {"garminconnect": module})
        installed.start()
        self.addCleanup(installed.stop)
        return api

    def page(self, client=None) -> str:
        html = (client or self.web).get(PAGE).get_data(as_text=True)
        return html.split('<div class="card sys-status">')[1].split("Wie gebruiken")[0].split(">Gebruikers</h2>")[0] if "sys-status" in html else ""

    def check(self, **how) -> int:
        return checks.run_checks(self.service, **how)

    def verdict(self) -> str:
        return self.page().split('role="status">')[1].split("</div></div>")[0]

    def result(self, key: str, aid: str = "") -> dict:
        return self.db.get_service_status(f"check:{key}", aid) or {}

    def age(self, key: str, aid: str = "", **ago) -> None:
        when = status.utc(datetime.now(timezone.utc) - timedelta(**ago))
        column = "error_at" if self.result(key, aid).get("error") else "ok_at"
        self.db.set_service_status(f"check:{key}", aid, **{column: when})

    def rows(self, component: str) -> list[dict]:
        return [r for r in self.db.recent_sync_logs(100) if r["component"] == component]


class AccessTests(StatusTestCase):
    def test_only_the_admin_gets_the_card(self) -> None:
        self.assertIn("Systeemstatus", self.page())
        for url in (PAGE, "/?athlete=runner_b&tab=settings&section=admin"):
            html = self.login("runner_b").get(url).get_data(as_text=True)
            self.assertNotIn("Systeemstatus", html)
            self.assertNotIn('class="card sys-status"', html)

    def test_drawing_the_page_calls_no_service(self) -> None:
        self.link_garmin()
        with patch.object(requests.Session, "request", side_effect=AssertionError("called")), \
             patch("requests.get", side_effect=AssertionError("called")), \
             patch("requests.post", side_effect=AssertionError("called")):
            self.assertIn("Logboek", self.page())
        self.garmin.session.get.assert_not_called()
        self.assertEqual(self.net.calls, [])

    def test_the_button_is_for_the_admin_and_checks_the_origin(self) -> None:
        other = self.login("runner_b")
        self.assertEqual(other.post("/actions/check_now", data={"athlete_id": "runner_b"}).status_code, 403)
        forged = self.web.post("/actions/check_now", data={"athlete_id": "runner_a"}, headers={"Origin": "https://evil.example"})
        self.assertEqual(forged.status_code, 403)
        self.assertEqual(self.net.calls, [])


class VerdictTests(StatusTestCase):
    def setUp(self) -> None:
        super().setUp()
        checks.beat(self.db)

    def test_nothing_checked_yet_is_not_all_fine(self) -> None:
        html = self.page()
        self.assertIn("Nog niet alles is gecontroleerd", html)
        self.assertNotIn("Alles werkt", html)

    def test_all_good_and_unconfigured_is_one_collapsed_line(self) -> None:
        self.check()
        html = self.page()
        self.assertIn("Alles werkt", html)
        self.assertIn("<summary>Niet ingesteld (dat is geen fout)</summary>", html)
        self.assertIn("Gecontroleerd vandaag", html)
        self.assertNotIn("Nog niet gebruikt", html)
        self.assertNotIn("pill-red", html)
        # a job that has not had its turn, or that failed, does not change the verdict
        self.assertIn("Nog niet aan de beurt", html)
        self.db.set_service_status("job:audit", "", error_at=status.utc(), error="other")
        self.assertIn("Alles werkt", self.verdict())
        self.assertIn("Automatische taken (1 niet gelukt)", self.page())

    def test_the_verdict_rests_on_checks_not_on_what_the_app_did(self) -> None:
        self.check()
        status.fail("weather", problem="503", db=self.db)
        self.assertIn("Alles werkt", self.verdict())

    def test_every_connection_is_checked_with_a_read(self) -> None:
        self.link_garmin()
        api = self.fake_garminconnect()
        runner = self.athlete()
        runner.intervals_athlete_id, runner.intervals_api_key = "i1", "secret-key-1"
        runner.external_calendar_ics_url = "webcal://calendar.example/abc.ics"
        self.db.upsert_athlete(runner)
        self.db.save_oauth_token("runner_a", "strava", "tok", "ref", 2_000_000_000)
        self.db.upsert_push_subscription("runner_a", "https://push.example/x", "p", "a")
        self.service.settings = replace(self.settings, telegram_bot_token="111:tg", anthropic_api_key="k", coach_provider="claude")
        self.net.answers["calendar.example"] = ok = answer()
        ok.iter_content.return_value = iter([b"BEGIN:VCALENDAR"])
        WebPushManager(self.db, self.db_path.parent)  # makes the keys, as the app does
        conn = Connection("anthropic", "k", "some-model")
        with patch("checks.connection", return_value=conn), patch("checks._is_safe_calendar_url", return_value=True):
            self.check()
        html = self.page()
        self.assertIn("Alles werkt", html)
        for url in ("intervals.icu/api/v1/athlete/i1", "strava.com/api/v3/athlete", "getMe", "api.anthropic.com/v1/models/",
                    "api.open-meteo.com", "/api/status", "elevation-tiles-prod", "tile.openstreetmap.org/0/0/0.png"):
            self.assertEqual(self.net.count(url), 1, url)
        self.assertEqual({m for m, _u in self.net.calls}, {"GET", "HEAD"})
        self.assertIn("alleen met de testknop", html)
        # Garmin watch upload: one read with the stored session, no password login, nothing sent
        api.client.connectapi.assert_called_once_with("/userprofile-service/socialProfile")
        self.assertEqual([c[0] for c in api.method_calls if not c[0].startswith("client.")], [])
        api.login.assert_not_called()
        self.assertEqual(self.garmin.session.get.call_count, 1)

    def test_openrouter_credit(self) -> None:
        conn = Connection("openrouter", "k", "m")
        resp = self.net.answers["openrouter.ai"] = answer()
        resp.json.return_value = {"data": {"limit_remaining": 4.5}}
        with patch("checks.connection", return_value=conn):
            self.check()
            self.assertIn("Nog $4.50 binnen de limiet", self.page())
            resp.json.return_value = {"data": {"limit_remaining": 0}}
            self.age("coach", hours=2)
            self.check()
            self.assertIn("Het tegoed is op", self.verdict())
            self.assertIn("Probleem", self.verdict())
        self.assertEqual(self.net.count("openrouter.ai/api/v1/key"), 2)

    def test_dead_garmin_session_says_link_again(self) -> None:
        api = self.fake_garminconnect()
        api.client._token_expires_soon.return_value = True
        refused = RuntimeError("DI token refresh failed: 400")
        refused.status_code = 400
        api.client._refresh_di_token.side_effect = refused
        self.check()
        self.assertEqual(self.result("garmin_push", "runner_a")["error"], "auth")
        self.assertIn("Garmin: naar horloge sturen van Runner A: Opnieuw koppelen", self.verdict())
        self.assertIn("Probleem", self.verdict())
        api.client.connectapi.assert_not_called()
        api.login.assert_not_called()

    def test_refreshed_garmin_session_is_saved(self) -> None:
        api = self.fake_garminconnect()
        api.client._token_expires_soon.return_value = True
        api.client.dumps.return_value = "new-tokens"
        self.check()
        self.assertEqual(self.garmin._token_file("runner_a").read_text(), "new-tokens")

    def test_a_short_outage_is_a_warning_and_an_error_text_is_not_kept(self) -> None:
        self.check()
        self.net.answers["open-meteo"] = requests.ConnectionError("https://x/bot123:secret 52.09070")
        self.age("weather", hours=2)
        with self.assertLogs("runcoach.checks", "WARNING") as logs:
            self.check()
        self.assertIn("Let op", self.verdict())
        self.assertIn("Weerbericht: Geen antwoord", self.verdict())
        self.assertNotIn("secret", str(logs.output) + str(self.db.list_service_status()))

    def test_disk_database_and_scheduler(self) -> None:
        with patch("checks.shutil.disk_usage", return_value=SimpleNamespace(total=10**11, used=10**11, free=10**8)):
            self.check()
        self.assertIn("Probleem", self.verdict())
        self.assertIn("De schijf is bijna vol", self.verdict())
        self.assertEqual(self.result("database")["error"], "")
        self.db.set_service_status("scheduler", "", ok_at=status.utc(datetime.now(timezone.utc) - timedelta(hours=9)))
        self.assertIn("De planner staat stil", self.page())
        self.db.delete_service_status("scheduler")
        self.assertIn("start dan de planner", self.page())

    def test_linking_again_forgets_the_old_result(self) -> None:
        self.db.set_service_status("check:garmin_push", "runner_a", error_at=status.utc(), error="auth")
        self.act("garmin_push", op="logout")
        self.assertEqual(self.result("garmin_push", "runner_a"), {})


class ScheduleTests(StatusTestCase):
    def test_each_check_has_its_own_interval(self) -> None:
        self.fake_garminconnect()
        self.check()
        first = len(self.net.calls)
        self.assertEqual(self.check(), 0)
        for key, aid in (("weather", ""), ("tiles", ""), ("garmin_push", "runner_a")):
            self.age(key, aid, hours=2)
        self.assertEqual(self.check(), 1)  # only the weather: tiles once a day, the watch login twice
        self.assertEqual(len(self.net.calls), first + 1)
        self.age("garmin_push", "runner_a", hours=13)
        self.assertEqual(self.check(), 1)

    def test_start_up_and_button_leave_a_recent_garmin_check_alone(self) -> None:
        api = self.fake_garminconnect()
        self.check(startup=True)
        self.check(startup=True)
        self.check(manual=True)
        self.assertEqual(api.client.connectapi.call_count, 1)
        self.age("garmin_push", "runner_a", hours=4)
        self.check(startup=True)
        self.assertEqual(api.client.connectapi.call_count, 2)

    def test_button_runs_the_checks_once_per_five_minutes(self) -> None:
        self.assertEqual(self.act("check_now"), "Controle klaar.")
        calls = len(self.net.calls)
        self.assertTrue(calls)
        self.assertIn("Je hebt net gecontroleerd", self.act("check_now"))
        self.assertEqual(len(self.net.calls), calls)

    def test_button_does_not_wait_for_a_slow_service(self) -> None:
        release = threading.Event()
        with patch("checks.requests.request", side_effect=lambda *a, **k: release.wait(10) and answer()), \
             patch("web.routes.integrations.CHECK_WAIT_SEC", 0.05):
            self.assertIn("De controle loopt nog", self.act("check_now"))
            self.assertIn("Er wordt nu gecontroleerd", self.page())
            self.assertEqual(self.check(), 0)  # no second run next to it
            self.assertIn("Er loopt al een controle", self.act("check_now"))
            release.set()
            for worker in threading.enumerate():
                if worker is not threading.current_thread() and worker.daemon:
                    worker.join(5)
        self.assertNotIn("Er wordt nu gecontroleerd", self.page())

    def test_the_scheduler_command_beats_and_checks(self) -> None:
        with patch.object(cli, "RunCoachService", return_value=self.service), patch("sys.argv", ["cli.py", "check", "--startup"]), \
             redirect_stdout(io.StringIO()):
            cli.main()
        self.assertIsNotNone(self.db.get_service_status("scheduler"))
        self.assertTrue(self.result("database")["ok_at"])


class RateLimitTests(StatusTestCase):
    def setUp(self) -> None:
        super().setUp()
        checks.beat(self.db)

    def test_read_is_left_alone_and_the_page_says_so(self) -> None:
        self.link_garmin()
        self.garmin.session.get.return_value = answer(429, {"Retry-After": "7200"})
        self.service.sync_athlete("runner_a")
        # one request that was refused; everything after it was not sent
        self.assertEqual(self.garmin.session.get.call_count, 1)
        self.service.sync_athlete("runner_a")
        self.assertEqual(self.garmin.session.get.call_count, 1)
        row = self.db.get_service_status("garmin_read", "runner_a")
        wait = status.parse_utc(row["limited_until"]) - datetime.now(timezone.utc)
        self.assertGreater(wait, timedelta(minutes=110))
        self.check()  # leaves a paused service alone
        self.assertEqual(self.garmin.session.get.call_count, 1)
        html = self.page()
        self.assertIn("Let op", html)
        self.assertIn("Te veel aanvragen (rate limit): we wachten tot ", html)
        self.assertEqual(self.rows("garmin")[0]["status"], "skipped")

        past = status.utc(datetime.now(timezone.utc))
        self.db.set_service_status("garmin_read", "runner_a", paused_until=past, limited_until=past)
        self.garmin.session.get.return_value = answer()
        self.check()
        self.assertIn("Alles werkt", self.verdict())

    def test_without_a_time_from_garmin_we_wait_an_hour(self) -> None:
        self.link_garmin()
        self.garmin.session.get.return_value = answer(429)
        with self.assertRaisesRegex(GarminError, "rate limit"):
            self.garmin.test_read(self.athlete())
        row = self.db.get_service_status("garmin_read", "runner_a")
        self.assertIsNone(row["limited_until"])
        wait = status.parse_utc(row["paused_until"]) - datetime.now(timezone.utc)
        self.assertTrue(timedelta(minutes=58) < wait <= timedelta(minutes=60))
        self.assertIn("we wachten tot", self.page())

    def test_push_stops_keeps_its_bookkeeping_and_waits(self) -> None:
        api = self.fake_garminconnect()
        yesterday_plus = (TODAY + timedelta(days=1)).isoformat()
        self.db.set_garmin_push("runner_a", yesterday_plus, "11", "old", "22")
        api.unschedule_workout.side_effect = RuntimeError("429 Too Many Requests")
        runner = self.athlete()
        runner.shadow_mode = False
        with self.assertRaises(RuntimeError):
            self.garmin.push_planned_workouts(runner, [])
        self.assertIn(yesterday_plus, self.db.get_garmin_pushes("runner_a"))  # not forgotten while still in Garmin
        api.delete_workout.assert_not_called()
        self.assertEqual(self.garmin.push_planned_workouts(runner, []), 0)
        self.assertEqual(api.login.call_count, 1)
        self.assertEqual(self.rows("watch_push")[0]["status"], "skipped")
        self.assertIn("we wachten tot", self.page())
        self.check()
        self.assertEqual(api.client.connectapi.call_count, 0)
        runner.watch_platform = "garmin"
        self.db.upsert_athlete(runner)
        self.assertIn("Watch-sync wacht", self.web.get("/?athlete=runner_a").get_data(as_text=True))


    def test_a_429_on_a_check_pauses_that_service(self) -> None:
        self.net.answers["open-meteo"] = answer(429, {"Retry-After": "7200"})
        self.check()
        wait = checks.blocked_until(self.db, "weather") - datetime.now(timezone.utc)
        self.assertTrue(timedelta(minutes=118) < wait <= timedelta(minutes=120))
        self.age("weather", hours=3)
        self.check(manual=True)
        self.assertEqual(self.net.count("open-meteo"), 1)
        self.assertIn("Weerbericht: Te veel aanvragen", self.verdict())
        # after the pause it is looked at again at the next run
        past = status.utc(datetime.now(timezone.utc) - timedelta(seconds=5))
        self.db.set_service_status("weather", "", paused_until=past, limited_until=past)
        del self.net.answers["open-meteo"]
        self.check()
        self.assertIn("Alles werkt", self.verdict())

    def test_a_429_on_the_watch_login_pauses_the_upload_too(self) -> None:
        api = self.fake_garminconnect()
        api.client.connectapi.side_effect = RuntimeError("API Error 429")
        self.check()
        self.assertIsNotNone(status.paused_until("garmin_push", "runner_a", db=self.db))
        with self.assertRaisesRegex(GarminError, "beperkt ons"):
            self.garmin._push_api(self.athlete())


class ActionLogTests(StatusTestCase):
    def test_sync_and_plan_have_a_duration_and_a_sync_logs_no_extra_plan_row(self) -> None:
        before = len(self.rows("plan"))
        self.service.sync_athlete("runner_a")
        sync = self.rows("sync")[0]
        self.assertEqual((sync["status"], sync["athlete_id"]), ("ok", "runner_a"))
        self.assertIsInstance(sync["duration_ms"], int)
        self.assertEqual(len(self.rows("plan")), before)
        self.service.recalculate_plan("runner_a", fetch_weather=False, sync_external_calendar=False, push_to_watch=False)
        self.assertEqual(len(self.rows("plan")), before + 1)
        html = self.page()
        self.assertIn("Alles bijwerken", html)
        self.assertIn("duurde 0,", html)

    def test_a_failed_route_is_logged(self) -> None:
        with self.assertRaises(ValueError):
            self.service.routing.generate_for_workout("runner_a", TODAY + timedelta(days=300))
        row = self.rows("routing")[0]
        self.assertEqual(row["status"], "error")
        self.assertIsNotNone(row["duration_ms"])
        self.assertIn("Geen geplande training", self.page())

    def test_problems_filter_holds_only_problems(self) -> None:
        self.db.log_sync("strava", "ok", "goed-gegaan", "runner_a")
        self.db.log_sync("strava", "error", "503 Server Error", "runner_a")
        html = self.page()
        problems = html.split('<div class="sys-problems">')[1]
        self.assertIn("Storing bij de dienst zelf.", problems)
        self.assertNotIn("goed-gegaan", problems)
        self.assertIn("goed-gegaan", html)
        self.assertIn("Alleen problemen", html)

    def test_secrets_and_places_are_not_stored_or_shown(self) -> None:
        nasty = ("401 Client Error for url: https://api.telegram.org/bot123456:AAHk3jd93kdkfjg84jfkd93jfk/sendMessage "
                 "jan@example.com 52.09070,5.12140 Authorization: Bearer abc123def456 key sk-or-v1-0123456789abcdef0123 "
                 '{"restingHeartRate": 48} <script>x</script>')
        self.db.log_sync("weekly_briefing", "error", nasty, "runner_a")
        self.db.log_sync("garmin_push", "ok", "Route 'RC Dorpstad' gestuurd", "runner_a")
        status.fail("telegram", problem=RuntimeError(nasty), db=self.db)
        stored = str(self.db.recent_sync_logs(100)) + str(self.db.list_service_status())
        for secret in ("AAHk3", "example.com", "52.0907", "abc123def456", "sk-or-v1", "restingHeartRate"):
            self.assertNotIn(secret, stored)
        html = self.page()
        for hidden in ("<script>x", "Dorpstad", "sendMessage"):
            self.assertNotIn(hidden, html)

    def test_logging_never_breaks_the_action(self) -> None:
        with patch.object(Database, "set_service_status", side_effect=sqlite3.OperationalError("locked")):
            status.ok("coach", db=self.db, duration_ms=1)
            status.fail("coach", problem="x", db=self.db)
        with patch.object(Database, "connect", side_effect=sqlite3.OperationalError("locked")):
            self.db.log_sync("plan", "ok", "x", "runner_a")

    def test_old_rows_are_pruned(self) -> None:
        with patch("db.notifications.SYNC_LOG_KEEP", 60):
            for i in range(200):
                self.db.log_sync("plan", "ok", str(i), "runner_a")
        self.assertLessEqual(len(self.db.recent_sync_logs(1000)), 110)


class ConnectionTests(StatusTestCase):
    def test_web_push_logs_result_and_duration(self) -> None:
        self.db.upsert_push_subscription("runner_a", "https://fcm.googleapis.com/fcm/send/abc", "p", "a")
        push = WebPushManager(self.db, self.db_path.parent)
        with patch("integrations.web_push.requests.post", return_value=answer(500)), self.assertLogs("integrations.web_push", "WARNING"):
            push.send_to_athlete("runner_a", title="t", body="geheim bericht")
        row = self.rows("push_notify")[0]
        self.assertEqual(row["status"], "error")
        self.assertIsNotNone(row["duration_ms"])
        self.assertNotIn("geheim", str(self.rows("push_notify")))

    def test_scheduled_job_records_success_and_failure(self) -> None:
        with patch.object(cli, "get_settings", return_value=self.settings):
            cli._run_job("sync", lambda: None)
            self.assertIsNotNone(self.db.get_service_status("job:sync")["ok_at"])
            with self.assertRaises(RuntimeError):
                cli._run_job("audit", MagicMock(side_effect=RuntimeError("boom")))
        self.assertIn("Automatische taken (1 niet gelukt)", self.page())

    def test_old_database_gets_the_new_column_and_table(self) -> None:
        self.assert_migrates("DROP TABLE service_status; PRAGMA user_version = 4;", SCHEMA_VERSION)

    def test_a_higher_version_number_does_not_skip_missing_columns(self) -> None:
        self.assert_migrates("ALTER TABLE service_status DROP COLUMN note; PRAGMA user_version = 9;", 9)

    def assert_migrates(self, downgrade: str, version: int) -> None:
        path = self.db_path.parent / "old.db"
        Database(path)
        with sqlite3.connect(path) as conn:
            conn.executescript(
                "ALTER TABLE sync_logs DROP COLUMN duration_ms;"
                "INSERT INTO sync_logs (component, status, message) VALUES ('garmin', 'ok', 'oud');" + downgrade
            )
        db = Database(path)
        self.assertEqual(db.recent_sync_logs()[0]["message"], "oud")
        db.log_sync("plan", "ok", "nieuw", None, 12)
        status.ok("coach", db=db)
        db.set_service_status("check:coach", note="x")
        self.assertEqual(db.recent_sync_logs()[0]["duration_ms"], 12)
        with db.connect() as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], version)
