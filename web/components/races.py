"""The races on Settings > Training: one block per race, the season in a few lines and honest warnings."""

from __future__ import annotations

import hashlib
import json
from datetime import date

from engine.season import MAIN, SIDE, Season, auto_priority, clock, season_lines, season_warnings, time_notes
from models import FitnessSnapshot, Goal, Preferences
from web.components import esc
from web.components.warnings import render_warnings

_DISTANCES = [("5k", "5 km"), ("10k", "10 km"), ("half_marathon", "Halve marathon"), ("marathon", "Marathon")]
_GOALS = [("general_fitness", "Algemene conditie (continu)"), *_DISTANCES]
_PRIORITY = {MAIN: "hoofddoel", SIDE: "tussendoel"}


def races_state(prefs: Preferences) -> str:
    """A short mark of the stored races, so that a page opened before a change can't undo it."""
    stored = json.dumps([r.to_dict() for r in prefs.all_races()], sort_keys=True)
    return hashlib.sha256(stored.encode()).hexdigest()[:16]


def _options(choices: list[tuple[str, str]], chosen: str) -> str:
    return "".join(f"<option value='{v}'{' selected' if v == chosen else ''}>{esc(label)}</option>" for v, label in choices)


def _race_block(race: Goal, races: list[Goal], today: date) -> str:
    distances = [*_DISTANCES, ("custom", "Eigen afstand")]
    if race.goal_type == "general_fitness":
        distances = [("general_fitness", "Andere afstand"), *distances]
    chosen = "custom" if race.distance_km else race.goal_type
    km = f"{race.distance_km:g}".replace(".", ",") if race.distance_km else ""
    auto = f"Auto: {_PRIORITY[auto_priority(race, races)]}" if race.race_date and len(races) > 1 else "Automatisch"
    priorities = [("", auto), (MAIN, "Hoofddoel"), (SIDE, "Tussendoel")]
    day = race.race_date.isoformat() if race.race_date else ""
    target = clock(race.target_time_sec) if race.target_time_sec else ""
    past = " <span class='pill pill-neutral'>Geweest</span>" if race.race_date and race.race_date < today else ""
    return f"""
    <fieldset class="race-block" data-race>
      <legend>Wedstrijd{past}</legend>
      <div class="race-grid">
        <label><span class="fld">Datum</span><input type="date" name="races_date" value="{day}" required></label>
        <label><span class="fld">Afstand</span><select name="races_type">{_options(distances, chosen)}</select></label>
        <label class="race-km"><span class="fld">Kilometers</span><input type="text" inputmode="decimal" name="races_km" value="{km}" maxlength="5" placeholder="Bijv. 26" autocomplete="off"></label>
        <label><span class="fld">Streeftijd (hoeft niet)</span><input type="text" name="races_target" value="{target}" maxlength="8" placeholder="Bijv. 1:55:00" autocomplete="off"></label>
        <label><span class="fld">Belang</span><select name="races_priority">{_options(priorities, race.priority)}</select></label>
        <label class="race-wide"><span class="fld">Naam (hoeft niet)</span><input type="text" name="races_name" value="{esc(race.race_name)}" maxlength="80" placeholder="Bijv. Voorjaarsloop"></label>
      </div>
      <button class="btn btn-danger-soft btn-sm" type="button" data-race-remove>Verwijder</button>
    </fieldset>"""


def _estimates(snap: FitnessSnapshot) -> dict[str, float]:
    """The app's finish times; the marathon follows from the half, slower than doubling because endurance runs out."""
    half = float(snap.pred_hm_sec or 0)
    return {"5k": snap.pred_5k_sec or 0, "10k": snap.pred_10k_sec or 0, "half_marathon": half, "marathon": half * 2.14}


def render_races(prefs: Preferences, snap: FitnessSnapshot | None, longest: float, today: date) -> str:
    """The fields for the goal and all races; part of the form of the training page. `longest`: training run of the last 30 days."""
    races = prefs.all_races()
    season_html = warnings_html = notes_html = ""
    if snap and races:
        warnings_html = render_warnings(season_warnings(prefs, today, longest, _estimates(snap), snap))
        notes_html = "".join(f"<p class='card-sub race-note'>{esc(x)}</p>" for x in time_notes(prefs, today, snap))
        lines = season_lines(prefs, today, longest, snap) if Season.of(prefs) else []
        if lines:
            items = "".join(f"<li>{esc(x)}</li>" for x in lines)
            season_html = (
                f"<div class='season'><h3>Zo ziet je seizoen eruit</h3><ol>{items}</ol>"
                "<p class='card-sub'>Schatting, als je de trainingen haalt. Loop je minder, dan schuift de opbouw mee.</p></div>"
            )
    goal_select = "" if races else (
        "<label class='fld' for='goal-type'>Doel zolang je geen wedstrijd hebt</label>"
        f"<select name='goal_type' id='goal-type'>{_options(_GOALS, prefs.goal.goal_type)}</select>"
    )
    return f"""
    <input type="hidden" name="has_races" value="1">
    <input type="hidden" name="races_shown" value="{races_state(prefs)}">
    {goal_select}
    {warnings_html}
    {notes_html}
    <div id="race-list">{"".join(_race_block(r, races, today) for r in races)}</div>
    <template id="race-template">{_race_block(Goal(goal_type="10k"), [], today)}</template>
    <button class="btn btn-pill-outline btn-sm" type="button" id="race-add">+ Wedstrijd toevoegen</button>
    <p class="card-sub" id="race-unsaved" role="status" hidden>Nog niet opgeslagen. Druk onderaan op de knop om op te slaan.</p>
    <details class="set-more"><summary>Wat betekenen streeftijd en belang?</summary>
      <p class="card-sub">Naar een <strong>hoofddoel</strong> bouwt je schema helemaal toe, met rustigere weken ervoor en erna.
      Een <strong>tussendoel</strong> loop je mee tijdens de opbouw, met alleen een rustigere week. Automatisch kiest de app het zelf:
      liggen twee wedstrijden binnen zes weken, dan is de langste het hoofddoel.</p>
      <p class="card-sub">Je <strong>streeftijd</strong> maakt je trainingen niet zwaarder. De app waarschuwt als hij niet past bij hoe je nu loopt.</p>
    </details>
    {season_html}"""
