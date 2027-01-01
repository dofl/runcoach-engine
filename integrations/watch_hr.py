"""Max and threshold heart rate as the watch knows them, asked at most once a day during the sync.

Garmin goes before Intervals.icu (Apple Watch), per value. A value only changes when a source gives a sane new one:
errors, missing data and nonsense keep what was there. Nothing is sent to the watch or the service.
"""

from __future__ import annotations

import logging
from datetime import date
from typing import Any, Callable

from integrations import status
from models import Athlete

logger = logging.getLogger(__name__)

SOURCE_LABELS = {"garmin": "Garmin", "intervals": "Intervals.icu"}


def _bpm(value: Any) -> int | None:
    try:
        return int(round(float(value)))
    except (TypeError, ValueError, OverflowError):
        return None


def refresh_watch_hr(db: Any, garmin: Any, intervals: Any, athlete: Athlete, today: date | None = None) -> bool:
    """Update `athlete` (and the database) from the watch. True when a value changed. Never raises."""
    try:
        return _refresh(db, garmin, intervals, athlete, (today or date.today()).isoformat())
    except Exception as exc:
        logger.warning("Watch heart rates of %s not updated: %s", athlete.athlete_id, status.clean(exc)[:200])
        return False


def _ask(db: Any, garmin: Any, intervals: Any, athlete: Athlete) -> tuple[bool, dict[str, list[tuple[int, str]]]]:
    """Whether a source was asked, and what each one said per value, Garmin first."""
    aid = athlete.athlete_id
    sources = []
    # One Garmin account, so a pause of either connection holds this back too
    if garmin.push_configured(athlete) and not any(
        status.paused_until(s, aid, db=db) for s in ("garmin_push", "garmin_read")
    ):
        sources.append(("garmin", garmin.heart_rate_settings))
    if intervals.is_configured(athlete) and not status.paused_until("intervals", aid, db=db):
        sources.append(("intervals", intervals.heart_rate_settings))

    asked = False
    said: dict[str, list[tuple[int, str]]] = {"max_hr": [], "lthr": []}
    for source, read in sources:
        if said["max_hr"] and said["lthr"]:
            break
        asked = True
        try:
            values = read(athlete) or {}
        except Exception as exc:
            logger.warning("%s heart rates of %s not read: %s", source, aid, status.clean(exc)[:200])
            continue
        for key, found in said.items():
            bpm = _bpm(values.get(key))
            if bpm is not None:
                found.append((bpm, source))
    return asked, said


def _refresh(db: Any, garmin: Any, intervals: Any, athlete: Athlete, today: str) -> bool:
    if (athlete.watch_hr or {}).get("checked") == today:
        return False
    asked, said = _ask(db, garmin, intervals, athlete)
    if not asked:
        return False

    # Fresh from the database: asking took a while
    stored = db.get_athlete(athlete.athlete_id)
    if stored is None:
        return False
    old = dict(stored.watch_hr or {})
    new = {**old, "checked": today}
    garmin_linked = garmin.push_configured(athlete)

    def take(key: str, src: str, sane: Callable[[int], bool]) -> None:
        for bpm, source in said[key]:
            if not sane(bpm):
                continue
            # A Garmin value stays while Garmin is linked, also when Garmin is failing today
            if source == "garmin" or old.get(src) != "garmin" or not garmin_linked:
                new[key], new[src] = bpm, source
            return

    take("max_hr", "max_src", lambda bpm: 130 <= bpm <= 225)
    ceiling = new.get("max_hr") or stored.hr_max
    take("lthr", "lthr_src", lambda bpm: 100 < bpm < ceiling)
    if new.get("lthr") and new["lthr"] >= ceiling:
        del new["lthr"], new["lthr_src"]

    was_max = old.get("max_hr") or stored.hr_max
    was_lthr = old.get("lthr") or stored.lthr
    changed_max = new.get("max_hr") not in (None, was_max)
    changed_lthr = new.get("lthr") not in (None, was_lthr)
    for target in (stored, athlete):
        target.watch_hr = new
        # Only on a change: a higher max measured in runs (engine/calibration.py) stays otherwise
        if changed_max:
            target.hr_max = new["max_hr"]
        if changed_lthr:
            target.lthr = new["lthr"]
    db.upsert_athlete(stored)
    if not (changed_max or changed_lthr):
        return False
    parts = []
    if changed_max:
        parts.append(f"max. hartslag {was_max} → {new['max_hr']} ({SOURCE_LABELS[new['max_src']]})")
    if changed_lthr:
        parts.append(f"omslagpunt {was_lthr or 'onbekend'} → {new['lthr']} ({SOURCE_LABELS[new['lthr_src']]})")
    db.log_sync("watch_hr", "ok", f"Van je horloge: {', '.join(parts)}.", athlete.athlete_id)
    return True
