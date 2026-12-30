"""Recovery card: an earlier night must never be shown or scored as last night (synthetic data)."""

from __future__ import annotations

import re
from datetime import date, timedelta

from engine.wellness import analyze_wellness
from models import WellnessDay
from tests.base import RunCoachTestCase
from web.components import wellness_data_note

AS_OF = date(2026, 3, 18)


def _history(as_of: date, sleep_h: float = 8.5) -> list[WellnessDay]:
    """30 complete, steady days up to and including yesterday."""
    return [
        WellnessDay(
            wellness_date=as_of - timedelta(days=i), athlete_id="runner_a", resting_hr=50.0, hrv_ms=60.0,
            hrv_type="rMSSD", sleep_secs=int(sleep_h * 3600), respiration_rpm=12.0, source="garmin",
        )
        for i in range(30, 0, -1)
    ]


def _today(as_of: date, **values) -> WellnessDay:
    return WellnessDay(wellness_date=as_of, athlete_id="runner_a", source="garmin", **values)


class SleepDayTests(RunCoachTestCase):
    def test_earlier_night_is_not_last_night(self) -> None:
        # Today's row exists (resting HR, respiration), but the night itself is not synced yet
        s = analyze_wellness(_history(AS_OF) + [_today(AS_OF, resting_hr=50.0, respiration_rpm=12.0)], AS_OF)
        self.assertIsNone(s.sleep_latest_h)
        self.assertEqual(s.night_missing, ["sleep", "hrv"])
        self.assertAlmostEqual(s.sleep_7d_avg_h, 8.5)
        self.assertEqual(
            wellness_data_note(s.to_dict()),
            "De slaap en HRV van vannacht zijn nog niet binnen. De score kan nog veranderen. De HRV-trend loopt tot 17 mrt.",
        )

    def test_earlier_long_night_gives_no_bonus(self) -> None:
        today = _today(AS_OF, resting_hr=50.0, hrv_ms=60.0, hrv_type="rMSSD", respiration_rpm=12.0)
        long_before = analyze_wellness(_history(AS_OF, 8.5) + [today], AS_OF)
        normal_before = analyze_wellness(_history(AS_OF, 7.0) + [today], AS_OF)
        self.assertEqual(long_before.recovery_score, normal_before.recovery_score)

    def test_protection_stays_on_while_the_night_is_missing(self) -> None:
        s = analyze_wellness(_history(AS_OF) + [_today(AS_OF, resting_hr=56.0, respiration_rpm=14.5)], AS_OF)
        self.assertTrue(s.illness_warning)
        self.assertEqual(s.status_band, "red")
        self.assertFalse(s.intensity_allowed)
        self.assertNotIn("slaap-ademhaling", s.coach_note)  # Garmin gives a whole-day average

    def test_synced_night_is_used_without_a_note(self) -> None:
        today = _today(AS_OF, resting_hr=50.0, hrv_ms=60.0, hrv_type="rMSSD", sleep_secs=5 * 3600, respiration_rpm=12.0)
        s = analyze_wellness(_history(AS_OF) + [today], AS_OF)
        self.assertAlmostEqual(s.sleep_latest_h, 5.0)
        self.assertIn("Korte nacht (5.0u)", s.acute_flags)
        self.assertEqual(wellness_data_note(s.to_dict()), "")

    def test_no_row_for_today_names_the_day_of_each_value(self) -> None:
        note = wellness_data_note(analyze_wellness(_history(AS_OF), AS_OF).to_dict())
        self.assertIn("De rusthartslag is van 17 mrt.", note)
        self.assertIn("De ademhaling is van 17 mrt.", note)

    def test_cards_show_a_dash_and_the_note(self) -> None:
        from web.ui import render_dashboard

        today = date.today()
        for w in _history(today) + [_today(today, resting_hr=50.0, respiration_rpm=12.0)]:
            self.db.upsert_wellness_day(w)
        user = {"username": "runner_a", "athlete_id": "runner_a", "is_admin": True}
        for tab in ("plan", "analytics"):
            html = render_dashboard(self.service, "runner_a", session_user=user, active_tab=tab)
            self.assertIn("De slaap en HRV van vannacht zijn nog niet binnen.", html)
            self.assertNotIn("<strong>8.5u</strong>", html)
            self.assertIsNone(re.search(r"Laatste nacht</div>\s*<div class=\"stat-tile-val\">8\.5 u", html))
