"""Every form action and JSON endpoint of the web app: what it stores, who may use it, and what bad input does."""

from __future__ import annotations

import io
import sys
from contextlib import redirect_stdout
from dataclasses import replace
from datetime import date, datetime, timedelta
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, unquote_plus, urlparse

import requests

import cli
from bot.telegram_coach import TelegramCoachBot
from coach.claude import ClaudeCoach
from coach.service import CoachService
from integrations.garmin import GarminError
from models import Activity, DayOverride, WellnessDay
from routing.models import GeneratedRoute
from tests.base import RunCoachTestCase
from web.app import create_app

TODAY = date.today()


class WebTestCase(RunCoachTestCase):
    def setUp(self) -> None:
        super().setUp()
        no_weather = patch("service.fetch_weather_forecast", return_value={})
        no_weather.start()
        self.addCleanup(no_weather.stop)
        self.app = create_app(service=self.service)
        self.web = self.login("runner_a")
        self.service.recalculate_plan("runner_a", fetch_weather=False, sync_external_calendar=False, push_to_watch=False)

    def login(self, who: str):
        c = self.app.test_client()
        resp = c.post("/login", data={"username": who, "password": f"{who.replace('_', '-')}-secret-123"})
        self.assertEqual(resp.status_code, 303)
        return c

    def act(self, action: str, client=None, **data) -> str:
        """Post a form and return the message shown afterwards."""
        resp = (client or self.web).post(f"/actions/{action}", data={"athlete_id": "runner_a", **data})
        self.assertEqual(resp.status_code, 303, resp.data)
        return unquote_plus(parse_qs(urlparse(resp.headers["Location"]).query).get("msg", [""])[0])

    def athlete(self):
        return self.db.get_athlete("runner_a")

    def override(self, day: date):
        return self.db.list_day_overrides("runner_a", day, day).get(day)

    def add_run(self, ext_id: str = "1", days_ago: int = 1) -> str:
        start = datetime.combine(TODAY - timedelta(days=days_ago), datetime.min.time()).replace(hour=18)
        self.service.add_manual_activity(Activity(
            activity_id=f"run-{ext_id}", athlete_id="runner_a", source="sim", external_id=ext_id, start_time=start, sport_type="Run",
            distance_m=6000, moving_time_sec=2100, elapsed_time_sec=2100, avg_hr=150, max_hr=165))
        return f"run-{ext_id}"


class AccessTests(WebTestCase):
    def test_every_action_needs_a_login_and_the_right_athlete(self) -> None:
        nobody, other = self.app.test_client(), self.login("runner_b")
        actions = [r.rule for r in self.app.url_map.iter_rules() if r.rule.startswith("/actions/")]
        self.assertGreater(len(actions), 20)
        for rule in actions:
            with self.subTest(rule):
                self.assertEqual(urlparse(nobody.post(rule).headers.get("Location", "")).path, "/login")
                self.assertEqual(other.post(rule, data={"athlete_id": "runner_a"}).status_code, 403)

    def test_every_api_needs_a_login_and_the_right_athlete(self) -> None:
        nobody, other = self.app.test_client(), self.login("runner_b")
        for rule in ("push/subscribe", "push/test", "notifications/read", "activities/rpe", "external-sport/checkin", "coach/clear", "coach/chat"):
            with self.subTest(rule):
                self.assertEqual(nobody.post(f"/api/{rule}", json={}).status_code, 401)
                self.assertEqual(other.post(f"/api/{rule}", json={"athlete_id": "runner_a"}).status_code, 403)
                self.assertEqual(self.web.post(f"/api/{rule}", data="{broken").status_code, 400)
                self.assertEqual(self.web.post(f"/api/{rule}", data="[1]").status_code, 400)
        for path in ("plan", "calendar", f"workouts/{TODAY}/garmin.json"):
            with self.subTest(path):
                self.assertEqual(nobody.get(f"/api/athletes/runner_a/{path}").status_code, 401)
                self.assertEqual(other.get(f"/api/athletes/runner_a/{path}").status_code, 403)
        for path in ("/api/push/vapid-key", "/api/notifications/latest"):
            self.assertEqual(nobody.get(path).status_code, 401)

    def test_login_lockout_logout_and_password_change(self) -> None:
        self.assertEqual(self.web.get("/login").headers["Location"], "/")
        second = self.login("runner_a")
        pw = {"current_password": "runner-a-secret-123", "new_password": "nieuw-geheim-1"}
        self.assertIn("minimaal 8", self.act("change_password", **{**pw, "new_password": "kort"}))
        self.assertIn("klopt niet", self.act("change_password", **{**pw, "current_password": "fout"}))
        self.assertIn("gewijzigd", self.act("change_password", **pw))
        self.assertEqual(self.web.get("/").status_code, 200)
        self.assertEqual(second.get("/").headers["Location"], "/login")  # other devices are logged out
        self.web.post("/logout")
        self.assertEqual(self.web.get("/").headers["Location"], "/login")

        guest = self.app.test_client()
        for _ in range(10):
            guest.post("/login", data={"username": "runner_a", "password": "fout"})
        resp = guest.post("/login", data={"username": "runner_a", "password": "nieuw-geheim-1"})
        self.assertIn("Te+veel", resp.headers["Location"])


class AgreedRunTests(WebTestCase):
    """'Wel lopen' with a minimum duration is an agreement: warn about it, never drop it."""

    TOMORROW = TODAY + timedelta(days=1)
    FORM = {"day_op": "save_day_settings", "run_setting": "preferred", "min_minutes": "90", "max_minutes": "90",
            "workout_focus": "LONG_RUN"}

    def setUp(self) -> None:
        super().setUp()
        self.db.clear_user_overrides("runner_a", TODAY, TODAY + timedelta(days=20))

    def history(self, as_of: date, run_today: bool = False) -> None:
        """A few runs of at most 44 minutes."""
        for days_ago, minutes in ((25, 42), (18, 43), (7, 44)) + (((0, 30),) if run_today else ()):
            start = datetime.combine(as_of - timedelta(days=days_ago), datetime.min.time()).replace(hour=7)
            self.service.add_manual_activity(Activity(
                activity_id=f"h-{start.date()}", athlete_id="runner_a", source="sim", external_id=f"h-{start.date()}", start_time=start,
                sport_type="Run", distance_m=minutes * 155, moving_time_sec=minutes * 60, elapsed_time_sec=minutes * 60, avg_hr=145, max_hr=160))

    def illness_signal(self, as_of: date) -> None:
        for days_ago in range(55, -1, -1):
            ill = days_ago <= 2
            self.db.upsert_wellness_day(WellnessDay(
                wellness_date=as_of - timedelta(days=days_ago), athlete_id="runner_a", resting_hr=66.0 if ill else 56.0,
                hrv_ms=30.0 if ill else 46.0, hrv_type="SDNN", sleep_secs=19000 if ill else 26500, respiration_rpm=13.0 if ill else 10.8))

    def plan(self, as_of: date, locked: bool = False) -> dict[date, tuple[str, int]]:
        self.service.recalculate_plan(
            "runner_a", as_of=as_of, fetch_weather=False, sync_external_calendar=False, push_to_watch=False, preserve_current_week=locked)
        return {w.scheduled_date: (w.workout_type, w.total_duration_sec // 60)
                for w in self.db.list_planned_workouts("runner_a", start_date=as_of) if w.status == "planned"}

    def agree(self, day: date, minutes: int) -> None:
        self.db.upsert_day_override(DayOverride(
            override_date=day, athlete_id="runner_a", preferred=True, min_minutes=minutes, max_minutes=minutes, requested_workout_type="LONG_RUN"))

    def save(self, **data) -> str:
        return self.act("day_quick_edit", target_date=self.TOMORROW, **{**self.FORM, **data})

    def tomorrow(self):
        return self.db.get_workout_for_date("runner_a", self.TOMORROW)

    def test_saved_run_survives_the_rest_advice(self) -> None:
        self.history(TODAY)
        self.illness_signal(TODAY)
        msg = self.save()
        self.assertIsNotNone(self.tomorrow(), msg)
        self.assertEqual((self.tomorrow().workout_type, self.tomorrow().total_duration_sec), ("LONG_RUN", 90 * 60))
        self.assertIn("flinke stap", msg)
        self.assertIn("onvoldoende herstel", msg)
        self.assertIn("overslaan is verstandig", msg)
        self.assertEqual(self.tomorrow().intensity_bucket, "easy")
        self.assertIn("overslaan is verstandig", self.tomorrow().reasoning)
        self.assertIn("overslaan is verstandig", self.web.get("/?tab=schedule").get_data(as_text=True))
        self.assertIsNone(self.db.get_workout_for_date("runner_a", TODAY))  # not chosen: still protected
        self.assertEqual(self.act("recalc"), "14-daags schema herberekend!")
        self.assertEqual(self.tomorrow().total_duration_sec, 90 * 60)
        self.assertEqual(self.plan(TODAY, locked=True)[self.TOMORROW], ("LONG_RUN", 90))

        # Asking for intervals, or no minimum: still a run, always an easy one
        for data in ({"workout_focus": "FILTER:INTERVALS"}, {"workout_focus": "FILTER:INTERVALS", "min_minutes": "", "max_minutes": ""}):
            self.assertIn("overslaan is verstandig", self.save(**data))
            self.assertEqual(self.tomorrow().workout_type, "EASY_RUN")

    def test_every_weekday_with_a_run_today(self) -> None:
        for i in range(7):
            today = date(2027, 3, 1) + timedelta(days=i)
            with self.subTest(today.strftime("%a")):
                self.db.clear_user_overrides("runner_a", today - timedelta(days=10), today + timedelta(days=30))
                with self.db.connect() as conn:
                    for table in ("activities", "wellness_daily", "planned_workouts"):
                        conn.execute(f"DELETE FROM {table} WHERE athlete_id = 'runner_a'")
                self.history(today, run_today=bool(i % 2))
                self.agree(today, 30)  # planned today, or already done
                self.agree(today + timedelta(days=1), 60)
                self.assertEqual(self.plan(today)[today + timedelta(days=1)], ("LONG_RUN", 60))
                self.illness_signal(today)
                self.assertEqual(self.plan(today, locked=True)[today + timedelta(days=1)], ("LONG_RUN", 60))
                self.agree(today + timedelta(days=1), 90)
                self.assertEqual(self.plan(today)[today + timedelta(days=1)], ("LONG_RUN", 90))

    def test_frozen_week_adds_the_missing_run_only(self) -> None:
        wednesday = date(2027, 3, 3)
        thursday = wednesday + timedelta(days=1)
        athlete = self.db.get_athlete("runner_a")
        athlete.preferences.rest_between_runs = False  # with it on, Wednesday's run would go (test_no_consecutive_days)
        self.db.upsert_athlete(athlete)
        self.history(wednesday)
        self.plan(wednesday)
        self.service.db.replace_future_plan("runner_a", thursday, thursday, [])
        sunday = wednesday + timedelta(days=4)
        before = {w.scheduled_date: w.workout_id for w in self.db.list_planned_workouts("runner_a", wednesday, sunday)}
        self.assertTrue(before)
        self.agree(thursday, 90)
        self.illness_signal(wednesday)
        self.assertEqual(self.plan(wednesday, locked=True)[thursday], ("LONG_RUN", 90))
        after = {w.scheduled_date: w.workout_id for w in self.db.list_planned_workouts("runner_a", wednesday, sunday)}
        added = after.pop(thursday)
        self.assertEqual(after, before)
        self.plan(wednesday, locked=True)
        self.assertEqual(self.db.get_workout_for_date("runner_a", thursday).workout_id, added)  # not replaced at every sync

    def test_an_unplanned_day_gets_a_reason(self) -> None:
        self.history(TODAY)
        self.save()
        self.assertIn("ziek gemeld", self.act("readiness", sick="1"))
        self.assertIsNone(self.tomorrow())
        for msg in (self.save(), self.act("recalc")):
            self.assertIn("niet gepland", msg.lower())
            self.assertIn("ziek gemeld", msg)
        self.add_run("now", days_ago=0)
        self.assertIn("al gelopen", self.act("day_quick_edit", target_date=TODAY, **self.FORM))

    def test_new_duration_keeps_the_chosen_start(self) -> None:
        self.save(min_minutes="60", max_minutes="60")
        route = GeneratedRoute(
            label="Oost", compass_dir="O", bearing_deg=90, costing="pedestrian", distance_m=self.tomorrow().estimated_distance_m,
            target_distance_m=self.tomorrow().estimated_distance_m, elevation_gain_m=0, quality_score=80, track=[], waypoints=[], encoded_path="")
        self.db.replace_workout_routes("runner_a", self.TOMORROW, [route], 52.02, 5.03, "Stadspark")
        hint = "Deze route past niet meer"
        self.assertNotIn(hint, self.web.get("/?tab=schedule").get_data(as_text=True))
        self.assertIn("startplek blijft staan", self.save())
        self.assertIn(hint, self.web.get("/?tab=schedule").get_data(as_text=True))
        for action, extra in (("shorter", {"minutes": "25"}), ("easier", {})):
            self.act(action, target_date=self.TOMORROW, **extra)
            self.assertEqual(self.db.get_selected_workout_route("runner_a", self.TOMORROW)["start_name"], "Stadspark", action)

    def test_route_auto_regen_option(self) -> None:
        self.assertFalse(self.athlete().preferences.route_auto_regen)
        self.act(
            "route_settings",
            op="save",
            route_start_name="Thuis",
            route_start_lat="52.09",
            route_start_lon="5.12",
            route_auto_regen="1",
        )
        self.assertTrue(self.athlete().preferences.route_auto_regen)

        self.save(min_minutes="60", max_minutes="60")
        route = GeneratedRoute(
            label="Oost", compass_dir="O", bearing_deg=90, costing="pedestrian", distance_m=self.tomorrow().estimated_distance_m,
            target_distance_m=self.tomorrow().estimated_distance_m, elevation_gain_m=0, quality_score=80, track=[], waypoints=[], encoded_path="")
        self.db.replace_workout_routes("runner_a", self.TOMORROW, [route], 52.02, 5.03, "Stadspark")

        seen_starts: list[tuple[float | None, float | None, str | None]] = []

        def fake_gen(aid: str, d, count: int = 3, **kw):
            seen_starts.append((kw.get("start_lat"), kw.get("start_lon"), kw.get("start_name")))
            w = self.db.get_workout_for_date(aid, d)
            new_r = GeneratedRoute(
                label="Nieuw", compass_dir="N", bearing_deg=0, costing="pedestrian",
                distance_m=w.estimated_distance_m, target_distance_m=w.estimated_distance_m,
                elevation_gain_m=0, quality_score=85, track=[], waypoints=[], encoded_path="",
            )
            self.db.replace_workout_routes(aid, d, [new_r], kw.get("start_lat", 52.0), kw.get("start_lon", 5.0), kw.get("start_name", ""))
            return [self.db.get_selected_workout_route(aid, d)]

        with patch.object(self.service.routing, "generate_for_workout", side_effect=fake_gen):
            msg = self.act("shorter", target_date=self.TOMORROW, minutes="25")
        self.assertEqual(seen_starts, [(52.02, 5.03, "Stadspark")])
        self.assertNotIn("past niet meer", msg)
        self.assertEqual(self.db.get_selected_workout_route("runner_a", self.TOMORROW)["start_name"], "Stadspark")

        # Switching it off restores default behavior
        self.act("route_settings", op="save", route_start_name="Thuis", route_start_lat="52.09", route_start_lon="5.12")
        self.assertFalse(self.athlete().preferences.route_auto_regen)

    def test_a_report_elsewhere_names_the_lost_day_too(self) -> None:
        self.history(TODAY)
        lost = f"Niet gepland op {self.TOMORROW:%d-%m}: je hebt je ziek gemeld"
        self.save()
        self.assertIn(lost, CoachService(self.service).handle_message(self.athlete(), "Ik ben ziek", use_agy=False).text)
        self.assertIn(lost, ClaudeCoach(self.service)._run_tool("runner_a", "log_readiness", {"soreness": 0, "sick": True}))
        out = io.StringIO()
        with patch.object(sys, "argv", ["cli.py", "readiness", "runner_a", "--sick"]), patch("cli.RunCoachService", return_value=self.service), \
             patch("cli.get_settings", return_value=self.settings), redirect_stdout(out):
            cli.main()
        self.assertIn(lost, out.getvalue())
        with patch.object(self.service, "unplanned_note", return_value=" " + lost):  # after a hard run the planner itself decides
            self.assertIn(lost, TelegramCoachBot(self.service).handle_callback(f"rpe|runner_a|{TODAY}|9")[1])


class PlanActionTests(WebTestCase):
    def planned(self):
        return next(w for w in self.db.list_planned_workouts("runner_a", start_date=TODAY) if w.status == "planned")

    def test_move_easier_and_shorter(self) -> None:
        w = self.planned()
        self.assertIn("verplaatst", self.act("move", from_date=w.scheduled_date, delta_days="1"))
        self.assertTrue(self.override(w.scheduled_date).blocked)
        day = TODAY + timedelta(days=5)
        self.assertIn("rustige", self.act("easier", target_date=day))
        self.assertEqual(self.override(day).requested_workout_type, "RECOVERY_RUN")
        self.assertIn("25 min", self.act("shorter", target_date=day, minutes="25"))
        self.assertEqual(self.override(day).max_minutes, 25)
        self.assertIn("herberekend", self.act("recalc"))

    def test_bad_input_shows_an_error_and_changes_nothing(self) -> None:
        before = self.athlete().preferences.to_dict()
        for action in ("move", "easier", "shorter", "day_quick_edit"):
            self.assertIn("ging iets mis", self.act(action, from_date="x", target_date="x"), action)
        self.assertIn("ging iets mis", self.act("preferences", race_date="31-12"))
        self.assertIn("ging iets mis", self.act("readiness", energy="veel"))
        self.assertIn("ging iets mis", self.act("sport_break_add", break_start="x", break_end="y"))
        self.assertEqual(self.athlete().preferences.to_dict(), before)
        with patch.object(self.service, "recalculate_plan", side_effect=RuntimeError("x")):
            for action in ("recalc", "clear_overrides", "external_sport", "calendar_overrides"):
                self.assertIn("ging iets mis", self.act(action), action)

    def test_three_week_calendar_and_reset(self) -> None:
        a, b, c = (TODAY + timedelta(days=i) for i in (1, 2, 3))
        msg = self.act("calendar_overrides", **{
            f"ov_status_{a}": "blocked", f"ov_status_{b}": "preferred", f"ov_max_{b}": "500", f"ov_status_{c}": "default",
            f"match_ov_{c}": "45"})
        self.assertIn("(3 dagkeuzes)", msg)
        self.assertTrue(self.override(a).blocked)
        self.assertEqual((self.override(b).preferred, self.override(b).max_minutes), (True, 180))
        self.assertIsNone(self.override(c))
        self.assertEqual(self.athlete().preferences.external_sport.date_overrides[c.isoformat()], 45)
        self.act("calendar_overrides", **{f"match_ov_{c}": "auto"})
        self.assertNotIn(c.isoformat(), self.athlete().preferences.external_sport.date_overrides)
        self.act("clear_overrides")
        self.assertIsNone(self.override(a))

    def test_day_buttons(self) -> None:
        day = TODAY + timedelta(days=4)
        ext = lambda: self.athlete().preferences.external_sport.date_overrides.get(day.isoformat())  # noqa: E731
        self.act("external_sport", ext_enabled="1", ext_match_weekday=("mon", "tue", "wed", "thu", "fri", "sat", "sun")[day.weekday()],
                 ext_default_minutes="999")
        self.assertEqual(self.athlete().preferences.external_sport.default_minutes, 120)

        def tap(op: str, **extra) -> str:
            return self.act("day_quick_edit", target_date=day, day_op=op, **extra)

        tap("run_prefer", max_minutes="40")
        self.assertEqual((self.override(day).preferred, self.override(day).max_minutes, ext()), (True, 40, 0))
        tap("match_90")
        self.assertEqual((ext(), self.override(day)), (90, None))  # match and run on one day don't go together
        tap("match_off")
        self.assertEqual(ext(), 0)
        tap("match_off_and_run")
        self.assertTrue(self.override(day).preferred)
        tap("set_max_min", max_minutes="35")
        self.assertEqual((self.override(day).preferred, self.override(day).max_minutes), (True, 35))
        tap("run_block")
        self.assertTrue(self.override(day).blocked)
        self.assertIsNone(self.db.get_workout_for_date("runner_a", day))
        tap("day_reset")
        self.assertEqual((self.override(day), ext()), (None, None))

    def test_day_form(self) -> None:
        day = TODAY + timedelta(days=4)

        def save(**data) -> None:
            self.act("day_quick_edit", target_date=day, day_op="save_day_settings", **data)

        save(min_minutes="50", max_minutes="30", workout_focus="FILTER:EASY_ONLY")  # swapped by accident
        ov = self.override(day)
        self.assertEqual((ov.min_minutes, ov.max_minutes, ov.preferred, ov.requested_workout_type), (30, 50, True, "FILTER:EASY_ONLY"))
        save(run_setting="blocked", min_minutes="30", workout_focus="bogus")
        ov = self.override(day)
        self.assertEqual((ov.blocked, ov.min_minutes, ov.requested_workout_type), (True, None, None))
        save(run_setting="default")
        self.assertIsNone(self.override(day))

    def test_joint_day_on_edit_and_off(self) -> None:
        day = TODAY + timedelta(days=4)
        form = {"target_date": day, "day_op": "save_day_settings", "run_setting": "preferred"}
        self.act("day_quick_edit", **form, has_joint_toggle="1", joint_run="1", max_minutes="60")
        self.assertEqual(self.db.get_joint_partner_for_date("runner_b", day), "runner_a")
        self.act("day_quick_edit", **form, max_minutes="45")  # the short form keeps the joint run
        self.assertEqual(self.db.get_joint_partner_for_date("runner_a", day), "runner_b")
        self.act("day_quick_edit", target_date=day, day_op="day_reset")
        self.assertIsNone(self.db.get_joint_partner_for_date("runner_a", day))

    def test_goal_style_and_breaks(self) -> None:
        race = TODAY + timedelta(days=70)
        self.act("preferences", runs_per_week="9", long_run_day="nope", goal_type="10k", race_date=race, race_name="Loop",
                 has_style_toggles="1", allow_long_runs="1", preferred_workout_hour="3", weekend_workout_hour="23",
                 preferred_days=["mon", "xxx"])
        p = self.athlete().preferences
        self.assertEqual((p.runs_per_week, p.long_run_day, p.goal.race_date, p.preferred_days), (7, "", race, ["mon"]))
        self.assertEqual((p.allow_intervals, p.allow_long_runs, p.preferred_workout_hour, p.weekend_workout_hour), (False, True, 5, 22))
        self.act("preferences", **{f"day_status_{d}": "unavailable" for d in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")})
        self.assertEqual(len(self.athlete().preferences.unavailable_weekdays), 6)  # one day always stays open

        self.act("sport_break_add", break_name="Winter", break_start="2027-02-10", break_end="2027-01-10")
        brk = self.athlete().preferences.external_sport.breaks[-1]
        self.assertEqual((brk.name, brk.start_date, brk.end_date), ("Winter", date(2027, 1, 10), date(2027, 2, 10)))
        n = len(self.athlete().preferences.external_sport.breaks)
        self.act("sport_break_delete", break_index="99")
        self.assertEqual(len(self.athlete().preferences.external_sport.breaks), n)
        self.act("sport_break_delete", break_index="0")
        self.assertEqual(len(self.athlete().preferences.external_sport.breaks), n - 1)

    def test_feedback_and_readiness(self) -> None:
        run = self.add_run()
        self.assertIn("RPE 8/10", self.act("activity_rpe", activity_id=run, rpe="8"))
        self.assertEqual(self.db.list_activities("runner_a")[-1].perceived_effort, 8)
        self.assertIn("Kies eerst", self.act("activity_rpe", activity_id=run))
        self.act("readiness", energy="2", soreness="1", sleep_quality="3", sick="1", note="grieperig")
        r = self.db.get_latest_readiness("runner_a", TODAY, max_age_days=0)
        self.assertEqual((r.energy, r.sick, r.note), (2, True, "grieperig"))

    def test_sync_and_pause_watch(self) -> None:
        with patch.object(self.service, "sync_athlete", return_value={"new_activities": ["run"]}), \
             patch("bot.telegram_coach.TelegramCoachBot.notify_new_runs", side_effect=RuntimeError("no bot")):
            self.assertIn("(1 nieuwe runs)", self.act("sync"))  # a failing notification doesn't matter
        with patch.object(self.service, "sync_athlete", side_effect=RuntimeError("x")):
            self.assertIn("ging iets mis", self.act("sync"))
        self.assertTrue(self.athlete().shadow_mode)
        provider = MagicMock(label="Garmin")
        with patch.object(self.service.watch, "push_provider", return_value=provider), patch.object(self.service.watch, "push", return_value=3):
            page = self.web.get("/").get_data(as_text=True)
            self.assertIn("Hervat horloge</button>", page)
            self.assertIn(">Horloge gepauzeerd</span>", page)
            self.assertIn("3 workouts naar Garmin", self.act("toggle_shadow"))
            self.assertIn("Pauzeer horloge</button>", self.web.get("/").get_data(as_text=True))
            msg = self.act("toggle_shadow")
            for part in ("Horloge gepauzeerd", "avondroute", "na een run", "slaap ophalen", "blijft staan"):
                self.assertIn(part, msg)
            self.assertIn("3 workouts naar Garmin", self.act("toggle_shadow"))
            self.act("toggle_shadow")
            self.db.log_sync("watch_push", "error", "kapot", "runner_a")
            self.assertIn("versturen mislukte: kapot", self.act("toggle_shadow"))


class IntegrationActionTests(WebTestCase):
    def test_start_places(self) -> None:
        self.act("route_settings", route_start_lat="52,1", route_start_lon="5.2", route_start_name="Thuis")
        p = self.athlete().preferences
        self.assertEqual((p.route_start_lat, p.route_start_lon, p.route_start_name), (52.1, 5.2, "Thuis"))
        self.assertIn("Ongeldige", self.act("route_settings", route_start_lat="152", route_start_lon="5"))
        for name in ("Bos", "bos", "Park"):
            self.act("route_settings", op="add_preset", route_start_lat="52", route_start_lon="5", route_start_name=name)
        self.assertEqual([x["name"] for x in self.athlete().preferences.route_presets], ["bos", "Park"])
        self.act("route_settings", op="remove_preset", preset_name="BOS")
        self.assertEqual([x["name"] for x in self.athlete().preferences.route_presets], ["Park"])

        address = MagicMock(status_code=200)
        address.json.return_value = [{"lat": "52.5", "lon": "5.5", "address": {"city": "Utrecht", "road": "Maliebaan"}}]
        with patch("web.routes.integrations.resolve_location", return_value=None), \
             patch("web.routes.integrations.requests.get", return_value=address) as get:
            self.act("route_settings", route_start_query="Maliebaan 10, Utrecht", route_start_name="Thuis")
            self.assertEqual((self.athlete().preferences.route_start_name, self.athlete().preferences.route_start_lat), ("Utrecht (Maliebaan)", 52.5))
            get.side_effect = requests.ConnectionError("offline")
            self.assertIn("niet gevonden", self.act("route_settings", route_start_query="Nergens"))

    def test_weather_place(self) -> None:
        with patch("web.routes.integrations.resolve_location") as find:
            find.return_value = (52.3, 4.9, "Amsterdam, NL")
            self.assertIn("Amsterdam", self.act("weather_location", weather_place="Amsterdam"))
            self.assertEqual(self.athlete().weather_lat, 52.3)
            find.return_value = None
            self.assertIn("niet gevonden", self.act("weather_location", weather_place="Nergens"))
            find.side_effect = requests.ConnectionError("offline")
            self.assertIn("niet bereikbaar", self.act("weather_location", weather_place="Amsterdam"))
            self.assertIn("Vul een", self.act("weather_location"))
        self.assertEqual(self.athlete().weather_location, "Amsterdam, NL")

    def test_watch_and_garmin_key(self) -> None:
        self.act("watch_profile", watch_platform="garmin", watch_model=" Fenix ")
        self.assertEqual((self.athlete().watch_platform, self.athlete().watch_model), ("garmin", "Fenix"))
        self.assertIn("Onbekend", self.act("watch_profile", watch_platform="sundial"))

        self.assertIn("Plak eerst", self.act("garmin_key"))
        with patch.object(self.service.garmin, "test_read", side_effect=GarminError("Key geweigerd")):
            self.assertIn("geweigerd", self.act("garmin_key", garmin_api_key="bad"))
        self.assertEqual(self.athlete().garmin_api_key, "")  # a rejected key is not saved
        with patch.object(self.service.garmin, "test_read", return_value="verbonden"), \
             patch.object(self.service, "sync_athlete", return_value={"new_activities": []}):
            self.assertIn("Garmin gekoppeld", self.act("garmin_key", garmin_api_key="good"))
        self.assertEqual(self.athlete().garmin_api_key, "good")
        self.assertNotIn("good", self.web.get("/?tab=settings&section=watch").get_data(as_text=True).split("garmin_key", 1)[1][:600])
        self.act("garmin_key", op="remove")
        self.assertEqual(self.athlete().garmin_api_key, "")

    def test_garmin_login_for_the_watch(self) -> None:
        g = self.service.garmin
        self.assertIn("Vul je Garmin", self.act("garmin_push", op="login"))
        self.assertIn("Log eerst in", self.act("garmin_push", op="push_now"))
        self.assertEqual(self.web.post("/actions/garmin_push", data={"athlete_id": "runner_a", "op": "?"}).status_code, 400)
        form = {"op": "login", "garmin_email": "a@example.com", "garmin_password": "pw"}
        errors = {"GarminConnectAuthenticationError": "onjuist", "GarminConnectTooManyRequestsError": "tijdelijk", "OSError2": "kapot"}
        for name, text in errors.items():
            with patch.object(g, "connect_push", side_effect=type(name, (Exception,), {})("kapot")):
                self.assertIn(text, self.act("garmin_push", **form))
        with patch.object(g, "connect_push", return_value="needs_mfa"):
            self.assertIn("verificatiecode", self.act("garmin_push", **form))
        with patch.object(g, "finish_mfa") as finish:
            self.assertIn("Hervat horloge", self.act("garmin_push", op="mfa", garmin_mfa="123"))
            self.assertEqual(finish.call_args[0][1], "123")
        with patch.object(g, "disconnect_push") as out:
            self.act("garmin_push", op="logout")
            out.assert_called_once_with("runner_a")

    def test_other_services(self) -> None:
        self.act("integrations", telegram_chat_id=" 42 ", external_calendar_ics_url="https://example.com/a.ics")
        self.assertEqual((self.athlete().telegram_chat_id, self.athlete().external_calendar_ics_url), ("42", "https://example.com/a.ics"))
        with patch.object(self.service, "sync_athlete", return_value={"new_activities": [1, 2]}) as sync:
            self.assertIn("2 runs", self.act("integrations", intervals_athlete_id="i1", intervals_api_key="k"))
            sync.side_effect = RuntimeError("x")
            self.assertIn("ging iets mis", self.act("integrations", intervals_athlete_id="i1"))
        self.assertEqual(self.athlete().intervals_api_key, "k")  # an empty key field keeps the old key

    def test_history_import_needs_a_source(self) -> None:
        with patch.object(self.service, "start_history_import") as start:
            self.assertIn("Koppel eerst", self.act("route_settings", op="history_import"))
            start.assert_not_called()

    def test_admin_only_actions(self) -> None:
        guest = self.login("runner_b")
        for action in ("strava_app", "run_audit"):
            self.assertEqual(guest.post(f"/actions/{action}", data={"athlete_id": "runner_b"}).status_code, 403)
        with patch("web.routes.integrations.run_full_audit", return_value={"has_issues": True}):
            self.assertIn("waarschuwingen", self.act("run_audit"))
        self.assertIn("zowel", self.act("strava_app", strava_client_id="1"))
        settings = replace(self.settings, strava_client_id="1", strava_client_secret="s")
        with patch("web.routes.integrations.save_env_values") as save, patch("web.routes.integrations.get_settings", return_value=settings):
            self.assertIn("opgeslagen", self.act("strava_app", strava_client_id="1", strava_client_secret="s"))
            save.assert_called_once_with({"STRAVA_CLIENT_ID": "1", "STRAVA_CLIENT_SECRET": "s"})
        self.assertTrue(self.service.strava.configured)

    def test_strava_login(self) -> None:
        self.assertIn("STRAVA_CLIENT_ID", unquote_plus(self.web.get("/auth/strava/runner_a").headers["Location"]))
        self.service.strava.settings = replace(self.settings, strava_client_id="1", strava_client_secret="s")
        self.assertEqual(self.login("runner_b").get("/auth/strava/runner_a").status_code, 403)

        def start() -> str:
            return parse_qs(urlparse(self.web.get("/auth/strava/runner_a").headers["Location"]).query)["state"][0]

        self.assertEqual(self.web.get("/auth/strava/callback?code=1&state=forged").status_code, 403)
        self.assertIn("geannuleerd", self.web.get(f"/auth/strava/callback?state={start()}").headers["Location"])
        nonce = start()
        with patch.object(self.service.strava, "exchange_code") as exchange, patch.object(self.service, "sync_athlete"):
            self.assertIn("gekoppeld", self.web.get(f"/auth/strava/callback?code=1&state={nonce}").headers["Location"])
            self.assertEqual(self.web.get(f"/auth/strava/callback?code=1&state={nonce}").status_code, 403)  # works only once
            exchange.side_effect = requests.HTTPError("x")
            self.assertIn("mislukt", self.web.get(f"/auth/strava/callback?code=1&state={start()}").headers["Location"])

    def test_strava_archive_upload(self) -> None:
        def upload(data: bytes, name: str = "activities.csv") -> str:
            return self.act("import_strava_archive", archive_file=(io.BytesIO(data), name))

        self.assertIn("Geen bestand", self.act("import_strava_archive"))
        self.assertIn("leeg", upload(b""))
        self.assertIn("Import fout", upload(b"\x00\x01", "kapot.zip"))


class ApiTests(WebTestCase):
    def test_plan_calendar_and_exports(self) -> None:
        base = "/api/athletes/runner_a"
        plan = self.web.get(f"{base}/plan").get_json()
        self.assertTrue(plan["workouts"])
        day = plan["workouts"][0]["scheduled_date"]
        self.assertIn("workoutName", self.web.get(f"{base}/workouts/{day}/garmin.json").get_json())
        self.assertIn("m", self.web.get(f"{base}/workouts/{day}/intervals.txt").get_data(as_text=True))
        for path in (f"{day}/other", "nodate/garmin.json", "2020-01-01/garmin.json"):
            self.assertEqual(self.web.get(f"{base}/workouts/{path}").status_code, 404)
        self.assertEqual(self.web.get(f"{base}/calendar?start=x&selected=y&weeks=z").status_code, 200)
        self.assertEqual(self.web.get("/api/athletes/nobody/plan").status_code, 404)
        self.assertEqual(self.web.get("/api/athletes/nobody/calendar").status_code, 404)

    def test_notifications(self) -> None:
        self.assertEqual(self.web.get("/api/notifications/latest").get_json()["title"], "RunCoach")
        self.db.add_notification("runner_a", title="Titel", body="b", kind="info", url="/")
        self.assertEqual(self.web.get("/api/notifications/latest").get_json()["title"], "Titel")
        other = self.login("runner_b").get("/api/notifications/latest?athlete=runner_a")
        self.assertEqual(other.get_json()["title"], "RunCoach")  # never someone else's message
        self.web.post("/api/notifications/read", json={})
        self.assertEqual(self.db.count_unread_notifications("runner_a"), 0)

        self.assertGreater(len(self.web.get("/api/push/vapid-key").get_json()["publicKey"]), 80)
        sub = {"subscription": {"endpoint": "https://push.example.com/1", "keys": {"p256dh": "p", "auth": "a"}}}
        with patch("web.routes.api.is_valid_push_endpoint", return_value=False):
            self.assertEqual(self.web.post("/api/push/subscribe", json=sub).status_code, 400)
        with patch("web.routes.api.is_valid_push_endpoint", return_value=True):
            self.assertEqual(self.web.post("/api/push/subscribe", json=sub).get_json()["subscriptions"], 1)
        with patch("integrations.web_push.is_valid_push_endpoint", return_value=True), \
             patch("integrations.web_push.requests.post", return_value=MagicMock(status_code=201)):
            self.assertEqual(self.web.post("/api/push/test", json={}).get_json()["sent"], 1)

    def test_run_feedback_and_match(self) -> None:
        run = self.add_run()
        url = "/api/activities/rpe"
        self.assertEqual(self.web.post(url, json={"activity_id": run, "rpe": "x"}).status_code, 400)
        self.assertEqual(self.web.post(url, json={"rpe": 5}).status_code, 400)
        self.assertEqual(self.web.post(url, json={"activity_id": run, "rpe": 99, "tag": "Knie"}).get_json()["rpe"], 10)
        r = self.db.get_latest_readiness("runner_a", TODAY, max_age_days=0)
        self.assertEqual((r.soreness, r.energy), (2, 2))
        url = "/api/external-sport/checkin"
        self.assertEqual(self.web.post(url, json={"match_date": "x"}).status_code, 400)
        res = self.web.post(url, json={"match_date": str(TODAY), "minutes": 500, "intensity_scale": 9}).get_json()
        self.assertEqual((res["minutes"], res["intensity_scale"]), (150, 1.35))

    def test_chat(self) -> None:
        def say(text: str):
            return self.web.post("/api/coach/chat", json={"message": text})

        self.assertEqual((say(" ").status_code, say("x" * 1001).status_code), (400, 400))
        self.assertIn("Status", say("/status").get_json()["reply"])
        self.assertIn("niet gekoppeld", say("blabla").get_json()["reply"])  # no AI configured: say so
        with patch("web.routes.api.CoachService.handle_message", side_effect=RuntimeError("x")):
            self.assertIn("ging iets mis", say("hallo").get_json()["reply"])
        self.assertEqual(len(self.db.list_coach_messages("runner_a")), 6)
        for _ in range(7):
            say("/status")
        self.assertEqual(say("/status").status_code, 429)
        self.web.post("/api/coach/clear", json={})
        self.assertEqual(self.db.list_coach_messages("runner_a"), [])

    def test_every_page_and_settings_section_renders(self) -> None:
        for i in range(1, 25, 3):
            self.add_run(str(i), i)
        for tab in ("plan", "schedule", "analytics", "recovery", "notifications", "settings"):
            page = self.web.get(f"/?tab={tab}").get_data(as_text=True)
            self.assertIn("</html>", page, tab)
            self.assertNotIn("Traceback", page)
