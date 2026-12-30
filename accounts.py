"""Users of the app: adding and naming runners (part of RunCoachService).

A runner has one name: it is shown everywhere and it is what they log in with. The athlete id stays internal.
"""

from __future__ import annotations

import secrets

from db.auth import name_key
from integrations.watch_providers import WATCH_PLATFORMS
from models import Athlete, Goal, Preferences

MAX_NAME_LENGTH = 40


def clean_name(raw_name: str) -> str:
    """One line without invisible characters. Raises ValueError with a Dutch message when it is not usable."""
    # So a name cannot break a message or calendar file
    name = "".join(c for c in " ".join(raw_name.split()) if c.isprintable()).strip()
    if not name:
        raise ValueError("Vul een naam in.")
    if len(name) > MAX_NAME_LENGTH:
        raise ValueError(f"Deze naam is te lang. Gebruik maximaal {MAX_NAME_LENGTH} tekens.")
    if any(c in name for c in ":()*`"):  # these have a meaning in joint run titles and chat messages
        raise ValueError("Gebruik geen haakjes, dubbele punt, sterretje of ` in de naam.")
    return name


class AccountsMixin:
    def check_name_free(self, name: str, athlete_id: str = "") -> None:
        """Nobody else may log in with this: as their name, an older username or their internal id (/koppel)."""
        key = name_key(name)
        others = [a for a in self.db.list_athletes() if a.athlete_id != athlete_id]
        taken = {name_key(x) for a in others for x in (a.name, a.athlete_id)}
        taken |= {u["username"].casefold() for u in self.db.list_users() if u["athlete_id"] != athlete_id}
        if key in taken:
            raise ValueError("Deze naam is al in gebruik. Kies een andere.")

    def add_runner(self, raw_name: str) -> Athlete:
        """A new user with neutral settings and no data. The caller gives them their first password."""
        name = clean_name(raw_name)
        with self._lock_for("_names"), self._process_lock("_names"):
            self.check_name_free(name)
            athlete = Athlete(
                athlete_id=f"u{secrets.token_hex(5)}",  # random: an id is never used twice
                name=name,
                sex="unknown",
                watch_platform="garmin",
                watch_model=WATCH_PLATFORMS["garmin"],
                weather_lat=self.settings.default_lat,
                weather_lon=self.settings.default_lon,
                weather_location=self.settings.default_location_name,
                preferences=Preferences(goal=Goal(goal_type="general_fitness")),
            )
            self.db.upsert_athlete(athlete)
            # The username is internal; a password nobody knows until the admin's one-time password replaces it
            self.db.upsert_user(athlete.athlete_id, athlete.athlete_id, secrets.token_urlsafe(24))
        return athlete
