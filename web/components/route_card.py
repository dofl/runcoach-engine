"""Interactive Route Preview & RunGo Push widget for Dashboard, Calendar & Day Sheet."""

from __future__ import annotations

import json
from typing import Any

from models import Athlete, PlannedWorkout
from routing.geometry import haversine_m
from routing.service import RouteService
from web.components import esc
from web.icons import icon

_ROUTE_SVG = (
    "<svg width='15' height='15' viewBox='0 0 24 24' fill='none' stroke='currentColor' "
    "stroke-width='2.2' stroke-linecap='round' stroke-linejoin='round' aria-hidden='true'>"
    "<circle cx='6' cy='19' r='3'/><path d='M9 19h8.5a3.5 3.5 0 0 0 0-7h-11a3.5 3.5 0 0 1 0-7H15'/>"
    "<circle cx='18' cy='5' r='3'/></svg>"
)

_TURN_NL = {
    "left": "Linksaf",
    "right": "Rechtsaf",
    "slight left": "Flauw links",
    "slight right": "Flauw rechts",
    "sharp left": "Scherp links",
    "sharp right": "Scherp rechts",
    "straight": "Rechtdoor",
    "around": "Omkeren",
}


def serialize_route_for_ui(rt: dict[str, Any]) -> dict[str, Any]:
    """Return a compact JSON-safe route payload for the Leaflet frontend widget."""
    track = rt.get("track") or []
    m = rt.get("metrics") or {}
    raw_joint = m.get("joint") if isinstance(m.get("joint"), dict) else None
    raw_split = (
        int(raw_joint["split_track_index"])
        if raw_joint and raw_joint.get("split_track_index") is not None
        else None
    )

    step = max(1, len(track) // 240)
    idx_set = set(range(0, len(track), step))
    if track:
        idx_set.add(len(track) - 1)
        if raw_split is not None and 0 < raw_split < len(track) - 1:
            idx_set.add(raw_split)
    indices = sorted(idx_set)
    coords = [[round(float(track[i]["Lat"]), 5), round(float(track[i]["Lon"]), 5)] for i in indices]
    split_coord_index = indices.index(raw_split) if (raw_split is not None and raw_split in idx_set) else None

    wps = rt.get("waypoints") or []
    cues = [
        {
            "turn": _TURN_NL.get(str(w.get("Turn") or "").lower(), str(w.get("Turn") or "Afslag")),
            "street": str(w.get("Street1") or "").strip(),
            "dist_m": int(round(float(w.get("dist") or 0.0))),
            "joint_split": bool(w.get("joint_split")),
        }
        for w in wps
        if w.get("type") == "turn"
    ]
    joint_ui: dict[str, Any] | None = None
    if raw_joint:
        joint_ui = {
            "role": str(raw_joint.get("role") or ""),
            "mode": str(raw_joint.get("mode") or "figure8"),
            "partner_id": str(raw_joint.get("partner_id") or ""),
            "partner_name": str(raw_joint.get("partner_name") or ""),
            "partner_route_id": str(raw_joint.get("partner_route_id") or ""),
            "shared_distance_m": round(float(raw_joint.get("shared_distance_m") or 0.0), 1),
            "cooldown_distance_m": round(float(raw_joint.get("cooldown_distance_m") or 0.0), 1),
            "solo_distance_m": round(float(raw_joint.get("solo_distance_m") or 0.0), 1),
            "shared_compass_dir": str(raw_joint.get("shared_compass_dir") or ""),
            "solo_compass_dir": str(raw_joint.get("solo_compass_dir") or ""),
            "split_coord_index": split_coord_index,
        }
    return {
        "route_id": rt["route_id"],
        "label": rt["label"],
        "compass_dir": rt.get("compass_dir") or "",
        "distance_m": round(float(rt["distance_m"]), 1),
        "target_distance_m": round(float(rt["target_distance_m"]), 1),
        "elevation_gain_m": round(float(rt.get("elevation_gain_m") or 0.0), 1),
        "quality_score": round(float(rt.get("quality_score") or 0.0), 1),
        "costing": rt.get("costing") or "pedestrian",
        "start_name": rt.get("start_name") or "",
        "rungo_route_id": rt.get("rungo_route_id") or "",
        "rungo_url": rt.get("rungo_url") or "",
        "garmin_course_id": rt.get("garmin_course_id") or "",
        "garmin_course_url": rt.get("garmin_course_url") or "",
        "is_selected": bool(rt.get("is_selected")),
        "is_favorite": bool(rt.get("is_favorite")),
        "coords": coords,
        "cues": cues,
        "joint": joint_ui,
        "metrics": {
            "diff_pct": m.get("diff_pct", 0.0),
            "overlap_pct": m.get("overlap_pct", 0.0),
            "busy_road_pct": m.get("busy_road_pct", 0.0),
            "paved_pct": m.get("paved_pct", 100.0),
            "rural_pct": m.get("rural_pct", 0.0),
            "green_pct": m.get("green_pct", 0.0),
            "wood_pct": m.get("wood_pct", 0.0),
            "nature_pct": m.get("nature_pct", 0.0),
            "residential_pct": m.get("residential_pct", 0.0),
            "water_pct": m.get("water_pct"),
            "lit_pct": m.get("lit_pct"),
            "traffic_signals": m.get("traffic_signals", 0),
            "busy_crossings": m.get("busy_crossings", 0),
            "backend": m.get("backend") or "",
            "avg_leg_m": m.get("avg_leg_m", 0),
            "turns_per_km": m.get("turns_per_km", 0.0),
            "u_turns": m.get("u_turns", 0),
            "n_turns": len(cues),
        },
    }


def render_route_box(
    athlete: Athlete,
    workout: PlannedWorkout,
    routes: list[dict[str, Any]],
    *,
    rungo_enabled: bool = False,
    garmin_enabled: bool = False,
    compact: bool = False,
) -> str:
    """Render an interactive route generator + Leaflet map + RunGo push block."""
    aid = esc(athlete.athlete_id)
    d_iso = workout.scheduled_date.isoformat()
    km_target = workout.estimated_distance_m / 1000.0
    km_nl = f"{km_target:.1f}".replace(".", ",")

    presets = list(athlete.preferences.route_presets or [])
    default_start = athlete.preferences.route_start_name or athlete.weather_location or "Thuis"
    home = RouteService.resolve_start_location(athlete)
    # Keep the start of the existing routes selected, so "Nieuwe routes" doesn't jump back to the default
    cur = next((r for r in routes if r.get("is_selected")), routes[0] if routes else None)
    places = [("", home.lat, home.lon)] + [(str(p["name"]), float(p["lat"]), float(p["lon"])) for p in presets if p.get("name")]
    chosen_opt = ""
    selected = ""
    if cur:
        here = (float(cur["start_lat"]), float(cur["start_lon"]))
        known = next((name for name, lat, lon in places if haversine_m(here, (lat, lon)) < 30), None)
        if known is None:
            selected = "__chosen__"
            label = esc(cur.get("start_name") or "Gekozen plek")
            chosen_opt = (
                f"<option value='__chosen__' data-lat='{here[0]:.6f}' data-lon='{here[1]:.6f}' "
                f"data-name='{label}' selected>{label}</option>"
            )
        else:
            selected = known
    map_center = f"{float(cur['start_lat']):.5f},{float(cur['start_lon']):.5f}" if cur else f"{home.lat:.5f},{home.lon:.5f}"
    opts = [
        f"<option value=''{'' if selected else ' selected'}>{esc(default_start)}</option>",
        chosen_opt,
        "<option value='__other__'>Andere plek kiezen…</option>",
        "<option value='__current__'>Huidige locatie (GPS)</option>",
    ]
    seen_names = {default_start.strip().lower()}
    for p in presets:
        pname = str(p.get("name") or "").strip()
        if not pname or pname.lower() in seen_names:
            continue
        seen_names.add(pname.lower())
        sel = " selected" if pname == selected else ""
        opts.append(f"<option value='{esc(pname)}'{sel}>{esc(pname)}</option>")
    preset_opts = (
        "<select class='rc-route-select rc-route-preset' aria-label='Startlocatie'>"
        + "".join(opts)
        + "</select>"
    )

    dir_select = (
        "<select class='rc-route-select rc-route-dir' aria-label='Voorkeursrichting'>"
        "<option value=''>Auto</option>"
        "<option value='0'>Noord</option>"
        "<option value='90'>Oost</option>"
        "<option value='180'>Zuid</option>"
        "<option value='270'>West</option>"
        "</select>"
    )

    dark = (cur.get("metrics") or {}).get("dark") if cur else None
    if dark is None:
        dark = RouteService.expects_dark(athlete, workout.scheduled_date, home)
    light_select = (
        "<select class='rc-route-select rc-route-light' aria-label='Licht' "
        "title='In het donker mijdt de route onverlichte paden'>"
        f"<option value='0'{'' if dark else ' selected'}>Overdag</option>"
        f"<option value='1'{' selected' if dark else ''}>In het donker</option>"
        "</select>"
    )

    ui_routes = [serialize_route_for_ui(r) for r in routes]
    data_attr = esc(json.dumps(ui_routes, separators=(",", ":")))
    rungo_attr = "1" if rungo_enabled else "0"
    garmin_attr = "1" if garmin_enabled else "0"
    is_joint_workout = bool(
        (workout.title or "").strip().lower().startswith("samenloop met ")
        or any(bool(r.get("joint")) for r in ui_routes)
    )
    joint_attr = "1" if is_joint_workout else "0"
    title_lbl = "Samenlooproute" if is_joint_workout else "Hardlooproute"
    h_px = 195 if compact else 230

    stale = ""
    if cur and workout.status == "planned" and not RouteService.route_fits(cur, workout):
        stale = "Deze route past niet meer bij de afstand van je training. Kies 'Nieuwe routes'; je startplek blijft staan."

    return f"""
      <div class="rc-route-box" data-athlete-id="{aid}" data-date="{d_iso}" data-target-km="{km_target:.1f}" data-rungo="{rungo_attr}" data-garmin="{garmin_attr}" data-joint="{joint_attr}" data-center="{map_center}" data-routes="{data_attr}">
        <div class="rc-route-head">
          <div class="rc-route-title">
            <span class="rc-route-title-left"><span class="rc-route-ico">{_ROUTE_SVG}</span><strong>{title_lbl}</strong></span>
            <span class="rc-route-goal-pill tnum">Doel &ge; {km_nl} km</span>
          </div>
          <div class="rc-route-controls">
            {preset_opts}
            {dir_select}
            {light_select}
            <button type="button" class="btn btn-subtle btn-sm rc-btn-gen" title="Genereer 3 nieuwe routevoorstellen">
              {icon('refresh')} <span>{'Nieuwe routes' if routes else 'Maak route'}</span>
            </button>
          </div>
        </div>
        <div class="rc-start-picker" style="display:none">
          <div class="rc-start-search">
            <input type="text" enterkeyhint="search" class="rc-start-q" maxlength="140" placeholder="Zoek adres, park of parkeerplaats" aria-label="Startplek zoeken">
            <button type="button" class="btn btn-secondary btn-sm rc-start-find">Zoek</button>
          </div>
          <div class="rc-start-results"></div>
          <div class="rc-start-map"></div>
          <p class="rc-start-chosen">Zoek een plek of tik op de kaart.</p>
          <label class="rc-start-save"><input type="checkbox" class="rc-start-keep"> Bewaar deze plek voor later</label>
        </div>
        <div class="rc-route-body" {'style="display:none"' if not routes else ''}>
          <div class="rc-route-pills"></div>
          <div class="rc-route-map-wrap">
            <div class="rc-route-map" style="height:{h_px}px"></div>
            <div class="rc-joint-legend" style="display:none"></div>
          </div>
          <div class="rc-route-badges tnum"></div>
          <div class="rc-route-actions"></div>
          <details class="rc-cue-drawer">
            <summary class="rc-cue-summary"></summary>
            <ol class="rc-cue-list tnum"></ol>
          </details>
        </div>
        <div class="rc-route-status" {'' if stale else 'style="display:none"'}>{stale}</div>
      </div>"""
