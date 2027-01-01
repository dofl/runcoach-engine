"""Switching to another running partner, and what the partner hears when a user is deleted."""

from __future__ import annotations

from models import DayOverride
from tests.test_more_runners import DAY, MoreRunnersCase


class SwitchPartnerTests(MoreRunnersCase):
    def test_switching_partner_keeps_your_own_day_choice(self) -> None:
        self.db.upsert_day_override(DayOverride(override_date=DAY, athlete_id=self.kim, min_minutes=50, preferred=True))
        self.db.upsert_day_override(DayOverride(override_date=DAY, athlete_id=self.sam, blocked=True))
        self.joint(self.kim, self.sam)
        self.joint(self.kim, "runner_b")
        self.assertTrue(self.override(self.sam).blocked)  # the old partner has their own choice back
        self.service.cancel_joint_run(self.kim, DAY)
        own = self.override(self.kim)
        self.assertIsNotNone(own)
        self.assertEqual((own.min_minutes, own.preferred, own.source != "joint"), (50, True, True))


class DeletedPartnerNoticeTests(MoreRunnersCase):
    def cancelled_after_deleting_kim(self, partner: str) -> list[str]:
        self.joint(self.kim, partner)
        resp = self.admin.post("/actions/user_delete", data={"runner_id": self.kim})
        self.assertEqual(resp.status_code, 303, resp.data)
        titles = [n["title"] for n in self.db.list_notifications(partner, limit=50) if n["kind"] == "joint"]
        return [t for t in titles if " af" in t]

    def assert_cancelled_by_the_deleted_user(self, titles: list[str]) -> None:
        self.assertEqual(len(titles), 1, titles)
        # The name is scrubbed from stored messages afterwards
        self.assertTrue(titles[0].startswith("Je loopmaatje zegt samen hardlopen"), titles[0])

    def test_partner_hears_the_deleted_user_cancel_not_the_admin(self) -> None:
        self.assert_cancelled_by_the_deleted_user(self.cancelled_after_deleting_kim(self.sam))

    def test_admin_who_is_the_partner_hears_it_too(self) -> None:
        self.assert_cancelled_by_the_deleted_user(self.cancelled_after_deleting_kim("runner_a"))
