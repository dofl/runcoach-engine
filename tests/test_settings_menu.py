"""The status lines in the settings menu: honest when nothing is linked, and never cut off."""

import re
from dataclasses import replace
from pathlib import Path

from tests.base import RunCoachTestCase
from web.components.settings import render_settings_view


class SettingsMenuTests(RunCoachTestCase):
    def _state(self, athlete, section: str, intervals_ok: bool = False) -> str:
        html = render_settings_view(
            self.service, athlete, {"athlete_id": athlete.athlete_id}, False, intervals_ok, "", "", [], "",
        )
        return re.search(rf'data-set-section="{section}".*?<small>(.*?)</small>', html).group(1)

    def test_nothing_linked_says_so(self) -> None:
        athlete = self.db.get_athlete("runner_b")
        athlete.telegram_chat_id = None
        self.assertEqual(self._state(athlete, "services"), "Niets gekoppeld")
        self.assertEqual(self._state(athlete, "services", intervals_ok=True), "Intervals.icu")

    def test_strava_counts_only_when_this_runner_linked_it(self) -> None:
        athlete = self.db.get_athlete("runner_b")
        athlete.telegram_chat_id = None
        self.service.strava.settings = replace(self.settings, strava_client_id="x", strava_client_secret="x")
        self.assertEqual(self._state(athlete, "services"), "Niets gekoppeld")
        self.db.save_oauth_token("runner_b", "strava", "token", "refresh", 0)
        self.assertEqual(self._state(athlete, "services"), "Strava")

    def test_status_lines_wrap(self) -> None:
        css = (Path(__file__).parent.parent / "web" / "static" / "app.css").read_text(encoding="utf-8")
        rule = re.search(r"^\.set-link small \{(.*?)\}", css, re.M).group(1)
        self.assertNotIn("nowrap", rule)
        self.assertNotIn("ellipsis", rule)
