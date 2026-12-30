"""Push notifications are set up on their own settings page, not on the coach page."""

from __future__ import annotations

import hashlib
import unittest

from tests.base import RunCoachTestCase
from web.ui import render_dashboard

PUSH_IDS = ("push-card", "push-status-pill", "btn-enable-push", "btn-test-push", "push-feedback")
ENDPOINT = "https://web.push.apple.com/test-sub-1"


class NotificationSettingsTest(RunCoachTestCase):
    def render(self, athlete_id: str = "runner_b", **kwargs: str) -> str:
        user = self.db.get_user(athlete_id)
        assert user
        return render_dashboard(self.service, athlete_id, session_user=user, **kwargs)

    def page(self, html: str) -> str:
        return html.split('data-set-page="notifications"')[1].split("data-set-page=")[0]

    def coach(self, html: str) -> str:
        return html.split('id="view-notifications"')[1].split('id="view-settings"')[0]

    def state_line(self, html: str) -> str:
        return html.split("<strong>Meldingen</strong><small>")[1].split("</small>")[0]

    def test_push_block_is_on_the_settings_page_only(self) -> None:
        html = self.render(active_tab="settings", section="notifications")
        self.assertIn('<div class="set-page active" data-set-page="notifications">', html)
        for element_id in PUSH_IDS:
            self.assertEqual(html.count(f'id="{element_id}"'), 1, element_id)
            self.assertIn(f'id="{element_id}"', self.page(html))
        coach = self.coach(html)
        self.assertNotIn("Pushmeldingen", coach)
        self.assertIn("Recente meldingen", coach)
        self.assertIn("AI Hardloopcoach", coach)
        self.assertEqual(coach.count("Meldingen instellen"), 1)
        self.assertIn("tab=settings&amp;section=notifications", coach)

    def test_state_line_and_device_hashes(self) -> None:
        html = self.render()
        self.assertEqual(self.state_line(html), "Pushmeldingen uit")
        self.assertIn('data-subs=""', html)
        self.db.upsert_push_subscription("runner_b", ENDPOINT, "p256", "auth", "Safari")
        html = self.render()
        self.assertEqual(self.state_line(html), "Aan op 1 apparaat")
        self.assertIn(f'data-subs="{hashlib.sha256(ENDPOINT.encode()).hexdigest()}"', html)
        self.assertNotIn(ENDPOINT, html)
        self.db.upsert_push_subscription("runner_b", ENDPOINT + "2", "p256", "auth", "Chrome")
        self.assertEqual(self.state_line(self.render()), "Aan op 2 apparaten")

    def test_paused_watch_is_shown_only_when_paused(self) -> None:
        html = self.render("runner_b")
        self.assertNotIn("Horloge gepauzeerd:", self.page(html))
        html = self.render("runner_a")  # the test base pauses this runner
        self.assertIn("Horloge gepauzeerd:", self.page(html))
        self.assertEqual(self.state_line(html), "Gepauzeerd")

    def test_banner_can_be_switched_off(self) -> None:
        self.assertIn('id="btn-banner-dismiss-push">Niet meer vragen</button>', self.render())


if __name__ == "__main__":
    unittest.main()
