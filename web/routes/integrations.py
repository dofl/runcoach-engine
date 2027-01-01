"""Integrations, settings, Strava and Garmin archive uploads, Garmin & audit form actions."""

from __future__ import annotations

import io
import logging
import os
import re
import threading
import zipfile
from datetime import datetime, timezone
from typing import IO
from urllib.parse import quote_plus

import requests
from flask import Blueprint, Response, request
from werkzeug.datastructures import FileStorage

import checks
from coach.connection import MODELS, CoachError, check_connection, openrouter_connection
from config import coach_link, get_settings, save_coach_link, save_env_values
from engine.audit import run_full_audit
from integrations.garmin import GarminError
from integrations.garmin_archive import MAX_UPLOAD_BYTES
from integrations.status import parse_utc, utc
from integrations.strava import StravaClient
from integrations.strava_archive import import_strava_upload
from integrations.watch_providers import WATCH_PLATFORMS
from integrations.weather import resolve_location
from models import ROUTE_PUSH_DAY_CHOICES
from routing.local_planner import LIGHTING_LABELS, ROUTE_STYLES, VARIETIES
from web.components.settings import route_push_on_watch_page
from web.state import (
    can_access_athlete,
    current_user,
    get_service,
    get_state,
    resolve_form_athlete,
    see_other,
)

log = logging.getLogger("runcoach.web.integrations")
CHECK_WAIT_SEC = 4.0  # how long "Nu controleren" waits for the result before showing the page
integrations_bp = Blueprint("integrations", __name__)


def _auth_action():
    user = current_user()
    if not user:
        return None, "", "settings", see_other("/login")
    aid, tab, err = resolve_form_athlete(user)
    return user, aid, tab, err


@integrations_bp.post("/actions/import_strava_archive")
def import_strava_archive():
    user = current_user()
    if not user:
        return see_other("/login")
    aid = (request.form.get("athlete_id") or user["athlete_id"]).strip()
    if not can_access_athlete(user, aid):
        return Response("Forbidden", status=403, mimetype="text/plain")
    back = f"/?athlete={aid}&tab=settings&section=import&msg="
    up = request.files.get("archive_file")
    if not up or not up.filename:
        return see_other(back + "Geen+bestand+geselecteerd.")
    file_bytes = up.read()
    if not file_bytes:
        return see_other(back + "Het+bestand+is+leeg.")
    svc = get_service()
    try:
        athlete = svc.db.get_athlete(aid)
        if not athlete:
            raise ValueError("Onbekende atleet")
        inserted, total = import_strava_upload(svc.db, athlete, up.filename, file_bytes)
        svc.recalculate_plan(aid, fetch_weather=True, sync_external_calendar=False, push_to_watch=False)
        return see_other(back + quote_plus(
            f"Strava-archief geïmporteerd: {inserted} nieuwe activiteiten, {total - inserted} al bekend. Je schema is bijgewerkt."
        ))
    except zipfile.BadZipFile:
        return see_other(back + quote_plus("Import fout: het zip-bestand is beschadigd of niet compleet."))
    except Exception as exc:
        log.warning("Strava archive import failed for %s: %s", aid, exc)
        return see_other(back + quote_plus(f"Import fout: {exc}"))


def _keep_upload(up: FileStorage) -> IO[bytes]:
    """The uploaded file for use after this request. Big uploads are on disk already, so this copies nothing."""
    try:
        fd = up.stream.fileno()
        up.stream.flush()
        return os.fdopen(os.dup(fd), "rb")
    except (AttributeError, io.UnsupportedOperation):
        return io.BytesIO(up.read())


@integrations_bp.post("/actions/import_garmin_archive")
def import_garmin_archive():
    user = current_user()
    if not user:
        return see_other("/login")
    request.max_content_length = MAX_UPLOAD_BYTES  # before the form is read, and only for someone who is logged in
    aid = (request.form.get("athlete_id") or user["athlete_id"]).strip()
    if not can_access_athlete(user, aid):
        return Response("Forbidden", status=403, mimetype="text/plain")
    back = f"/?athlete={aid}&tab=settings&section=import&msg="
    uploads = [up for up in request.files.getlist("archive_file") if up.filename]
    if not uploads:
        return see_other(back + "Geen+bestand+geselecteerd.")
    svc = get_service()
    files = [_keep_upload(up) for up in uploads]
    if not svc.start_garmin_archive_import(aid, files):
        for fh in files:
            fh.close()
        return see_other(back + "Er+loopt+al+een+import.+Wacht+tot+die+klaar+is.")
    running, text = svc.garmin_archive_status(aid, wait=5.0)
    return see_other(back + quote_plus("De import loopt. Je kunt deze pagina sluiten." if running else text))


@integrations_bp.post("/actions/strava_app")
def strava_app():
    user, aid, _tab, err = _auth_action()
    if err is not None:
        return err
    if not user["is_admin"]:
        return Response("Forbidden", status=403, mimetype="text/plain")
    svc = get_service()
    state = get_state()
    cid = (request.form.get("strava_client_id") or "").strip()
    csec = (request.form.get("strava_client_secret") or "").strip() or svc.settings.strava_client_secret
    if not cid or not csec:
        return see_other(f"/?athlete={aid}&tab=settings&msg=Vul+zowel+Client+ID+als+Client+Secret+in.")
    save_env_values({"STRAVA_CLIENT_ID": cid, "STRAVA_CLIENT_SECRET": csec})
    with state.state_lock:
        svc.settings = get_settings()
        svc.strava = StravaClient(svc.db, svc.settings)
    return see_other(f"/?athlete={aid}&tab=settings&msg=Strava+API+opgeslagen!+Klik+nu+op+Koppel+Strava.")


@integrations_bp.post("/actions/coach_link")
def link_coach():
    user, aid, _tab, err = _auth_action()
    if err is not None:
        return err
    if not user["is_admin"]:
        return Response("Forbidden", status=403, mimetype="text/plain")
    svc = get_service()

    def done(text: str) -> Response:
        return see_other(f"/?athlete={aid}&tab=settings&section=services&msg={quote_plus(text)}")

    try:
        if request.form.get("op") == "remove":
            with get_state().state_lock:
                save_coach_link()
            checks.forget(svc.db, "coach")
            svc.db.log_sync("coach_ai", "ok", "Ontkoppeld.", aid)
            return done("AI-coach ontkoppeld. De sleutel is hier gewist.")
        model = request.form.get("ai_model") or ""
        if model not in MODELS:
            return done("Kies een model.")
        key = (request.form.get("ai_key") or "").strip() or coach_link()[0]
        if not key:
            return done("Plak eerst je sleutel van OpenRouter.")
        if not re.fullmatch(r"[A-Za-z0-9_-]{8,300}", key):
            return done("Dit lijkt geen sleutel. Kopieer hem opnieuw, zonder spaties.")
        if key.startswith("sk-ant-"):
            return done("Dit is een sleutel van Anthropic. Plak een sleutel van OpenRouter.")
        check_connection(openrouter_connection(key, model))
        with get_state().state_lock:
            save_coach_link(key, model)
        checks.forget(svc.db, "coach")
    except CoachError as exc:
        svc.db.log_sync("coach_ai", "error", str(exc), aid)
        return done(f"Niet opgeslagen. {exc}")
    except OSError as exc:
        log.warning("Saving the AI coach link failed: %s", type(exc).__name__)
        return done("Opslaan lukt niet. De app kan niet schrijven in de map config.")
    svc.db.log_sync("coach_ai", "ok", "Gekoppeld via OpenRouter.", aid)
    return done(f"AI-coach gekoppeld ({MODELS[model][1]}). Je kunt meteen chatten.")


@integrations_bp.post("/actions/check_now")
def check_now():
    user, aid, _tab, err = _auth_action()
    if err is not None:
        return err
    if not user["is_admin"]:
        return Response("Forbidden", status=403, mimetype="text/plain")
    svc = get_service()

    def done(text: str) -> Response:
        return see_other(f"/?athlete={aid}&tab=settings&section=admin&msg={quote_plus(text)}")

    with get_state().state_lock:
        if checks.running(svc.db):
            return done("Er loopt al een controle. Ververs de pagina zo.")
        last = parse_utc((svc.db.get_service_status("check:button") or {}).get("ok_at"))
        wait = checks.BUTTON_COOLDOWN_SEC - (datetime.now(timezone.utc) - last).total_seconds() if last else 0
        if wait > 0:
            return done(f"Je hebt net gecontroleerd. Over {int(wait // 60) + 1} minuten kan het weer.")
        svc.db.set_service_status("check:button", ok_at=utc())
        # In the background: a slow service must not keep the page waiting
        worker = threading.Thread(target=checks.run_checks, args=(svc,), kwargs={"manual": True}, daemon=True)
        worker.start()
    worker.join(CHECK_WAIT_SEC)
    return done("De controle loopt nog. Ververs de pagina over een halve minuut." if worker.is_alive() else "Controle klaar.")


@integrations_bp.post("/actions/run_audit")
def run_audit():
    user, aid, _tab, err = _auth_action()
    if err is not None:
        return err
    if not user["is_admin"]:
        return Response("Forbidden", status=403, mimetype="text/plain")
    rep = run_full_audit(get_service(), include_ai=False, notify_max=False)
    st = "waarschuwingen+gevonden" if rep["has_issues"] else "alle+checks+groen!"
    return see_other(f"/?athlete={aid}&tab=settings&msg=Algoritme-audit+voltooid:+{st}")


def _geocode_route_query(query: str) -> tuple[float, float, str] | None:
    """Resolve a city, street address, or 'lat, lon' string to (lat, lon, label)."""
    q = query.strip()
    if not q:
        return None
    # 1. Try Open-Meteo / lat,lon parser first (fast, supports "51.45, 5.79" and city names)
    try:
        found = resolve_location(q)
        if found:
            return found
    except Exception:
        pass
    # 2. Fallback to OSM Nominatim for full street addresses (e.g. "Maliebaan 10, Utrecht")
    try:
        resp = requests.get(
            "https://nominatim.openstreetmap.org/search",
            params={"q": q, "format": "jsonv2", "limit": 1, "addressdetails": 1},
            headers={"User-Agent": "RunCoach/1.0 (+self-hosted-adaptive-running-coach)"},
            timeout=5,
        )
        if resp.status_code == 200:
            rows = resp.json() or []
            if rows:
                r = rows[0]
                addr = r.get("address") or {}
                town = addr.get("city") or addr.get("town") or addr.get("village") or ""
                road = addr.get("road") or ""
                lbl = f"{town} ({road})" if (town and road) else (town or road or q)
                return float(r["lat"]), float(r["lon"]), str(lbl)[:60]
    except Exception:
        pass
    return None


@integrations_bp.post("/actions/route_settings")
def route_settings():
    _user, aid, _tab, err = _auth_action()
    if err is not None:
        return err
    svc = get_service()
    athlete = svc.db.get_athlete(aid)
    if not athlete:
        return see_other("/?tab=settings&msg=Atleet+niet+gevonden.")

    op = (request.form.get("op") or "save").strip()
    if op == "remove_preset":
        target_name = (request.form.get("preset_name") or "").strip().lower()
        athlete.preferences.route_presets = [
            p for p in (athlete.preferences.route_presets or [])
            if str(p.get("name") or "").strip().lower() != target_name
        ]
        svc.db.upsert_athlete(athlete)
        return see_other(f"/?athlete={aid}&tab=settings&msg=Startlocatie+verwijderd.")

    if op == "style":
        style = request.form.get("route_style") or ""
        if style in ROUTE_STYLES:
            athlete.preferences.route_style = style
        variety = request.form.get("route_variety") or ""
        if variety in VARIETIES:
            athlete.preferences.route_variety = variety
        lighting = request.form.get("route_lighting") or ""
        if lighting in LIGHTING_LABELS:
            athlete.preferences.route_lighting = lighting
        svc.db.upsert_athlete(athlete)
        return see_other(f"/?athlete={aid}&tab=settings&msg=Routevoorkeur+opgeslagen.+Klik+bij+je+training+op+Nieuwe+routes.")
    if op == "history_import":
        if not svc.garmin.read_configured(athlete) and not svc.intervals.is_configured(athlete):
            return see_other(f"/?athlete={aid}&tab=settings&section=routes&msg=Koppel+eerst+Garmin+Connect+of+Intervals.icu.")
        athlete.preferences.route_history = True
        svc.db.upsert_athlete(athlete)
        svc.start_history_import(aid)
        return see_other(f"/?athlete={aid}&tab=settings&section=routes&msg=Loopgeschiedenis+wordt+opgehaald.+Dit+duurt+enkele+minuten.")
    if op == "history_delete":
        athlete.preferences.route_history = False
        svc.db.upsert_athlete(athlete)
        n = svc.db.delete_run_tracks(aid)
        return see_other(f"/?athlete={aid}&tab=settings&msg=Loopgeschiedenis+gewist+({n}+runs).")

    query = (request.form.get("route_start_query") or "").strip()[:140]
    name = (request.form.get("route_start_name") or "").strip()[:80]
    raw_lat = (request.form.get("route_start_lat") or "").strip().replace(",", ".")
    raw_lon = (request.form.get("route_start_lon") or "").strip().replace(",", ".")

    lat: float | None = None
    lon: float | None = None
    if query:
        geo = _geocode_route_query(query)
        if not geo:
            return see_other(
                f"/?athlete={aid}&tab=settings&msg=Locatie+%27{quote_plus(query)}%27+niet+gevonden.+Gebruik+bijv.+plaatsnaam%2C+adres+of+Huidige+locatie."
            )
        lat, lon, resolved_name = geo
        if not name or name.lower() == (athlete.preferences.route_start_name or "").strip().lower():
            name = resolved_name
    else:
        try:
            lat = float(raw_lat)
            lon = float(raw_lon)
            if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
                raise ValueError("out of range")
        except ValueError:
            return see_other(f"/?athlete={aid}&tab=settings&msg=Ongeldige+startco%C3%B6rdinaten.")

    if op == "add_preset":
        p_name = name or "Extra locatie"
        presets = [
            p for p in (athlete.preferences.route_presets or [])
            if str(p.get("name") or "").strip().lower() != p_name.lower()
        ]
        presets.append({"name": p_name, "lat": round(lat, 6), "lon": round(lon, 6)})
        athlete.preferences.route_presets = presets[:8]
        svc.db.upsert_athlete(athlete)
        return see_other(f"/?athlete={aid}&tab=settings&msg=Extra+startlocatie+%27{quote_plus(p_name)}%27+toegevoegd!")

    athlete.preferences.route_start_name = name or athlete.weather_location or "Thuis"
    athlete.preferences.route_start_lat = round(lat, 6)
    athlete.preferences.route_start_lon = round(lon, 6)
    athlete.preferences.route_auto_regen = request.form.get("route_auto_regen") == "1"
    # What is on the watch page is not sent by this form
    if svc.routing.rungo_configured_for(athlete) and not route_push_on_watch_page(svc, athlete):
        athlete.preferences.rungo_enabled = request.form.get("rungo_enabled") == "1"
        athlete.preferences.rungo_auto_push = request.form.get("rungo_auto_push") == "1"
    svc.db.upsert_athlete(athlete)
    return see_other(
        f"/?athlete={aid}&tab=settings&msg=Startlocatie+ingesteld+op+{quote_plus(athlete.preferences.route_start_name)}!"
    )


@integrations_bp.post("/actions/route_push_settings")
def route_push_settings():
    """Automatic route push preferences from the watch page (Garmin, RunGo); the start location is left alone."""
    _user, aid, _tab, err = _auth_action()
    if err is not None:
        return err
    svc = get_service()

    def done(text: str) -> Response:
        return see_other(f"/?athlete={aid}&tab=settings&section=watch&msg={quote_plus(text)}")

    athlete = svc.db.get_athlete(aid)
    if not athlete or not route_push_on_watch_page(svc, athlete):
        return done("Koppel eerst je horloge.")
    days = {str(c): c for c in ROUTE_PUSH_DAY_CHOICES}.get(request.form.get("route_push_days", ""))
    if days is None:
        return done("Niet opgeslagen. Kies hoeveel dagen vooruit.")
    athlete.preferences.route_push_days = days
    athlete.preferences.rungo_auto_push = request.form.get("rungo_auto_push") == "1"
    garmin = svc.routing.is_garmin_enabled_for(athlete)
    if garmin:
        athlete.preferences.garmin_cleanup_old_courses = request.form.get("garmin_cleanup_old_courses") == "1"
    if svc.routing.rungo_configured_for(athlete):
        athlete.preferences.rungo_enabled = request.form.get("rungo_enabled") == "1"
        athlete.preferences.rungo_cleanup_old_routes = request.form.get("rungo_cleanup_old_routes") == "1"
    svc.db.upsert_athlete(athlete)
    return done("Route-instellingen opgeslagen.")


@integrations_bp.post("/actions/weather_location")
def weather_location():
    _user, aid, _tab, err = _auth_action()
    if err is not None:
        return err
    svc = get_service()
    place = (request.form.get("weather_place") or "").strip()[:120]
    athlete = svc.db.get_athlete(aid)
    if not athlete or not place:
        return see_other(f"/?athlete={aid}&tab=settings&msg=Vul+een+woonplaats+of+co%C3%B6rdinaten+in.")
    try:
        found = resolve_location(place)
    except Exception:
        return see_other(f"/?athlete={aid}&tab=settings&msg=Weerdienst+niet+bereikbaar.+Probeer+het+later+opnieuw.")
    if not found:
        return see_other(
            f"/?athlete={aid}&tab=settings&msg=Locatie+%27{quote_plus(place)}%27+niet+gevonden.+Probeer+bijv.+%27Amsterdam%2C+NL%27."
        )
    athlete.weather_lat, athlete.weather_lon, athlete.weather_location = found
    svc.db.upsert_athlete(athlete)
    svc.recalculate_plan(aid, fetch_weather=True, sync_external_calendar=False)
    return see_other(
        f"/?athlete={aid}&tab=settings&msg=Weerlocatie+ingesteld+op+{quote_plus(found[2])}+en+schema+herberekend."
    )


@integrations_bp.post("/actions/watch_profile")
def watch_profile():
    _user, aid, _tab, err = _auth_action()
    if err is not None:
        return err
    svc = get_service()
    athlete = svc.db.get_athlete(aid)
    platform = request.form.get("watch_platform") or ""
    if athlete and platform in WATCH_PLATFORMS:
        athlete.watch_platform = platform
        model = (request.form.get("watch_model") or "").strip()[:60]
        athlete.watch_model = model or WATCH_PLATFORMS[platform]
        svc.db.upsert_athlete(athlete)
        return see_other(f"/?athlete={aid}&tab=settings&msg=Horloge+opgeslagen.")
    return see_other(f"/?athlete={aid}&tab=settings&msg=Onbekend+horloge-platform.")


@integrations_bp.post("/actions/garmin_key")
def garmin_key():
    _user, aid, _tab, err = _auth_action()
    if err is not None:
        return err
    svc = get_service()
    athlete = svc.db.get_athlete(aid)
    op = request.form.get("op") or "save"
    if not athlete:
        return see_other(f"/?athlete={aid}&tab=settings")
    if op == "remove":
        athlete.garmin_api_key = ""
        svc.db.upsert_athlete(athlete)
        checks.forget(svc.db, "garmin_read", aid)
        return see_other(f"/?athlete={aid}&tab=settings&msg=Garmin+API-key+verwijderd.")
    new_key = (request.form.get("garmin_api_key") or "").strip()
    if new_key:
        athlete.garmin_api_key = new_key[:512]
    if not athlete.garmin_api_key:
        return see_other(f"/?athlete={aid}&tab=settings&msg=Plak+eerst+je+Garmin+Personal+API+key.")
    try:
        info = svc.garmin.test_read(athlete)
    except (GarminError, requests.RequestException) as exc:
        msg = str(exc) if isinstance(exc, GarminError) else "Garmin niet bereikbaar of key ongeldig."
        return see_other(f"/?athlete={aid}&tab=settings&msg={quote_plus(msg)}")
    svc.db.upsert_athlete(athlete)
    checks.forget(svc.db, "garmin_read", aid)
    svc.db.log_sync("garmin", "ok", "Garmin API-sleutel gekoppeld.", aid)
    res = svc.sync_athlete(aid)
    msg = f"Garmin gekoppeld ({info}). {len(res['new_activities'])} nieuwe activiteiten ingeladen."
    return see_other(f"/?athlete={aid}&tab=settings&msg={quote_plus(msg)}")


@integrations_bp.post("/actions/garmin_push")
def garmin_push():
    _user, aid, _tab, err = _auth_action()
    if err is not None:
        return err
    svc = get_service()
    op = request.form.get("op") or ""
    athlete = svc.db.get_athlete(aid)
    if not athlete:
        return see_other(f"/?athlete={aid}&tab=settings")
    if op == "logout":
        svc.garmin.disconnect_push(aid)
        checks.forget(svc.db, "garmin_push", aid)
        return see_other(f"/?athlete={aid}&tab=settings&msg=Garmin+workout-push+ontkoppeld.")
    try:
        if op == "login":
            email = (request.form.get("garmin_email") or "").strip()
            password = request.form.get("garmin_password") or ""
            if not email or not password:
                return see_other(f"/?athlete={aid}&tab=settings&msg=Vul+je+Garmin+e-mail+en+wachtwoord+in.")
            status = svc.garmin.connect_push(athlete, email, password)
            del password
            checks.forget(svc.db, "garmin_push", aid)
            if status == "needs_mfa":
                return see_other(
                    f"/?athlete={aid}&tab=settings&msg=Garmin+stuurde+een+verificatiecode.+Vul+die+hieronder+in."
                )
        elif op == "mfa":
            svc.garmin.finish_mfa(athlete, request.form.get("garmin_mfa") or "")
            checks.forget(svc.db, "garmin_push", aid)
        elif op == "push_now":
            if not svc.garmin.push_configured(athlete):
                return see_other(f"/?athlete={aid}&tab=settings&msg=Log+eerst+in+bij+Garmin+om+trainingen+te+sturen.")
        else:
            return Response("Unknown op", status=400, mimetype="text/plain")
    except Exception as exc:
        log.warning("Garmin %s failed for %s: %s", op, aid, type(exc).__name__)
        name = type(exc).__name__
        hint = (
            "Inloggen+bij+Garmin+mislukt+(e-mail%2Fwachtwoord+of+code+onjuist)."
            if "Authentication" in name or "MFA" in name.upper()
            else "Garmin+weigert+de+login+tijdelijk+(te+veel+pogingen%3F).+Probeer+het+over+een+uur+opnieuw."
            if "TooManyRequests" in name or "429" in str(exc)
            else quote_plus(f"Garmin-koppeling mislukt: {str(exc)[:160]}")
        )
        return see_other(f"/?athlete={aid}&tab=settings&msg={hint}")

    svc.recalculate_plan(aid, fetch_weather=True, sync_external_calendar=False)
    last = svc.db.last_sync_log(aid, "watch_push") or {}
    lead = "Verstuurd." if op == "push_now" else "Garmin gekoppeld."
    provider = svc.watch.push_provider(athlete)
    if last.get("status") == "error":
        msg = f"{lead} Pushen mislukte: {str(last.get('message') or '')[:160]}"
    elif athlete.shadow_mode:
        msg = f"{lead} Je horloge is gepauzeerd: kies 'Hervat horloge' op het dashboard om trainingen te sturen."
    elif provider is None or provider.key != "garmin_connect":
        msg = f"{lead} Let op: je horloge-platform staat niet op Garmin, dus er wordt niet via Garmin Connect gepusht."
    elif last.get("status") == "skipped":
        msg = str(last.get("message") or "")[:160]  # nothing was sent: Garmin is limiting us
    else:
        msg = f"{lead} {str(last.get('message') or '')[:160]}"
    return see_other(f"/?athlete={aid}&tab=settings&msg={quote_plus(msg)}")


@integrations_bp.post("/actions/integrations")
def save_integrations():
    _user, aid, tab, err = _auth_action()
    if err is not None:
        return err
    svc = get_service()
    form = request.form
    try:
        athlete = svc.db.get_athlete(aid)
        if athlete:
            # Each settings page sends only its own fields; leave the others alone
            if "intervals_athlete_id" in form:
                athlete.intervals_athlete_id = form["intervals_athlete_id"].strip()
            new_icu_key = (form.get("intervals_api_key") or "").strip()
            if new_icu_key:
                athlete.intervals_api_key = new_icu_key
            if "external_calendar_ics_url" in form:
                athlete.external_calendar_ics_url = form["external_calendar_ics_url"].strip()
            if "telegram_chat_id" in form:
                athlete.telegram_chat_id = form["telegram_chat_id"].strip() or None
            svc.db.upsert_athlete(athlete)
            for field, key in (("intervals_athlete_id", "intervals"), ("external_calendar_ics_url", "calendar")):
                if field in form:
                    checks.forget(svc.db, key, aid)
            if "intervals_athlete_id" in form and svc.intervals.is_configured(athlete):
                res = svc.sync_athlete(aid)
                n_new = len(res["new_activities"])
                return see_other(
                    f"/?athlete={aid}&tab=plan&msg=Intervals.icu+gekoppeld!+{n_new}+runs+ingeladen+en+schema+gekalibreerd."
                )
        return see_other(f"/?athlete={aid}&tab=settings&msg=Koppelingen+opgeslagen!")
    except Exception as exc:
        log.warning("Action /actions/integrations failed for %s: %s", aid, exc)
        return see_other(f"/?athlete={aid}&tab={tab}&msg=Er+ging+iets+mis+bij+het+opslaan.+Probeer+het+opnieuw.")
