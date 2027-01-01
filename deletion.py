"""Deleting a user with all their data (part of RunCoachService)."""

from __future__ import annotations

import os
from datetime import date

from config import forget_athlete_env

_GONE = "je loopmaatje"  # what stays in the other runner's texts about a deleted one


class DeletionMixin:
    def delete_runner(self, athlete_id: str) -> str:
        """Erase a user and all their data; joint runs are cancelled for the partner. Returns the name."""
        athlete = self.db.get_athlete(athlete_id)
        if not athlete:
            raise ValueError("Deze gebruiker bestaat niet meer. Ververs de pagina.")
        if not any(u["is_admin"] and u["athlete_id"] != athlete_id for u in self.db.list_users()):
            raise ValueError("De laatste beheerder kun je niet verwijderen.")
        name = athlete.name
        # First off: nothing is pushed, synced or sent to them anymore while the rest happens
        athlete.active, athlete.shadow_mode = False, True
        self.db.upsert_athlete(athlete)
        self.db.delete_athlete_sessions(athlete_id)
        with self.db.connect() as conn:
            joint = conn.execute(
                "SELECT run_date, partner_a, partner_b FROM joint_run_days WHERE run_date >= ? AND ? IN (partner_a, partner_b)",
                (date.today().isoformat(), athlete_id),
            ).fetchall()
        actor = getattr(self._thread_local, "actor", "")
        self.set_actor(athlete_id)  # the partner hears it as this runner cancelling, also when the partner is the admin
        try:
            for row in joint:
                partner_id = row["partner_b"] if row["partner_a"] == athlete_id else row["partner_a"]
                day = date.fromisoformat(row["run_date"])
                self.set_joint_run_day(partner_id, athlete_id, day, enabled=False, push_to_watch=True)
        finally:
            self.set_actor(actor)

        # Waits for a sync or recalculation of this runner that is still running
        with self._lock_for(athlete_id), self._process_lock(athlete_id):
            self.db.scrub_partner(athlete_id, name, _GONE)
            self.garmin.forget(athlete_id)
            from engine.audit import forget_athlete_in_audits  # here: the audit itself imports the service

            forget_athlete_in_audits(athlete_id)
            forget_athlete_env(athlete_id)
            self.settings.telegram_bot_tokens.pop(athlete_id, None)
            self.settings.rungo_accounts.pop(athlete_id, None)
            self.db.delete_athlete(athlete_id)
        try:
            os.unlink(self.db.db_path.parent / f".runcoach_{athlete_id}.lock")
        except FileNotFoundError:
            pass
        return name
