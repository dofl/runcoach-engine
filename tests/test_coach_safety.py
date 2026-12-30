"""Safety of the Claude coach: what is checked, reported and sent. The Claude API is faked."""

from __future__ import annotations

import json
import os
import sys
from dataclasses import replace
from datetime import date, datetime, timedelta
from unittest.mock import MagicMock, patch

import requests

from coach.claude import DONE_MARK, TOOLS, ClaudeCoach, _ToolLog, check_arguments
from coach.connection import without_private_data
from coach.service import CoachService
from engine import audit
from models import Activity
from tests.base import RunCoachTestCase
from web.app import create_app

TODAY = date.today()
LAST_PLANNED = TODAY + timedelta(days=20 - TODAY.weekday())
FAKE_KEY = "sk-ant-api03-abc123secret"


def http(status: int = 200, **body) -> MagicMock:
    resp = MagicMock(status_code=status)
    resp.json.return_value = body
    return resp


def answer(*blocks, stop: str = "") -> MagicMock:
    """Messages API answer; a string is a text block, a (name, arguments) pair a tool call."""
    content = [
        {"type": "text", "text": b} if isinstance(b, str)
        else {"type": "tool_use", "id": f"t{i}", "name": b[0],
              "input": {k: str(v) if isinstance(v, date) else v for k, v in b[1].items()} if isinstance(b[1], dict) else b[1]}
        for i, b in enumerate(blocks)]
    calls = any(b["type"] == "tool_use" for b in content)
    return http(content=content, stop_reason=stop or ("tool_use" if calls else "end_turn"))


def error(status: int, kind: str = "", message: str = "") -> MagicMock:
    return http(status, type="error", error={"type": kind, "message": message})


class SafetyTestCase(RunCoachTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.post = MagicMock(return_value=answer("ok"))
        for p in (patch("coach.claude.requests.post", self.post),
                  patch("coach.connection.coach_link", return_value=("", "")),  # not the link of this machine
                  patch("service.fetch_weather_forecast", return_value={})):
            p.start()
            self.addCleanup(p.stop)
        self.service.settings = replace(self.settings, coach_provider="claude", anthropic_api_key=FAKE_KEY)
        self.web = create_app(service=self.service).test_client()
        self.web.post("/login", data={"username": "runner_a", "password": "runner-a-secret-123"})
        self.service.recalculate_plan("runner_a")
        self.day = TODAY + timedelta(days=3)

    def say(self, message: str) -> str:
        return self.web.post("/api/coach/chat", json={"message": message}).get_json()["reply"]

    def sent(self, i: int = -1) -> dict:
        return json.loads(self.post.call_args_list[i][1]["data"])

    def overrides(self) -> dict:
        return self.db.list_day_overrides("runner_a", TODAY - timedelta(days=30), TODAY + timedelta(days=90))

    def athlete(self):
        return self.db.get_athlete("runner_a")

    def use(self, name: str, **args) -> tuple[str, _ToolLog]:
        did = _ToolLog()
        args = {k: str(v) if isinstance(v, date) else v for k, v in args.items()}
        result = ClaudeCoach(self.service)._use_tool("runner_a", TOOLS, {"name": name, "input": args}, did)
        return result["content"].split("\nHet schema is nu")[0], did

    def planned_days(self) -> list[date]:
        rows = self.db.list_planned_workouts("runner_a", start_date=TODAY + timedelta(days=1), end_date=LAST_PLANNED)
        return [w.scheduled_date for w in rows if w.status == "planned"]

    def run_today(self) -> None:
        self.service.add_manual_activity(Activity(
            activity_id="today", athlete_id="runner_a", source="sim", external_id="today",
            start_time=datetime(TODAY.year, TODAY.month, TODAY.day, 0, 5), sport_type="Run",
            distance_m=5000, moving_time_sec=1800, elapsed_time_sec=1800,
        ))


class ArgumentTests(SafetyTestCase):
    def test_wrong_tool_calls_never_change_the_plan(self) -> None:
        past, far = TODAY - timedelta(days=1), TODAY + timedelta(days=400)
        rest_day = next(d for d in (TODAY + timedelta(days=i) for i in range(14)) if self.db.get_workout_for_date("runner_a", d) is None)
        wrong = {
            "broken input": ("block_day", None), "no object": ("block_day", [1]), "invented tool": ("delete_plan", {}),
            "no date": ("block_day", {}), "impossible date": ("block_day", {"date": "2027-02-30"}), "words": ("block_day", {"date": "morgen"}),
            "past": ("block_day", {"date": past}), "far away": ("block_day", {"date": far}), "number": ("block_day", {"date": 20270101}),
            "unknown field": ("block_day", {"date": self.day, "athlete_id": "runner_b"}),
            "too long": ("set_max_minutes", {"date": self.day, "minutes": 200}), "too short": ("set_max_minutes", {"date": self.day, "minutes": 10}),
            "text": ("set_max_minutes", {"date": self.day, "minutes": "30"}),
            "true": ("set_runs_per_week", {"count": True}), "8 runs": ("set_runs_per_week", {"count": 8}),
            "wrong weekday": ("set_run_days", {"days": ["mon", "maandag"]}), "no days": ("set_run_days", {"days": []}),
            "wrong goal": ("set_goal", {"goal_type": "100k"}), "past race": ("set_goal", {"goal_type": "5k", "race_date": past}),
            "same day": ("move_workout", {"from_date": self.day, "to_date": self.day}),
            "nothing to move": ("move_workout", {"from_date": rest_day, "to_date": rest_day + timedelta(days=1)}),
            "pain 9": ("log_readiness", {"energy": 3, "soreness": 9, "sleep": 3}),
        }
        before = (self.overrides(), self.athlete().preferences)
        for name, call in wrong.items():
            with self.subTest(name), patch.object(ClaudeCoach, "_run_tool") as run:
                self.post.side_effect = [answer(call), answer(f"Gelukt!\n{DONE_MARK} alles.")]
                reply = ClaudeCoach(self.service).ask(self.athlete(), "Pas mijn schema aan")
                run.assert_not_called()
                self.assertEqual(reply, "Gelukt!")  # a made-up success line is removed
                result = self.sent()["messages"][-1]["content"][0]
                self.assertTrue(result["is_error"])
                self.assertIn("Er is niets veranderd.", result["content"])
        self.assertEqual((self.overrides(), self.athlete().preferences), before)

    def test_good_arguments_are_accepted(self) -> None:
        for name, args in (("get_plan", {"start_date": str(TODAY - timedelta(days=14)), "end_date": str(TODAY)}),
                           ("set_goal", {"goal_type": "10k", "race_date": str(TODAY + timedelta(days=200)), "race_name": None}),
                           ("set_run_days", {"days": ["mon", "sun"], "this_week_only": True})):
            check_arguments(TOOLS, name, args, TODAY)
        with self.assertRaisesRegex(ValueError, "begindatum"):
            check_arguments(TOOLS, "get_plan", {"start_date": str(TODAY), "end_date": str(TODAY - timedelta(days=1))}, TODAY)

    def test_cut_off_or_empty_answers_change_nothing(self) -> None:
        for name, reply in {
            "empty": answer(""), "nothing": answer(), "no content": http(x=1),
            "tool call cut off": answer(("block_day", {"date": self.day}), stop="max_tokens"),
        }.items():
            with self.subTest(name):
                self.post.return_value = reply
                # A fixed command, which the offline parser would run
                self.assertIn("Er is niets aan je schema veranderd", self.say("Ik kan morgen niet"))
                self.assertEqual(self.db.last_sync_log("runner_a", "coach_claude")["status"], "fallback")
        self.assertEqual(self.overrides(), {})

    def test_endless_tool_calls_stop(self) -> None:
        self.post.return_value = answer(("get_plan", {"start_date": TODAY, "end_date": TODAY}))
        self.assertIn("te veel stappen", self.say("Ik kan morgen niet"))
        self.assertEqual(self.post.call_count, 6)
        self.assertEqual(self.overrides(), {})


class TextTests(SafetyTestCase):
    def test_a_warning_before_a_tool_call_is_shown(self) -> None:
        warning = "Stop met lopen en bel 112."
        plan = ("get_plan", {"start_date": TODAY, "end_date": TODAY})
        self.post.side_effect = [answer(warning, plan), answer(f"{warning}\n\nIk kijk mee.", plan),
                                 answer("stop met lopen en  bel 112.\n\nSterkte.")]
        self.assertEqual(self.say("Druk op mijn borst"), f"{warning}\n\nIk kijk mee.\n\nSterkte.")

    def test_the_warning_stays_when_the_rest_fails(self) -> None:
        warning = "Stop met lopen en bel 112."
        plan = ("get_plan", {"start_date": TODAY, "end_date": TODAY})
        for last in (answer(), error(429), answer(("block_day", {"date": self.day}), stop="max_tokens")):
            with self.subTest(last.json.return_value):
                self.post.side_effect = [answer(warning, plan), last]
                self.assertTrue(self.say("Druk op mijn borst").startswith(warning))
        self.assertEqual(self.db.last_sync_log("runner_a", "coach_claude")["status"], "fallback")
        self.assertEqual(self.overrides(), {})

    def test_made_up_lines_are_removed_in_every_form(self) -> None:
        fakes = ("* {} x", "- {} x", "_{} x_", "> {} x", "**{}** x", "1. {} x", "✅ **Aangepast:** x", "✅ *Aangepast*: x",
                 "- **✅ aangepast:** x")
        self.post.return_value = answer("Goed.\n" + "\n".join(f.format(DONE_MARK) for f in fakes) + "\n✅ Verplaatst naar morgen")
        self.assertEqual(self.say("Hoi"), "Goed.\nVerplaatst naar morgen")

    def test_rules_in_the_prompt(self) -> None:
        prompt = ClaudeCoach(self.service)._system_prompt(self.athlete())
        for rule in ("NOODGEVAL gaat voor alles", "taal van het laatste bericht", "geen diagnose", "koorts", "10%", "langste loop in 30 dagen",
                     "alleen als de atleet daar in het laatste bericht duidelijk om vraagt",
                     "Een klacht is geen verzoek", "Zal ik dat doen?", "druk op de borst", "112", "niet mag lopen", "volgende zondag"):
            self.assertIn(rule, prompt)


class OutcomeTests(SafetyTestCase):
    def test_a_day_after_the_plan_is_refused_before_anything_changes(self) -> None:
        source, far = self.planned_days()[0], LAST_PLANNED + timedelta(days=3)
        for name, args in (("move_workout", {"from_date": source, "to_date": far}), ("make_easier", {"date": far})):
            with self.subTest(name):
                out, did = self.use(name, **args)
                self.assertIn(f"het schema loopt tot en met {LAST_PLANNED}", out)
                self.assertEqual((did.done, did.refused), ([], True))
        self.assertEqual(self.overrides(), {})
        self.assertIn(source, self.planned_days())

    def test_moving_to_a_day_already_run_is_refused(self) -> None:
        self.run_today()
        out, did = self.use("move_workout", from_date=self.planned_days()[0], to_date=TODAY)
        self.assertIn("heb je al gelopen", out)
        self.assertEqual((did.done, self.overrides()), ([], {}))

    def test_a_move_without_a_run_on_the_new_day_says_so(self) -> None:
        source, target = self.planned_days()[:2]
        with patch.object(self.service, "move_workout"), patch.object(self.db, "get_workout_for_date", return_value=None):
            out, did = self.use("move_workout", from_date=source, to_date=target)
        self.assertEqual(out, f"OK: {source} is nu een rustdag. Op {target} is geen training gepland: "
                              "het schema heeft daar geen training gezet.")
        self.assertTrue(did.no_run)

    def test_a_real_move_is_still_reported_as_a_move(self) -> None:
        source = self.planned_days()[0]
        target = next(d for d in (source + timedelta(days=i) for i in range(1, 7)) if d not in self.planned_days())
        out, did = self.use("move_workout", from_date=source, to_date=target)
        self.assertEqual(out, f"OK: training verplaatst van {source} naar {target}.")
        self.assertFalse(did.no_run)

    def test_other_tools_do_not_claim_a_run_that_is_not_there(self) -> None:
        far = LAST_PLANNED + timedelta(days=3)
        out, _ = self.use("set_max_minutes", date=far, minutes=30)
        self.assertEqual(out, f"OK: {far} maximaal 30 min. Op {far} is geen training gepland: "
                              "het schema loopt nog niet zo ver vooruit.")
        out, _ = self.use("set_joint_run", date=far + timedelta(days=1), enabled=True)
        self.assertNotIn("ingeschakeld", out)
        self.assertIn("is geen training gepland", out)
        self.assertIn("Voor Runner B", out)
        self.run_today()
        out, _ = self.use("block_day", date=TODAY)
        self.assertIn("je hebt op deze dag al gelopen", out)
        out, _ = self.use("make_easier", date=TODAY)
        self.assertNotIn("is nu een rustige herstelloop", out)
        self.assertIn("is geen training gepland", out)

    def test_the_reason_a_chosen_day_has_no_run_is_passed_on(self) -> None:
        far = LAST_PLANNED + timedelta(days=3)
        with patch.object(self.service, "unplanned_reason", return_value="je hebt je ziek gemeld"):
            out, _ = self.use("set_max_minutes", date=far, minutes=30)
        self.assertEqual(out, f"OK: {far} maximaal 30 min. Op {far} is geen training gepland: je hebt je ziek gemeld.")
        with patch.object(self.service, "unplanned_note", return_value=" Niet gepland op 01-01: x."):
            out, did = self.use("set_run_days", days=["mon"], this_week_only=True)
        self.assertIn("Niet gepland op 01-01", out)
        self.assertTrue(did.no_run)

    def test_a_run_that_stays_is_reported(self) -> None:
        day = next(d for d in self.planned_days()
                   if self.db.get_workout_for_date("runner_a", d).workout_type != "RECOVERY_RUN")
        workout = self.db.get_workout_for_date("runner_a", day)
        with patch.object(self.service, "block_day"), patch.object(self.service, "set_day_max_minutes"), \
                patch.object(self.service, "make_day_easier"):
            self.assertIn(f"'{workout.title}' staat er nog", self.use("block_day", date=day)[0])
            self.assertIn(f"'{workout.title}' duurt nog", self.use("set_max_minutes", date=day, minutes=15)[0])
            self.assertIn(f"'{workout.title}' blijft wel staan", self.use("make_easier", date=day)[0])

    def test_the_athlete_reads_the_real_outcome(self) -> None:
        far = LAST_PLANNED + timedelta(days=3)
        self.post.side_effect = [answer(("set_max_minutes", {"date": far, "minutes": 30})), answer("Geregeld.")]
        self.assertIn(f"{DONE_MARK} {far} maximaal 30 min. Op {far} is geen training gepland", self.say("Maximaal 30 min"))

    def test_a_failed_change_asks_to_check_the_plan(self) -> None:
        self.post.side_effect = [answer(("block_day", {"date": TODAY})), answer("Sorry.")]
        with patch.object(self.service, "block_day", side_effect=OSError("half")):
            self.assertIn("Controleer je schema", self.say("Blokkeer vandaag"))


class OnlyOnceTests(SafetyTestCase):
    def test_a_failure_after_a_change_does_not_run_the_message_again(self) -> None:
        for last in (error(429), requests.ConnectionError("x")):
            with self.subTest(last):
                self.post.side_effect = [answer(("block_day", {"date": self.day})), last]
                with patch.object(CoachService, "handle_with_local_parser") as fallback:
                    reply = self.say("Ik kan die dag niet")
                fallback.assert_not_called()
                self.assertIn("schema aangepast", reply)
                self.assertIn(f"{DONE_MARK} {self.day} is nu een rustdag.", reply)

    def test_an_unexpected_error_after_a_change_does_not_run_the_message_again(self) -> None:
        self.post.side_effect = [answer(("block_day", {"date": self.day}))]
        plan_lines = MagicMock(side_effect=["plan", OSError("db weg")])  # prompt, then after the tool
        with patch.object(ClaudeCoach, "_plan_lines", plan_lines), \
                patch.object(CoachService, "handle_with_local_parser") as fallback:
            reply = self.say("Ik kan die dag niet")
        fallback.assert_not_called()
        self.assertIn(f"{DONE_MARK} {self.day} is nu een rustdag.", reply)

    def test_a_failing_log_does_not_run_the_message_again(self) -> None:
        self.post.return_value = answer("Rustig aan.")
        with patch.object(self.db, "log_sync", side_effect=OSError("db weg")), \
                patch.object(CoachService, "handle_with_local_parser") as fallback:
            self.assertEqual(self.say("Ik kan morgen niet"), "Rustig aan.")
        fallback.assert_not_called()

    def test_agy_is_still_the_fallback_when_nothing_happened(self) -> None:
        coach = CoachService(self.service, replace(self.service.settings, agy_enabled=True, agy_bin=sys.executable))
        with patch.object(CoachService, "ask_antigravity", return_value="agy"):
            self.post.return_value = error(429)
            self.assertEqual(coach.handle_message(self.athlete(), "blabla").text, "agy")


class PrivacyTests(SafetyTestCase):
    def test_errors_hold_no_response_text(self) -> None:
        cases = {
            "weigert de sleutel": error(401, "authentication_error", FAKE_KEY),
            "tegoed": error(400, "invalid_request_error", "Your credit balance is too low"),
            "te druk": error(529, "overloaded_error"), "bestaat niet": error(404, "not_found_error"),
            "geen toegang": error(403, "permission_error"), "code 500": http(500, detail=FAKE_KEY),
            "code 302": http(302),
        }
        for expected, reply in cases.items():
            with self.subTest(expected):
                self.post.return_value = reply
                self.assertIn("geeft nu geen antwoord", self.say("blabla"))
                self.assertIn(expected, self.db.last_sync_log("runner_a", "coach_claude")["message"])
        self.post.side_effect = requests.ConnectionError(FAKE_KEY)
        self.say("blabla")
        self.assertIn("Geen verbinding", self.db.last_sync_log("runner_a", "coach_claude")["message"])
        self.assertNotIn("abc123secret", str(self.db.recent_sync_logs(100)))
        self.assertFalse(self.post.call_args[1]["allow_redirects"])

    def test_private_data_is_never_sent(self) -> None:
        athlete = self.athlete()
        athlete.weather_lat, athlete.weather_lon, athlete.weather_location = 12.34567, 23.45678, "Dorpstad"
        athlete.intervals_api_key = athlete.garmin_api_key = "privatekey"
        self.db.upsert_athlete(athlete)
        self.say("/agenda")  # this reply holds the private calendar link and stays in the chat history
        self.say("Mail mij op a.b@example.com, ik start op 12.34567, 23.45678")
        with patch.object(self.service, "block_day", side_effect=requests.ConnectionError("https://host/privatekey")):
            self.post.side_effect = [answer(("block_day", {"date": TODAY})), answer("ok")]
            self.say("Nog een vraag")
        self.assertGreaterEqual(self.post.call_count, 3)
        for i in range(self.post.call_count):
            out = json.dumps(self.sent(i), ensure_ascii=False)
            for private in (athlete.ics_token, "://", "@", "12.345", "23.456", "Dorpstad", "privatekey", "abc123secret"):
                self.assertNotIn(private, out)

    def test_filter(self) -> None:
        for text, kept in (("52,0907 5,1214 en " + FAKE_KEY, "[locatie] en [code]"), ("52.0907, lon 5.1214", "[locatie]"),
                           ("lat 52.0907", "[locatie]"), ("lat: 52,0907 en lon=5,1214", "[locatie] en [locatie]")):
            self.assertEqual(without_private_data(text), kept)
        for text in ("10 km in 52:30, tempo 5:15/km op 2027-05-10", "VDOT 45.1, ACWR 1.05, 12.5 km en 8,25 km",
                     "half_marathon", "12,5 km op 27-12-2026 om 07:30", "long run 10.000 meter", "lon 5 km, VDOT 45.1"):
            self.assertEqual(without_private_data(text), text)

    def test_the_weekly_review_gets_no_server_path(self) -> None:
        self.post.return_value = answer("Prima")
        with patch.object(audit, "AUDITS_DIR", audit.Path(self._tmp.name)):
            audit.run_full_audit(self.service, include_ai=True, notify_max=False)
        self.assertEqual(self.post.call_count, 1)
        self.assertNotIn(str(audit.BASE_DIR), json.dumps(self.sent()))
        self.assertNotIn(os.path.expanduser("~"), json.dumps(self.sent()))
