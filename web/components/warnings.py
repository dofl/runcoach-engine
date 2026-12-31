"""Warning box for a planned run or after saving a day; stays as long as the run is planned."""

from __future__ import annotations

from engine.jump import SERIOUS
from web.components import esc


def render_warnings(lines: list[str] | None) -> str:
    """One box for all warnings in the given order; the first sentence of each is its heading."""
    if not lines:
        return ""
    items = "".join(
        f"<div><strong>{esc(head)}.</strong><p>{esc(text)}</p></div>"
        for head, _, text in (line.rstrip().partition(". ") for line in lines)
    )
    serious = " is-serious" if any(line.startswith(SERIOUS) for line in lines) else ""
    return f"<div class='run-warning{serious}' role='alert'>{items}</div>"
