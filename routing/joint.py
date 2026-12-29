"""Joint Run ("Samenloopdag") route stitching & solo-extension matching.

On a Joint Run day, two athletes run together from the same start location:
- The shorter runner (e.g. 5.3 km) runs the clean shared loop (`shared_route`).
- The longer runner (e.g. 9.2 km) runs the EXACT same shared loop first (starting
  and returning together at the start/home point), and then immediately continues
  into a non-overlapping solo extension loop (`solo_route`) to complete their full
  planned distance in a single continuous figure-8 route.

Both routes remain 100% compatible with GPX, Garmin TCX/Courses, and RunGo turn-by-turn
voice navigation (monotonically increasing distances, valid turn waypoints, and an
explicit transition cue at the shared/solo split point).
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from routing.geometry import (
    compute_geometry_metrics,
    cumulative_distances_m,
    detect_spurs_and_reversals,
    encode_polyline5,
    haversine_m,
    initial_bearing_deg,
    signed_turn_angle_deg,
    track_bearing_around,
    track_similarity,
)
from routing.models import GeneratedRoute
from routing.valhalla import _smooth_waypoint_chicanes

# Minimum remaining distance required before adding a dedicated second solo loop.
# Below this threshold both athletes simply share the exact same loop.
MIN_SOLO_EXTENSION_M = 1200.0


def _route_pts(route: GeneratedRoute) -> list[tuple[float, float]]:
    return [(float(p["Lat"]), float(p["Lon"])) for p in route.track]


def _classify_transition_turn(angle_deg: float) -> tuple[str, bool]:
    """Classify the geometric turn angle at the shared -> solo transition point."""
    a = abs(angle_deg)
    if a < 22.0:
        return "straight", True
    if a >= 145.0:
        return "around", False
    if angle_deg <= -110.0:
        return "sharp left", False
    if angle_deg <= -42.0:
        return "left", False
    if angle_deg < 0.0:
        return "slight left", False
    if angle_deg >= 110.0:
        return "sharp right", False
    if angle_deg >= 42.0:
        return "right", False
    return "slight right", False


def _first_solo_street(solo_route: GeneratedRoute) -> str:
    """Return the first named street near the start of the solo loop, if any."""
    for wp in solo_route.waypoints:
        if wp.get("type") != "turn":
            continue
        if float(wp.get("dist") or 0.0) <= 350.0:
            st = str(wp.get("Street1") or "").strip()
            if st:
                return st
    return ""


def score_solo_extension(
    shared_route: GeneratedRoute,
    solo_route: GeneratedRoute,
    target_total_m: float,
) -> float:
    """Score how well `solo_route` pairs as a figure-8 continuation after `shared_route`."""
    total_m = shared_route.distance_m + solo_route.distance_m
    target = max(1000.0, float(target_total_m))
    ratio = total_m / target

    # 1. Total distance accuracy (prefer slightly >= target, matching core asymmetric bias)
    if ratio < 0.94:
        dist_score = -40.0 - (0.94 - ratio) * 180.0
    elif ratio < 1.0:
        dist_score = -14.0 - (1.0 - ratio) * 160.0
    elif ratio <= 1.065:
        dist_score = 22.0 - abs(ratio - 1.028) * 140.0
    elif ratio <= 1.12:
        dist_score = 12.0 - (ratio - 1.065) * 180.0
    else:
        dist_score = -10.0 - (ratio - 1.12) * 200.0

    # 2. Anti-overlap with shared loop (prefer exploring a fresh direction for the solo loop!)
    sh_pts = _route_pts(shared_route)
    so_pts = _route_pts(solo_route)
    sim = track_similarity(sh_pts, so_pts)
    if sim <= 0.12:
        overlap_score = 22.0
    elif sim <= 0.25:
        overlap_score = 12.0 - (sim - 0.12) * 65.0
    elif sim <= 0.45:
        overlap_score = -10.0 - (sim - 0.25) * 125.0
    else:
        overlap_score = -50.0 - (sim - 0.45) * 120.0

    # 3. Compass separation bonus (different side of town feels much nicer than repeating direction)
    ang_sep = abs(((solo_route.bearing_deg - shared_route.bearing_deg + 540.0) % 360.0) - 180.0)
    if ang_sep >= 90.0:
        sep_score = 16.0
    elif ang_sep >= 55.0:
        sep_score = 8.0
    elif ang_sep >= 30.0:
        sep_score = -4.0
    else:
        sep_score = -18.0

    # 4. Smooth transition at the start/home junction (gentle tie-breaker against 180° U-turn)
    join_score = 0.0
    if len(sh_pts) >= 4 and len(so_pts) >= 4:
        sh_cum = cumulative_distances_m(sh_pts)
        b_in, _ = track_bearing_around(sh_pts, sh_cum, len(sh_pts) - 1, window_m=30.0)
        so_cum = cumulative_distances_m(so_pts)
        _, b_out = track_bearing_around(so_pts, so_cum, 0, window_m=30.0)
        join_turn = abs(signed_turn_angle_deg(b_in, b_out))
        if join_turn >= 155.0:
            join_score = -5.0
        elif join_turn <= 105.0:
            join_score = 3.0

    # 5. Intrinsic route quality of the solo loop (rural %, low busy roads, smooth turns)
    return round(solo_route.quality_score * 0.65 + dist_score + overlap_score + sep_score + join_score, 2)


def pick_best_solo_extension(
    shared_route: GeneratedRoute,
    solo_candidates: list[GeneratedRoute],
    target_total_m: float,
) -> GeneratedRoute | None:
    """Choose the best non-overlapping solo continuation loop for `shared_route`."""
    if not solo_candidates:
        return None
    best = max(
        solo_candidates,
        key=lambda cand: score_solo_extension(shared_route, cand, target_total_m),
    )
    return best


def _steps_distance_m(steps: list[Any], fallback_pace_sec: float = 420.0) -> float:
    """Estimate pace-weighted distance (m) of WorkoutStep objects (duck-typed for tests)."""
    tot = 0.0
    for s in steps:
        subs = getattr(s, "substeps", None) or []
        rep = max(1, int(getattr(s, "repeat", 1) or 1))
        if subs:
            tot += rep * _steps_distance_m(subs, fallback_pace_sec=fallback_pace_sec)
            continue
        dur = max(0, int(s.total_duration_sec()))
        if dur <= 0:
            continue
        pf = getattr(s, "pace_fast_sec", None)
        ps = getattr(s, "pace_slow_sec", None)
        if pf and ps:
            pace = (float(pf) + float(ps)) / 2.0
        elif pf:
            pace = float(pf)
        else:
            pace = fallback_pace_sec
        tot += (dur / max(180.0, pace)) * 1000.0
    return tot


def estimate_shared_portion_m(
    short_workout: Any,
    long_workout: Any,
    shared_route_distance_m: float,
) -> float:
    """Estimate how far the two athletes run together before the longer runner branches off.

    Uses pace-weighted step distances (accurate even for Progression / Sub-Threshold
    intervals where the main block is faster than the trailing cooldown). When the
    longer runner runs 100% of the shorter runner's workout including cooldown (Case 2),
    returns `shared_route_distance_m` so routing uses figure-8 at Start/Home.
    """
    d_sh = max(500.0, float(shared_route_distance_m))
    short_steps = getattr(short_workout, "steps", None) or []
    long_steps = getattr(long_workout, "steps", None) or []
    short_tot_sec = max(1, int(getattr(short_workout, "total_duration_sec", 0) or 0))
    if short_steps and long_steps:
        shared_steps: list[Any] = []
        shared_sec = 0
        found_solo = False
        for s in long_steps:
            lbl = str(getattr(s, "label", "") or "").lower()
            if "solo" in lbl:
                found_solo = True
                break
            shared_steps.append(s)
            shared_sec += int(s.total_duration_sec())
        if found_solo and shared_sec > 0:
            if shared_sec >= short_tot_sec - 30:
                return d_sh
            sh_dist = _steps_distance_m(shared_steps)
            full_dist = _steps_distance_m(short_steps)
            if sh_dist > 0 and full_dist > 0:
                frac = sh_dist / full_dist
            else:
                frac = shared_sec / float(short_tot_sec)
            return d_sh * max(0.65, min(0.90, frac))
    # Default: split ~600m before home (typical 4-5 min partner cooldown)
    return max(d_sh * 0.65, min(d_sh * 0.88, d_sh - 600.0))


def find_branch_split_point(
    shared_route: GeneratedRoute,
    target_split_m: float,
) -> tuple[int, tuple[float, float], float, float]:
    """Locate the ideal split point `P_split` on `shared_route` before returning home.

    Returns ``(split_index, (lat, lon), actual_split_dist_m, incoming_bearing_deg)``.
    Prefers snapping to an existing intersection/turn waypoint within ±180 m of
    `target_split_m` (while staying >= 220 m away from home) so the split happens at
    a memorable, natural corner instead of mid-straight.
    """
    pts = _route_pts(shared_route)
    if len(pts) < 6:
        return len(pts) - 1, pts[-1], shared_route.distance_m, shared_route.bearing_deg
    cum = cumulative_distances_m(pts)
    total_m = cum[-1]
    home = pts[0]
    min_m = total_m * 0.62
    max_m = total_m * 0.90
    desired_m = max(min_m, min(max_m, float(target_split_m)))

    # Prefer a nearby real turn/intersection within ±180m of desired_m
    best_wp_idx: int | None = None
    best_wp_err = 185.0
    for wp in shared_route.waypoints:
        if wp.get("type") != "turn":
            continue
        idx_w = int(wp.get("trackIndex", -1))
        if not (2 <= idx_w < len(pts) - 2):
            continue
        d_w = float(cum[idx_w])
        if not (min_m <= d_w <= max_m):
            continue
        if haversine_m(pts[idx_w], home) < 220.0:
            continue
        err = abs(d_w - desired_m)
        if err < best_wp_err:
            best_wp_err = err
            best_wp_idx = idx_w

    if best_wp_idx is not None:
        best_idx = best_wp_idx
    else:
        best_idx = min(range(2, len(pts) - 2), key=lambda i: abs(cum[i] - desired_m))
        if haversine_m(pts[best_idx], home) < 220.0:
            for i in range(best_idx, max(2, int(len(pts) * 0.55)), -1):
                if haversine_m(pts[i], home) >= 220.0:
                    best_idx = i
                    break

    b_in, _ = track_bearing_around(pts, cum, best_idx, window_m=30.0)
    return best_idx, pts[best_idx], float(cum[best_idx]), b_in


def stitch_joint_route(
    shared_route: GeneratedRoute,
    solo_route: GeneratedRoute,
    *,
    short_athlete_name: str,
    long_target_distance_m: float,
    split_index_on_shared: int | None = None,
) -> GeneratedRoute:
    """Stitch `shared_route[:split+1]` + `solo_route` into one continuous GeneratedRoute.

    Supports both:
    - **Branch-out mode** (`split_index_on_shared` < len(shared_route.track) - 1): the longer
      runner runs `Start -> P_split` together with their partner, then branches directly off
      onto `solo_route` (`P_split -> buitengebied -> Home`) — never passing home twice!
    - **Figure-8 fallback** (`split_index_on_shared is None` or end of shared loop): returns
      to start first, then runs a second loop.
    """
    full_sh_track = deepcopy(shared_route.track)
    so_track = deepcopy(solo_route.track)
    if not full_sh_track or not so_track:
        raise ValueError("Kan geen samenlooproute koppelen zonder GPS-track.")

    is_branch = (
        split_index_on_shared is not None
        and 2 <= split_index_on_shared < len(full_sh_track) - 1
    )
    sh_track = full_sh_track[: split_index_on_shared + 1] if is_branch else full_sh_track

    # Deduplicate exact/near-identical junction point between shared split & solo start
    junction_gap = haversine_m(
        (float(sh_track[-1]["Lat"]), float(sh_track[-1]["Lon"])),
        (float(so_track[0]["Lat"]), float(so_track[0]["Lon"])),
    )
    split_track_index = len(sh_track) - 1
    if junction_gap <= 6.0:
        combined_track = sh_track + so_track[1:]
        solo_index_offset = split_track_index
    else:
        combined_track = sh_track + so_track
        solo_index_offset = len(sh_track)

    combined_pts = [(float(p["Lat"]), float(p["Lon"])) for p in combined_track]
    combined_cum = cumulative_distances_m(combined_pts)
    shared_dist_m = float(combined_cum[split_track_index])
    total_dist_m = float(combined_cum[-1])
    solo_dist_m = max(0.0, total_dist_m - shared_dist_m)

    # Build stitched turn-by-turn waypoints (only shared cues strictly before P_split)
    stitched_wps: list[dict[str, Any]] = []
    for wp in shared_route.waypoints:
        if wp.get("type") == "end":
            continue
        if is_branch and wp.get("type") == "turn":
            if int(wp.get("trackIndex", 0)) >= split_track_index or float(wp.get("dist") or 0.0) >= shared_dist_m - 25.0:
                continue
        stitched_wps.append(deepcopy(wp))

    # Ensure start waypoint exists
    if not stitched_wps:
        stitched_wps.append({
            "type": "start",
            "dist": 0.0,
            "trackIndex": 0,
            "wLat": round(combined_pts[0][0], 6),
            "wLon": round(combined_pts[0][1], 6),
            "angle": 0,
            "heading": 0,
            "continue": False,
        })

    # Compute transition turn cue right at the shared -> solo junction
    b_in, _ = track_bearing_around(combined_pts, combined_cum, split_track_index, window_m=30.0)
    _, b_out = track_bearing_around(combined_pts, combined_cum, split_track_index, window_m=30.0)
    join_ang = signed_turn_angle_deg(b_in, b_out)
    turn_str, is_cont = _classify_transition_turn(join_ang)
    solo_street = _first_solo_street(solo_route)
    split_street = f"{solo_street} (solo vervolg)" if solo_street else "Solo vervolg"
    split_pt = combined_pts[split_track_index]

    stitched_wps.append({
        "type": "turn",
        "Turn": turn_str,
        "Street1": split_street,
        "Street2": split_street,
        "dist": round(shared_dist_m, 2),
        "trackIndex": split_track_index,
        "wLat": round(split_pt[0], 6),
        "wLon": round(split_pt[1], 6),
        "angle": round(join_ang, 2),
        "heading": round(b_out, 2),
        "continue": is_cont,
        "joint_split": True,
    })

    # Append solo-loop turn waypoints shifted by shared_dist_m & solo_index_offset
    for wp in solo_route.waypoints:
        if wp.get("type") != "turn":
            continue
        local_dist = float(wp.get("dist") or 0.0)
        if local_dist < 28.0:
            # Skip redundant micro-cue immediately overlapping the junction cue
            continue
        new_wp = deepcopy(wp)
        new_idx = min(len(combined_track) - 1, int(wp.get("trackIndex", 0)) + solo_index_offset)
        new_wp["trackIndex"] = new_idx
        new_wp["dist"] = round(float(combined_cum[new_idx]), 2)
        stitched_wps.append(new_wp)

    stitched_wps.append({
        "type": "end",
        "dist": round(total_dist_m, 2),
        "trackIndex": len(combined_track) - 1,
        "wLat": round(combined_pts[-1][0], 6),
        "wLon": round(combined_pts[-1][1], 6),
        "angle": 0,
        "heading": 0,
        "continue": False,
    })
    stitched_wps = _smooth_waypoint_chicanes(stitched_wps, combined_pts, combined_cum)

    # Combine road/quality metrics weighted by segment length & audit REAL stitched geometry
    w_sh = max(1.0, shared_dist_m)
    w_so = max(1.0, solo_dist_m)
    w_tot = w_sh + w_so
    m_sh = shared_route.metrics or {}
    m_so = solo_route.metrics or {}

    def _wavg(key: str, default: float = 0.0) -> float:
        return round(
            (float(m_sh.get(key, default)) * w_sh + float(m_so.get(key, default)) * w_so) / w_tot,
            1,
        )

    real_geom = compute_geometry_metrics(combined_pts)
    real_spurs = detect_spurs_and_reversals(combined_pts, stitched_wps)
    n_turns = sum(1 for w in stitched_wps if w.get("type") == "turn")
    target_m = max(1000.0, float(long_target_distance_m))
    diff_pct = round(((total_dist_m - target_m) / target_m) * 100.0, 1)
    # Re-evaluate total distance score fairly on the stitched total & penalize real stitched spurs/overlap
    solo_base_q = float(solo_route.quality_score)
    solo_diff = abs(float(m_so.get("diff_pct", 0.0)))
    if solo_diff > 7.0 and -1.0 <= diff_pct <= 8.5:
        solo_base_q = min(92.0, solo_base_q + min(18.0, (solo_diff - 5.0) * 1.4))
    raw_combined = (shared_route.quality_score * w_sh + solo_base_q * w_so) / w_tot
    if diff_pct < -1.5:
        raw_combined -= min(22.0, (-1.5 - diff_pct) * 3.5)
    elif diff_pct > 8.5:
        raw_combined -= min(18.0, (diff_pct - 8.5) * 2.5)
    if real_spurs["mid_overlap_m"] > 125:
        raw_combined -= min(18.0, (real_spurs["mid_overlap_m"] - 125) * 0.06)
    if real_spurs["wp_reversals"] > 0:
        raw_combined -= real_spurs["wp_reversals"] * 12.0
    combined_score = round(min(99.0, max(10.0, raw_combined)), 1)
    sh_dir = shared_route.compass_dir or "Start"
    so_dir = solo_route.compass_dir or "Vervolg"
    km_str = f"{total_dist_m / 1000.0:.1f}".replace(".", ",")
    if sh_dir.lower() != so_dir.lower():
        label = f"{sh_dir} + {so_dir} · {km_str} km"
        compass = f"{sh_dir}+{so_dir}"
    else:
        label = f"{sh_dir} (2 lussen) · {km_str} km"
        compass = sh_dir

    def _wavg_opt(key: str) -> float | None:
        v_sh = m_sh.get(key)
        v_so = m_so.get(key)
        if v_sh is None and v_so is None:
            return None
        if v_sh is None:
            return round(float(v_so), 1)
        if v_so is None:
            return round(float(v_sh), 1)
        return round((float(v_sh) * w_sh + float(v_so) * w_so) / w_tot, 1)

    metrics: dict[str, Any] = {
        "diff_pct": diff_pct,
        "overlap_pct": round(real_geom["overlap_pct"], 1),
        "mid_overlap_m": int(real_spurs["mid_overlap_m"]),
        "hairpins": int(real_geom["hairpins"]),
        "geo_reversals": int(real_spurs["geo_reversals"]),
        "busy_road_pct": _wavg("busy_road_pct", 0.0),
        "rural_pct": _wavg("rural_pct", 0.0),
        "residential_pct": _wavg("residential_pct", 0.0),
        "paved_pct": _wavg("paved_pct", 100.0),
        "unpaved_pct": _wavg("unpaved_pct", 0.0),
        "quiet_road_pct": _wavg("quiet_road_pct", 0.0),
        "nature_pct": _wavg_opt("nature_pct"),
        "water_pct": _wavg_opt("water_pct"),
        "lit_pct": _wavg_opt("lit_pct"),
        "traffic_signals": int(m_sh.get("traffic_signals") or 0) + int(m_so.get("traffic_signals") or 0),
        "busy_crossings": int(m_sh.get("busy_crossings") or 0) + int(m_so.get("busy_crossings") or 0),
        "backend": m_so.get("backend") or m_sh.get("backend"),
        "avg_leg_m": round(total_dist_m / max(1, n_turns + 1)),
        "turns_per_km": round(n_turns / max(0.5, total_dist_m / 1000.0), 2),
        "u_turns": int(real_spurs["wp_reversals"]),
        "n_turns": n_turns,
        "joint": {
            "role": "shared_plus_solo",
            "mode": "branch" if is_branch else "figure8",
            "partner_name": short_athlete_name,
            "shared_distance_m": round(shared_dist_m, 1),
            "solo_distance_m": round(solo_dist_m, 1),
            "split_track_index": split_track_index,
            "shared_compass_dir": sh_dir,
            "solo_compass_dir": so_dir,
        },
    }

    sh_elev_gain = (
        round(shared_route.elevation_gain_m * (shared_dist_m / max(1.0, shared_route.distance_m)), 1)
        if is_branch
        else shared_route.elevation_gain_m
    )
    return GeneratedRoute(
        label=label,
        compass_dir=compass,
        bearing_deg=shared_route.bearing_deg,
        costing=shared_route.costing,
        distance_m=round(total_dist_m, 1),
        target_distance_m=round(target_m, 1),
        elevation_gain_m=round(sh_elev_gain + solo_route.elevation_gain_m, 1),
        quality_score=combined_score,
        track=combined_track,
        waypoints=stitched_wps,
        encoded_path=encode_polyline5(combined_pts),
        metrics=metrics,
    )


def build_joint_route_pair(
    shared_route: GeneratedRoute,
    solo_route: GeneratedRoute | None,
    *,
    short_athlete_name: str,
    long_athlete_name: str,
    long_target_distance_m: float,
    split_index_on_shared: int | None = None,
) -> tuple[GeneratedRoute, GeneratedRoute]:
    """Build synchronized `(short_runner_route, long_runner_route)` for a Joint Run day.

    - `short_runner_route` is the clean shared loop annotated with `metrics["joint"]`.
    - `long_runner_route` is either the stitched branch-out / figure-8 (`shared + solo`)
      when `solo_route` is provided, or an identical shared loop if both athletes run the
      same distance.
    """
    short_rt = deepcopy(shared_route)
    short_rt.metrics = dict(short_rt.metrics or {})
    is_branch_pair = (
        solo_route is not None
        and split_index_on_shared is not None
        and 2 <= split_index_on_shared < len(short_rt.track) - 1
    )
    if is_branch_pair and split_index_on_shared is not None:
        sh_pts_all = _route_pts(short_rt)
        sh_cum_all = cumulative_distances_m(sh_pts_all)
        sh_together_m = float(sh_cum_all[split_index_on_shared])
        sh_cd_m = max(0.0, float(sh_cum_all[-1]) - sh_together_m)
    else:
        sh_together_m = float(short_rt.distance_m)
        sh_cd_m = 0.0

    short_rt.metrics["joint"] = {
        "role": "shared_only",
        "mode": "branch" if is_branch_pair else "figure8",
        "partner_name": long_athlete_name,
        "shared_distance_m": round(sh_together_m, 1),
        "cooldown_distance_m": round(sh_cd_m, 1),
        "solo_distance_m": 0.0,
        "split_track_index": split_index_on_shared if is_branch_pair else None,
        "shared_compass_dir": short_rt.compass_dir,
        "solo_compass_dir": solo_route.compass_dir if solo_route else "",
    }

    if solo_route is not None:
        long_rt = stitch_joint_route(
            shared_route,
            solo_route,
            short_athlete_name=short_athlete_name,
            long_target_distance_m=long_target_distance_m,
            split_index_on_shared=split_index_on_shared,
        )
    else:
        long_rt = deepcopy(shared_route)
        long_rt.target_distance_m = round(float(long_target_distance_m), 1)
        long_rt.metrics = dict(long_rt.metrics or {})
        diff_pct = round(
            ((long_rt.distance_m - max(1000.0, float(long_target_distance_m)))
             / max(1000.0, float(long_target_distance_m))) * 100.0,
            1,
        )
        long_rt.metrics["diff_pct"] = diff_pct
        long_rt.metrics["joint"] = {
            "role": "shared_only",
            "partner_name": short_athlete_name,
            "shared_distance_m": round(long_rt.distance_m, 1),
            "solo_distance_m": 0.0,
            "shared_compass_dir": long_rt.compass_dir,
            "solo_compass_dir": "",
        }

    return short_rt, long_rt
