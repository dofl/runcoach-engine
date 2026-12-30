"""The button that erases the athlete's day choices: what it counts, what it asks first and what it says after."""

from __future__ import annotations

import re
import unittest
from datetime import date, timedelta

from models import DayOverride
from tests.test_web_actions import WebTestCase
from web.components.planning import day_choices_text, erasable_day_choices

TODAY = date.today()
TOMORROW = TODAY + timedelta(days=1)
LAST = TODAY - timedelta(days=TODAY.weekday()) + timedelta(days=20)


class ClearDayChoicesTests(WebTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.db.clear_user_overrides("runner_a", TODAY, LAST)

    def choose(self, day: date, **values) -> None:
        self.db.upsert_day_override(DayOverride(override_date=day, athlete_id="runner_a", **values))

    def match(self, day: date, minutes: int) -> None:
        athlete = self.athlete()
        athlete.preferences.external_sport.date_overrides[day.isoformat()] = minutes
        self.db.upsert_athlete(athlete)

    def page(self) -> str:
        resp = self.web.get("/?tab=schedule")
        self.assertEqual(resp.status_code, 200)
        return resp.get_data(as_text=True)

    def dialog(self) -> str:
        return re.search(r'<div id="clear-day-choices".*?</form>', self.page(), re.S).group(0)

    def test_nothing_to_erase_shows_no_button(self) -> None:
        self.choose(TODAY + timedelta(days=2), blocked=True, source="calendar_ics")
        self.choose(LAST + timedelta(days=1), blocked=True)
        self.match(TODAY - timedelta(days=1), 45)
        html = self.page()
        self.assertIn("0 dagkeuzes</span>", html)
        self.assertNotIn("/actions/clear_overrides", html)
        self.assertNotIn("Wis mijn dagkeuzes", html)

    def test_confirmation_names_each_day_and_what_is_lost(self) -> None:
        self.choose(TOMORROW, preferred=True, min_minutes=90)
        self.choose(LAST, blocked=True)
        self.match(LAST, 0)
        html = self.page()
        self.assertIn("2 dagkeuzes</span>", html)
        self.assertNotIn("itzondering", html)
        self.assertNotIn("Wis uitz.", html)
        dialog = self.dialog()
        for text in ("Je wist je keuzes voor 2 dagen", "wel lopen, minimaal 90 min", "niet lopen, geen wedstrijd",
                     "vaste weekrooster", "niet ongedaan", "Annuleren", "autofocus"):
            self.assertIn(text, dialog)
        self.assertEqual(dialog.count("<li>"), 2)
        self.assertNotIn("onclick", dialog)
        self.assertEqual(dialog.count('type="submit"'), 1)

    def test_every_kind_of_choice_is_described(self) -> None:
        self.choose(TODAY, max_minutes=30, requested_workout_type="FILTER:NO_LONG")
        self.match(TOMORROW, 45)
        choices = erasable_day_choices(self.athlete(), self.db.list_day_overrides("runner_a", TODAY, LAST), TODAY)
        self.assertEqual(choices, {TODAY: "maximaal 30 min, geen lange duurloop", TOMORROW: "wedstrijd 45 min"})
        self.assertEqual(day_choices_text(1), "1 dagkeuze")

    def test_message_counts_what_was_erased_and_calendar_choices_stay(self) -> None:
        calendar_day = TODAY + timedelta(days=3)
        self.choose(calendar_day, blocked=True, source="calendar_ics")
        self.choose(TOMORROW, preferred=True)
        self.match(TODAY + timedelta(days=2), 90)
        self.assertEqual(self.act("clear_overrides"), "2 dagkeuzes gewist; je vaste weekrooster geldt weer.")
        self.assertIsNone(self.override(TOMORROW))
        self.assertTrue(self.override(calendar_day).blocked)
        self.assertEqual(self.athlete().preferences.external_sport.date_overrides, {})

    def test_messages_of_day_reset_and_calendar_form(self) -> None:
        msg = self.act("day_quick_edit", day_op="day_reset", target_date=TOMORROW.isoformat())
        self.assertIn("Dagkeuzes op", msg)
        self.assertNotIn("itzondering", msg)
        self.assertIn("(1 dagkeuze)", self.act("calendar_overrides", **{f"ov_status_{TOMORROW}": "blocked"}))


if __name__ == "__main__":
    unittest.main()
