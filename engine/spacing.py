"""'Nooit 2 dagen achter elkaar rennen': no runs on two calendar days in a row.

Days the athlete chose for that date, races and joint runs stay. Walks and matches are not runs.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from datetime import date, timedelta
from itertools import combinations

from models import DayOverride

DAY = timedelta(days=1)


def chosen(ov: DayOverride | None) -> bool:
    """True when the athlete asked for a run on this date (a rest day or a filter for easy running is no such request)."""
    if not ov or ov.blocked:
        return False
    kind = ov.requested_workout_type or ""
    return bool(ov.preferred or ov.min_minutes or (kind and (kind == "FILTER:INTERVALS" or not kind.startswith("FILTER:"))))


def beside(day: date, runs: Collection[date]) -> bool:
    return day - DAY in runs or day + DAY in runs


def conflicts(planned: Iterable[date], done: Collection[date], keep: Collection[date]) -> set[date]:
    """The planned days to drop, so that only days in `keep` are next to another run."""
    planned = sorted(set(planned))
    taken = set(done) | (set(keep) & set(planned))
    dropped: set[date] = set()
    for d in planned:
        if d in keep or d in done:
            continue
        if beside(d, taken):
            dropped.add(d)
        else:
            taken.add(d)
    return dropped


def spaced_sets(days: Iterable[date], size: int) -> list[tuple[date, ...]]:
    """The largest choices of at most `size` days with a rest day between every two."""
    days = sorted(days)
    for n in range(min(size, len(days)), 0, -1):
        found = [c for c in combinations(days, n) if all((b - a).days > 1 for a, b in zip(c, c[1:]))]
        if found:
            return found
    return [()]
