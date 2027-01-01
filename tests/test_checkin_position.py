"""The check-in card sits in the right column of the dashboard, directly under Plan & Voorkeuren."""

from __future__ import annotations

from tests.test_web_actions import WebTestCase


class CheckinPositionTests(WebTestCase):
    def test_directly_under_plan_card_in_right_column(self) -> None:
        for linked in (False, True):
            if linked:
                athlete = self.athlete()
                athlete.garmin_api_key = "key"
                self.db.upsert_athlete(athlete)
            html = self.web.get("/?tab=plan").get_data(as_text=True)
            column = html.split('<div class="tao-side-col">')[1].split('<div class="section-head">')[0]
            after_plan = column.split("Plan &amp; Voorkeuren</h3>")[1]
            between = after_plan.split('id="checkin-card"')[0]
            self.assertEqual(between.count('class="tao-card"'), 1)  # only the check-in's own opening tag
