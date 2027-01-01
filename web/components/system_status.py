"""Systeemstatus (admin, under Beheer): does every connection work, then the scheduled jobs and the last actions.

The verdict rests on the results of the active checks (checks.py). Drawing the page calls no external service.
Error texts of services are never shown, only our own words for them.
"""

from __future__ import annotations

import logging
import os
import re
from datetime import datetime, timedelta, timezone

import checks
from integrations import status
from service import RunCoachService
from web.components import esc
from web.icons import icon

logger = logging.getLogger(__name__)

OK, WARN, BAD, IDLE = 0, 1, 2, -1
_PILL = {OK: "pill-green", WARN: "pill-amber", BAD: "pill-red", IDLE: "pill-neutral"}
_ICON = {OK: "check", WARN: "clock", BAD: "x"}

# key: (name, group for the services everyone shares)
_NAMES = {
    "garmin_read": ("Garmin: gegevens ophalen", ""),
    "garmin_push": ("Garmin: naar horloge sturen", ""),
    "intervals": ("Intervals.icu (Apple Watch of Garmin)", ""),
    "strava": ("Strava", ""),
    "calendar": ("Eigen agenda", ""),
    "webpush": ("Pushmeldingen", ""),
    "rungo": ("RunGo", ""),
    "coach": ("AI-coach", "Voor iedereen"),
    "telegram": ("Telegram", "Voor iedereen"),
    "weather": ("Weerbericht", "Voor iedereen"),
    "overpass": ("Kaartgegevens voor routes", "Voor iedereen"),
    "elevation": ("Hoogtegegevens", "Voor iedereen"),
    "tiles": ("Kaartplaatjes", "Voor iedereen"),
    "database": ("Database", "Server"),
    "disk": ("Schijfruimte", "Server"),
    "scheduler": ("Planner van automatische taken", "Server"),
}
_PER_RUNNER = tuple(k for k, (_n, group) in _NAMES.items() if not group)
_OPTIONAL_SHARED = ("coach", "telegram")

# What to do, in one sentence. First match of (service, code), then (code).
_ADVICE = {
    ("garmin_read", "auth"): "Maak een nieuwe API-sleutel in Garmin Connect en plak die bij Instellingen, Horloge.",
    ("garmin_push", "auth"): "Opnieuw koppelen bij Instellingen, Horloge.",
    ("intervals", "auth"): "Vul je gegevens van Intervals.icu opnieuw in bij Instellingen, Koppelingen.",
    ("strava", "auth"): "Koppel Strava opnieuw bij Instellingen, Koppelingen.",
    ("coach", "auth"): "De sleutel wordt geweigerd: plak hem opnieuw bij Instellingen, Koppelingen.",
    ("coach", "credit"): "Het tegoed is op of de limiet is bereikt: vul het aan bij de AI-dienst.",
    ("coach", "model"): "Dit model bestaat niet meer: kies een ander model.",
    ("telegram", "auth"): "Het token van de bot klopt niet: kijk het na in de serverinstellingen.",
    ("calendar", "auth"): "Maak een nieuwe agendalink en plak die bij Instellingen, Agenda.",
    ("calendar", "gone"): "Deze link geeft geen agenda of is niet bereikbaar: controleer hem bij Instellingen, Agenda.",
    "auth": "De dienst weigert de toegang: kijk de instellingen na.",
    "keys": "De sleutels voor meldingen ontbreken of kloppen niet: zet ze terug uit een back-up.",
    "subscription": "Zet meldingen op dit apparaat uit en weer aan bij Instellingen, Meldingen.",
    "library": "De server mist een onderdeel om naar het horloge te sturen: installeer de app opnieuw.",
    "broken": "De database is beschadigd: zet een back-up terug.",
    "full": "De schijf is bijna vol: maak nu ruimte vrij op de server.",
    "low": "De schijf raakt vol: maak ruimte vrij op de server.",
    "network": "Geen antwoord. Meestal gaat dit vanzelf over; blijft het, kijk dan of de server internet heeft.",
    "server": "Storing bij de dienst zelf: wacht even, hier hoef je niets te doen.",
    "credit": "Het tegoed is op of de limiet is bereikt.",
    "gone": "Het adres bestaat niet: kijk de instellingen na.",
    "other": "Onverwacht antwoord: kijk in het serverlogboek.",
}
# Broken until somebody does something
_LASTING = {"auth", "credit", "model", "keys", "library", "broken", "full", "gone", "subscription"}

# name, job, env variable, default time, weekday
_JOBS = (
    ("Gegevens ophalen en schema bijwerken", "sync", "", "", None),
    ("Ochtendbericht", "daily-briefing", "RUNCOACH_DAILY_BRIEFING_AT", "07:00", None),
    ("Weekoverzicht", "briefing", "RUNCOACH_WEEKLY_BRIEFING_AT", "07:30", 0),
    ("Routes vooruit klaarzetten", "route-push", "RUNCOACH_ROUTE_PUSH_AT", "20:00", None),
    ("Controle van het algoritme", "audit", "RUNCOACH_AUDIT_AT", "20:00", 6),
    ("Nieuw weekschema", "weekly-plan", "RUNCOACH_WEEKLY_PLAN_AT", "21:00", 6),
)
_WORDS = {
    "sync": "Alles bijwerken",
    "bg_sync": "Alles bijwerken",
    "plan": "Schema berekenen",
    "routing": "Route berekenen",
    "garmin": "Gegevens ophalen bij Garmin",
    "intervals": "Gegevens ophalen bij Intervals.icu",
    "strava": "Gegevens ophalen bij Strava",
    "watch_push": "Training naar horloge sturen",
    "garmin_push": "Route naar Garmin sturen",
    "rungo_push": "Route naar RunGo sturen",
    "route_push": "Route klaarzetten",
    "rungo_auto": "Route klaarzetten",
    "garmin_cleanup": "Oude routes opruimen",
    "rungo_cleanup": "Oude routes opruimen (RunGo)",
    "push_notify": "Pushmelding sturen",
    "coach_ai": "Vraag aan de AI-coach",
    "coach_claude": "Vraag aan de AI-coach",
    "telegram_agy": "Vraag aan de AI-coach",
    "weekly_briefing": "Weekoverzicht sturen",
    "daily_briefing": "Ochtendbericht sturen",
    "route_history": "Loopgeschiedenis ophalen",
    "watch_hr": "Hartslagwaarden van horloge",
    "garmin_archive": "Garmin-archief importeren",
    "strava_archive": "Strava-archief importeren",
}
# Their error texts are written by this app in plain Dutch
_OWN_TEXT = {"routing", "coach_ai", "coach_claude", "garmin_archive", "push_notify"}
_RESULT = {
    "ok": ("Gelukt", OK),
    "partial": ("Gelukt", OK),
    "error": ("Mislukt", BAD),
    "fallback": ("Mislukt", BAD),
    "warning": ("Let op", WARN),
    "skipped": ("Overgeslagen", IDLE),
    "busy": ("Bezig", IDLE),
}


def _when(text: str | None, now: datetime) -> str:
    moment = status.parse_utc(text)
    if not moment:
        return "nooit"
    local, today = moment.astimezone(), now.astimezone().date()
    day = {0: "vandaag", 1: "gisteren", -1: "morgen"}.get((today - local.date()).days, f"{local:%d-%m}")
    return f"{day} {local:%H:%M}"


def _duration(ms: int | None) -> str:
    if ms is None:
        return ""
    if ms < 10_000:
        return f"{max(ms, 100) / 1000:.1f} s".replace(".", ",")
    secs = round(ms / 1000)
    return f"{secs} s" if secs < 120 else f"{secs // 60} min"


def _pill(level: int, text: str) -> str:
    mark = icon(_ICON[level]) if level in _ICON else ""
    return f"<span class='pill {_PILL[level]} sys-pill'>{mark}{esc(text)}</span>"


def _line(title: str, pill: str, details: list[str]) -> str:
    small = "".join(f"<div class='sys-small'>{d}</div>" for d in details)
    return f"<div class='sys-row'><div class='sys-head'><strong>{esc(title)}</strong>{pill}</div>{small}</div>"


def _state(service: RunCoachService, t: checks.Target, now: datetime) -> tuple[int, str, str, str]:
    """(level, status word, when checked, sentence) of one connection, from its last check."""
    db = service.db
    row = db.get_service_status(f"check:{t.key}", t.athlete_id) or {}
    last = max((x for x in (row.get("ok_at"), row.get("error_at")) if x), default=None)
    checked = f"Gecontroleerd {_when(last, now)}" if last else ""
    until = checks.blocked_until(db, t.key, t.athlete_id)
    if until:
        return WARN, "Beperkt", checked, f"Te veel aanvragen (rate limit): we wachten tot {_when(status.utc(until), now)}."
    if t.run is None:
        why = "dat lukt alleen door in te loggen, dus je merkt het bij het sturen van een route" if t.key == "rungo" \
            else "deze kaartdienst heeft geen gratis statuspagina"
        return IDLE, "Niet te controleren", "", f"Niet veilig te controleren: {why}."
    code = row.get("error")
    if not last or code == "rate":  # the pause is over, the next run looks again
        return IDLE, "Nog niet gecontroleerd", "", ""
    if not code:
        return OK, "In orde" if t.key == "webpush" else "Werkt", checked, row.get("note") or ""
    ok_at = status.parse_utc(row.get("ok_at"))
    level = BAD if code in _LASTING or not ok_at or now - ok_at > timedelta(hours=24) else WARN
    if t.key in checks.NOT_ESSENTIAL or code == "low":
        level = WARN
    advice = _ADVICE.get((t.key, code)) or _ADVICE.get(code) or _ADVICE["other"]
    note = f" ({row['note']})" if row.get("note") else ""
    return level, "Let op" if code == "low" else "Werkt niet", checked, advice + note


def _scheduler(service: RunCoachService, now: datetime) -> tuple[int, str, str, str]:
    """Alive as long as it keeps running checks or jobs."""
    seen = [
        row.get(column)
        for (name, _aid), row in service.db.list_service_status().items()
        if name == "scheduler" or name.startswith("job:")
        for column in ("ok_at", "error_at")
        if row.get(column)
    ]
    if not seen:
        return WARN, "Nog niet gedraaid", "", "Komt dit niet binnen een paar minuten goed, start dan de planner op de server."
    last = max(seen)
    checked = f"Laatst actief {_when(last, now)}"
    limit = timedelta(minutes=max(3 * _sync_minutes(), 120))
    if now - status.parse_utc(last) > limit:
        return BAD, "Werkt niet", checked, "De planner staat stil: start hem opnieuw op de server."
    return OK, "Werkt", checked, ""


def _connections(service: RunCoachService, now: datetime) -> tuple[str, list[tuple[int, str]], str]:
    """The rows, the problems for the verdict, and the newest check time."""
    runners = service.db.list_athletes(active_only=True)  # a runner who is switched off is not named
    found = checks.targets(service)
    groups: dict[str, str] = {}
    problems: list[tuple[int, str]] = []
    unchecked = 0

    def add(heading: str, key: str, state: tuple[int, str, str, str], who: str = "") -> None:
        level, word, checked, sentence = state
        name = _NAMES[key][0]
        small = [esc(part) for part in (checked, sentence) if part]
        groups[heading] = groups.get(heading, "") + _line(name, _pill(level, word), small)
        if level > OK:
            label = f"{name.split(' (')[0]}{f' van {who}' if who else ''}"
            problems.append((level, f"{label}: {sentence or word}"))

    for athlete in runners:
        for t in found:
            if t.athlete_id == athlete.athlete_id:
                state = _state(service, t, now)
                unchecked += state[1] == "Nog niet gecontroleerd"
                add(athlete.name, t.key, state, athlete.name)
    for t in found:
        if not t.athlete_id:
            state = _state(service, t, now)
            unchecked += state[1] == "Nog niet gecontroleerd"
            add(_NAMES[t.key][1], t.key, state)
    add("Server", "scheduler", _scheduler(service, now))
    if unchecked:
        problems.append((WARN, "Nog niet alles is gecontroleerd. Druk op Nu controleren."))

    html = "".join(f"<h4 class='sys-sub'>{esc(h)}</h4>{rows}" for h, rows in groups.items())
    missing = []
    for athlete in runners:
        have = {t.key for t in found if t.athlete_id == athlete.athlete_id}
        names = [_NAMES[k][0].split(" (")[0] for k in _PER_RUNNER if k not in have]
        if names:
            missing.append(f"{athlete.name}: {', '.join(names)}")
    shared = [_NAMES[k][0] for k in _OPTIONAL_SHARED if k not in {t.key for t in found}]
    if shared:
        missing.append(f"Voor iedereen: {', '.join(shared)}")
    if missing:
        small = "".join(f"<div class='sys-small'>{esc(m)}</div>" for m in missing)
        html += f"<details class='sys-more'><summary>Niet ingesteld (dat is geen fout)</summary>{small}</details>"
    times = [
        row.get(column)
        for (name, _aid), row in service.db.list_service_status().items()
        if name.startswith("check:") and name != "check:button"
        for column in ("ok_at", "error_at")
        if row.get(column)
    ]
    return html, problems, f"Laatste controle: {_when(max(times), now)}." if times else "Nog niet gecontroleerd."


def _job_time(env: str, default: str) -> str:
    raw = os.environ.get(env, default).strip().lower()
    return "" if raw in ("", "off", "0", "false", "no") else raw


def _sync_minutes() -> int:
    try:
        return int(os.environ.get("RUNCOACH_SYNC_MINUTES", "30"))
    except ValueError:
        return 30


def _jobs(service: RunCoachService, now: datetime) -> tuple[str, int]:
    """The rows and how many jobs are not fine. Not part of the verdict: a stopped scheduler is checked above."""
    rows = service.db.list_service_status()
    html, wrong = "", 0
    every = _sync_minutes()
    for name, job, env, default, weekday in _JOBS:
        if job == "sync":
            on, plan = every > 0, f"elke {every} minuten"
            limit = timedelta(minutes=max(3 * every, 120))
        else:
            at = _job_time(env, default)
            on = bool(at)
            plan = f"{('elke maandag' if weekday == 0 else 'elke zondag') if weekday is not None else 'elke dag'} om {at}"
            limit = timedelta(days=8) if weekday is not None else timedelta(hours=26)
        if not on:
            html += _line(name, _pill(IDLE, "Staat uit"), [])
            continue
        row = rows.get((f"job:{job}", "")) or {}
        ok_at, error_at = status.parse_utc(row.get("ok_at")), status.parse_utc(row.get("error_at"))
        last = max((t for t in (ok_at, error_at) if t), default=None)
        details = [esc(plan[:1].upper() + plan[1:])]
        if last:
            took = _duration(row.get("duration_ms"))
            last_text = row["ok_at"] if last == ok_at else row["error_at"]
            details.append(f"Laatst gedraaid: {_when(last_text, now)}{f' · duurde {took}' if took else ''}")
        if not last:
            level, word = IDLE, "Nog niet aan de beurt"
        elif now - last > limit:
            level, word = WARN, "Te lang geleden"
        elif last == error_at and error_at != ok_at:
            level, word = WARN, "Mislukt"
        else:
            level, word = OK, "Gelukt"
        wrong += level > OK
        html += _line(name, _pill(level, word), details)
    return html, wrong


def _message(row: dict) -> str:
    component, result, text = row["component"], row["status"], status.clean(row["message"])
    if result in ("error", "fallback"):
        code = status.classify(text)
        if component in _OWN_TEXT:
            text = re.sub(r"^\w*(Error|Exception): ", "", text)
        else:
            if code == "rate" and component in ("garmin", "watch_push", "garmin_push", "route_history"):
                return "Garmin beperkt ons tijdelijk (rate limit)."
            return status.ERRORS[code]
    # Route and activity names can hold a place name
    text = re.sub(r"'[^']*'", "", re.sub(r"laatste activiteit: .*", "", text))
    return text if len(text) <= 160 else text[:159] + "…"


def _action(row: dict, names: dict[str, str], now: datetime) -> str:
    word, level = _RESULT.get(row["status"], (row["status"], IDLE))
    meta = [_when(row["created_at"], now)]
    if row["athlete_id"] in names:
        meta.append(names[row["athlete_id"]])
    took = _duration(row.get("duration_ms"))
    if took:
        meta.append(f"duurde {took}")
    return _line(_WORDS.get(row["component"], "Actie"), _pill(level, word), [esc(" · ".join(meta)), esc(_message(row))])


def _card(service: RunCoachService, aid: str) -> str:
    now = datetime.now(timezone.utc)
    names = {a.athlete_id: a.name for a in service.db.list_athletes(active_only=True)}
    connections, problems, last_check = _connections(service, now)
    jobs, wrong = _jobs(service, now)
    if checks.running(service.db):
        last_check = "Er wordt nu gecontroleerd."
    problems.sort(key=lambda p: -p[0])  # most serious first
    if problems:
        level = problems[0][0]
        verdict, reason = ("Probleem" if level == BAD else "Let op"), problems[0][1]
        if len(problems) > 1:
            reason += f" En nog {len(problems) - 1}."
    else:
        level, verdict, reason = OK, "Alles werkt", "Alle ingestelde koppelingen zijn gecontroleerd."
    box = {OK: "green", WARN: "amber", BAD: "red"}[level]
    jobs_label = f"Automatische taken ({wrong} niet gelukt)" if wrong else "Automatische taken"

    def rows(problems_only: bool) -> str:
        found = service.db.list_actions(50, problems_only)
        empty = "Geen problemen." if problems_only else "Nog geen acties."
        return "".join(_action(r, names, now) for r in found) or f"<p class='sys-small'>{empty}</p>"

    return f"""
        <div class="card sys-status">
          <h2 class="card-title">Systeemstatus</h2>
          <div class="sys-verdict sys-{box}" role="status">{icon(_ICON[level])}<div><strong>{verdict}</strong><span>{esc(reason)}</span></div></div>
          <form method="post" action="/actions/check_now" class="sys-check">
            <input type="hidden" name="athlete_id" value="{aid}">
            <button class="btn btn-primary btn-sm" type="submit">Nu controleren</button>
            <span class="sys-small">{esc(last_check)} <a href="/?athlete={aid}&amp;tab=settings&amp;section=admin">Ververs</a></span>
          </form>
          <h3 class="sys-title">Koppelingen</h3>
          {connections}
          <details class="sys-more"><summary>{jobs_label}</summary>{jobs}</details>
          <details class="sys-more"><summary>Logboek</summary>
            <label class="sys-filter"><input type="checkbox" class="sys-only" autocomplete="off"> Alleen problemen</label>
            <div class="sys-all">{rows(False)}</div>
            <div class="sys-problems">{rows(True)}</div>
          </details>
        </div>
"""


def render_system_status(service: RunCoachService, aid: str) -> str:
    """The card for the admin (`aid`: escaped id of the runner on screen). The caller checks the role."""
    try:
        return _card(service, aid)
    except Exception:
        logger.exception("Systeemstatus could not be built")
        return "<div class='card'><h2 class='card-title'>Systeemstatus</h2><p class='card-sub'>Dit overzicht kon niet worden gemaakt.</p></div>"
