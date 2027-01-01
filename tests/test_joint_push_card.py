"""Settings → Meldingen names the joint run message, also while the watch is paused (synthetic data)."""

from __future__ import annotations

import unittest

from tests.base import RunCoachTestCase
from web.ui import render_dashboard


class JointPushCardTests(RunCoachTestCase):
    def card(self) -> str:
        user = {"username": "runner_a", "athlete_id": "runner_a", "is_admin": True}
        html = render_dashboard(self.service, "runner_a", session_user=user, active_tab="settings")
        return html.split('id="push-card"')[1].split("</section>")[0]

    def test_joint_message_is_listed_also_when_paused(self) -> None:
        card = self.card()  # runner_a starts with the watch paused
        self.assertIn("plant, aanpast of afzegt", card)
        self.assertIn("behalve over samen hardlopen", card)

    def test_nothing_about_joint_runs_with_one_active_runner(self) -> None:
        other = self.db.get_athlete("runner_b")
        other.active = False
        self.db.upsert_athlete(other)
        self.assertNotIn("samen", self.card().lower())


if __name__ == "__main__":
    unittest.main()
