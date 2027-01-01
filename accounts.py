"""The names of the app's users (part of RunCoachService).

A runner has one name: it is shown everywhere and it is what they log in with. The athlete id stays internal.
"""

from __future__ import annotations

from db.auth import name_key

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
