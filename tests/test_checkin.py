"""Last block of the dashboard: watch data counts by itself, soreness and illness take one tap, no watch means a form."""

from __future__ import annotations

import re
from datetime import timedelta
from unittest.mock import MagicMock

from coach.service import CoachService
from models import DayOverride, WellnessDay
from tests.test_web_actions import TODAY, WebTestCase

TOMORROW = TODAY + timedelta(days=1)


class CheckinTests(WebTestCase):
    def link(self, **fields) -> None:
        athlete = self.athlete()
        for name, value in (fields or {"garmin_api_key": "key"}).items():
            setattr(athlete, name, value)
        self.db.upsert_athlete(athlete)

    def seed(self, last: int = 1, source: str = "garmin", **today) -> None:
        """Forty normal days (HRV about 50, resting heart rate about 50, 7.5 h sleep) up to `last` days ago, then today."""
        for ago in range(last, last + 40):
            wobble = (-1, 0, 1)[ago % 3]
            self.add_day(ago, source, resting_hr=50 + wobble, hrv_ms=50 + 3 * wobble, sleep_secs=27000, respiration_rpm=14 + 0.2 * wobble)
        if today:
            self.add_day(0, source, **today)

    def add_day(self, ago: int, source: str = "garmin", **values) -> None:
        self.db.upsert_wellness_day(WellnessDay(
            TODAY - timedelta(days=ago), "runner_a", source=source, hrv_type="SDNN" if source == "intervals" else "rMSSD", **values))

    def page(self) -> str:
        return self.web.get("/?tab=plan").get_data(as_text=True)

    def view(self, name: str, html: str = "") -> str:
        return (html or self.page()).split(f'<section id="view-{name}"')[1].split("</section>")[0]

    def card(self) -> str:
        return self.view("plan").split('id="checkin-card"')[1]

    def on(self) -> list[str]:
        """The buttons that are switched on."""
        return re.findall(r"aria-pressed='true'>([^<]+)<", self.card())

    def tap(self, label: str) -> str:
        name, value = re.search(rf"name='(\w+)' style='[^']+' value='(\d)' aria-pressed='\w+'>{label}<", self.card()).groups()
        return self.act("readiness", **{name: value})

    def saved(self):
        return self.db.get_latest_readiness("runner_a", TODAY, max_age_days=0)

    def recalc(self) -> None:
        self.service.recalculate_plan("runner_a", fetch_weather=False, sync_external_calendar=False, push_to_watch=False)

    def plan(self) -> list[tuple]:
        return [(w.scheduled_date, w.workout_type, w.total_duration_sec, w.status) for w in self.db.list_planned_workouts("runner_a")]

    def snap(self):
        return self.service.get_snapshot("runner_a")

    def test_last_block_of_the_dashboard_and_gone_from_history(self) -> None:
        for linked in (False, True):
            if linked:
                self.link()
            html = self.page()
            dash = self.view("plan", html)
            self.assertGreater(dash.index("checkin-card"), dash.rindex("week-block"))
            self.assertEqual(html.count("/actions/readiness"), 1)
            self.assertNotIn("heck-in", self.view("recovery", html))
            self.assertIn("Recente hardloopsessies", self.view("recovery", html))

    def test_garmin_values_are_read_only(self) -> None:
        self.link()
        self.seed(resting_hr=50, hrv_ms=51, sleep_secs=7 * 3600 + 20 * 60)
        card = self.card()
        self.assertIn(f" {TODAY.day} ", card)
        self.assertIn("slaap 7 u 20 · HRV normaal · rusthartslag 50. Herstel: Sterk herstel", card)
        self.assertEqual(set(re.findall(r"name=['\"](\w+)", card)), {"athlete_id", "soreness", "sick"})
        for word in ("ingevuld", "energie", "Voel je je ziek", "Opslaan"):
            self.assertNotIn(word, card)
        self.assertEqual(self.on(), [])

    def test_intervals_automatic_checkin_is_not_a_report(self) -> None:
        self.link(intervals_athlete_id="i1", intervals_api_key="key")
        self.seed(source="intervals")
        icu = self.service.intervals
        icu.session = MagicMock()
        row = {"id": TODAY.isoformat(), "restingHR": 50, "hrvSDNN": 51, "sleepSecs": 28800}
        icu.session.get.return_value.json.return_value = [row]
        self.assertEqual(icu.pull_wellness(self.athlete()), 1)
        self.assertTrue(self.saved().is_automatic)
        self.assertIn("slaap 8 u 00", self.card())
        self.assertNotIn("Auto wellness", self.card())
        self.assertEqual(self.on(), [])

        self.tap("Lichte spierpijn")
        row["sleepSecs"] = 5 * 3600  # corrected at the source
        icu.pull_wellness(self.athlete())
        self.assertIn("slaap 5 u 00", self.card())
        self.assertEqual(self.on(), ["Lichte spierpijn"])
        self.assertEqual(self.snap().wellness_summary["sleep_latest_h"], 5.0)

    def test_watch_data_counts_without_a_checkin(self) -> None:
        """Normal HRV and a long night, but a raised resting heart rate and breathing rate."""
        self.link()
        self.seed(resting_hr=50, hrv_ms=53, sleep_secs=28800)
        normal = self.snap()
        self.add_day(0, resting_hr=55, respiration_rpm=16.0)
        self.assertIsNone(self.saved())
        snap = self.snap()
        self.assertEqual((normal.wellness_band, snap.wellness_band), ("green", "red"))
        self.assertGreater(snap.injury_risk, normal.injury_risk)
        card = self.card()
        self.assertIn("HRV normaal · rusthartslag 55, 5 hoger dan normaal · ademhaling hoger dan normaal. Herstel: Herstel eerst", card)
        self.assertIn("Voel je je ziek?", card)
        self.assertEqual(self.on(), [])

    def test_short_night_and_low_hrv(self) -> None:
        self.link()
        self.seed(resting_hr=50, hrv_ms=36, sleep_secs=5 * 3600)
        self.assertIn("slaap 5 u 00 · HRV lager dan normaal", self.card())

    def test_complaint_leaves_energy_and_sleep_to_the_watch(self) -> None:
        self.link()
        self.seed(resting_hr=50, hrv_ms=51, sleep_secs=28800)
        self.recalc()
        plan, before = self.plan(), self.snap()
        self.assertEqual(self.tap("Duidelijke spierpijn"), "Opgeslagen. Je schema is bijgewerkt.")
        self.assertEqual((self.saved().energy, self.saved().sleep_quality, self.saved().soreness), (None, None, 2))
        self.assertEqual(self.on(), ["Duidelijke spierpijn"])
        self.assertAlmostEqual(self.snap().injury_risk, before.injury_risk + 0.25, delta=0.05)  # the soreness and nothing else

        self.add_day(0, sleep_secs=4 * 3600)  # corrected in Garmin afterwards
        self.assertIn("slaap 4 u 00", self.card())
        self.assertTrue(self.snap().wellness_summary["acute_today_only"])
        self.add_day(0, sleep_secs=28800)

        self.assertEqual(self.tap("Duidelijke spierpijn"), "Uitgezet. Je schema is bijgewerkt.")
        self.assertEqual(self.on(), [])
        after = self.snap()
        self.assertEqual((after.injury_risk, after.readiness_score), (before.injury_risk, before.readiness_score))
        self.assertEqual(self.plan(), plan)

    def test_sick_and_soreness_are_separate(self) -> None:
        self.link()
        self.tap("Ziek")
        self.assertGreaterEqual(self.snap().injury_risk, 0.9)
        self.tap("Lichte spierpijn")
        self.assertEqual(self.on(), ["Lichte spierpijn", "Ziek"])
        self.tap("Scherpe pijn")
        self.assertEqual(self.on(), ["Scherpe pijn", "Ziek"])
        self.tap("Ziek")
        self.assertEqual(self.on(), ["Scherpe pijn"])
        self.assertIn("ging iets mis", self.act("readiness", soreness="veel"))
        self.assertEqual(self.on(), ["Scherpe pijn"])

    def test_earlier_report_that_still_counts_is_shown_and_can_be_switched_off(self) -> None:
        self.link()
        self.service.log_readiness("runner_a", energy=1, sleep_quality=2, sick=True, checkin_date=TODAY - timedelta(days=1))
        card = self.card()
        self.assertEqual(self.on(), ["Ziek"])
        self.assertIn("Gemeld op", card)
        self.tap("Ziek")
        self.assertEqual(self.on(), [])
        self.assertLess(self.snap().injury_risk, 0.5)

    def test_missing_measurement_and_never_yesterdays(self) -> None:
        self.link()
        self.assertIn("Nog geen meting van vannacht", self.card())
        self.seed(last=2)
        self.add_day(1, resting_hr=61, hrv_ms=31, sleep_secs=4 * 3600)
        for steps_only in (False, True):  # a watch that only counted steps today has not measured the night
            if steps_only:
                self.add_day(0, steps=900)
            card = self.card()
            self.assertIn("Nog geen meting van vannacht", card)
            for old in ("4 u 00", "61", "Herstel:", "Voel je je ziek"):
                self.assertNotIn(old, card)
        self.add_day(0, sleep_secs=27000)
        self.assertIn("slaap 7 u 30. Herstel", self.card())

    def test_without_a_watch_the_form_stays(self) -> None:
        card = self.card()
        self.assertEqual(re.findall(r"name='(\w+)' value='(\d)' checked", card), [("energy", "4"), ("sleep_quality", "4")])
        self.assertNotIn("vannacht", card)
        msg = self.act("readiness", energy="2", sleep_quality="1", soreness="1", sick="1", note="<b>kuit</b>")
        self.assertEqual(msg, "Check-in opgeslagen. Je schema is bijgewerkt.")
        card = self.card()
        self.assertIn("Vandaag ingevuld", card)
        self.assertEqual(re.findall(r"name='(\w+)' value='(\d)' checked", card), [("energy", "2"), ("sleep_quality", "1")])
        self.assertIn("value='1' selected", card)
        self.assertIn('value="1" checked', card)
        self.assertIn("&lt;b&gt;kuit", card)
        self.assertNotIn("<b>kuit", card)

    def test_saving_stays_on_the_dashboard(self) -> None:
        self.link()
        resp = self.web.post("/actions/readiness", data={"athlete_id": "runner_a", "soreness": "1"}, follow_redirects=True)
        html = resp.get_data(as_text=True)
        self.assertIn('id="view-plan" class="view active"', html)
        self.assertIn("Opgeslagen. Je schema is bijgewerkt.", html)

    def test_opening_the_page_changes_nothing(self) -> None:
        self.link()
        self.seed(resting_hr=55, hrv_ms=53, sleep_secs=28800, respiration_rpm=16.0)

        def dump() -> list:
            with self.db.connect() as conn:
                return [[tuple(r) for r in conn.execute(f"SELECT * FROM {t}")] for t in ("readiness_checkins", "wellness_daily", "planned_workouts", "athletes")]

        before = dump()
        self.page()
        self.page()
        self.assertEqual(dump(), before)
        self.assertIsNone(self.saved())

    def recovery_card(self) -> str:
        return self.page().split("Herstel &amp; Biometrie</h3>")[1].split("</button>")[0]

    def tomorrow(self) -> tuple[str, int] | None:
        w = self.db.get_workout_for_date("runner_a", TOMORROW)
        return (w.workout_type, w.total_duration_sec // 60) if w else None

    def test_both_blocks_say_the_same(self) -> None:
        self.link()
        self.seed(resting_hr=50, respiration_rpm=14.0)  # today is known, last night is not
        missing = "De slaap en HRV van vannacht zijn nog niet binnen."
        for html in (self.recovery_card(), self.card()):
            self.assertIn(missing, html)
        self.assertIn("rusthartslag 50. Herstel: Sterk herstel", self.card())
        self.assertNotIn("slaap 7", self.card())
        self.assertIn("<span>Slaap</span><strong>—</strong>", self.recovery_card())

        self.add_day(0, sleep_secs=5 * 3600, hrv_ms=51)  # one short night: a mild warning, not "strong recovery"
        self.assertIn("Groen · vandaag mild</span>", self.recovery_card())  # words only, no score
        self.assertIn("slaap 5 u 00 · HRV normaal · rusthartslag 50. Herstel: Groen · vandaag mild.", self.card())
        for html in (self.recovery_card(), self.card()):
            self.assertNotIn("vannacht", html)

        self.add_day(0, resting_hr=57, respiration_rpm=17.0)
        self.assertIn("Herstel eerst</span>", self.recovery_card())
        self.assertIn("rusthartslag 57, 7 hoger dan normaal · ademhaling hoger dan normaal. Herstel: Herstel eerst.", self.card())

    def test_rejected_heart_rate_is_not_shown_as_todays(self) -> None:
        self.link()
        self.seed(resting_hr=90, steps=900)  # a daytime reading, the watch was not worn at night
        self.assertIn("Nog geen meting van vannacht", self.card())
        self.assertIn("De rusthartslag is van", self.recovery_card())

    def test_sick_report_names_the_chosen_day_and_undo_brings_it_back(self) -> None:
        self.link()
        self.seed(resting_hr=57, hrv_ms=51, sleep_secs=27000, respiration_rpm=17.0)  # protection is active
        for n, days_ago in enumerate((25, 18, 7)):
            self.add_run(f"h{n}", days_ago)
        self.db.clear_user_overrides("runner_a", TODAY, TODAY + timedelta(days=20))
        self.db.upsert_day_override(DayOverride(
            override_date=TOMORROW, athlete_id="runner_a", preferred=True, min_minutes=90, max_minutes=90, requested_workout_type="LONG_RUN"))
        self.recalc()
        self.assertEqual(self.tomorrow(), ("LONG_RUN", 90))
        self.assertEqual(self.tap("Lichte spierpijn"), "Opgeslagen. Je schema is bijgewerkt.")
        self.assertEqual(self.tomorrow(), ("LONG_RUN", 90))
        lost = f"Niet gepland op {TOMORROW:%d-%m}: je hebt "
        self.assertIn(lost + "je ziek gemeld", self.tap("Ziek"))
        self.assertIsNone(self.tomorrow())
        self.assertEqual(self.tap("Ziek"), "Uitgezet. Je schema is bijgewerkt.")
        self.assertEqual(self.tomorrow(), ("LONG_RUN", 90))
        self.assertIn(lost + "veel spierpijn", self.tap("Scherpe pijn"))
        self.assertIn(lost, self.tap("Ziek"))
        self.assertIn(lost, self.tap("Scherpe pijn"))  # one of the two switched off, still sick
        self.tap("Ziek")
        self.assertEqual(self.tomorrow(), ("LONG_RUN", 90))
        reply_text = CoachService(self.service).handle_message(self.athlete(), "Ik ben ziek", use_agy=False).text
        self.assertIn(lost + "je ziek gemeld", reply_text)
