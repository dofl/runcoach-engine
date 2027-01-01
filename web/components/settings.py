"""Instellingen: a menu with one page per subject (training, routes, watch, calendar, weather, services, notifications, import, account, admin)."""

from __future__ import annotations

import re
from collections import Counter
from datetime import date

from coach.connection import MODELS, connection
from db.auth import name_key
from engine.audit import load_latest_audit
from integrations.garmin_archive import MAX_UPLOAD_BYTES, MB
from integrations.watch_hr import SOURCE_LABELS
from engine.season import distance_label
from models import ROUTE_PUSH_DAY_CHOICES, Athlete, FitnessSnapshot
from service import MAX_NAME_LENGTH, RunCoachService
from web.components import esc
from web.components.notifications_view import render_push_card
from web.components.planning import render_training_settings
from web.components.races import render_races
from web.components.system_status import render_system_status
from web.icons import icon


def _name_form(aid: str, runner: Athlete) -> str:
    """Name field with its own save button (`aid`: escaped id of the runner on screen)."""
    return f"""<form method="post" action="/actions/runner_name" style="display:flex;align-items:center;gap:8px;flex:1 1 230px;min-width:0;margin:0">
              <input type="hidden" name="athlete_id" value="{aid}">
              <input type="hidden" name="runner_id" value="{esc(runner.athlete_id)}">
              <input type="text" name="name" value="{esc(runner.name)}" maxlength="{MAX_NAME_LENGTH}" required autocomplete="off" aria-label="Naam" style="flex:1;min-width:0">
              <button class="btn btn-primary btn-sm" type="submit">Opslaan</button>
            </form>"""


def route_push_on_watch_page(service: RunCoachService, athlete: Athlete) -> bool:
    """Route push settings live in the watch card: Garmin push connection, or a RunGo account."""
    return service.routing.is_garmin_enabled_for(athlete) or service.routing.rungo_configured_for(athlete)


def _check(name: str, checked: bool, text: str) -> str:
    return f"""<label style="display:flex;align-items:center;gap:8px;margin-top:8px;font-size:13px;cursor:pointer">
              <input type="checkbox" name="{name}" value="1" {'checked' if checked else ''}>
              <span>{text}</span>
            </label>"""


def _route_push_form(service: RunCoachService, aid: str, athlete: Athlete) -> str:
    """Which routes the app puts on Garmin / RunGo by itself; empty when not on the watch page."""
    if not route_push_on_watch_page(service, athlete):
        return ""
    prefs = athlete.preferences
    garmin = service.routing.is_garmin_enabled_for(athlete)
    rungo = service.routing.rungo_configured_for(athlete)
    rungo_on = service.routing.is_rungo_enabled_for(athlete)
    if garmin:
        title, after = "3. Routes naar je horloge", "Na de sync staat hij op je horloge."
        target = "Garmin Connect &amp; RunGo" if rungo_on else "Garmin Connect"
        ahead = "Garmin en RunGo" if rungo_on else "Garmin"
    else:
        title, after = "Routes naar je horloge", "Na de sync staat hij in RunGo op je iPhone en Apple Watch."
        target = ahead = "RunGo"
    days = "".join(
        f'<option value="{d}"{" selected" if prefs.route_push_days == d else ""}>{f"{d} dagen" if d else "Alleen morgen"}</option>'
        for d in ROUTE_PUSH_DAY_CHOICES
    )
    enable = _check(
        "rungo_enabled", prefs.rungo_enabled,
        "<strong>RunGo inschakelen (optioneel)</strong> · direct pushen voor spraaknavigatie op Apple Watch / iPhone",
    ) if rungo else ""
    auto = _check("rungo_auto_push", prefs.rungo_auto_push, f"Automatisch je route klaarzetten, elke avond (20:00), in {target}")
    cleanup = ""
    if garmin:
        cleanup += _check(
            "garmin_cleanup_old_courses", prefs.garmin_cleanup_old_courses,
            "<strong>Oude koersen van de app op Garmin opruimen</strong> · favorieten en je eigen koersen blijven staan",
        )
    if rungo:
        cleanup += _check(
            "rungo_cleanup_old_routes", prefs.rungo_cleanup_old_routes,
            "<strong>Oude routes van de app in RunGo opruimen</strong> · favorieten en je eigen routes blijven staan",
        )
    return f"""<h3 style="font-size:13.5px;margin:18px 0 6px">{title}</h3>
          <p class="muted" style="font-size:12.5px;margin:0">Uiterlijk de avond ervoor om 20:00 zet de app de route klaar. {after}</p>
          <form method="post" action="/actions/route_push_settings">
            <input type="hidden" name="athlete_id" value="{aid}">
            {enable}
            {auto}
            <div style="margin-top:8px;font-size:13px">
              <label class="fld" for="route-push-days">Routes vooruit op {ahead}</label>
              <select id="route-push-days" name="route_push_days">{days}</select>
            </div>
            {cleanup}
            <button class="btn btn-primary btn-sm" type="submit" style="margin-top:12px">Opslaan</button>
          </form>"""


def _confirm(pop: str, button: str, button_class: str, title: str, body: str, action: str, hidden: str, confirm: str) -> str:
    """A button that asks first; Cancel is the easy choice."""
    return f"""<button type="button" class="btn {button_class} btn-sm" popovertarget="{pop}">{button}</button>
            <div id="{pop}" class="confirm-pop" popover role="dialog" aria-labelledby="{pop}-title">
              <h3 id="{pop}-title" style="overflow-wrap:anywhere">{title}</h3>
              {body}
              <form method="post" action="{action}" class="confirm-actions">
                {hidden}
                <button type="button" class="btn btn-subtle" popovertarget="{pop}" popovertargetaction="hide" autofocus>Annuleren</button>
                <button type="submit" class="btn btn-primary">{confirm}</button>
              </form>
            </div>"""


def _user_block(aid: str, runner: Athlete, logins: list[dict], own: bool, double: bool) -> str:
    """One user on the admin page: name, on or off, a new password and delete (`aid`: escaped id of the runner on screen)."""
    rid, name = esc(runner.athlete_id), esc(runner.name)
    pills = f"<span class='pill {'pill-green' if runner.active else 'pill-neutral'}'>{'Staat aan' if runner.active else 'Staat uit'}</span>"
    if any(u["is_admin"] for u in logins):
        pills += "<span class='pill pill-navy'>Beheerder</span>"
    notes, buttons, switch = [], "", ""
    if own:
        pills += "<span class='pill pill-neutral'>Jij</span>"
    else:
        switch = f"""<form method="post" action="/actions/runner_active" style="margin:0 0 0 auto">
              <input type="hidden" name="athlete_id" value="{aid}">
              <input type="hidden" name="runner_id" value="{rid}">
              <button class="btn btn-secondary btn-sm" type="submit" name="active" value="{0 if runner.active else 1}">{'Uitzetten' if runner.active else 'Aanzetten'}</button>
            </form>"""
        password = _confirm(
            f"new-password-{rid}", "Nieuw wachtwoord", "btn-secondary", f"Nieuw wachtwoord voor {name}?",
            f"<p>De app maakt een wachtwoord voor {name} en laat het één keer zien. Het oude wachtwoord werkt dan niet meer en {name} wordt overal uitgelogd.</p>",
            "/actions/user_password", f'<input type="hidden" name="runner_id" value="{rid}">', "Ja, maak wachtwoord",
        )
        delete = _confirm(
            f"delete-{rid}", "Verwijderen", "btn-danger-soft", f"{name} verwijderen?",
            f"<p>Alles van {name} wordt gewist: runs, herstelgegevens, schema's, routes, koppelingen en meldingen. Geplande runs samen met {name} worden afgezegd.</p>"
            f"<p><strong>Dit kun je niet ongedaan maken.</strong> Wil je alleen dat inloggen niet meer kan? Kies dan Uitzetten.</p>"
            f'<p class="muted">Trainingen en routes die al op het horloge of bij Garmin, Strava of Intervals.icu staan, blijven daar.</p>',
            "/actions/user_delete", f'<input type="hidden" name="runner_id" value="{rid}">', f"Ja, verwijder {name}",
        )
        buttons = f"<div style='display:flex;flex-wrap:wrap;gap:8px;margin-top:10px'>{password}{delete}</div>"
        states = {u["password_state"] for u in logins}
        if states <= {""}:
            notes.append("Nog geen wachtwoord gegeven.")
        elif "temporary" in states:
            notes.append("Moet bij het inloggen nog een eigen wachtwoord kiezen.")
    # Older usernames keep working; a new user's internal one is not shown
    older = [
        u["username"] for u in logins
        if name_key(u["username"]) != name_key(runner.name) and not re.fullmatch(r"u[0-9a-f]{10}", u["username"])
    ]
    if older:
        notes.append("Inloggen kan ook nog met " + " of ".join(f"<strong>{esc(u)}</strong>" for u in older) + ".")
    if double:
        notes.append("<strong>Deze naam komt twee keer voor. Geef een van de twee een andere naam.</strong>")
    note = f"<p class='muted' style='font-size:12.5px;margin:6px 0 0'>{' '.join(notes)}</p>" if notes else ""
    return f"""<div style="padding:14px 0;border-top:1px solid var(--border)">
          <div style="display:flex;flex-wrap:wrap;align-items:center;gap:8px"><strong style="overflow-wrap:anywhere">{name}</strong>{pills}{switch}</div>
          <div class="fld">Naam (hiermee logt deze gebruiker in)</div>
          {_name_form(aid, runner)}
          {note}{buttons}
        </div>"""
def _coach_card(service: RunCoachService, aid: str, conn) -> str:
    """Link the AI coach by pasting an OpenRouter key (admin only). The key itself is never put in the page."""
    in_app = bool(conn and conn.choice)
    log_name = conn.log_name if conn else "coach_ai"
    logs = [service.db.last_sync_log(a.athlete_id, log_name) for a in service.db.list_athletes()]
    last = max((row for row in logs if row), key=lambda row: row["id"], default={})
    error = ""
    if last.get("status") in ("error", "fallback"):
        error = (
            f"<p style='font-size:13px;margin:0 0 10px'><strong>Laatste fout:</strong> {esc(last['message'])} "
            f"<span class='muted'>({esc(str(last['created_at'])[:16])} UTC)</span></p>"
        )
    if in_app:
        sub = f"Gekoppeld via OpenRouter met {MODELS[conn.choice][1]}. Je kunt vrij chatten met de coach."
    elif conn:
        sub = "Gekoppeld via de serverinstellingen. Koppel je hier OpenRouter, dan gaat dat voor."
    else:
        sub = "Plak één keer een sleutel van OpenRouter. Daarna kun je vrij chatten met de coach."
    models = "".join(
        f'<option value="{k}"{" selected" if in_app and conn.choice == k else ""}>{name}</option>'
        for k, (_id, name, _text) in MODELS.items()
    )
    about = "".join(f"<li><strong>{name}:</strong> {text}</li>" for _id, name, text in MODELS.values())
    return f"""
      <div class="card">
        <div class="card-head">
          <div>
            <h2 class="card-title">AI-coach</h2>
            <p class="card-sub">{sub}</p>
          </div>
          <span class="pill {'pill-green' if conn else 'pill-neutral'}">{'Gekoppeld' if conn else 'Niet gekoppeld'}</span>
        </div>
        {error}
        <form method="post" action="/actions/coach_link" autocomplete="off">
          <input type="hidden" name="athlete_id" value="{aid}">
          <div class="grid-2" style="gap:10px">
            <div><label class="fld" for="ai-key">Sleutel (API key)</label><input type="password" id="ai-key" name="ai_key" value="" maxlength="300" placeholder="{'•••••••• (opgeslagen)' if in_app else 'Plak hier je sleutel'}" autocomplete="new-password"></div>
            <div><label class="fld" for="ai-model">Model</label><select id="ai-model" name="ai_model">{models}</select></div>
          </div>
          <p class="muted" style="font-size:12.5px;margin:8px 0 0"><strong>Alle gebruikers gebruiken deze sleutel.</strong> De kosten van hun berichten komen dus op jouw account.</p>
          <ul class="muted" style="font-size:12.5px;margin:8px 0 0;padding-left:18px;line-height:1.5">{about}</ul>
          <p class="muted" style="font-size:12.5px;margin:8px 0 0">Maak een sleutel op <a href="https://openrouter.ai/keys" target="_blank" rel="noopener">openrouter.ai/keys</a>. Je betaalt per bericht, meestal minder dan een cent.</p>
          <p class="muted" style="font-size:12.5px;margin:6px 0 0">Naar de AI-dienst gaan namen, chatberichten, het trainingsschema en gezondheidscijfers uit runs en herstel (zoals hartslag, slaap en HRV), maar geen GPS-locaties, e-mailadressen of sleutels.</p>
          <div style="display:flex;gap:8px;margin-top:12px;flex-wrap:wrap">
            <button class="btn btn-primary btn-sm" type="submit" name="op" value="save">Koppelen</button>
            {'<button class="btn btn-subtle btn-sm" type="submit" name="op" value="remove">Ontkoppelen</button>' if in_app else ''}
          </div>
        </form>
      </div>"""


def _heart_rate_line(athlete) -> str:
    """Read-only: the heart rates in use and where each one comes from."""
    watch = athlete.watch_hr

    def source(key: str, src: str, used: int) -> str:
        if not watch.get(key):
            return "niet van je horloge"
        label = SOURCE_LABELS[watch[src]]
        return label if watch[key] == used else f"uit je runs; {label} zegt {watch[key]}"

    parts = [f"Max. hartslag {athlete.hr_max} ({source('max_hr', 'max_src', athlete.hr_max)})"]
    if athlete.lthr:
        parts.append(f"omslagpunt {athlete.lthr} ({source('lthr', 'lthr_src', athlete.lthr)})")
    return " · ".join(parts)


def render_settings_view(
    service: RunCoachService,
    athlete: Athlete,
    session_user: dict,
    is_admin: bool,
    intervals_ok: bool,
    ics_url: str,
    webcal_url: str,
    push_subs: list[dict],
    vapid_public_key: str,
    section: str = "",
    snap: FitnessSnapshot | None = None,
) -> str:
    aid = esc(athlete.athlete_id)

    # --- Garmin Connect state ---
    garmin_read = service.garmin.read_configured(athlete)
    garmin_push = service.garmin.push_configured(athlete)
    garmin_read_status = ""
    if garmin_read:
        last_g = service.db.last_sync_log(athlete.athlete_id, "garmin")
        if last_g:
            garmin_read_status = f"{'fout' if last_g.get('status') == 'error' else 'ok'} · {str(last_g.get('message') or '')[:140]} ({str(last_g.get('created_at') or '')[:16]} UTC)"
    if not service.garmin.push_library_available():
        garmin_push_html = "<p class='muted' style='font-size:12.5px'>Niet beschikbaar: de server mist het pakket <code>garminconnect</code> (zie requirements-garmin.txt).</p>"
    elif garmin_push:
        last_p = service.db.last_sync_log(athlete.athlete_id, "watch_push")
        p_status = (
            f"<p class='muted' style='font-size:12.5px;margin:0 0 8px'>Laatste push: <strong>{esc(str(last_p.get('message') or '')[:160])}</strong> ({esc(str(last_p.get('created_at') or '')[:16])} UTC)</p>"
            if last_p
            else ""
        )
        garmin_push_html = f"""{p_status}
          <form method="post" action="/actions/garmin_push" style="display:flex;gap:8px;flex-wrap:wrap">
            <input type="hidden" name="athlete_id" value="{aid}">
            <button class="btn btn-primary btn-sm" type="submit" name="op" value="push_now">Nu naar horloge sturen</button>
            <button class="btn btn-subtle btn-sm" type="submit" name="op" value="logout">Ontkoppelen</button>
          </form>"""
    elif service.garmin.mfa_pending(athlete.athlete_id):
        garmin_push_html = f"""
          <form method="post" action="/actions/garmin_push" autocomplete="off">
            <input type="hidden" name="athlete_id" value="{aid}">
            <input type="hidden" name="op" value="mfa">
            <label class="fld">Verificatiecode (e-mail of authenticator-app)</label>
            <input type="text" name="garmin_mfa" inputmode="numeric" autocomplete="one-time-code" maxlength="10" required>
            <button class="btn btn-primary btn-sm" type="submit" style="margin-top:10px">Bevestigen</button>
          </form>"""
    else:
        garmin_push_html = f"""
          <form method="post" action="/actions/garmin_push" autocomplete="off">
            <input type="hidden" name="athlete_id" value="{aid}">
            <input type="hidden" name="op" value="login">
            <div class="grid-2" style="gap:10px">
              <div><label class="fld">Garmin e-mail</label><input type="email" name="garmin_email" autocomplete="off" required></div>
              <div><label class="fld">Garmin wachtwoord</label><input type="password" name="garmin_password" autocomplete="new-password" required></div>
            </div>
            <button class="btn btn-primary btn-sm" type="submit" style="margin-top:10px">Inloggen bij Garmin</button>
          </form>"""

    # --- Watch profile + platform-specific connection card (generic: integrations/watch_providers.py) ---
    from integrations.watch_providers import WATCH_PLATFORMS

    push_provider = service.watch.push_provider(athlete)
    hr_line = _heart_rate_line(athlete)
    readers = ", ".join(p.label for p in service.watch.readers(athlete)) or "geen"
    platform_opts = "".join(
        f'<option value="{k}"{" selected" if athlete.watch_platform == k else ""}>{esc(v)}</option>'
        for k, v in WATCH_PLATFORMS.items()
    )
    watch_card_html = f"""
        <div class="card" style="margin-bottom:0">
          <div class="card-head">
            <div>
              <h2 class="card-title">Horloge</h2>
              <p class="card-sub">Kies je horloge. Hieronder staat hoe je het koppelt.</p>
            </div>
            <span class="pill {'pill-green' if push_provider else 'pill-neutral'}">{esc(push_provider.label) if push_provider else 'Niet gekoppeld'}</span>
          </div>
          <form method="post" action="/actions/watch_profile">
            <input type="hidden" name="athlete_id" value="{aid}">
            <div class="grid-2" style="gap:10px">
              <div><label class="fld">Platform</label><select name="watch_platform">{platform_opts}</select></div>
              <div><label class="fld">Model</label><input type="text" name="watch_model" value="{esc(athlete.watch_model)}" maxlength="60" placeholder="Bijv. Forerunner 265 of Series 9"></div>
            </div>
            <button class="btn btn-primary btn-sm" type="submit" style="margin-top:12px">Opslaan</button>
          </form>
          <p class="muted" style="font-size:12.5px;margin:10px 0 0">Data ophalen via: <strong>{esc(readers)}</strong> · Trainingen naar horloge via: <strong>{esc(push_provider.label) if push_provider else 'nog niets'}</strong></p>
          <p class="muted" style="font-size:12.5px;margin:6px 0 0">{esc(hr_line)}</p>
        </div>"""
    if athlete.watch_platform == "apple_watch":
        platform_card_html = f"""
        <div class="card" style="margin-bottom:0">
          <div class="card-head">
            <div>
              <h2 class="card-title">Apple Watch</h2>
              <p class="card-sub">Apple heeft geen web-API; de koppeling loopt via Intervals.icu en een iPhone-app.</p>
            </div>
          </div>
          <ol class="muted" style="font-size:12.5px;margin:0;padding-left:18px;line-height:1.6">
            <li>Vul bij <a href="/?tab=settings&amp;section=services">Koppelingen</a> je Intervals.icu Athlete ID en API key in.</li>
            <li>Installeer op je iPhone <strong>Intervals Companion</strong> (of HealthFit) en koppel Intervals.icu: je runs, HRV en slaap gaan dan naar RunCoach.</li>
            <li>Geplande workouts van RunCoach verschijnen in Intervals.icu; de app zet ze via Apple WorkoutKit op je Apple Watch (app Workout → Aangepast).</li>
          </ol>
          {_route_push_form(service, aid, athlete)}
        </div>"""
    elif athlete.watch_platform == "garmin":
        platform_card_html = f"""        <div class="card" style="margin-bottom:0">
          <div class="card-head">
            <div>
              <h2 class="card-title">Garmin Connect</h2>
              <p class="card-sub">Direct koppelen, zonder Intervals.icu. Twee losse delen: gegevens ophalen (officiële Garmin API) en trainingen naar je horloge sturen.</p>
            </div>
            <span class="pill {'pill-green' if garmin_read and garmin_push else ('pill-amber' if garmin_read or garmin_push else 'pill-neutral')}">{'Gekoppeld' if garmin_read and garmin_push else ('Deels' if garmin_read or garmin_push else 'Niet gekoppeld')}</span>
          </div>

          <h3 style="font-size:13.5px;margin:4px 0 6px">1. Gegevens ophalen <span class="muted" style="font-weight:400">· runs, hartslag, HRV, slaap</span></h3>
          <p class="muted" style="font-size:12.5px;margin:0 0 8px">Maak een <em>Personal API key</em> aan op <a href="https://connect.garmin.com/app/settings/personalApiToken" target="_blank" rel="noopener">Garmin Connect → Instellingen → Personal API key</a> (alleen-lezen; kies een vervaldatum) en plak hem hier.
          {('<br>Status: <strong>' + esc(garmin_read_status) + '</strong>') if garmin_read_status else ''}</p>
          <form method="post" action="/actions/garmin_key" autocomplete="off">
            <input type="hidden" name="athlete_id" value="{aid}">
            <input type="password" name="garmin_api_key" value="" placeholder="{'•••••••• (opgeslagen; plak een nieuwe om te vervangen)' if garmin_read else 'Personal API key'}" autocomplete="new-password">
            <div style="display:flex;gap:8px;margin-top:10px;flex-wrap:wrap">
              <button class="btn btn-primary btn-sm" type="submit" name="op" value="save">Opslaan &amp; testen</button>
              {'<button class="btn btn-subtle btn-sm" type="submit" name="op" value="remove" formnovalidate>Ontkoppelen</button>' if garmin_read else ''}
            </div>
          </form>

          <h3 style="font-size:13.5px;margin:18px 0 6px">2. Trainingen naar je horloge</h3>
          <p class="muted" style="font-size:12.5px;margin:0 0 8px">Gestructureerde workouts (warming-up, intervallen, tempo-doelen) komen in je Garmin-agenda en op je horloge na de volgende sync. Garmin heeft hier geen officiële API voor; RunCoach logt eenmalig in met je Garmin-account en bewaart alleen de inlogsleutel, <strong>nooit je wachtwoord</strong>. Werkt het later niet meer, log dan opnieuw in.</p>
          {garmin_push_html}
          {_route_push_form(service, aid, athlete)}
        </div>
"""
    else:
        platform_card_html = ""

    # --- Route planner: preference + opt-in GPS history ---
    from routing.local_planner import LIGHTING_LABELS, ROUTE_STYLES, VARIETY_LABELS

    prefs = athlete.preferences
    style_opts = "".join(
        f'<option value="{k}"{" selected" if prefs.route_style == k else ""}>{esc(v)}</option>' for k, v in ROUTE_STYLES.items()
    )
    variety_opts = "".join(
        f'<option value="{k}"{" selected" if prefs.route_variety == k else ""}>{esc(v)}</option>' for k, v in VARIETY_LABELS.items()
    )
    lighting_opts = "".join(
        f'<option value="{k}"{" selected" if prefs.route_lighting == k else ""}>{esc(v)}</option>' for k, v in LIGHTING_LABELS.items()
    )
    if prefs.route_history:
        n_tracks = len(service.db.list_run_tracks(athlete.athlete_id))
        last_h = service.db.last_sync_log(athlete.athlete_id, "route_history") or {}
        if service.history_import_running(athlete.athlete_id):
            h_status = f"Bezig met ophalen: {n_tracks} runs tot nu toe. Ververs de pagina voor de stand."
        elif last_h.get("status") == "error":
            h_status = f"{n_tracks} runs opgeslagen. Laatste poging mislukt: {str(last_h.get('message') or '')[:140]}"
        else:
            h_status = f"{n_tracks} runs opgeslagen. Nieuwe runs komen er bij elke sync vanzelf bij."
    else:
        h_status = "Niet ingeschakeld."
    can_import_history = garmin_read or intervals_ok
    history_btns = (
        '<button class="btn btn-secondary btn-sm" type="submit" name="op" value="history_import">'
        f"{'Opnieuw controleren' if prefs.route_history else 'Loopgeschiedenis ophalen'}</button>"
        if can_import_history
        else '<span class="muted" style="font-size:12.5px">Koppel hiervoor eerst Garmin Connect of Intervals.icu.</span>'
    )
    if prefs.route_history:
        history_btns += ' <button class="btn btn-subtle btn-sm" type="submit" name="op" value="history_delete">Geschiedenis wissen</button>'
    route_style_html = f"""
          <form method="post" action="/actions/route_settings" style="margin-bottom:16px">
            <input type="hidden" name="athlete_id" value="{aid}">
            <label class="fld">Voorkeur voor routes</label>
            <select name="route_style">{style_opts}</select>
            <label class="fld" style="margin-top:12px">Afwisseling</label>
            <select name="route_variety">{variety_opts}</select>
            <label class="fld" style="margin-top:12px">Daglicht / donker</label>
            <select name="route_lighting">{lighting_opts}</select>
            <button class="btn btn-primary btn-sm" type="submit" name="op" value="style" style="margin-top:12px">Opslaan</button>
            <p class="muted" style="font-size:12px;margin:6px 0 0">RunCoach rekent de routes zelf uit: passend bij je training, met weinig bochten en met afwisseling. Je startpunt gaat niet naar een routeserver.</p>
          </form>
          <form method="post" action="/actions/route_settings" style="margin-bottom:18px">
            <input type="hidden" name="athlete_id" value="{aid}">
            <label class="fld">Loopgeschiedenis (GPS-sporen)</label>
            <p class="muted" style="font-size:12.5px;margin:0 0 8px">Waar je eerder liep, helpt om prettige straten te kiezen en recente te vermijden. De GPS-sporen blijven op deze server. <strong>{esc(h_status)}</strong></p>
            {history_btns}
          </form>"""

    runners_card = admin_card = strava_card = coach_card = ""
    coach_conn = connection(service.settings) if is_admin else None
    login_note = " De naam staat ook op de knop van de inlogpagina." if service.settings.login_quick_users else ""
    if is_admin:
        coach_card = _coach_card(service, aid, coach_conn)
        runners = service.db.list_athletes()
        names = {a.athlete_id: a.name for a in runners}
        latest_audit = load_latest_audit()
        if latest_audit:
            f_lines = "".join(
                f"<div style='padding:10px 12px;background:var(--surface-alt);border:1px solid var(--border);border-radius:10px;margin-bottom:8px;font-size:13.5px'>"
                f"<strong>{esc(names.get(ar.get('athlete_id'), ar['name']))}</strong> — "
                f"{esc('; '.join(f['message'] for f in ar.get('findings', [])))}</div>"
                for ar in latest_audit.get("athletes", [])
            )
            ai_rev = (
                f"<div class='coach-box' style='margin-top:12px'><div class='coach-box-title'>AI Review</div>"
                f"<p style='white-space:pre-wrap'>{esc(latest_audit['ai_review'])}</p></div>"
                if latest_audit.get("ai_review")
                else ""
            )
            audit_body = (
                f"<p class='card-sub' style='margin-bottom:12px'>Laatste check: {esc(latest_audit.get('generated_at', '-'))} · Elke zondag 20:00</p>"
                f"{f_lines}{ai_rev}"
            )
        else:
            audit_body = "<p class='card-sub'>Nog geen audit uitgevoerd. Draait automatisch elke zondag om 20:00.</p>"

        logins = service.db.list_users()
        counts = Counter(name_key(a.name) for a in runners)
        user_blocks = "".join(
            _user_block(
                aid, a, [u for u in logins if u["athlete_id"] == a.athlete_id],
                own=a.athlete_id == session_user["athlete_id"], double=counts[name_key(a.name)] > 1,
            )
            for a in sorted(runners, key=lambda a: name_key(a.name))
        )
        runners_card = f"""
        <div class="card">
          <h2 class="card-title">Gebruikers</h2>
          <p class="card-sub" style="margin-bottom:10px">Elke gebruiker logt in met zijn eigen naam en heeft een eigen schema en horloge. Als beheerder kun je de gegevens van alle gebruikers zien en aanpassen.</p>
          <p class="card-sub" style="margin-bottom:10px">Staat een gebruiker uit, dan kan die niet inloggen en verdwijnt samen hardlopen. De gegevens blijven bewaard.{login_note}</p>
          {user_blocks}
          <form method="post" action="/actions/user_add" style="margin:0;padding-top:14px;border-top:1px solid var(--border)">
            <label class="fld" for="new-user-name">Nieuwe gebruiker: naam</label>
            <div style="display:flex;flex-wrap:wrap;gap:8px">
              <input type="text" id="new-user-name" name="name" maxlength="{MAX_NAME_LENGTH}" required autocomplete="off" style="flex:1 1 180px;min-width:0">
              <button class="btn btn-primary btn-sm" type="submit">Gebruiker toevoegen</button>
            </div>
          </form>
          <p class="muted" style="font-size:12.5px;margin:10px 0 0">Je krijgt daarna een wachtwoord om door te geven. Je eigen wachtwoord wijzig je bij <a data-set-section="account" href="/?athlete={aid}&amp;tab=settings&amp;section=account">Account</a>.</p>
        </div>
"""
        admin_card = f"""
          <div class="card">
            <div class="card-head">
              <div>
                <h2 class="card-title">Controle van het algoritme</h2>
                <p class="card-sub">Controleert elke week of de schema's lichamelijk verantwoord zijn.</p>
              </div>
              <form method="post" action="/actions/run_audit" style="margin:0">
                <input type="hidden" name="athlete_id" value="{aid}">
                <button class="btn btn-secondary btn-sm" type="submit">Draai check nu</button>
              </form>
            </div>
            {audit_body}
          </div>

"""
        strava_card = f"""
          <div class="card">
            <div class="card-head">
              <div>
                <h2 class="card-title">Strava</h2>
                <p class="card-sub">Alleen met een betaald Strava-ontwikkelaarsaccount. Niet nodig als je Garmin of Intervals.icu gebruikt.</p>
              </div>
              <span class="pill {'pill-green' if service.strava.configured else 'pill-neutral'}">{'Ingesteld' if service.strava.configured else 'Optioneel'}</span>
            </div>
            <form method="post" action="/actions/strava_app">
              <input type="hidden" name="athlete_id" value="{aid}">
              <label class="fld">Client ID</label>
              <input type="text" name="strava_client_id" value="{esc(service.settings.strava_client_id)}" placeholder="Strava Client ID">
              <label class="fld">Client Secret</label>
              <input type="password" name="strava_client_secret" value="" placeholder="{'•••••••• (ongewijzigd laten)' if service.settings.strava_client_secret else 'Strava Client Secret'}" autocomplete="new-password">
              <div style="display:flex;gap:8px;margin-top:14px">
                <button class="btn btn-secondary btn-sm" type="submit">Strava API opslaan</button>
                {f'<a class="btn btn-primary btn-sm" href="/auth/strava/{aid}">Koppel Strava</a>' if service.strava.configured else ''}
              </div>
            </form>
          </div>
"""

    # Where the watch card has the route push settings (_route_push_form) they are not repeated here
    if route_push_on_watch_page(service, athlete):
        auto_push_html = ""
    elif service.routing.rungo_configured_for(athlete):
        auto_push_html = f"""<label style="display:flex;align-items:center;gap:8px;margin-top:8px;font-size:13px;cursor:pointer">
              <input type="checkbox" name="rungo_auto_push" value="1" {'checked' if prefs.rungo_auto_push else ''}>
              <span>Automatisch je route klaarzetten, elke avond (20:00), in RunGo</span>
            </label>"""
    else:
        auto_push_html = "<p class='muted' style='font-size:12px;margin:10px 0 0'>GPX &amp; TCX downloads werken altijd. Koppel Garmin Connect bij Horloge om routes naar je horloge te sturen.</p>"

    routes_page = f"""
      <div class="card">
        <div class="card-head">
          <div>
            <h2 class="card-title">Wat voor routes wil je?</h2>
            <p class="card-sub">RunCoach maakt lussen die passen bij je training.</p>
          </div>
        </div>
          {route_style_html}
      </div>
      <div class="card">
        <div class="card-head">
          <div>
            <h2 class="card-title">Startplek en klaarzetten</h2>
            <p class="card-sub">Je vaste startplek. Voor één training kies je een andere plek bij de route zelf.</p>
          </div>
        </div>
          <form method="post" action="/actions/route_settings" id="rc-route-settings-form">
            <input type="hidden" name="athlete_id" value="{aid}">
            <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;margin-bottom:6px">
              <label class="fld" style="margin:0">Adres, plaats of coördinaten zoeken</label>
              <button type="button" class="btn btn-subtle btn-sm" data-rc-gps-fill="#rc-route-settings-form">
                {icon('map_pin')} <span>Gebruik huidige locatie</span>
              </button>
            </div>
            <input type="text" name="route_start_query" value="" placeholder="Bijv. straatnaam + plaats, woonplaats of 52.0907, 5.1214">
            <div>
              <div>
                <label class="fld">Naam standaard startpunt</label>
                <input type="text" name="route_start_name" value="{esc(athlete.preferences.route_start_name or athlete.weather_location or 'Thuis')}" placeholder="Bijv. Thuis">
              </div>
            </div>
            <details class="set-more"><summary>Coördinaten</summary>
              <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px">
                <div>
                  <label class="fld">Latitude</label>
                  <input type="text" name="route_start_lat" class="tnum" value="{f'{athlete.preferences.route_start_lat:.5f}' if athlete.preferences.route_start_lat is not None else f'{athlete.weather_lat:.5f}'}" placeholder="52.09070">
                </div>
                <div>
                  <label class="fld">Longitude</label>
                  <input type="text" name="route_start_lon" class="tnum" value="{f'{athlete.preferences.route_start_lon:.5f}' if athlete.preferences.route_start_lon is not None else f'{athlete.weather_lon:.5f}'}" placeholder="5.12140">
                </div>
              </div>
            </details>
            {f'''<label style="display:flex;align-items:center;gap:8px;margin-top:12px;font-size:13px;cursor:pointer">
              <input type="checkbox" name="rungo_enabled" value="1" {'checked' if athlete.preferences.rungo_enabled else ''}>
              <span><strong>RunGo inschakelen (optioneel)</strong> · direct pushen voor spraaknavigatie op Apple Watch / iPhone</span>
            </label>''' if service.routing.rungo_configured_for(athlete) and not route_push_on_watch_page(service, athlete) else ''}
            {auto_push_html}
            <label style="display:flex;align-items:center;gap:8px;margin-top:8px;font-size:13px;cursor:pointer">
              <input type="checkbox" name="route_auto_regen" value="1" {'checked' if athlete.preferences.route_auto_regen else ''}>
              <span><strong>Routes direct opnieuw maken als een training verandert</strong> · behoudt je gekozen startplek wanneer je een training korter of rustiger maakt</span>
            </label>
            <div style="display:flex;gap:8px;flex-wrap:wrap;margin-top:12px">
              <button class="btn btn-primary btn-sm" type="submit" name="op" value="save">Startlocatie opslaan</button>
              <button class="btn btn-subtle btn-sm" type="submit" name="op" value="add_preset">+ Bewaar als extra locatie</button>
            </div>
          </form>
          {(''.join(
              f"<form method='post' action='/actions/route_settings' style='display:inline-flex;align-items:center;gap:6px;margin:10px 6px 0 0;padding:4px 10px;border-radius:999px;background:var(--surface-alt);border:1px solid var(--border);font-size:12px'>"
              f"<input type='hidden' name='athlete_id' value='{aid}'>"
              f"<input type='hidden' name='op' value='remove_preset'>"
              f"<input type='hidden' name='preset_name' value='{esc(str(p.get('name') or ''))}'>"
              f"<span>{esc(str(p.get('name') or ''))}</span>"
              f"<button type='submit' title='Verwijder' style='background:none;border:none;color:var(--text-3);cursor:pointer;padding:0;font-weight:700;line-height:1'>&times;</button>"
              f"</form>"
              for p in (athlete.preferences.route_presets or [])
              if str(p.get('name') or '').strip()
          )) if athlete.preferences.route_presets else ''}
      </div>
      <details class="set-more"><summary>Bronnen van de kaart- en hoogtegegevens</summary>
        <p class="muted">Wegen en groen: © OpenStreetMap-bijdragers. Hoogte: Terrain Tiles (Mapzen), met gegevens van onder meer SRTM en GMTED2010 (U.S. Geological Survey) en EU-DEM (geproduceerd met Copernicus-gegevens, gefinancierd door de Europese Unie). <a href="https://github.com/tilezen/joerd/blob/master/docs/attribution.md" target="_blank" rel="noopener">Volledige lijst</a></p>
      </details>
"""
    watch_page = f"{watch_card_html}{platform_card_html}"
    calendar_page = f"""
      <div class="card">
        <div class="card-head">
          <div>
            <h2 class="card-title">iOS / Webcal</h2>
            <p class="card-sub">Zet je trainingen in je agenda. Werkt met elke agenda-app die een webcal-link kan openen, op Android, iOS en computer.</p>
          </div>
        </div>
          <div class="copy-box">
            <code id="ics-url">{esc(ics_url)}</code>
            <button type="button" class="btn btn-secondary btn-sm" data-copy-target="ics-url" data-copy-msg="Webcal-link gekopieerd">{icon('copy')} Kopieer</button>
          </div>
          <div style="margin-top:12px">
            <a class="btn btn-subtle btn-sm" href="{esc(webcal_url)}">{icon('calendar')} Open in agenda-app</a>
          </div>
      </div>
      <div class="card">
        <div class="card-head">
          <div>
            <h2 class="card-title">Je eigen agenda laten meetellen</h2>
            <p class="card-sub">Plak een .ics-link van je agenda. Op drukke dagen plant RunCoach dan geen training, of een korte.</p>
          </div>
        </div>
        <form method="post" action="/actions/integrations">
          <input type="hidden" name="athlete_id" value="{aid}">
          <input type="hidden" name="return_tab" value="settings">
          <label class="fld">Link naar je agenda (optioneel)</label>
          <input type="text" name="external_calendar_ics_url" value="{esc(athlete.external_calendar_ics_url)}" placeholder="https://... of webcal://...">
          <button class="btn btn-primary btn-sm" type="submit" style="margin-top:12px">Opslaan</button>
        </form>
      </div>
"""
    weather_page = f"""
      <div class="card">
        <div class="card-head">
          <div>
            <h2 class="card-title">Weerlocatie</h2>
            <p class="card-sub">Bij warmte of een hoge luchtvochtigheid past RunCoach je tempo aan.</p>
          </div>
        </div>
          <p style="font-size:13.5px;margin:0 0 10px">Nu: <strong>{esc(athlete.weather_location or 'standaardlocatie')}</strong></p>
          <form method="post" action="/actions/weather_location">
            <input type="hidden" name="athlete_id" value="{aid}">
            <label class="fld">Woonplaats of coördinaten</label>
            <input type="text" name="weather_place" value="" placeholder="Bijv. Amsterdam, of Amsterdam, NL, of 52.37, 4.90" required>
            <button class="btn btn-primary btn-sm" type="submit" style="margin-top:12px">Locatie opslaan</button>
          </form>
      </div>
"""
    services_page = f"""{coach_card}
      <div class="card">
        <div class="card-head">
          <div>
            <h2 class="card-title">Intervals.icu</h2>
            <p class="card-sub">Nodig voor Apple Watch. Heb je Garmin direct gekoppeld, dan kun je dit overslaan.</p>
          </div>
          <span class="pill {'pill-green' if intervals_ok else 'pill-neutral'}">{'Gekoppeld' if intervals_ok else 'Niet gekoppeld'}</span>
        </div>
        <form method="post" action="/actions/integrations">
          <input type="hidden" name="athlete_id" value="{aid}">
          <input type="hidden" name="return_tab" value="settings">
          <div class="grid-2" style="gap:10px">
            <div>
              <label class="fld">Athlete ID</label>
              <input type="text" name="intervals_athlete_id" value="{esc(athlete.intervals_athlete_id)}" placeholder="Bijv. i840228">
            </div>
            <div>
              <label class="fld">API key</label>
              <input type="password" name="intervals_api_key" value="" placeholder="{'•••••••• (ongewijzigd laten)' if athlete.intervals_api_key else 'API key'}" autocomplete="new-password">
            </div>
          </div>
          <button class="btn btn-primary btn-sm" type="submit" style="margin-top:12px">Opslaan</button>
        </form>
      </div>
      <div class="card">
        <div class="card-head">
          <div>
            <h2 class="card-title">Telegram</h2>
            <p class="card-sub">Ontvang herinneringen en chat met de coach via Telegram. Staat push aan (zie <a data-set-section="notifications" href="/?athlete={aid}&amp;tab=settings&amp;section=notifications">Meldingen</a>), dan komen de herinneringen als pushmelding.</p>
          </div>
        </div>
        <form method="post" action="/actions/integrations">
          <input type="hidden" name="athlete_id" value="{aid}">
          <input type="hidden" name="return_tab" value="settings">
          <label class="fld">Chat ID (optioneel)</label>
          <input type="text" name="telegram_chat_id" value="{esc(athlete.telegram_chat_id or '')}" placeholder="Wordt gevuld na /koppel in Telegram">
          <button class="btn btn-primary btn-sm" type="submit" style="margin-top:12px">Opslaan</button>
        </form>
      </div>
      {strava_card}"""
    archive_busy, archive_status = service.garmin_archive_status(athlete.athlete_id)
    if archive_busy:
        archive_status = f"Bezig. {archive_status} Ververs de pagina voor de stand."
    archive_status_html = f"<p style='font-size:13px;margin:12px 0 0'><strong>Laatste import:</strong> {esc(archive_status)}</p>" if archive_status else ""
    max_mb = MAX_UPLOAD_BYTES // MB
    import_page = f"""
      <div class="card">
        <h2 class="card-title">Garmin</h2>
        <p class="card-sub" style="margin-bottom:10px">Haal je hele geschiedenis in één keer binnen: datum, afstand, duur en hartslag van al je activiteiten. Runs die er al staan, blijven zoals ze zijn.</p>
        <ol class="muted" style="font-size:13px;margin:0 0 12px;padding-left:18px;line-height:1.6">
          <li>Vraag je archief aan bij <a href="https://www.garmin.com/account/datamanagement/exportdata/" target="_blank" rel="noopener">Garmin: gegevens exporteren</a>.</li>
          <li>Garmin mailt een downloadlink. Dat duurt meestal een paar dagen.</li>
          <li>Kies hieronder het zip-bestand. Uitpakken hoeft niet.</li>
        </ol>
        <form method="post" action="/actions/import_garmin_archive" enctype="multipart/form-data">
          <input type="hidden" name="athlete_id" value="{aid}">
          <div class="dropzone">
            <input type="file" name="archive_file" accept=".zip,.json,.fit" aria-label="Garmin-archief" data-max-mb="{max_mb}" multiple required>
            <button class="btn btn-primary btn-sm" type="submit"{' disabled' if archive_busy else ''}>{icon('upload')} Importeren</button>
          </div>
        </form>
        {archive_status_html}
        <details class="set-more"><summary>Is het bestand groter dan {max_mb} MB?</summary>
          <p class="muted">Pak de zip uit en open de map DI_CONNECT, dan DI-Connect-Fitness. Kies alle bestanden die eindigen op <code>summarizedActivities.json</code>. Daar staan al je activiteiten in, zonder GPS-sporen. Losse .fit-bestanden mogen ook.</p>
        </details>
        <p class="muted" style="font-size:12.5px;margin:10px 0 0">{'GPS-sporen van je runs gaan mee voor afwisseling in je routes.' if prefs.route_history else 'GPS-sporen worden niet bewaard, omdat je loopgeschiedenis bij Routes uit staat.'} Slaap en HRV worden niet gelezen.</p>
      </div>
      <div class="card">
        <h2 class="card-title">Strava</h2>
        <p class="card-sub" style="margin-bottom:10px">Leest datum, afstand, duur en hartslag van al je activiteiten.</p>
        <ol class="muted" style="font-size:13px;margin:0 0 12px;padding-left:18px;line-height:1.6">
          <li>Ga op strava.com naar Instellingen → Mijn account → Download of verwijder je account.</li>
          <li>Vraag je archief aan. Strava mailt een downloadlink.</li>
          <li>Pak de zip uit en kies hieronder <code>activities.csv</code>. Een zip tot 50 MB mag ook.</li>
        </ol>
        <form method="post" action="/actions/import_strava_archive" enctype="multipart/form-data">
          <input type="hidden" name="athlete_id" value="{aid}">
          <div class="dropzone">
            <input type="file" name="archive_file" accept=".csv,.zip" aria-label="Strava-archief" data-max-mb="50" required>
            <button class="btn btn-primary btn-sm" type="submit">{icon('upload')} Importeren</button>
          </div>
        </form>
      </div>
"""
    own_name_card = "" if is_admin else f"""
      <div class="card">
        <h2 class="card-title">Jouw naam</h2>
        <p class="card-sub" style="margin-bottom:10px">Zo heet je in de app en in berichten. Met deze naam log je ook in.{login_note}</p>
        {_name_form(aid, athlete)}
      </div>
"""
    own = service.db.get_athlete(session_user["athlete_id"])
    account_page = f"""
      <div class="card">
        <div class="card-head">
          <div>
            <h2 class="card-title">Weergave en uitloggen</h2>
            <p class="card-sub">Je keuze geldt alleen voor dit apparaat.</p>
          </div>
        </div>
          <fieldset class="theme-choice" aria-describedby="theme-hint">
            <legend class="fld">Thema</legend>
            <div class="seg">
              <label><input type="radio" name="rc_theme" value="auto" autocomplete="off" checked><span class="s-pref">Automatisch</span></label>
              <label><input type="radio" name="rc_theme" value="light" autocomplete="off"><span class="s-pref">Licht</span></label>
              <label><input type="radio" name="rc_theme" value="dark" autocomplete="off"><span class="s-pref">Donker</span></label>
            </div>
          </fieldset>
          <p class="muted" id="theme-hint" style="font-size:12.5px;margin:8px 0 14px">Volgt Automatisch je apparaat niet? Kies dan zelf Donker.</p>
          <form method="post" action="/logout" style="margin:0">
            <button class="btn btn-subtle btn-sm" type="submit">{icon('logout')} Uitloggen</button>
          </form>
      </div>
{own_name_card}
      <div class="card">
        <div class="card-head">
          <div>
            <h2 class="card-title">Wachtwoord</h2>
            <p class="card-sub">Ingelogd als <strong>{esc(own.name if own else "")}</strong></p>
          </div>
        </div>
          <form method="post" action="/actions/change_password">
            <input type="hidden" name="athlete_id" value="{aid}">
            <input type="hidden" name="return_tab" value="settings">
            <div class="grid-2" style="gap:10px">
              <div><label class="fld">Huidig wachtwoord</label><input type="password" name="current_password" required autocomplete="current-password"></div>
              <div><label class="fld">Nieuw wachtwoord (min. 8)</label><input type="password" name="new_password" required minlength="8" autocomplete="new-password"></div>
            </div>
            <button class="btn btn-secondary" type="submit" style="margin-top:14px">Wachtwoord wijzigen</button>
          </form>
      </div>
"""

    goal_names = {"general_fitness": "Conditie", "5k": "5 km", "10k": "10 km", "half_marathon": "Halve marathon", "marathon": "Marathon"}
    goal_state = f"{len(prefs.races)} wedstrijden" if prefs.races else distance_label(prefs.goal).capitalize() if prefs.goal.custom else goal_names.get(prefs.goal.goal_type, prefs.goal.goal_type)
    services_on = [n for n, on in (("AI-coach", coach_conn), ("Intervals.icu", intervals_ok), ("Telegram", athlete.telegram_chat_id), ("Strava", service.db.get_oauth_token(athlete.athlete_id, "strava"))) if on]
    if athlete.shadow_mode:
        push_state = "Gepauzeerd"
    elif push_subs:
        push_state = f"Aan op {len(push_subs)} {'apparaat' if len(push_subs) == 1 else 'apparaten'}"
    else:
        push_state = "Pushmeldingen uit"
    # (key, icon, title, current state, page)
    pages = [
        ("training", "runner", "Training", f"{prefs.runs_per_week}× per week · {goal_state}",
         render_training_settings(athlete, render_races(prefs, snap, service.longest_training_run(athlete), date.today()))),
        ("routes", "map_pin", "Routes", ROUTE_STYLES.get(prefs.route_style, "").split(":")[0], routes_page),
        ("watch", "watch", "Horloge", f"{athlete.watch_model} · {'gekoppeld' if push_provider else 'niet gekoppeld'}", watch_page),
        ("notifications", "bell", "Meldingen", push_state,
         render_push_card(athlete, push_subs, vapid_public_key, can_resume=push_provider is not None,
                          joint=bool(service.joint_partners(athlete.athlete_id)))),
        ("calendar", "calendar", "Agenda", "Trainingen in je agenda-app", calendar_page),
        ("weather", "sun", "Weer", athlete.weather_location or "Standaardlocatie", weather_page),
        ("services", "cloud", "Koppelingen", ", ".join(services_on) or "Niets gekoppeld", services_page),
        ("import", "upload", "Importeren", "Archief van Garmin of Strava", import_page),
        ("account", "logout", "Account", "Wachtwoord, thema, uitloggen", account_page),
    ]
    if is_admin:
        pages.append(("admin", "settings", "Beheer", "Status, gebruikers, controle",
                      f"{render_system_status(service, aid)}{runners_card}{admin_card}"))
    if section not in {key for key, *_ in pages}:
        section = ""
    shown = section or "training"  # wide screens always show a page next to the menu
    menu = pages_html = ""
    for key, ico, title, state, content in pages:
        active = " active" if key == shown else ""
        menu += (
            f'<a class="set-link{active}" data-set-section="{key}" href="/?athlete={aid}&amp;tab=settings&amp;section={key}">'
            f'<span class="set-ico">{icon(ico)}</span><span><strong>{title}</strong><small>{esc(state)}</small></span></a>'
        )
        # Every form remembers its page, so saving returns there (see web/app.py)
        content = content.replace('method="post"', "method='post'")
        content = re.sub(r"(<form method='post' action='?\"?/actions/[^>]*>)", rf"\1<input type='hidden' name='section' value='{key}'>", content)
        pages_html += (
            f'<div class="set-page{active}" data-set-page="{key}">'
            f'<a class="set-back" data-set-section="" href="/?athlete={aid}&amp;tab=settings">‹ Alle instellingen</a>{content}</div>'
        )
    return f"""<div class="set-wrap" data-section="{section}"><nav class="set-menu" aria-label="Instellingen">{menu}</nav><div class="set-pages">{pages_html}</div></div>"""
