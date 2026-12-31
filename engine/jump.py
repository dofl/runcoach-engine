"""One rule for a run that is much longer than the athlete's recent runs.

Schuster Brandt Frandsen et al. (2025, BJSM, doi:10.1136/bjsports-2024-109380; 5,205 runners, observational)
compared each run with the longest one of the 30 days before it. Overuse injuries were more frequent from
+10% (hazard ratio 1.64 up to +30%, 1.52 up to +100%) and most frequent above +100% (2.28). So there is
evidence for a line at 10% and one at double, and none for a line in between.
The study used distance, we use minutes; "about double" therefore starts a little below 2.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date

STEP_RATIO = 1.10
BIG_RATIO = 1.90
SHORT_RUN_MIN = 30  # a run up to this length is never called a jump
MIN_REFERENCE = 20  # reference after a month without (real) runs

SERIOUS = "Waarschuwing: "  # how a serious warning starts; milder ones start with "Let op: "
_TIMES = {2: "twee", 3: "drie", 4: "vier", 5: "vijf"}


def longest_before(runs: Iterable[tuple[date, float]], day: date) -> float:
    """Longest run in minutes in the 30 days before `day` (0 = none)."""
    return max((float(m) for d, m in runs if 1 <= (day - d).days <= 30), default=0.0)


def jump_level(minutes: float, longest: float) -> str:
    """'big' (about double or more), 'step' (more than 10% longer) or ''."""
    if minutes <= SHORT_RUN_MIN:
        return ""
    if minutes >= max(longest, MIN_REFERENCE) * BIG_RATIO:
        return "big"
    return "step" if minutes > longest * STEP_RATIO else ""


def planned_references(done: Iterable[tuple[date, float]], planned: Iterable[tuple[date, float]]) -> dict[date, float]:
    """For each planned day the longest run of the 30 days before it.

    Earlier planned runs count too, so a gradual build-up is no jump; a planned jump only counts once it is really run.
    """
    runs = list(done)
    found: dict[date, float] = {}
    for d, minutes in sorted(planned):
        found[d] = longest_before(runs, d)
        if not jump_level(minutes, found[d]):
            runs.append((d, minutes))
    return found


def big_jumps(done: list[tuple[date, float]], planned: list[tuple[date, float]], since: date) -> set[date]:
    """Days from `since` with a big jump, finished or planned."""
    refs = planned_references(done, planned)
    return {d for d, m in done if d >= since and jump_level(m, longest_before(done, d)) == "big"} | {
        d for d, m in planned if d >= since and jump_level(m, refs[d]) == "big"
    }


def jump_warning(minutes: int, longest: float) -> str:
    """What the athlete reads about this run; the first sentence is the heading. Empty when it is no jump."""
    level = jump_level(minutes, longest)
    if not level:
        return ""
    fits = max(SHORT_RUN_MIN, int(longest * STEP_RATIO))
    if longest < 1:
        compared = "Je hebt in de 30 dagen ervoor niet gelopen."
    elif level == "big":
        ratio = minutes / longest
        times = int(ratio + 0.1)
        about = "ongeveer" if ratio < times + 0.2 else "ruim"
        compared = f"Dat is {about} {_TIMES.get(times, times)} keer zo lang als je langste run in de 30 dagen ervoor ({longest:.0f} min)."
    else:
        compared = f"Je langste run in de 30 dagen ervoor was {longest:.0f} min."
    if level == "step":
        return (
            f"Let op: {minutes} min is een flinke stap. {compared} De kans op een blessure is dan groter. "
            f"Loop rustig, of houd het op maximaal {fits} min."
        )
    return (
        f"{SERIOUS}{minutes} min is een heel flinke stap. {compared} De kans op een blessure is dan duidelijk groter. "
        "Ga je toch? Loop op praattempo, kies een route waarop je eerder terug kunt en stop bij pijn. "
        f"Maximaal {fits} min past beter bij je recente runs."
    )
