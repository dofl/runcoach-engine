"""Instellingen view: Watch/Intervals.icu, iOS Calendar, Account & Admin Audit."""

from __future__ import annotations

from engine.audit import load_latest_audit
from models import Athlete
from service import RunCoachService
from web.components import esc
from web.icons import icon


def render_settings_view(
    service: RunCoachService,
    athlete: Athlete,
    session_user: dict,
    is_admin: bool,
    intervals_ok: bool,
    ics_url: str,
    webcal_url: str,
) -> str:
    aid = esc(athlete.athlete_id)

    admin_cards = ""
    if is_admin:
        latest_audit = load_latest_audit()
        if latest_audit:
            f_lines = "".join(
                f"<div style='padding:10px 12px;background:var(--surface-alt);border:1px solid var(--border);border-radius:10px;margin-bottom:8px;font-size:13.5px'>"
                f"<strong>{esc(ar['name'])}</strong> <span class='tnum' style='color:var(--text-3)'>(ACWR {ar['acwr']:.2f}, {esc(ar['risk_band'])})</span> — "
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

        admin_cards = f"""
        <div class="grid-2">
          <div class="card">
            <div class="card-head">
              <div>
                <h2 class="card-title">Algoritme-Audit (Beheerder)</h2>
                <p class="card-sub">Automatische fysiologische sanity-checks op de gegenereerde schema's.</p>
              </div>
              <form method="post" action="/actions/run_audit" style="margin:0">
                <input type="hidden" name="athlete_id" value="{aid}">
                <button class="btn btn-secondary btn-sm" type="submit">Draai check nu</button>
              </form>
            </div>
            {audit_body}
          </div>

          <div class="card">
            <div class="card-head">
              <div>
                <h2 class="card-title">Optionele Strava API App</h2>
                <p class="card-sub">Alleen nodig bij een betaald Strava-ontwikkelaarsaccount. Met Intervals.icu is dit overbodig.</p>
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
        </div>"""

    return f"""
    <div class="grid-2">
      <div class="card">
        <div class="card-head">
          <div>
            <h2 class="card-title">Horloge &amp; Intervals.icu</h2>
            <p class="card-sub">100% gratis 2-weg sync. Gebruik <strong>Intervals Companion</strong> (iOS) voor Apple Watch of koppel Garmin Connect in Intervals.icu.</p>
          </div>
          <span class="pill {'pill-green' if intervals_ok else 'pill-amber'}">{'Gekoppeld' if intervals_ok else 'Niet gekoppeld'}</span>
        </div>

        <form method="post" action="/actions/integrations">
          <input type="hidden" name="athlete_id" value="{aid}">
          <input type="hidden" name="return_tab" value="settings">

          <div class="grid-2" style="gap:10px">
            <div>
              <label class="fld">Intervals.icu Athlete ID</label>
              <input type="text" name="intervals_athlete_id" value="{esc(athlete.intervals_athlete_id)}" placeholder="Bijv. i840228">
            </div>
            <div>
              <label class="fld">Intervals.icu API Key</label>
              <input type="password" name="intervals_api_key" value="" placeholder="{'•••••••• (ongewijzigd laten)' if athlete.intervals_api_key else 'API Key'}" autocomplete="new-password">
            </div>
          </div>

          <label class="fld">Inkomende iCloud / iOS Agenda .ics URL (optioneel)</label>
          <input type="text" name="external_calendar_ics_url" value="{esc(athlete.external_calendar_ics_url)}" placeholder="webcal://...">

          <label class="fld">Telegram Chat ID (optioneel)</label>
          <input type="text" name="telegram_chat_id" value="{esc(athlete.telegram_chat_id or '')}" placeholder="Wordt gevuld na /koppel in Telegram">

          <button class="btn btn-primary" type="submit" style="margin-top:16px">Koppelingen opslaan</button>
        </form>
      </div>

      <div style="display:flex;flex-direction:column;gap:20px">
        <div class="card" style="margin-bottom:0">
          <div class="card-head">
            <div>
              <h2 class="card-title">Weerlocatie</h2>
              <p class="card-sub">Weersverwachting via Open-Meteo (gratis, geen account). Bij warmte of hoge luchtvochtigheid worden je tempo's automatisch aangepast.</p>
            </div>
            <span class="pill {'pill-green' if athlete.weather_location else 'pill-amber'}">{esc(athlete.weather_location) if athlete.weather_location else 'Standaard'}</span>
          </div>
          <p class="muted" style="font-size:12.5px;margin:0 0 10px">Huidige locatie: <strong>{esc(athlete.weather_location or 'niet ingesteld (standaardlocatie)')}</strong> · <span class="tnum">{athlete.weather_lat:.4f}, {athlete.weather_lon:.4f}</span></p>
          <form method="post" action="/actions/weather_location">
            <input type="hidden" name="athlete_id" value="{aid}">
            <label class="fld">Woonplaats of coördinaten</label>
            <input type="text" name="weather_place" value="" placeholder="Bijv. Amsterdam, of Amsterdam, NL, of 52.37, 4.90" required>
            <button class="btn btn-primary btn-sm" type="submit" style="margin-top:12px">Locatie opslaan</button>
          </form>
        </div>

        <div class="card" style="margin-bottom:0">
          <div class="card-head">
            <div>
              <h2 class="card-title">iOS Agenda-abonnement</h2>
              <p class="card-sub">Zet al je geplande workouts inclusief tempo's automatisch in Apple Agenda.</p>
            </div>
          </div>
          <div class="copy-box">
            <code id="ics-url">{esc(ics_url)}</code>
            <button type="button" class="btn btn-secondary btn-sm" data-copy-target="ics-url" data-copy-msg="iOS Agenda-link gekopieerd">{icon('copy')} Kopieer</button>
          </div>
          <div style="margin-top:12px">
            <a class="btn btn-subtle btn-sm" href="{esc(webcal_url)}">{icon('calendar')} Open direct in iOS Agenda</a>
          </div>
        </div>

        <div class="card" style="margin-bottom:0">
          <div class="card-head">
            <div>
              <h2 class="card-title">Account &amp; Wachtwoord</h2>
              <p class="card-sub">Ingelogd als <strong>{esc(session_user['username'])}</strong> · {esc(athlete.watch_model)}</p>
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
          <div style="display:flex;flex-wrap:wrap;gap:8px;margin-top:16px;padding-top:14px;border-top:1px solid var(--border, #e2e8f0)">
            <button type="button" class="btn btn-subtle btn-sm" data-toggle-theme>{icon('moon')} <span data-theme-label>Donker</span> thema</button>
            <form method="post" action="/logout" style="margin:0">
              <button class="btn btn-subtle btn-sm" type="submit">{icon('logout')} Uitloggen ({esc(session_user['username'])})</button>
            </form>
          </div>
        </div>
      </div>
    </div>
    {admin_cards}"""
