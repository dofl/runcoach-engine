"""Runner names from the settings menu: who may change them, what is refused, and where they show up."""

from __future__ import annotations

from datetime import date, timedelta
from html import unescape
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from bot.telegram_coach import TelegramCoachBot, _markdown_to_tg_html
from db import Database
from integrations.calendar_ics import generate_ics_feed
from routing.models import GeneratedRoute
from service import RunCoachService
from tests.base import RunCoachTestCase
from web.app import create_app

TODAY = date.today()
JOINT_DAY = TODAY + timedelta(days=2)


class RunnerNameTests(RunCoachTestCase):
    def setUp(self) -> None:
        super().setUp()
        no_weather = patch("service.fetch_weather_forecast", return_value={})
        no_weather.start()
        self.addCleanup(no_weather.stop)
        self.app = create_app(service=self.service)
        self.admin, self.other = self.login("runner_a"), self.login("runner_b")

    def login(self, who: str):
        c = self.app.test_client()
        c.post("/login", data={"username": who, "password": f"{who.replace('_', '-')}-secret-123"})
        return c

    def rename(self, name: str, runner: str = "runner_b", client=None, athlete: str = "runner_a", section: str = "admin") -> str:
        """Save a name and return the message shown afterwards."""
        resp = (client or self.admin).post("/actions/runner_name", data={
            "athlete_id": athlete, "runner_id": runner, "name": name, "section": section})
        self.assertEqual(resp.status_code, 303, resp.data)
        query = parse_qs(urlparse(resp.headers["Location"]).query)
        self.assertEqual((query["tab"], query["section"]), (["settings"], [section]))
        return query["msg"][0]

    def name(self, runner: str = "runner_b") -> str:
        return self.db.get_athlete(runner).name

    def page(self, client=None, url: str = "/") -> str:
        return (client or self.admin).get(url).get_data(as_text=True)

    def test_admin_renames_and_the_name_survives_a_restart(self) -> None:
        self.assertEqual(self.rename("  Loper \r\n  Twee\u200b "), "Naam opgeslagen: Loper Twee.")
        self.rename("Loper Een", runner="runner_a")
        RunCoachService(db=Database(self.db_path), settings=self.settings)  # seeds again
        self.assertEqual((self.name(), self.name("runner_a")), ("Loper Twee", "Loper Een"))
        self.assertEqual({u["username"] for u in self.db.list_users()}, {"runner_a", "runner_b"})
        page = self.page()
        self.assertIn(">Loper Twee</a>", page)
        self.assertIn("<span>Loper Een</span>", page)
        for old in ("Runner A", "Runner B"):
            self.assertNotIn(old, page)

    def test_who_may_change_a_name(self) -> None:
        guest = self.app.test_client().post("/actions/runner_name", data={"runner_id": "runner_b", "name": "X"})
        self.assertEqual(guest.headers["Location"], "/login")
        for athlete in ("runner_a", "runner_b"):  # also not by passing your own id for the page
            resp = self.other.post("/actions/runner_name", data={"athlete_id": athlete, "runner_id": "runner_a", "name": "X"})
            self.assertEqual(resp.status_code, 403)
        self.assertEqual((self.name(), self.name("runner_a")), ("Runner B", "Runner A"))

        account = self.page(self.other, "/?tab=settings&section=account")
        self.assertIn("Jouw naam", account)
        self.assertNotIn('value="runner_a"', account)
        self.rename("Eigen Naam", client=self.other, athlete="runner_b", section="account")
        self.assertEqual(self.name(), "Eigen Naam")
        self.assertIn("bestaat niet", self.rename("X", runner="nobody"))

    def test_unusable_names_are_refused(self) -> None:
        for bad in ("", " \t\n", "\u200b"):
            self.assertEqual(self.rename(bad), "Vul een naam in.")
        self.assertIn("maximaal 40", self.rename("x" * 41))
        for bad in ("A: B", "A (B)", "**A**", "`A`"):
            self.assertIn("Gebruik geen", self.rename(bad))
        self.assertEqual(self.name(), "Runner B")
        self.rename("x" * 40)
        self.assertEqual(self.name(), "x" * 40)

    def test_name_is_escaped_everywhere(self) -> None:
        self.rename("<b>x</b>")
        self.rename("<i>'\"&</i>", runner="runner_a")
        self.service.set_joint_run_day("runner_a", "runner_b", JOINT_DAY, enabled=True)
        pages = [self.page(), self.page(self.other), self.page(url="/?tab=settings&section=admin"), self.page(self.app.test_client(), "/login")]
        for page in pages:
            self.assertNotIn("<b>x</b>", page)
            self.assertNotIn("<i>'", page)
        self.assertIn("&lt;b&gt;x&lt;/b&gt;", pages[0])
        self.assertIn('value="&lt;i&gt;&#x27;&quot;&amp;&lt;/i&gt;"', pages[2])
        telegram = _markdown_to_tg_html(TelegramCoachBot(self.service)._format_week_overview(self.db.get_athlete("runner_b"), TODAY))
        self.assertIn("<b>Weekoverzicht &lt;b&gt;x&lt;/b&gt;</b>", telegram)

    def test_name_is_escaped_in_the_calendar_file(self) -> None:
        self.rename("Een, twee; \\drie")
        self.service.set_joint_run_day("runner_a", "runner_b", JOINT_DAY, enabled=True)
        ics = generate_ics_feed(self.db.get_athlete("runner_a"), self.db.list_planned_workouts("runner_a", TODAY))
        self.assertIn("Samenloop met Een\\, twee\\; \\\\drie", ics.replace("\r\n ", ""))

    def test_planned_joint_runs_get_the_new_name(self) -> None:
        self.service.set_joint_run_day("runner_a", "runner_b", JOINT_DAY, enabled=True)
        self.assertIn("Runner B", self.db.get_workout_for_date("runner_a", JOINT_DAY).title)
        self.db.replace_workout_routes("runner_a", JOINT_DAY, [GeneratedRoute(
            label="R", compass_dir="N", bearing_deg=0.0, costing="pedestrian", distance_m=5000.0, target_distance_m=5000.0,
            elevation_gain_m=0.0, quality_score=80.0, track=[], waypoints=[], encoded_path="",
            metrics={"joint": {"partner_id": "runner_b", "partner_name": "Runner B"}})], 0.0, 0.0)
        for name in ("Loper Twee", "Loper Drie"):  # twice: nothing of an earlier name may stay behind
            self.rename(name)
        for runner in ("runner_a", "runner_b"):
            text = str(self.db.get_workout_for_date(runner, JOINT_DAY).to_dict())
            self.assertIn("Loper Drie" if runner == "runner_a" else "Runner A", text)
            self.assertNotRegex(text, "Runner B|Loper Twee")
        self.assertEqual(self.db.list_day_overrides("runner_a", JOINT_DAY, JOINT_DAY)[JOINT_DAY].reason, "Samenlopen met Loper Drie")
        self.assertEqual(self.db.list_workout_routes("runner_a", JOINT_DAY)[0]["metrics"]["joint"]["partner_name"], "Loper Drie")
        page = unescape(self.page(url="/?tab=schedule"))
        self.assertIn("Samen hardlopen met Loper Drie", page)
        self.assertNotIn("Runner B", page)

    def test_rename_without_joint_runs_leaves_the_plans_alone(self) -> None:
        with patch.object(self.service, "recalculate_plan") as recalc:
            self.rename("Loper Twee")
        recalc.assert_not_called()

    def test_rename_with_joint_runs_changes_texts_only(self) -> None:
        self.service.set_joint_run_day("runner_a", "runner_b", JOINT_DAY, enabled=True)

        def plans() -> list[tuple]:
            return [(w.athlete_id, w.workout_id, w.scheduled_date, w.workout_type, w.total_duration_sec, w.estimated_load)
                    for a in ("runner_a", "runner_b") for w in self.db.list_planned_workouts(a, TODAY)]

        before = plans()
        with patch.object(self.service, "recalculate_plan") as recalc:
            self.rename("Loper \\1 Twee")
        recalc.assert_not_called()
        self.assertEqual(plans(), before)
        self.assertIn("Loper \\1 Twee", self.db.get_workout_for_date("runner_a", JOINT_DAY).title)

    def test_login_buttons(self) -> None:
        settings = self.service.settings
        object.__setattr__(settings, "login_quick_users", (("runner_a", "Etiket A"), ("runner_b", "Etiket B"), ("weg", "Etiket C")))
        self.rename("Loper Twee")
        page = self.page(self.app.test_client(), "/login")
        self.assertIn('data-quick-user="Loper Twee">Loper Twee</button>', page)
        self.assertIn(">Etiket A</button>", page)  # name never changed: the configured label stays
        self.assertNotIn("Etiket C", page)  # this username does not exist
        object.__setattr__(settings, "login_quick_users", ())
        self.assertNotIn("Loper Twee", self.page(self.app.test_client(), "/login"))

    def test_one_runner_left_hides_the_name(self) -> None:
        self.rename("Loper Een", runner="runner_a")
        self.admin.post("/actions/runner_active", data={"athlete_id": "runner_a", "runner_id": "runner_b", "active": "0"})
        self.assertNotIn("<span>Loper Een</span>", self.page())
        self.assertIn("Staat uit", self.page(url="/?tab=settings&section=admin"))
