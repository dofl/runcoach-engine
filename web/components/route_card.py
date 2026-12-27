"""Interactive Route Preview & RunGo Push widget for Dashboard, Calendar & Day Sheet."""

from __future__ import annotations

import json
from typing import Any

from models import Athlete, PlannedWorkout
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
    "around": "Omkeren",
}


def serialize_route_for_ui(rt: dict[str, Any]) -> dict[str, Any]:
    """Return a compact JSON-safe route payload for the Leaflet frontend widget."""
    track = rt.get("track") or []
    step = max(1, len(track) // 240)
    coords = [[round(float(p["Lat"]), 5), round(float(p["Lon"]), 5)] for p in track[::step]]
    if track and coords and coords[-1] != [round(float(track[-1]["Lat"]), 5), round(float(track[-1]["Lon"]), 5)]:
        coords.append([round(float(track[-1]["Lat"]), 5), round(float(track[-1]["Lon"]), 5)])

    wps = rt.get("waypoints") or []
    cues = [
        {
            "turn": _TURN_NL.get(str(w.get("Turn") or "").lower(), str(w.get("Turn") or "Afslag")),
            "street": str(w.get("Street1") or "").strip(),
            "dist_m": int(round(float(w.get("dist") or 0.0))),
        }
        for w in wps
        if w.get("type") == "turn"
    ]
    m = rt.get("metrics") or {}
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
        "metrics": {
            "diff_pct": m.get("diff_pct", 0.0),
            "overlap_pct": m.get("overlap_pct", 0.0),
            "busy_road_pct": m.get("busy_road_pct", 0.0),
            "paved_pct": m.get("paved_pct", 100.0),
            "rural_pct": m.get("rural_pct", 0.0),
            "residential_pct": m.get("residential_pct", 0.0),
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
    opts = [
        f"<option value='' selected>{esc(default_start)}</option>",
        "<option value='__current__'>Huidige locatie (GPS)</option>",
    ]
    seen_names = {default_start.strip().lower()}
    for p in presets:
        pname = str(p.get("name") or "").strip()
        if not pname or pname.lower() in seen_names:
            continue
        seen_names.add(pname.lower())
        opts.append(f"<option value='{esc(pname)}'>{esc(pname)}</option>")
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

    ui_routes = [serialize_route_for_ui(r) for r in routes]
    data_attr = esc(json.dumps(ui_routes, separators=(",", ":")))
    rungo_attr = "1" if rungo_enabled else "0"
    garmin_attr = "1" if garmin_enabled else "0"
    h_px = 195 if compact else 230

    return f"""
      <div class="rc-route-box" data-athlete-id="{aid}" data-date="{d_iso}" data-target-km="{km_target:.1f}" data-rungo="{rungo_attr}" data-garmin="{garmin_attr}" data-routes="{data_attr}">
        <div class="rc-route-head">
          <div class="rc-route-title">
            <span class="rc-route-title-left"><span class="rc-route-ico">{_ROUTE_SVG}</span><strong>Hardlooproute</strong></span>
            <span class="rc-route-goal-pill tnum">Doel &ge; {km_nl} km</span>
          </div>
          <div class="rc-route-controls">
            {preset_opts}
            {dir_select}
            <button type="button" class="btn btn-subtle btn-sm rc-btn-gen" title="Genereer 3 nieuwe routevoorstellen">
              {icon('refresh')} <span>{'Nieuwe routes' if routes else 'Maak route'}</span>
            </button>
          </div>
        </div>
        <div class="rc-route-body" {'style="display:none"' if not routes else ''}>
          <div class="rc-route-pills"></div>
          <div class="rc-route-map-wrap">
            <div class="rc-route-map" style="height:{h_px}px"></div>
          </div>
          <div class="rc-route-badges tnum"></div>
          <div class="rc-route-actions"></div>
          <details class="rc-cue-drawer">
            <summary class="rc-cue-summary"></summary>
            <ol class="rc-cue-list tnum"></ol>
          </details>
        </div>
        <div class="rc-route-status" style="display:none"></div>
      </div>"""
