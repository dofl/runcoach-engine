"""Shared Slide-Over Day Sheet component for ANY day (Mon-Sun) in the 3-week calendar.

Keeps calendar cells super clean and uncluttered: clicking any day >= today (on Overzicht OR
Planning) opens this single unified drawer with contextual details and specific per-day overrides:
- Running override: Standaard / Wel lopen / Niet lopen + optional Max duur (min)
- Voetbal (Amateur) override (when enabled): Standaard / Geen / 45 min / 90 min on ANY weekday!
- Workout breakdown & quick mutations when a run is planned on that day.
"""

from __future__ import annotations

from datetime import date, timedelta

from engine.external_sport import (
    estimate_match_loads,
    get_active_break_name,
    get_match_minutes_for_date,
)
from models import (
    WEEKDAY_CODES,
    WEEKDAY_NL,
    Athlete,
    DayOverride,
    PlannedWorkout,
    format_duration,
)
from web.components import (
    BUCKET_META,
    esc,
    render_profile_bar,
    render_steps_list,
    render_workout_actions,
)
from web.components.route_card import render_route_box
from web.icons import icon


def render_day_sheet_template(
    tpl_id: str,
    athlete: Athlete,
    d: date,
    workout: PlannedWorkout | None,
    ov_day: DayOverride | None,
    routes: list[dict] | None = None,
    rungo_enabled: bool = False,
    garmin_enabled: bool = False,
    joint_partner_name: str | None = None,
    is_joint_day: bool = False,
) -> str:
    """Render a <template id=...> containing the unified slide-over panel for date `d`."""
    aid = esc(athlete.athlete_id)
    d_iso = d.isoformat()
    wd_code = WEEKDAY_CODES[d.weekday()]
    ext = athlete.preferences.external_sport
    match_min = get_match_minutes_for_date(athlete.preferences, d)
    brk_name = get_active_break_name(athlete.preferences, d)
    unavail_set = set(athlete.preferences.unavailable_weekdays)
    has_custom_ov = bool(ov_day or (d_iso in ext.date_overrides) or is_joint_day)

    # Current running override state
    if ov_day and ov_day.blocked:
        run_state = "blocked"
    elif ov_day and ov_day.preferred:
        run_state = "preferred"
    else:
        run_state = "default"
    min_val = str(ov_day.min_minutes) if (ov_day and ov_day.min_minutes is not None) else ""
    max_val = str(ov_day.max_minutes) if (ov_day and ov_day.max_minutes is not None) else ""
    valid_focuses = {
        "FILTER:EASY_ONLY",
        "FILTER:NO_INTERVALS",
        "FILTER:NO_LONG",
        "FILTER:INTERVALS",
        "LONG_RUN",
    }
    raw_req = (ov_day.requested_workout_type or "").strip() if ov_day else ""
    focus_state = raw_req if raw_req in valid_focuses else "auto"

    # Current match override state ("auto", "0", "45", "90")
    if d_iso in ext.date_overrides:
        raw_m = ext.date_overrides[d_iso]
        match_state = "0" if raw_m == 0 else ("45" if raw_m <= 60 else "90")
    else:
        match_state = "auto"

    # Compute what "Standaard" means for football on this date
    if not ext.enabled:
        match_default_hint = ""
    elif brk_name and wd_code == ext.match_weekday:
        match_default_hint = f"Standaard ({brk_name}: geen)"
    elif wd_code == ext.match_weekday:
        match_default_hint = f"Standaard ({ext.default_minutes}m)"
    else:
        match_default_hint = "Standaard (geen)"

    # --- Top section: Context (Workout OR Match OR Rest status) ---
    if workout is not None:
        b_col, b_pill, b_lbl = BUCKET_META.get(workout.intensity_bucket, ("#2563eb", "pill-brand", ""))
        km = workout.estimated_distance_m / 1000.0
        s_facts = []
        if workout.physiological_purpose:
            s_facts.append(f"<div class='meta-fact'><span class='meta-fact-k'>Doel</span><span class='meta-fact-v'>{esc(workout.physiological_purpose)}</span></div>")
        if workout.rpe_target:
            s_facts.append(f"<div class='meta-fact'><span class='meta-fact-k'>Gevoel</span><span class='meta-fact-v'>{esc(workout.rpe_target)}</span></div>")
        if workout.weather_note:
            s_facts.append(f"<div class='meta-fact'><span class='meta-fact-k'>Weer</span><span class='meta-fact-v'>{esc(workout.weather_note)}</span></div>")

        top_html = (
            f"<div style='display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap'>"
            f"<h3 style='margin:0;font-size:21px;font-weight:800'>{esc(workout.title)}</h3>"
            f"<span class='pill {b_pill}'>{b_lbl} · {esc(workout.phase.upper())}</span>"
            f"</div>"
            f"<div class='spot-stats' style='margin:4px 0'>"
            f"<div class='stat-tile'><div class='stat-tile-lbl'>Duur</div><div class='stat-tile-val tnum'>{format_duration(workout.total_duration_sec)}</div></div>"
            f"<div class='stat-tile'><div class='stat-tile-lbl'>Afstand</div><div class='stat-tile-val tnum'>~{km:.1f} km</div></div>"
            f"<div class='stat-tile'><div class='stat-tile-lbl'>Belasting</div><div class='stat-tile-val tnum'>{workout.estimated_load:.0f}<span class='stat-tile-sub'>/{workout.estimated_mech_load:.0f}</span></div></div>"
            f"</div>"
            f"{render_profile_bar(workout)}"
            f"{render_steps_list(workout)}"
            f"<div class='coach-box'><div class='coach-box-title'>Coach uitleg</div><p>{esc(workout.reasoning)}</p></div>"
            f"{f'<div class=\"meta-facts\">{chr(32).join(s_facts)}</div>' if s_facts else ''}"
            f"{render_route_box(athlete, workout, routes or [], rungo_enabled=rungo_enabled, garmin_enabled=garmin_enabled, compact=True)}"
            f"{render_workout_actions(athlete.athlete_id, d_iso)}"
            f"<a class='btn btn-subtle btn-sm' style='width:100%' href='/api/athletes/{aid}/workouts/{d_iso}/garmin.json' target='_blank'>{icon('download')} Garmin JSON downloaden</a>"
        )
    elif match_min > 0:
        m_cv, m_mech = estimate_match_loads(match_min, "low_amateur")
        top_html = (
            f"<div style='display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap'>"
            f"<h3 style='margin:0;font-size:21px;font-weight:800'>Voetbal (Amateur)</h3>"
            f"<span class='pill pill-teal tnum'>{match_min} minuten</span>"
            f"</div>"
            f"<div class='spot-stats' style='margin:4px 0'>"
            f"<div class='stat-tile'><div class='stat-tile-lbl'>Speelduur</div><div class='stat-tile-val tnum'>{match_min} min</div></div>"
            f"<div class='stat-tile'><div class='stat-tile-lbl'>Cardio-load</div><div class='stat-tile-val tnum'>~{m_cv:.0f}</div></div>"
            f"<div class='stat-tile'><div class='stat-tile-lbl'>Pezen-impact</div><div class='stat-tile-val tnum'>~{m_mech:.0f}</div></div>"
            f"</div>"
            f"<div class='coach-box'><div class='coach-box-title'>Invloed op je hardloopschema</div>"
            f"<p>Deze wedstrijd telt mee in je Cardio- en Pezenbelasting. De dag ervoor blijft licht of rustig en de 24–48 uur erna beschermt het algoritme je hamstrings en pezen tegen zware intervallen.</p></div>"
        )
    else:
        pre_m = get_match_minutes_for_date(athlete.preferences, d + timedelta(days=1))
        post_24 = get_match_minutes_for_date(athlete.preferences, d - timedelta(days=1))
        if run_state == "blocked":
            rest_title = "Vrij gezet"
            rest_why = "Je hebt deze dag eenmalig als niet beschikbaar ingesteld."
        elif d_iso in ext.date_overrides and ext.date_overrides[d_iso] == 0:
            rest_title = "Rustdag (geen wedstrijd)"
            rest_why = "De voetbalwedstrijd op deze datum is eenmalig uitgezet. Je kunt hier nu desgewenst ook een run inplannen."
        elif post_24 >= 60:
            rest_title = "Hersteldag na voetbal"
            rest_why = "24 uur na je voetbalwedstrijd. Rust geeft je hamstrings en pezen ruimte om te herstellen."
        elif pre_m >= 60:
            rest_title = "Rustdag vóór voetbal"
            rest_why = "Morgen speel je een wedstrijd — vandaag rust houdt je benen fris en voorkomt hamstring-vermoeidheid."
        elif brk_name and wd_code == ext.match_weekday:
            rest_title = f"Rustdag ({brk_name})"
            rest_why = f"Geen reguliere wedstrijd door {brk_name}. Je kunt hier vrij een run of losse oefenwedstrijd inplannen."
        elif wd_code in unavail_set:
            rest_title = "Niet beschikbaar"
            rest_why = f"{WEEKDAY_NL[wd_code].capitalize()} staat in je vaste weekrooster op Vrij. Hieronder kun je deze ene datum toch openzetten."
        else:
            rest_title = "Rustdag"
            rest_why = "Geplande rustdag op basis van je weekfrequentie en optimale herstelspreiding."

        top_html = (
            f"<div style='display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap'>"
            f"<h3 style='margin:0;font-size:21px;font-weight:800'>{esc(rest_title)}</h3>"
            f"<span class='pill pill-neutral'>Geen loop gepland</span>"
            f"</div>"
            f"<div class='coach-box'><div class='coach-box-title'>Status van deze dag</div><p>{esc(rest_why)}</p></div>"
        )

    # --- Unified Per-Day Settings Form (Running + Football on ANY day!) ---
    football_controls = ""
    if ext.enabled:
        football_controls = (
            f"<label class='fld' style='margin-top:14px'>Voetbal (Amateur) op deze dag</label>"
            f"<div class='pill-radios'>"
            f"<label><input type='radio' name='match_setting' value='auto' {'checked' if match_state == 'auto' else ''}><span>{esc(match_default_hint)}</span></label>"
            f"<label><input type='radio' name='match_setting' value='0' {'checked' if match_state == '0' else ''}><span>Geen wedstrijd</span></label>"
            f"<label><input type='radio' name='match_setting' value='45' {'checked' if match_state == '45' else ''}><span>45 min</span></label>"
            f"<label><input type='radio' name='match_setting' value='90' {'checked' if match_state == '90' else ''}><span>90 min</span></label>"
            f"</div>"
        )

    reset_btn = (
        f"<form method='post' action='/actions/day_quick_edit' style='margin:0'>"
        f"<input type='hidden' name='athlete_id' value='{aid}'>"
        f"<input type='hidden' name='target_date' value='{d_iso}'>"
        f"<input type='hidden' name='return_tab' value='plan' data-sync-tab>"
        f"<input type='hidden' name='day_op' value='day_reset'>"
        f"<button class='btn btn-subtle btn-sm' style='width:100%' type='submit'>Herstel deze dag naar standaard</button>"
        f"</form>"
        if has_custom_ov
        else ""
    )

    joint_controls = ""
    if joint_partner_name:
        jp = esc(joint_partner_name)
        joint_controls = (
            f"<input type='hidden' name='has_joint_toggle' value='1'>"
            f"<label class='tao-joint-toggle {'is-active' if is_joint_day else ''}'>"
            f"<input type='checkbox' name='joint_run' value='1' {'checked' if is_joint_day else ''}>"
            f"<span class='tao-joint-body'>"
            f"<strong>Samen hardlopen met {jp}</strong>"
            f"<span>Zelfde schema &amp; tempo tot de splitsing; de langere loper pakt direct een solo-vervolg op.</span>"
            f"</span>"
            f"</label>"
        )

    cancel_joint_btn = (
        f"<form method='post' action='/actions/cancel_joint' style='margin:0 0 8px'>"
        f"<input type='hidden' name='athlete_id' value='{aid}'>"
        f"<input type='hidden' name='target_date' value='{d_iso}'>"
        f"<input type='hidden' name='return_tab' value='plan' data-sync-tab>"
        f"<button class='btn btn-danger-soft btn-sm' style='width:100%' type='submit'>Samen hardlopen afzeggen</button>"
        f"</form>"
        if is_joint_day and joint_partner_name and d >= date.today()
        else ""
    )

    settings_form = (
        f"<div class='sheet-divider'>"
        f"<div class='sheet-sec-title'>Specifieke instellingen voor deze dag</div>"
        f"<form method='post' action='/actions/day_quick_edit' style='margin:0'>"
        f"<input type='hidden' name='athlete_id' value='{aid}'>"
        f"<input type='hidden' name='target_date' value='{d_iso}'>"
        f"<input type='hidden' name='return_tab' value='plan' data-sync-tab>"
        f"<input type='hidden' name='day_op' value='save_day_settings'>"
        f"<label class='fld' style='margin-top:4px'>Hardlopen op deze dag</label>"
        f"<div class='pill-radios'>"
        f"<label><input type='radio' name='run_setting' value='default' {'checked' if run_state == 'default' else ''}><span>Standaard</span></label>"
        f"<label><input type='radio' name='run_setting' value='preferred' {'checked' if run_state == 'preferred' else ''}><span>Wel lopen</span></label>"
        f"<label><input type='radio' name='run_setting' value='blocked' {'checked' if run_state == 'blocked' else ''}><span>Niet lopen</span></label>"
        f"</div>"
        f"<label class='fld'>Min duur hardlopen in minuten (optioneel, gelijk aan max = vaste duur)</label>"
        f"<input class='tnum' type='number' name='min_minutes' min='15' max='180' step='1' value='{min_val}' placeholder='Leeg = algoritme bepaalt (Auto)'>"
        f"<label class='fld'>Max duur hardlopen in minuten (optioneel)</label>"
        f"<input class='tnum' type='number' name='max_minutes' min='15' max='180' step='1' value='{max_val}' placeholder='Leeg = algoritme bepaalt (Auto)'>"
        f"<label class='fld'>Type training op deze dag</label>"
        f"<div class='pill-radios'>"
        f"<label><input type='radio' name='workout_focus' value='auto' {'checked' if focus_state == 'auto' else ''}><span>Automatisch</span></label>"
        f"<label><input type='radio' name='workout_focus' value='FILTER:EASY_ONLY' {'checked' if focus_state == 'FILTER:EASY_ONLY' else ''}><span>Alleen rustig</span></label>"
        f"<label><input type='radio' name='workout_focus' value='FILTER:NO_INTERVALS' {'checked' if focus_state == 'FILTER:NO_INTERVALS' else ''}><span>Geen intervallen</span></label>"
        f"<label><input type='radio' name='workout_focus' value='FILTER:NO_LONG' {'checked' if focus_state == 'FILTER:NO_LONG' else ''}><span>Geen lange run</span></label>"
        f"<label><input type='radio' name='workout_focus' value='FILTER:INTERVALS' {'checked' if focus_state == 'FILTER:INTERVALS' else ''}><span>Intervallen / Tempo</span></label>"
        f"<label><input type='radio' name='workout_focus' value='LONG_RUN' {'checked' if focus_state == 'LONG_RUN' else ''}><span>Lange duurloop</span></label>"
        f"</div>"
        f"{joint_controls}"
        f"{football_controls}"
        f"<button class='btn btn-primary btn-block' type='submit' style='margin-top:16px'>Opslaan &amp; schema herberekenen</button>"
        f"</form>"
        f"{cancel_joint_btn}"
        f"{reset_btn}"
        f"</div>"
    )

    return f"<template id='{tpl_id}'>{top_html}{settings_form}</template>"
