"""Command line, coach chat (Claude, Antigravity, fixed sentences) and the Telegram bot. All services are faked."""

from __future__ import annotations

import io
import sys
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import date, datetime, timedelta
from unittest.mock import MagicMock, patch

import requests

import cli
from bot.telegram_coach import TelegramCoachBot, _markdown_to_tg_html, run_all_bots_forever
from coach.claude import ClaudeCoach
from coach.nl_parser import parse_dutch_message
from coach.service import CoachService
from models import Activity
from tests.base import RunCoachTestCase

TODAY = date.today()


class ChatTestCase(RunCoachTestCase):
    def setUp(self) -> None:
        super().setUp()
        no_weather = patch("service.fetch_weather_forecast", return_value={})
        no_weather.start()
        self.addCleanup(no_weather.stop)
        a = self.db.get_athlete("runner_a")
        a.shadow_mode = False
        self.db.upsert_athlete(a)
        self.service.recalculate_plan("runner_a", fetch_weather=False, sync_external_calendar=False, push_to_watch=False)

    def athlete(self):
        return self.db.get_athlete("runner_a")

    def override(self, day: date):
        return self.db.list_day_overrides("runner_a", day, day).get(day)

    def add_run(self) -> Activity:
        run = Activity(
            activity_id="run-1", athlete_id="runner_a", source="sim", external_id="1", sport_type="Run",
            start_time=datetime.combine(TODAY, datetime.min.time()).replace(hour=7), distance_m=6000, moving_time_sec=2100,
            elapsed_time_sec=2100, avg_hr=150, max_hr=165)
        self.service.add_manual_activity(run)
        return run


class CliTests(ChatTestCase):
    def cli(self, *args: str) -> str:
        out = io.StringIO()
        with patch.object(sys, "argv", ["cli.py", *map(str, args)]), patch("cli.RunCoachService", return_value=self.service), \
             patch("cli.get_settings", return_value=self.settings), redirect_stdout(out):
            cli.main()
        return out.getvalue()

    def test_reading_commands(self) -> None:
        self.add_run()
        self.assertIn("RunCoach Schema voor runner_a", self.cli("plan", "runner_a", "--no-weather", "--no-calendar"))
        self.assertIn("6.0 km", self.cli("context", "runner_a"))
        self.assertIn("SIMULATIE", self.cli("simulate"))
        with patch("cli.run_full_audit", return_value={
            "generated_at": "nu", "has_issues": True, "ai_review": "Prima", "athletes": [
                {"name": "A", "acwr": 1.0, "risk_band": "green", "findings": [{"severity": "warn", "code": "X", "message": "m"}]}]}):
            out = self.cli("audit", "--ai")
        self.assertIn("[WARN] X: m", out)
        self.assertIn("Prima", out)

    def test_changing_the_plan(self) -> None:
        a, b = TODAY + timedelta(days=3), TODAY + timedelta(days=5)
        self.cli("move", "runner_a", a, b)
        self.assertEqual((self.override(a).blocked, self.override(b).preferred), (True, True))
        self.cli("max-min", "runner_a", b, "30")
        self.assertEqual(self.override(b).max_minutes, 30)
        self.cli("easier", "runner_a", b)
        self.assertEqual(self.override(b).requested_workout_type, "RECOVERY_RUN")
        self.cli("block", "runner_a", b)
        self.assertTrue(self.override(b).blocked)
        day = TODAY + timedelta(days=6)
        self.assertIn("ingeschakeld", self.cli("joint", "runner_a", day))
        self.assertEqual(self.db.get_joint_partner_for_date("runner_a", day), "runner_b")
        self.assertIn("uitgeschakeld", self.cli("joint", "runner_a", day, "--off"))
        self.assertIsNone(self.db.get_joint_partner_for_date("runner_a", day))

    def test_changing_settings(self) -> None:
        self.cli("set-days", "runner_a", "mon, thu")
        self.assertEqual(self.athlete().preferences.preferred_days, ["mon", "thu"])
        self.cli("set-runs", "runner_a", "12")
        self.assertEqual(self.athlete().preferences.runs_per_week, 7)
        race = TODAY + timedelta(days=60)
        self.cli("goal", "runner_a", "10k", "--race-date", race)
        self.assertEqual(self.athlete().preferences.goal.race_date, race)
        self.assertIn("readiness gelogd", self.cli("readiness", "runner_a", "--sick"))
        self.assertTrue(self.db.get_latest_readiness("runner_a", TODAY, max_age_days=0).sick)
        self.cli("set-password", "runner_a", "nieuw-geheim")
        self.assertTrue(self.db.authenticate_user("runner_a", "nieuw-geheim")["is_admin"])

    def test_unknown_people_stop_with_an_error(self) -> None:
        for args in (("context", "nobody"), ("set-runs", "nobody", "2"), ("set-password", "nobody", "x"), ("unknown",)):
            with self.subTest(args), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as stop:
                self.cli(*args)
            self.assertNotIn(stop.exception.code, (0, None))

    def test_scheduled_jobs(self) -> None:
        snap = self.service.get_snapshot("runner_a")
        res = {"new_activities": ["run"], "wellness_synced": 2, "workouts": [], "snapshot": snap}
        with patch.object(self.service, "sync_athlete", return_value=res) as sync, \
             patch("cli.TelegramCoachBot.notify_new_runs", side_effect=RuntimeError("no bot")):
            self.assertIn("1 nieuwe runs, 2 wellness", self.cli("sync"))
            self.assertEqual(sync.call_count, 2)
        with patch.object(self.service.routing, "push_routes_for_date", return_value={"runner_a": "Oost"}) as push:
            self.assertIn("runner_a (Oost)", self.cli("route-push"))
            push.assert_called_once_with(TODAY + timedelta(days=1))
        self.assertIn("verzonden: 0", self.cli("briefing"))
        self.assertIn("verzonden: 0", self.cli("daily-briefing"))
        with patch.object(self.service, "recalculate_plan", return_value=([], snap, [])) as plan:
            self.assertIn("[weekly-plan:runner_a]", self.cli("weekly-plan"))
            self.assertFalse(plan.call_args[1]["preserve_current_week"])

    def test_route_command(self) -> None:
        route = {"label": "Oost · 5 km", "distance_m": 5000, "quality_score": 80.0, "metrics": {}, "route_id": 1}
        routing = self.service.routing
        with patch.object(routing, "generate_for_workout", return_value=[route]) as make, \
             patch.object(routing, "is_garmin_enabled_for", return_value=True), \
             patch.object(routing, "push_route", return_value={"garmin_course_url": "https://garmin/1"}):
            out = self.cli("route", "runner_a", "--push")
            nxt = next(w for w in self.db.list_planned_workouts("runner_a", start_date=TODAY) if w.status == "planned")
            self.assertEqual(make.call_args[0], ("runner_a", nxt.scheduled_date))
        self.assertIn("5.00 km", out)
        self.assertIn("https://garmin/1", out)
        self.assertIn("Geen geplande training", self.cli("route", "nobody"))


class DutchSentencesTests(ChatTestCase):
    MONDAY = date(2027, 1, 4)

    def test_sentences(self) -> None:
        d = lambda n: self.MONDAY + timedelta(days=n)  # noqa: E731
        cases = {
            "Ik ben ziek": ("readiness", {"sick": True}),
            "mijn knie doet pijn": ("readiness", {"soreness": 3}),
            "Zware benen": ("readiness", {"soreness": 2}),
            "ik ben moe": ("readiness", {"energy": 2}),
            "topfit!": ("readiness", {"energy": 5}),
            "wat loop ik vandaag": ("show_today", {}),
            "laat mijn weekschema zien": ("show_week", {}),
            "hoe is mijn vorm": ("show_status", {}),
            "mijn doel is een halve marathon op 2027-04-11": ("goal", {"goal_type": "half_marathon", "race_date": date(2027, 4, 11)}),
            "doel: marathon 2027-99-99": ("goal", {"goal_type": "marathon", "race_date": None}),
            "wedstrijd 10 km": ("goal", {"goal_type": "10k"}),
            "nieuw doel 5k": ("goal", {"goal_type": "5k"}),
            "Verplaats vandaag naar morgen": ("move", {"from_date": d(0), "to_date": d(1)}),
            "schuif woensdag naar overmorgen": ("move", {"from_date": d(2), "to_date": d(2)}),
            "verplaats donderdag naar maandag": ("move", {"from_date": d(3), "to_date": d(7)}),
            "voortaan wil ik ma, wo en zo lopen": ("set_days", {"weekdays": ["mon", "wed", "sun"], "permanent": True}),
            "vrijdag maar 30 min": ("max_minutes", {"target_date": d(4), "minutes": 30}),
            "zaterdag samen lopen": ("joint_run", {"target_date": d(5), "enabled": True}),
            "zaterdag toch niet samen lopen": ("joint_run", {"enabled": False}),
            "Ik kan donderdag niet lopen": ("block", {"target_date": d(3)}),
            "geen tijd op zo": ("block", {"target_date": d(6)}),
            "maak 2027-01-08 lichter": ("easier", {"target_date": d(4)}),
            "blabla": ("unknown", {}),
        }
        for text, (action, params) in cases.items():
            with self.subTest(text):
                got = parse_dutch_message(text, today=self.MONDAY)
                self.assertEqual(got.action, action)
                self.assertEqual({k: got.params[k] for k in params}, params)

    def test_sentences_change_the_plan(self) -> None:
        coach = CoachService(self.service)
        say = lambda text: coach.handle_message(self.athlete(), text, use_agy=False, today=TODAY).text  # noqa: E731
        day = TODAY + timedelta(days=3)
        self.assertIn("rustdag", say(f"ik kan {day} niet lopen"))
        self.assertTrue(self.override(day).blocked)
        self.assertIn("max 30 min", say(f"{day} maar 30 min"))
        self.assertEqual(self.override(day).max_minutes, 30)
        say(f"maak {day} lichter")
        self.assertEqual(self.override(day).requested_workout_type, "RECOVERY_RUN")
        self.assertIn("voortaan standaard", say("voortaan wil ik ma en do lopen"))
        self.assertEqual(self.athlete().preferences.preferred_days, ["mon", "thu"])
        self.assertIn("10K", say(f"doel 10k op {TODAY + timedelta(days=50)}"))
        self.assertIn("verplaatst", say("verplaats vandaag naar morgen").lower())
        self.assertIn("Samenloop met Runner B", say(f"{day} samen lopen"))
        self.assertIn("uitgeschakeld", say(f"{day} niet samen lopen"))
        self.assertIn("herstel", say("ik ben ziek"))
        self.assertIn("niet gekoppeld", say("blabla"))

    def test_commands(self) -> None:
        coach = CoachService(self.service)
        say = lambda text: coach.handle_message(self.athlete(), text, use_agy=False).text  # noqa: E731
        self.assertIn("/week", say("/help"))
        self.assertIn(f"{self.athlete().ics_token}.ics", say("/agenda"))
        self.assertIn("Weekoverzicht", say("/week"))
        self.assertIn("Status", say("/status"))
        self.assertTrue(say("/vandaag"))
        with patch.object(self.service, "sync_athlete", return_value={"new_activities": [], "snapshot": self.service.get_snapshot("runner_a")}):
            self.assertIn("0 nieuwe runs", say("/sync"))
        a = self.athlete()
        a.telegram_conversation_id = "old"
        self.db.upsert_athlete(a)
        say("/nieuw")
        self.assertIsNone(self.athlete().telegram_conversation_id)

    def test_feedback_after_a_run(self) -> None:
        text = CoachService(self.service).format_post_run_feedback(self.athlete(), self.add_run())
        self.assertIn("6.00 km", text)
        self.assertIn("150 bpm", text)


class ClaudeTests(ChatTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.ai = replace(self.settings, coach_provider="claude", anthropic_api_key="key")
        self.claude = ClaudeCoach(self.service, self.ai)

    @staticmethod
    def answer(*blocks, stop: str = "end_turn") -> MagicMock:
        resp = MagicMock(status_code=200)
        resp.json.return_value = {"content": list(blocks), "stop_reason": stop}
        return resp

    def test_every_tool_changes_the_right_thing(self) -> None:
        a, b = (TODAY + timedelta(days=i) for i in (3, 5))
        run = lambda name, **args: self.claude._run_tool("runner_a", name, args)  # noqa: E731
        self.assertIn("status=", run("get_plan", start_date=TODAY, end_date=TODAY + timedelta(days=13)))
        run("move_workout", from_date=a, to_date=b)
        self.assertEqual((self.override(a).blocked, self.override(b).preferred), (True, True))
        run("set_max_minutes", date=b, minutes=30)
        self.assertEqual(self.override(b).max_minutes, 30)
        run("make_easier", date=b)
        self.assertEqual(self.override(b).requested_workout_type, "RECOVERY_RUN")
        run("block_day", date=b)
        self.assertTrue(self.override(b).blocked)
        run("set_run_days", days=["tue", "xxx"])
        run("set_runs_per_week", count=20)
        run("set_goal", goal_type="5k", race_date=str(TODAY + timedelta(days=40)))
        p = self.athlete().preferences
        self.assertEqual((p.preferred_days, p.runs_per_week, p.goal.goal_type), (["tue"], 7, "5k"))
        self.assertIn("check-in", run("log_readiness", energy=2, soreness=1, sleep=3))
        self.assertIn("niet gevonden", self.claude._run_tool("nobody", "set_runs_per_week", {"count": 2}))
        self.assertIn("Onbekende tool", run("delete_everything"))

    def test_errors_fall_back_to_fixed_sentences(self) -> None:
        coach = CoachService(self.service, self.ai)
        with patch("coach.claude.requests.post", return_value=MagicMock(status_code=500, text="overloaded")):
            self.assertIn("Status", coach.handle_message(self.athlete(), "hoe is mijn vorm", use_agy=False).text)
        self.assertIn("500", self.db.last_sync_log("runner_a", "coach_claude")["message"])
        with patch("coach.claude.requests.post", return_value=self.answer()), self.assertRaisesRegex(RuntimeError, "Leeg"):
            self.claude.ask(self.athlete(), "hoi")
        tool = {"type": "tool_use", "id": "1", "name": "get_plan", "input": {"start_date": str(TODAY), "end_date": str(TODAY)}}
        with patch("coach.claude.requests.post", return_value=self.answer(tool, stop="tool_use")), self.assertRaisesRegex(RuntimeError, "te veel"):
            self.claude.ask(self.athlete(), "hoi")
        with patch("coach.claude.requests.post", return_value=self.answer({"type": "text", "text": " Prima "})):
            self.assertEqual(self.claude.review("Beoordeel"), "Prima")

    def test_antigravity(self) -> None:
        self.assertFalse(self.settings.agy_enabled)
        coach = CoachService(self.service, replace(self.settings, agy_enabled=True, agy_bin=sys.executable))
        done = MagicMock(returncode=0, stdout='log\n{"conversation_id": "c1", "response": "Hoi"}\n', stderr="")
        with patch("coach.service.subprocess.run", return_value=done) as run, patch.dict("os.environ", {"RUNCOACH_SECRET": "s"}):
            self.assertEqual(coach.handle_message(self.athlete(), "hoe ging mijn training").text, "Hoi")
            self.assertNotIn("RUNCOACH_SECRET", run.call_args[1]["env"])
            self.assertEqual(self.athlete().telegram_conversation_id, "c1")
            done.stdout, done.returncode, done.stderr = "", 1, "kapot"
            self.assertIn("begreep", coach.handle_message(self.athlete(), "blabla").text)
        self.assertIn("kapot", self.db.last_sync_log("runner_a", "telegram_agy")["message"])


class TelegramTests(ChatTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.http = patch("bot.telegram_coach.requests.post").start()
        self.addCleanup(patch.stopall)
        self.http.return_value.json.return_value = {"result": []}
        self.bot = TelegramCoachBot(self.service, replace(self.settings, telegram_bot_token="tok", telegram_allowed_chat_ids=("1", "2")))

    def sent(self) -> list[dict]:
        return [c[1]["json"] for c in self.http.call_args_list if c[0][0].endswith("/sendMessage")]

    def test_linking_and_access(self) -> None:
        self.assertIn("geen toegang", self.bot.handle_text_message("9", "hoi")[0])
        self.assertIn("Koppel eerst", self.bot.handle_text_message("1", "hoi")[0])
        self.assertIn("beschikbaar", self.bot.handle_text_message("1", "/koppel")[0])
        self.assertIn("Onbekend", self.bot.handle_text_message("1", "/koppel niemand")[0])
        self.assertIn("Gekoppeld", self.bot.handle_text_message("1", "/koppel runner_a")[0])
        self.assertEqual(self.athlete().telegram_chat_id, "1")
        self.assertIn("Status", self.bot.handle_text_message("1", "/status")[0])
        own = TelegramCoachBot(self.service, bound_athlete_id="runner_b", token_override="t2")
        self.assertIn("hoort bij", own.handle_text_message("2", "/koppel runner_a")[0])
        own.handle_text_message("2", "/status")
        self.assertEqual(self.db.get_athlete("runner_b").telegram_chat_id, "2")

    def test_buttons(self) -> None:
        self.bot.handle_text_message("1", "/koppel runner_a")
        run = self.add_run()
        day = TODAY + timedelta(days=3)
        tap = lambda data, chat="1": self.bot.handle_callback(data, chat)  # noqa: E731
        self.assertIn("Geen toegang", tap("done|runner_a|x", "9")[0])
        self.assertIn("Niet geautoriseerd", tap(f"done|runner_a|{TODAY}", "2")[0])
        self.assertEqual([tap(x)[0] for x in ("x", "done|runner_a|x", f"?|runner_a|{TODAY}")],
                         ["Ongeldige actie", "Ongeldige datum", "Onbekende actie"])
        tap(f"rpe|runner_a|{TODAY}|3")
        self.assertEqual(self.db.list_activities("runner_a")[-1].perceived_effort, 3)
        self.assertIn("beschermd", tap(f"rpe|runner_a|{TODAY}|9")[0])
        self.assertEqual(run.activity_id, "run-1")
        tap(f"short|runner_a|{day}|25")
        self.assertEqual(self.override(day).max_minutes, 25)
        tap(f"easier|runner_a|{day}")
        self.assertEqual(self.override(day).requested_workout_type, "RECOVERY_RUN")
        tap(f"move|runner_a|{day}|1")
        self.assertTrue(self.override(day).blocked)
        tap(f"skip|runner_a|{day + timedelta(days=1)}")
        self.assertTrue(self.override(day + timedelta(days=1)).blocked)
        self.assertIn("webcal://", tap(f"agenda|runner_a|{TODAY}")[1])
        self.assertIn("Status", tap(f"status|runner_a|{TODAY}")[1])
        self.assertTrue(tap(f"week_ok|runner_a|{TODAY}")[1])
        planned = next(w for w in self.db.list_planned_workouts("runner_a", start_date=TODAY) if w.status == "planned")
        tap(f"done|runner_a|{planned.scheduled_date}")
        self.assertEqual(self.db.get_workout_for_date("runner_a", planned.scheduled_date).status, "completed")

    def test_messages_are_sent_as_safe_html_or_plain_text(self) -> None:
        self.assertEqual(_markdown_to_tg_html("# Kop\n**vet** <b> `a<b`"), "<b>Kop</b>\n<b>vet</b> &lt;b&gt; <code>a&lt;b</code>")
        self.http.side_effect = [requests.HTTPError("bad html"), MagicMock()]
        self.bot.send_message("1", "**x**", parse_html=True)
        self.assertNotIn("parse_mode", self.sent()[-1])
        self.assertEqual(self.sent()[-1]["text"], "**x**")
        self.http.side_effect = requests.HTTPError("down")
        with self.assertRaises(requests.HTTPError):
            self.bot.send_message("1", "x")
        self.bot.answer_callback("1", "x")  # best effort: no error
        self.bot.set_bot_commands()
        with self.assertRaises(RuntimeError):
            TelegramCoachBot(self.service)._api("getMe")

    def test_briefings_and_run_feedback(self) -> None:
        self.assertEqual(self.bot.send_weekly_briefings(), 0)  # nobody linked
        self.bot.handle_text_message("1", "/koppel runner_a")
        self.assertEqual(self.bot.send_weekly_briefings(), 1)
        planned = next(w for w in self.db.list_planned_workouts("runner_a", start_date=TODAY) if w.status == "planned")
        self.assertEqual(self.bot.send_daily_morning_reminders(planned.scheduled_date), 1)
        self.assertIn(planned.title.split(" (")[0], self.sent()[-1]["text"].replace("&amp;", "&"))
        run = self.add_run()
        with patch.object(self.service, "sync_athlete", return_value={"new_activities": [run]}):
            self.bot._run_background_sync_once()
        self.assertIn("Run verwerkt", self.sent()[-1]["text"] + str(self.db.list_notifications("runner_a")))
        old = replace(run, start_time=run.start_time - timedelta(days=5))
        self.assertEqual(self.bot.notify_new_runs(self.athlete(), [old, replace(run, sport_type="Ride")]), 0)

    def test_polling_handles_messages_and_buttons(self) -> None:
        self.bot.handle_text_message("1", "/koppel runner_a")
        updates = [{"update_id": 7, "message": {"chat": {"id": 1}, "text": "/status"}},
                   {"update_id": 8, "callback_query": {"id": "c", "data": f"status|runner_a|{TODAY}", "message": {"chat": {"id": 1}}}}]
        thread = lambda target, args=(), kwargs=None, daemon=None: MagicMock(start=lambda: target(*args) if target.__name__ != "_typing_loop" else None)  # noqa: E731
        with patch.object(self.bot, "_api", side_effect=[{}, {"result": updates}] + [{}] * 5) as api, \
             patch("bot.telegram_coach.threading.Thread", side_effect=thread):
            calls = []

            def step(method, *a, **k):
                calls.append(method)
                if calls.count("getUpdates") == 2:
                    raise KeyboardInterrupt
                return {"result": updates}

            api.side_effect = step
            self.bot.poll_forever(run_background_sync=False)
        self.assertEqual(self.bot._offset, 9)
        self.assertEqual((calls.count("sendMessage"), calls.count("answerCallbackQuery")), (2, 1))

    def test_one_bot_per_token(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "Geen Telegram"):
            run_all_bots_forever(self.service)
        self.service.settings = replace(self.settings, telegram_bot_token="t1", telegram_bot_tokens={"runner_a": "t2", "runner_b": "t1"})
        with patch("bot.telegram_coach.threading.Thread") as thread, patch.object(TelegramCoachBot, "poll_forever") as poll:
            run_all_bots_forever(self.service)
        self.assertEqual((thread.call_count, poll.call_count), (1, 1))
