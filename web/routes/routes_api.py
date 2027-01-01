"""Dedicated REST API Blueprint for automated running routes & pluggable exporters."""

from __future__ import annotations

import json
import logging
import re
from datetime import date

import requests
from flask import Blueprint, Response, request

from web.components.route_card import serialize_route_for_ui
from web.state import can_access_athlete, current_user, get_service

log = logging.getLogger("runcoach.web.routes_api")
routes_api_bp = Blueprint("routes_api", __name__)


def _json_response(payload: dict, status: int = 200) -> Response:
    return Response(
        json.dumps(payload, default=str).encode("utf-8"),
        status=status,
        content_type="application/json; charset=utf-8",
    )


def _parse_route_post():
    user = current_user()
    if not user:
        return None, None, "", _json_response({"error": "unauthorized"}, 401)
    raw = request.get_data(as_text=True) or ""
    try:
        body = json.loads(raw) if raw.strip() else {}
    except Exception:
        return None, None, "", _json_response({"error": "invalid_json"}, 400)
    if not isinstance(body, dict):
        return None, None, "", _json_response({"error": "invalid_json"}, 400)
    aid = str(body.get("athlete_id") or user["athlete_id"]).strip()
    if not can_access_athlete(user, aid):
        return None, None, "", _json_response({"error": "forbidden"}, 403)
    return user, body, aid, None


@routes_api_bp.get("/tiles/<int:z>/<int:x>/<int:y>.png")
def map_tile(z: int, x: int, y: int):
    """Background map image for logged-in users, so the map doesn't depend on the browser's Referer settings."""
    if not current_user():
        return Response(status=401)
    svc = get_service()
    referer = (svc.settings.public_base_url or request.host_url).rstrip("/") + "/"
    body = svc.routing.tiles.get(z, x, y, referer=referer)
    if body is None:
        return Response(status=404)
    return Response(body, content_type="image/png", headers={"Cache-Control": "private, max-age=86400"})


@routes_api_bp.get("/api/athletes/<athlete_id>/routes/exporters")
def api_route_exporters(athlete_id: str):
    """List route exporters available for this athlete (GPX, TCX, optional RunGo)."""
    user = current_user()
    if not user:
        return _json_response({"error": "unauthorized"}, 401)
    if not can_access_athlete(user, athlete_id):
        return _json_response({"error": "forbidden"}, 403)
    svc = get_service()
    athlete = svc.db.get_athlete(athlete_id)
    if not athlete:
        return _json_response({"error": "not_found"}, 404)
    exps = svc.routing.available_exporters(athlete)
    return _json_response({
        "ok": True,
        "exporters": [
            {
                "key": e.key,
                "label": e.label,
                "supports_push": e.supports_push,
                "file_extension": e.file_extension,
            }
            for e in exps
        ],
    })


@routes_api_bp.get("/api/athletes/<athlete_id>/routes/<date_str>")
def api_list_workout_routes(athlete_id: str, date_str: str):
    user = current_user()
    if not user:
        return _json_response({"error": "unauthorized"}, 401)
    if not can_access_athlete(user, athlete_id):
        return _json_response({"error": "forbidden"}, 403)
    try:
        d = date.fromisoformat(date_str)
    except ValueError:
        return _json_response({"error": "invalid_date"}, 400)
    svc = get_service()
    athlete = svc.db.get_athlete(athlete_id)
    routes = svc.db.list_workout_routes(athlete_id, d)
    return _json_response({
        "ok": True,
        "rungo_enabled": bool(athlete and svc.routing.is_rungo_enabled_for(athlete)),
        "garmin_enabled": bool(athlete and svc.routing.is_garmin_enabled_for(athlete)),
        "routes": [serialize_route_for_ui(r) for r in routes],
    })


@routes_api_bp.get("/api/athletes/<athlete_id>/routes/<date_str>/route.<ext>")
def api_download_route_file(athlete_id: str, date_str: str, ext: str):
    """Download the selected workout route in GPX 1.1 (`.gpx`) or Garmin Course TCX (`.tcx`)."""
    user = current_user()
    if not user:
        return _json_response({"error": "unauthorized"}, 401)
    if not can_access_athlete(user, athlete_id):
        return _json_response({"error": "forbidden"}, 403)
    fmt = ext.strip().lower()
    if fmt not in ("gpx", "tcx"):
        return Response("Unsupported format", status=404, mimetype="text/plain")
    try:
        d = date.fromisoformat(date_str)
    except ValueError:
        return Response("Invalid date", status=400, mimetype="text/plain")
    svc = get_service()
    route_id = (request.args.get("route_id") or "").strip() or None
    try:
        data, ctype, fname = svc.routing.export_file(athlete_id, d, fmt, route_id=route_id)
    except ValueError:
        return Response("Route not found", status=404, mimetype="text/plain")
    return Response(
        data,
        status=200,
        content_type=ctype,
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


@routes_api_bp.post("/api/routes/generate")
def api_generate_routes():
    _user, body, aid, err = _parse_route_post()
    if err is not None:
        return err
    raw_date = str(body.get("date") or "").strip()
    try:
        d = date.fromisoformat(raw_date)
    except ValueError:
        return _json_response({"error": "invalid_date"}, 400)
    preset = str(body.get("preset") or "").strip()

    def number(key: str) -> float | None:
        raw = body.get(key)
        return float(raw) if raw is not None and str(raw).strip() != "" else None

    try:
        bearing, dist_m = number("preferred_bearing"), number("distance_m")
        start_lat, start_lon = number("start_lat"), number("start_lon")
    except (TypeError, ValueError):
        return _json_response({"error": "invalid_number"}, 400)
    if start_lat is not None and start_lon is not None:
        if not (-90.0 <= start_lat <= 90.0 and -180.0 <= start_lon <= 180.0):
            return _json_response({"error": "invalid_coordinates"}, 400)
    start_name = str(body.get("start_name") or "").strip()[:80]
    svc = get_service()
    athlete = svc.db.get_athlete(aid)
    # Generating removes the sent routes (on a joint day the partner's too): note first where they were
    partner_id = svc.db.get_joint_partner_for_date(aid, d)
    runners = [athlete, svc.db.get_athlete(partner_id) if partner_id else None]
    pushed = {a.athlete_id: svc.routing.pushed_exporters(a, d) for a in runners if a}
    try:
        routes = svc.routing.generate_for_workout(
            aid,
            d,
            count=3,
            preset_name=preset,
            preferred_bearing=bearing,
            distance_override_m=dist_m,
            start_lat=start_lat,
            start_lon=start_lon,
            start_name=start_name,
            dark=body["dark"] if isinstance(body.get("dark"), bool) else None,
        )
    except Exception as exc:
        log.warning("Route generation failed for %s on %s: %s", aid, raw_date, exc)
        return _json_response({"error": str(exc)}, 400)
    if athlete and body.get("save_start") is True and start_lat is not None and start_lon is not None and start_name:
        others = [
            x for x in (athlete.preferences.route_presets or [])
            if str(x.get("name") or "").strip().lower() != start_name.lower()
        ]
        athlete = svc.db.get_athlete(aid) or athlete
        athlete.preferences.route_presets = (
            others + [{"name": start_name, "lat": round(start_lat, 6), "lon": round(start_lon, 6)}]
        )[-8:]
        svc.db.upsert_athlete(athlete)
    if routes and any(pushed.values()):
        for runner_id, keys in pushed.items():
            svc.routing.replace_pushed_route(runner_id, d, keys)
        routes = svc.db.list_workout_routes(aid, d)
    return _json_response({
        "ok": True,
        "rungo_enabled": bool(athlete and svc.routing.is_rungo_enabled_for(athlete)),
        "garmin_enabled": bool(athlete and svc.routing.is_garmin_enabled_for(athlete)),
        "routes": [serialize_route_for_ui(r) for r in routes],
    })


@routes_api_bp.post("/api/routes/select")
def api_select_route():
    _user, body, aid, err = _parse_route_post()
    if err is not None:
        return err
    raw_date = str(body.get("date") or "").strip()
    route_id = str(body.get("route_id") or "").strip()
    try:
        d = date.fromisoformat(raw_date)
    except ValueError:
        return _json_response({"error": "invalid_date"}, 400)
    if not route_id:
        return _json_response({"error": "missing_route_id"}, 400)
    svc = get_service()
    athlete = svc.db.get_athlete(aid)
    was_pushed = bool(athlete and svc.routing.is_auto_pushed(athlete, d))
    rt = svc.routing.select_route(aid, d, route_id)
    if not rt:
        return _json_response({"error": "not_found"}, 404)
    if was_pushed:
        svc.routing.replace_pushed_route(aid, d)
    routes = svc.db.list_workout_routes(aid, d)
    return _json_response({
        "ok": True,
        "rungo_enabled": bool(athlete and svc.routing.is_rungo_enabled_for(athlete)),
        "garmin_enabled": bool(athlete and svc.routing.is_garmin_enabled_for(athlete)),
        "routes": [serialize_route_for_ui(r) for r in routes],
    })


@routes_api_bp.post("/api/routes/favorite")
def api_toggle_route_favorite():
    _user, body, aid, err = _parse_route_post()
    if err is not None:
        return err
    raw_date = str(body.get("date") or "").strip()
    route_id = str(body.get("route_id") or "").strip()
    try:
        d = date.fromisoformat(raw_date)
    except ValueError:
        return _json_response({"error": "invalid_date"}, 400)
    if not route_id:
        return _json_response({"error": "missing_route_id"}, 400)
    svc = get_service()
    athlete = svc.db.get_athlete(aid)
    rt = svc.db.get_workout_route(route_id)
    if not rt or rt["athlete_id"] != aid:
        return _json_response({"error": "not_found"}, 404)
    is_fav = svc.db.toggle_workout_route_favorite(route_id)
    routes = svc.db.list_workout_routes(aid, d)
    return _json_response({
        "ok": True,
        "is_favorite": is_fav,
        "rungo_enabled": bool(athlete and svc.routing.is_rungo_enabled_for(athlete)),
        "garmin_enabled": bool(athlete and svc.routing.is_garmin_enabled_for(athlete)),
        "routes": [serialize_route_for_ui(r) for r in routes],
    })


@routes_api_bp.post("/api/routes/push")
@routes_api_bp.post("/api/routes/push-rungo")
def api_push_route():
    """Push the selected route to a pluggable push-capable exporter (default: `rungo`)."""
    _user, body, aid, err = _parse_route_post()
    if err is not None:
        return err
    raw_date = str(body.get("date") or "").strip()
    route_id = str(body.get("route_id") or "").strip() or None
    exporter = str(body.get("exporter") or "rungo").strip().lower()
    try:
        d = date.fromisoformat(raw_date)
    except ValueError:
        return _json_response({"error": "invalid_date"}, 400)
    svc = get_service()
    athlete = svc.db.get_athlete(aid)
    try:
        pushed = svc.routing.push_route(aid, d, exporter_key=exporter, route_id=route_id)
    except Exception as exc:
        log.warning("Route push (%s) failed for %s on %s: %s", exporter, aid, raw_date, exc)
        return _json_response({"error": str(exc)}, 400)
    routes = svc.db.list_workout_routes(aid, d)
    return _json_response({
        "ok": True,
        "exporter": exporter,
        "warning": pushed.get("watch_warning") or "",
        "rungo_url": pushed.get("rungo_url") or "",
        "rungo_route_id": pushed.get("rungo_route_id") or "",
        "garmin_course_url": pushed.get("garmin_course_url") or "",
        "garmin_course_id": pushed.get("garmin_course_id") or "",
        "rungo_enabled": bool(athlete and svc.routing.is_rungo_enabled_for(athlete)),
        "garmin_enabled": bool(athlete and svc.routing.is_garmin_enabled_for(athlete)),
        "routes": [serialize_route_for_ui(r) for r in routes],
    })


@routes_api_bp.get("/api/routes/geocode")
def api_geocode():
    """Search a start place by name or address, or as 'lat, lon'. Returns up to 5 matches, nearby ones first."""
    user = current_user()
    if not user:
        return _json_response({"error": "unauthorized"}, 401)
    q = (request.args.get("q") or "").strip()[:140]
    if len(q) < 3:
        return _json_response({"error": "Vul minstens 3 tekens in."}, 400)
    m = re.fullmatch(r"(-?\d{1,2}(?:\.\d+)?)\s*[,;]\s*(-?\d{1,3}(?:\.\d+)?)", q)
    if m and abs(float(m[1])) <= 90 and abs(float(m[2])) <= 180:
        return _json_response({"ok": True, "results": [{"name": "Gekozen plek", "detail": q, "lat": float(m[1]), "lon": float(m[2])}]})
    params = {"q": q, "format": "jsonv2", "limit": 5, "addressdetails": 1, "accept-language": "nl"}
    athlete = get_service().db.get_athlete(user["athlete_id"])
    if athlete:
        # Prefer matches in the region; rounded, so the home address isn't sent along
        lat, lon = round(athlete.weather_lat * 2) / 2, round(athlete.weather_lon * 2) / 2
        params["viewbox"] = f"{lon - 0.75},{lat + 0.5},{lon + 0.75},{lat - 0.5}"
    try:
        resp = requests.get(
            "https://nominatim.openstreetmap.org/search",
            params=params,
            headers={"User-Agent": "RunCoach/1.0 (+self-hosted-adaptive-running-coach)"},
            timeout=8,
        )
        resp.raise_for_status()
        rows = resp.json() or []
    except Exception as exc:
        log.warning("Place search failed: %s", exc)
        return _json_response({"error": "Zoeken lukt nu niet. Tik de plek aan op de kaart."}, 502)
    results = []
    for r in rows:
        parts = [x.strip() for x in str(r.get("display_name") or "").split(",") if x.strip()]
        addr = r.get("address") or {}
        road = " ".join(x for x in (addr.get("road"), addr.get("house_number")) if x)
        town = addr.get("city") or addr.get("town") or addr.get("village") or addr.get("municipality") or ""
        name = str(r.get("name") or road or (parts[0] if parts else q))
        if road and name == addr.get("road"):
            name = road
        detail = ", ".join(x for x in (road, town) if x and x != name) or ", ".join(parts[1:3])
        results.append({"name": name[:60], "detail": detail[:100], "lat": float(r["lat"]), "lon": float(r["lon"])})
    return _json_response({"ok": True, "results": results})


@routes_api_bp.get("/api/routes/reverse-geocode")
def api_reverse_geocode():
    """Resolve GPS lat/lon to a friendly Dutch place/street label (best effort)."""
    user = current_user()
    if not user:
        return _json_response({"error": "unauthorized"}, 401)
    try:
        lat = float((request.args.get("lat") or "").replace(",", "."))
        lon = float((request.args.get("lon") or "").replace(",", "."))
        if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            raise ValueError("out of range")
    except ValueError:
        return _json_response({"error": "invalid_coordinates"}, 400)
    label = "Huidige locatie"
    try:
        resp = requests.get(
            "https://nominatim.openstreetmap.org/reverse",
            params={"lat": f"{lat:.6f}", "lon": f"{lon:.6f}", "format": "jsonv2", "zoom": 16},
            headers={"User-Agent": "RunCoach/1.0 (+self-hosted-adaptive-running-coach)"},
            timeout=4,
        )
        if resp.status_code == 200:
            addr = (resp.json() or {}).get("address") or {}
            town = (
                addr.get("city")
                or addr.get("town")
                or addr.get("village")
                or addr.get("municipality")
                or addr.get("suburb")
                or ""
            )
            road = addr.get("road") or ""
            if town and road:
                label = f"{town} ({road})"[:60]
            elif town:
                label = str(town)[:60]
            elif road:
                label = str(road)[:60]
    except Exception:
        pass
    return _json_response({"ok": True, "name": label, "lat": round(lat, 6), "lon": round(lon, 6)})
