"""Valhalla (OpenStreetMap) loop generator, road-attribute auditor & turn-cue builder."""

from __future__ import annotations

import logging
import math
import random
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import requests

from routing.geometry import (
    compass_label_nl,
    compute_geometry_metrics,
    cumulative_distances_m,
    decode_polyline6,
    detect_spurs_and_reversals,
    encode_polyline5,
    haversine_m,
    initial_bearing_deg,
    offset_latlon,
    prune_spurs_from_track,
    signed_turn_angle_deg,
    track_bearing_around,
    track_similarity,
)
from routing.models import GeneratedRoute
from routing.scoring import analyze_turn_smoothness, count_zigzag_clusters, score_candidate

logger = logging.getLogger(__name__)

DEFAULT_VALHALLA_URL = "https://valhalla1.openstreetmap.de"
USER_AGENT = "RunCoach/1.0 (+self-hosted-adaptive-running-coach)"


def _classify_turn(valhalla_type: int, angle_deg: float) -> str | None:
    """Map Valhalla maneuver type + geometric turn angle to normalized turn labels."""
    if valhalla_type in (12, 13):
        return "around"
    if valhalla_type == 26:
        if angle_deg <= -135.0 or angle_deg >= 135.0:
            return "around"
        if angle_deg <= -40.0:
            return "left"
        if angle_deg >= 40.0:
            return "right"
        if angle_deg <= -20.0:
            return "slight left"
        if angle_deg >= 20.0:
            return "slight right"
        return None
    # Non-roundabout straight/near-straight bends (< 20 deg) are road curves, not turns
    if abs(angle_deg) < 20.0:
        return None
    if valhalla_type == 11:
        return "sharp right" if abs(angle_deg) >= 105.0 else "right"
    if valhalla_type == 14:
        return "sharp left" if abs(angle_deg) >= 105.0 else "left"
    if valhalla_type == 10:
        return "right" if abs(angle_deg) >= 38.0 else "slight right"
    if valhalla_type == 15:
        return "left" if abs(angle_deg) >= 38.0 else "slight left"
    if valhalla_type == 9:
        return "slight right" if abs(angle_deg) < 55.0 else "right"
    if valhalla_type == 16:
        return "slight left" if abs(angle_deg) < 55.0 else "left"
    return None


def _smooth_waypoint_chicanes(
    waypoints: list[dict[str, Any]],
    pts: list[tuple[float, float]],
    cum: list[float],
) -> list[dict[str, Any]]:
    """Collapse noisy split-crossing / bike-lane chicane pairs into clean voice cues."""
    if len(waypoints) <= 3:
        return waypoints
    out: list[dict[str, Any]] = [waypoints[0]]
    turns = waypoints[1:-1]
    i = 0
    while i < len(turns):
        if i + 1 < len(turns):
            w1 = turns[i]
            w2 = turns[i + 1]
            gap_m = float(w2["dist"]) - float(w1["dist"])
            s1 = str(w1.get("Street1") or "").strip().lower()
            s2 = str(w2.get("Street1") or "").strip().lower()
            same_or_unnamed = (s1 == s2) or (not s1) or (not s2)
            a1 = float(w1.get("angle", 0.0))
            a2 = float(w2.get("angle", 0.0))
            opposite = (a1 * a2) < 0.0
            if gap_m <= 75.0 and same_or_unnamed and opposite:
                b_before, _ = track_bearing_around(pts, cum, int(w1["trackIndex"]), window_m=32.0)
                _, b_after = track_bearing_around(pts, cum, int(w2["trackIndex"]), window_m=32.0)
                net_ang = signed_turn_angle_deg(b_before, b_after)
                if abs(net_ang) < 35.0:
                    i += 2
                    continue
                merged = dict(w1)
                merged["angle"] = round(net_ang, 2)
                merged["heading"] = round(b_after, 2)
                merged["Turn"] = (
                    "sharp left" if net_ang <= -115 else
                    "left" if net_ang <= -42 else
                    "slight left" if net_ang < 0 else
                    "sharp right" if net_ang >= 115 else
                    "right" if net_ang >= 42 else
                    "slight right"
                )
                if not merged.get("Street1") and w2.get("Street1"):
                    merged["Street1"] = w2["Street1"]
                    merged["Street2"] = w2["Street1"]
                out.append(merged)
                i += 2
                continue
        out.append(turns[i])
        i += 1
    out.append(waypoints[-1])
    return out


def build_turn_waypoints(
    pts: list[tuple[float, float]],
    maneuvers: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Convert Valhalla maneuvers into clean, noise-filtered turn-by-turn waypoints."""
    if not pts:
        return []
    cum = cumulative_distances_m(pts)
    total_m = cum[-1]

    waypoints: list[dict[str, Any]] = [
        {
            "type": "start",
            "dist": 0.0,
            "trackIndex": 0,
            "wLat": round(pts[0][0], 6),
            "wLon": round(pts[0][1], 6),
            "angle": 0,
            "heading": 0,
            "continue": False,
        }
    ]

    last_wp_dist = 0.0
    last_street = ""
    i = 0
    while i < len(maneuvers):
        m = maneuvers[i]
        mtype = int(m.get("type", 0))
        idx = max(0, min(len(pts) - 1, int(m.get("begin_shape_index", 0))))

        if mtype in (1, 2, 3, 4, 5, 6, 7, 8, 27, 28):
            streets = m.get("street_names") or []
            if streets:
                last_street = str(streets[0])
            i += 1
            continue

        dist_here = cum[idx]
        if dist_here < 30.0 or (total_m - dist_here) < 35.0:
            i += 1
            continue

        if mtype == 26:
            exit_idx = int(m.get("end_shape_index", idx))
            exit_street = ""
            if i + 1 < len(maneuvers) and int(maneuvers[i + 1].get("type", 0)) == 27:
                nxt = maneuvers[i + 1]
                exit_idx = int(nxt.get("end_shape_index", exit_idx))
                nxt_streets = nxt.get("street_names") or []
                if nxt_streets:
                    exit_street = str(nxt_streets[0])
                i += 1
            exit_idx = max(idx, min(len(pts) - 1, exit_idx))
            b_in, _ = track_bearing_around(pts, cum, idx, window_m=35.0)
            _, b_out = track_bearing_around(pts, cum, exit_idx, window_m=35.0)
            ang = signed_turn_angle_deg(b_in, b_out)
            turn_str = _classify_turn(26, ang)
            street = exit_street or ((m.get("street_names") or [""])[0])
            if turn_str and (dist_here - last_wp_dist) >= 25.0:
                wp: dict[str, Any] = {
                    "type": "turn",
                    "Turn": turn_str,
                    "dist": round(dist_here, 2),
                    "trackIndex": idx,
                    "wLat": round(pts[idx][0], 6),
                    "wLon": round(pts[idx][1], 6),
                    "angle": round(ang, 2),
                    "heading": round(b_out, 2),
                    "continue": False,
                }
                if street:
                    wp["Street1"] = street
                    wp["Street2"] = street
                waypoints.append(wp)
                last_wp_dist = dist_here
                if street:
                    last_street = street
            i += 1
            continue

        b_in, b_out = track_bearing_around(pts, cum, idx, window_m=28.0)
        ang = signed_turn_angle_deg(b_in, b_out)
        turn_str = _classify_turn(mtype, ang)
        if not turn_str:
            i += 1
            continue

        streets = m.get("street_names") or []
        street = str(streets[0]) if streets else ""

        if turn_str in ("slight left", "slight right") and abs(ang) < 32.0 and (not street or street == last_street):
            i += 1
            continue

        if (dist_here - last_wp_dist) < 35.0 and abs(ang) < 68.0:
            i += 1
            continue

        if "left" in turn_str and ang > 0:
            ang = -abs(ang)
        elif "right" in turn_str and ang < 0:
            ang = abs(ang)

        wp = {
            "type": "turn",
            "Turn": turn_str,
            "dist": round(dist_here, 2),
            "trackIndex": idx,
            "wLat": round(pts[idx][0], 6),
            "wLon": round(pts[idx][1], 6),
            "angle": round(ang, 2),
            "heading": round(b_out, 2),
            "continue": False,
        }
        if street:
            wp["Street1"] = street
            wp["Street2"] = street
            last_street = street

        waypoints.append(wp)
        last_wp_dist = dist_here
        i += 1

    waypoints.append(
        {
            "type": "end",
            "dist": round(total_m, 2),
            "trackIndex": len(pts) - 1,
            "wLat": round(pts[-1][0], 6),
            "wLon": round(pts[-1][1], 6),
            "angle": 0,
            "heading": 0,
            "continue": False,
        }
    )
    return _smooth_waypoint_chicanes(waypoints, pts, cum)


class ValhallaRouter:
    """Client & multi-candidate loop generator backed by Valhalla (FOSSGIS or self-hosted)."""

    def __init__(self, base_url: str = DEFAULT_VALHALLA_URL, timeout: int = 12) -> None:
        self.base_url = (base_url or DEFAULT_VALHALLA_URL).rstrip("/")
        self.timeout = timeout

    @staticmethod
    def _costing_options(costing: str, intensity_bucket: str) -> dict[str, Any]:
        is_fast = intensity_bucket in ("hard", "moderate")
        if costing == "bicycle":
            return {
                "bicycle": {
                    "bicycle_type": "Hybrid",
                    "use_roads": 0.28 if is_fast else 0.24,
                    "avoid_bad_surfaces": 0.78 if is_fast else 0.32,
                    "use_hills": 0.15 if is_fast else 0.22,
                    "use_ferry": 0.0,
                    "maneuver_penalty": 42 if is_fast else 35,
                    "service_penalty": 65,
                    "service_factor": 2.8,
                    "use_living_streets": 0.05,
                }
            }
        return {
            "pedestrian": {
                "walkway_factor": 1.0,
                "sidewalk_factor": 1.0,
                "alley_factor": 10.0,
                "driveway_factor": 25.0,
                "step_penalty": 120,
                "service_penalty": 60,
                "service_factor": 3.0,
                "use_living_streets": 0.05,
                "use_hills": 0.15 if is_fast else 0.25,
                "max_hiking_difficulty": 0 if is_fast else 1,
                "walking_speed": 5.1,
                "use_ferry": 0.0,
                "use_tracks": 0.10 if is_fast else 0.65,
            }
        }

    @staticmethod
    def _blend_bearings(b1: float, b2: float) -> float:
        x = math.cos(math.radians(b1)) + math.cos(math.radians(b2))
        y = math.sin(math.radians(b1)) + math.sin(math.radians(b2))
        return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0

    def _locate_rural_ring(
        self,
        session: requests.Session,
        start: tuple[float, float],
        ring_dist_m: float,
        preferred_bearing: float | None = None,
        n_sectors: int = 16,
    ) -> list[dict[str, Any]]:
        """Scan a 360-degree ring via Valhalla /locate to discover non-deadend rural roads.

        Returns verified through-road anchor points ranked by rural quality (low OSM edge
        density, unclassified/cycleway/track roads, strictly excluding dead-ends, cul-de-sacs,
        and busy primary/secondary highways).
        """
        rad = int(min(380.0, max(160.0, ring_dist_m * 0.25)))
        locs: list[dict[str, Any]] = []
        bearings: list[float] = []
        step_deg = 360.0 / n_sectors
        for k in range(n_sectors):
            b = (k * step_deg) % 360.0
            lat, lon = offset_latlon(start[0], start[1], ring_dist_m, b)
            locs.append({"lat": lat, "lon": lon, "radius": rad})
            bearings.append(b)
        try:
            resp = session.post(
                f"{self.base_url}/locate",
                json={"locations": locs, "costing": "bicycle", "verbose": True},
                timeout=self.timeout,
            )
            if resp.status_code == 429:
                time.sleep(1.5)
                resp = session.post(
                    f"{self.base_url}/locate",
                    json={"locations": locs, "costing": "bicycle", "verbose": True},
                    timeout=self.timeout,
                )
            if resp.status_code != 200:
                return []
            data = resp.json()
            if not isinstance(data, list) or len(data) != len(bearings):
                return []
        except Exception as exc:
            logger.debug("Valhalla /locate rural ring failed: %s", exc)
            return []

        sectors: list[dict[str, Any]] = []
        for b, item in zip(bearings, data):
            edges = item.get("edges") or []
            n_edges = len(edges)
            best_e: dict[str, Any] | None = None
            best_q = -999.0
            for e in edges:
                ec = e.get("edge") or {}
                cls = ec.get("classification") or {}
                rc = str(cls.get("classification") or "")
                use = str(cls.get("use") or "")
                if ec.get("deadend", False):
                    continue
                if rc in ("motorway", "trunk", "primary", "secondary"):
                    continue
                if use in (
                    "driveway",
                    "parking_aisle",
                    "alley",
                    "living_street",
                    "service_road",
                    "emergency_access",
                    "culdesac",
                ):
                    continue
                if int(e.get("outbound_reach") or 0) < 50 or int(e.get("inbound_reach") or 0) < 50:
                    continue
                names = (e.get("edge_info") or {}).get("names") or []
                if rc == "unclassified":
                    q = 38.0
                elif use in ("cycleway", "track", "path"):
                    q = 36.0
                elif rc == "tertiary":
                    q = 18.0
                elif rc == "residential":
                    q = -28.0
                else:
                    q = 0.0
                if names:
                    q += 10.0
                q -= min(38.0, n_edges * 0.11)
                q -= float(e.get("distance") or 0.0) * 0.015
                if preferred_bearing is not None:
                    ang_diff = abs(((b - preferred_bearing + 540.0) % 360.0) - 180.0)
                    if ang_diff <= 70.0:
                        q += 28.0 - (ang_diff / 70.0) * 14.0
                    else:
                        q -= 25.0
                if q > best_q:
                    best_q = q
                    best_e = e
            if best_e:
                sectors.append({
                    "bearing": b,
                    "lat": float(best_e["correlated_lat"]),
                    "lon": float(best_e["correlated_lon"]),
                    "q": best_q,
                    "n_edges": n_edges,
                })
        sectors.sort(key=lambda x: -x["q"])
        return sectors

    def _request_loop_via_points(
        self,
        session: requests.Session,
        start: tuple[float, float],
        via_pts: list[tuple[float, float]],
        costing: str,
        intensity_bucket: str,
        *,
        via_radius_m: int = 180,
        heading_tolerance: int = 75,
        bearing_deg: float = 0.0,
    ) -> dict[str, Any] | None:
        """Route a closed loop Start -> via_pts -> Start with loop-tangent headings."""
        if not via_pts:
            return None
        locs: list[dict[str, Any]] = [{"lat": start[0], "lon": start[1], "type": "break"}]
        chain = [start] + list(via_pts) + [start]
        for idx in range(1, len(chain) - 1):
            b_in = initial_bearing_deg(chain[idx - 1], chain[idx])
            b_out = initial_bearing_deg(chain[idx], chain[idx + 1])
            tang = self._blend_bearings(b_in, b_out)
            locs.append({
                "lat": chain[idx][0],
                "lon": chain[idx][1],
                "type": "through",
                "radius": via_radius_m,
                "heading": int(round(tang)) % 360,
                "heading_tolerance": heading_tolerance,
                "minimum_reachability": 500,
            })
        locs.append({"lat": start[0], "lon": start[1], "type": "break"})
        body = {
            "locations": locs,
            "costing": costing,
            "costing_options": self._costing_options(costing, intensity_bucket),
            "directions_options": {"units": "kilometers", "language": "nl-NL"},
        }
        try:
            resp = session.post(f"{self.base_url}/route", json=body, timeout=self.timeout)
            if resp.status_code == 429:
                time.sleep(1.2)
                resp = session.post(f"{self.base_url}/route", json=body, timeout=self.timeout)
            if resp.status_code != 200:
                return None
            trip = resp.json().get("trip") or {}
            legs = trip.get("legs") or []
            if not legs:
                return None
            leg = legs[0]
            pts = decode_polyline6(leg.get("shape") or "")
            if len(pts) < 10:
                return None
            dist_m = float((trip.get("summary") or {}).get("length", 0.0)) * 1000.0
            return {
                "dist_m": dist_m,
                "pts": pts,
                "maneuvers": leg.get("maneuvers") or [],
                "bearing_deg": bearing_deg,
                "costing": costing,
            }
        except Exception as exc:
            logger.debug("Valhalla via-point route failed: %s", exc)
            return None

    def _reroute_clean_body(
        self,
        session: requests.Session,
        start: tuple[float, float],
        clean_res: list[tuple[float, float]],
        costing: str,
        intensity_bucket: str,
        bearing_deg: float,
        n_via: int = 2,
    ) -> dict[str, Any] | None:
        """Re-route Start -> clean loop body -> Start after pruning dead-end spurs."""
        n = len(clean_res)
        if n < 16:
            return None
        fracs = (0.33, 0.67) if n_via <= 2 else (0.25, 0.50, 0.75)
        locs: list[dict[str, Any]] = [{"lat": start[0], "lon": start[1], "type": "break"}]
        for f in fracs:
            idx = max(2, min(n - 3, int(n * f)))
            p = clean_res[idx]
            hdg = initial_bearing_deg(clean_res[idx - 2], clean_res[idx + 2])
            locs.append({
                "lat": p[0],
                "lon": p[1],
                "type": "through",
                "radius": 70,
                "heading": int(round(hdg)) % 360,
                "heading_tolerance": 60,
                "minimum_reachability": 500,
            })
        locs.append({"lat": start[0], "lon": start[1], "type": "break"})
        body = {
            "locations": locs,
            "costing": costing,
            "costing_options": self._costing_options(costing, intensity_bucket),
            "directions_options": {"units": "kilometers", "language": "nl-NL"},
        }
        try:
            resp = session.post(f"{self.base_url}/route", json=body, timeout=self.timeout)
            if resp.status_code == 429:
                time.sleep(1.2)
                resp = session.post(f"{self.base_url}/route", json=body, timeout=self.timeout)
            if resp.status_code != 200:
                return None
            trip = resp.json().get("trip") or {}
            legs = trip.get("legs") or []
            if not legs:
                return None
            leg = legs[0]
            pts = decode_polyline6(leg.get("shape") or "")
            if len(pts) < 10:
                return None
            dist_m = float((trip.get("summary") or {}).get("length", 0.0)) * 1000.0
            return {
                "dist_m": dist_m,
                "pts": pts,
                "maneuvers": leg.get("maneuvers") or [],
                "bearing_deg": bearing_deg,
                "costing": costing,
            }
        except Exception:
            return None

    def _request_loop(
        self,
        session: requests.Session,
        start: tuple[float, float],
        target_m: float,
        bearing_deg: float,
        costing: str,
        intensity_bucket: str,
        clockwise: bool,
        n_via: int,
        scale: float,
        aspect: float,
    ) -> dict[str, Any] | None:
        aim_m = target_m * 1.032 * scale
        # Gentle outward-stretched oval reaches buitengebied faster on shorter runs
        # while staying wide enough to keep outbound & return on separate parallel roads.
        stretch = 1.18 if target_m <= 9500.0 else 1.10
        width = (0.84 if target_m <= 9500.0 else 0.92) * aspect
        p_norm = math.pi * (
            3.0 * (stretch + width)
            - math.sqrt((3.0 * stretch + width) * (stretch + 3.0 * width))
        )
        tortuosity = (1.38 if n_via <= 2 else 1.44) if costing == "bicycle" else 1.30
        r_base = max(220.0, aim_m / (p_norm * tortuosity))
        semi_a = r_base * stretch
        semi_w = r_base * width

        center = offset_latlon(start[0], start[1], semi_a, bearing_deg)
        sign = 1.0 if clockwise else -1.0
        via_radius_m = int(min(300.0, max(120.0, r_base * 0.22)))
        locs: list[dict[str, Any]] = [{"lat": start[0], "lon": start[1], "type": "break"}]

        # Place via-points on the outward half of the oval so loops push deep into buitengebied
        if n_via == 2:
            rel_angles = (-62.0 * sign, 62.0 * sign)
        elif n_via == 3:
            rel_angles = (-88.0 * sign, 0.0, 88.0 * sign)
        else:
            rel_angles = tuple(
                sign * (-110.0 + (220.0 * k / (n_via - 1))) for k in range(n_via)
            )

        for rel in rel_angles:
            rad_rel = math.radians(rel)
            dx = semi_a * math.cos(rad_rel)
            dy = semi_w * math.sin(rad_rel)
            dist_c = math.hypot(dx, dy)
            ang_c = (bearing_deg + math.degrees(math.atan2(dy, dx))) % 360.0
            vp = offset_latlon(center[0], center[1], dist_c, ang_c)
            locs.append({
                "lat": vp[0],
                "lon": vp[1],
                "type": "through",
                "radius": via_radius_m,
                "minimum_reachability": 500,
            })
        locs.append({"lat": start[0], "lon": start[1], "type": "break"})

        body = {
            "locations": locs,
            "costing": costing,
            "costing_options": self._costing_options(costing, intensity_bucket),
            "directions_options": {"units": "kilometers", "language": "nl-NL"},
        }
        try:
            resp = session.post(f"{self.base_url}/route", json=body, timeout=self.timeout)
            if resp.status_code == 429:
                time.sleep(1.2)
                resp = session.post(f"{self.base_url}/route", json=body, timeout=self.timeout)
            if resp.status_code != 200:
                return None
            trip = resp.json().get("trip") or {}
            legs = trip.get("legs") or []
            if not legs:
                return None
            leg = legs[0]
            pts = decode_polyline6(leg.get("shape") or "")
            if len(pts) < 10:
                return None
            dist_m = float((trip.get("summary") or {}).get("length", 0.0)) * 1000.0
            return {
                "dist_m": dist_m,
                "pts": pts,
                "maneuvers": leg.get("maneuvers") or [],
                "bearing_deg": bearing_deg,
                "costing": costing,
            }
        except Exception as exc:
            logger.debug("Valhalla route failed (dir=%s, costing=%s): %s", bearing_deg, costing, exc)
            return None

    def _trace_road_attributes(
        self,
        session: requests.Session,
        pts: list[tuple[float, float]],
        costing: str,
    ) -> dict[str, Any]:
        step = max(1, len(pts) // 80)
        sample = pts[::step]
        if sample[-1] != pts[-1]:
            sample.append(pts[-1])
        body = {
            "shape": [{"lat": p[0], "lon": p[1]} for p in sample],
            "costing": costing,
            "shape_match": "walk_or_snap",
            "filters": {
                "attributes": ["edge.road_class", "edge.use", "edge.surface", "edge.length", "edge.density"],
                "action": "include",
            },
        }
        try:
            resp = session.post(f"{self.base_url}/trace_attributes", json=body, timeout=self.timeout)
            if resp.status_code != 200:
                return {}
            edges = resp.json().get("edges") or []
            if not edges:
                return {}
            tot = busy = cycle_foot = quiet_road = rural = residential = paved = unpaved = 0.0
            dens_sum = high_dens = 0.0
            rc_map: dict[str, float] = {}
            surf_map: dict[str, float] = {}
            for e in edges:
                seg_len = float(e.get("length", 0.0))
                if seg_len <= 0:
                    continue
                tot += seg_len
                rc = str(e.get("road_class", "other"))
                use = str(e.get("use", "road"))
                sf = str(e.get("surface", "paved"))
                dens = float(e.get("density", 5.0))
                dens_sum += dens * seg_len
                if dens >= 8.0:
                    high_dens += seg_len
                rc_map[rc] = rc_map.get(rc, 0.0) + seg_len
                surf_map[sf] = surf_map.get(sf, 0.0) + seg_len
                if rc in ("motorway", "trunk", "primary", "secondary"):
                    busy += seg_len
                if use in ("cycleway", "footway", "path", "pedestrian", "track"):
                    cycle_foot += seg_len
                if rc == "residential" or use in ("living_street", "parking_aisle", "alley"):
                    residential += seg_len
                if (
                    (rc == "unclassified" and dens <= 6.5)
                    or (use in ("cycleway", "track", "path", "footway") and dens <= 6.5)
                    or (rc == "tertiary" and dens <= 4.5)
                ):
                    rural += seg_len
                if rc in ("unclassified", "service_other") or use in ("cycleway", "track", "path", "footway"):
                    quiet_road += seg_len
                if sf in ("paved_smooth", "paved", "paved_rough"):
                    paved += seg_len
                else:
                    unpaved += seg_len
            if tot <= 0:
                return {}
            return {
                "busy_road_pct": round((busy / tot) * 100.0, 1),
                "cycle_foot_pct": round((cycle_foot / tot) * 100.0, 1),
                "rural_pct": round((rural / tot) * 100.0, 1),
                "residential_pct": round((residential / tot) * 100.0, 1),
                "avg_density": round(dens_sum / tot, 1),
                "high_density_pct": round((high_dens / tot) * 100.0, 1),
                "quiet_road_pct": round((quiet_road / tot) * 100.0, 1),
                "paved_pct": round((paved / tot) * 100.0, 1),
                "unpaved_pct": round((unpaved / tot) * 100.0, 1),
                "road_classes": {k: round((v / tot) * 100.0, 1) for k, v in sorted(rc_map.items(), key=lambda x: -x[1])[:5]},
                "surfaces": {k: round((v / tot) * 100.0, 1) for k, v in sorted(surf_map.items(), key=lambda x: -x[1])[:4]},
            }
        except Exception as exc:
            logger.debug("Valhalla trace_attributes failed: %s", exc)
            return {}

    def _fetch_elevations_batch(
        self,
        session: requests.Session,
        routes_pts: list[list[tuple[float, float]]],
    ) -> list[tuple[list[float], float]]:
        if not routes_pts:
            return []
        combined_shape: list[dict[str, float]] = []
        meta: list[tuple[int, list[int], int]] = []
        for pts in routes_pts:
            n = len(pts)
            if n == 0:
                meta.append((0, [], len(combined_shape)))
                continue
            step = max(1, n // 45)
            indices = list(range(0, n, step))
            if indices[-1] != n - 1:
                indices.append(n - 1)
            start_off = len(combined_shape)
            for i in indices:
                combined_shape.append({"lat": pts[i][0], "lon": pts[i][1]})
            meta.append((n, indices, start_off))

        all_raw_h: list[float | None] | None = None
        if combined_shape:
            try:
                resp = session.post(
                    f"{self.base_url}/height",
                    json={"shape": combined_shape, "range": False},
                    timeout=max(8, self.timeout - 2),
                )
                if resp.status_code == 200:
                    h_list = resp.json().get("height") or []
                    if len(h_list) == len(combined_shape):
                        all_raw_h = h_list
            except Exception:
                all_raw_h = None

        results: list[tuple[list[float], float]] = []
        for n, indices, start_off in meta:
            if n == 0:
                results.append(([], 0.0))
                continue
            if all_raw_h is None:
                results.append(([25.0] * n, 0.0))
                continue
            sampled_h = [
                float(h) if h is not None else 25.0
                for h in all_raw_h[start_off : start_off + len(indices)]
            ]
            full_h = [sampled_h[0]] * n
            for k in range(len(indices) - 1):
                i0, i1 = indices[k], indices[k + 1]
                h0, h1 = sampled_h[k], sampled_h[k + 1]
                span = max(1, i1 - i0)
                for j in range(i0, i1 + 1):
                    full_h[j] = round(h0 + (h1 - h0) * ((j - i0) / span), 1)
            gain = 0.0
            ref = sampled_h[0]
            for h in sampled_h[1:]:
                if h - ref >= 2.0:
                    gain += h - ref
                    ref = h
                elif ref - h >= 2.0:
                    ref = h
            results.append((full_h, round(gain, 1)))
        return results

    def generate_candidates(
        self,
        start_lat: float,
        start_lon: float,
        target_distance_m: float,
        intensity_bucket: str = "easy",
        count: int = 3,
        seed: int | None = None,
        recent_bearings: list[float] | None = None,
        preferred_bearing: float | None = None,
        fast_mode: bool = False,
    ) -> list[GeneratedRoute]:
        """Generate and rank the top `count` distinct, spur-free rural running loops."""
        rng = random.Random(seed)
        start = (float(start_lat), float(start_lon))
        target_m = max(1400.0, float(target_distance_m))

        def _dist_loss(d_m: float) -> float:
            r = d_m / target_m
            return abs(r - 1.030) + (0.40 if r < 1.0 else 0.0)

        def _heal_if_spurred(
            sess: requests.Session,
            res: dict[str, Any],
            costing: str,
            n_via: int,
        ) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, int]]:
            wps = build_turn_waypoints(res["pts"], res["maneuvers"])
            spurs = detect_spurs_and_reversals(res["pts"], wps)
            if spurs["wp_reversals"] > 0 or spurs["geo_reversals"] > 0 or spurs["mid_overlap_m"] > 75:
                clean_res = prune_spurs_from_track(res["pts"])
                healed = self._reroute_clean_body(
                    sess, start, clean_res, costing, intensity_bucket, res["bearing_deg"], n_via=n_via
                )
                if healed and healed["dist_m"] >= target_m * 0.78:
                    wps_h = build_turn_waypoints(healed["pts"], healed["maneuvers"])
                    spurs_h = detect_spurs_and_reversals(healed["pts"], wps_h)
                    cur_bad = (spurs["wp_reversals"] + spurs["geo_reversals"], spurs["mid_overlap_m"])
                    new_bad = (spurs_h["wp_reversals"] + spurs_h["geo_reversals"], spurs_h["mid_overlap_m"])
                    if new_bad < cur_bad:
                        return healed, wps_h, spurs_h
            return res, wps, spurs

        def _finalize_candidate(
            sess: requests.Session,
            res: dict[str, Any],
            wps: list[dict[str, Any]],
            spurs: dict[str, int],
            costing: str,
            bearing: float,
        ) -> dict[str, Any] | None:
            pts = res["pts"]
            if haversine_m(pts[0], start) > 160.0 or haversine_m(pts[-1], start) > 160.0:
                return None
            final_ratio = res["dist_m"] / target_m
            if final_ratio < 0.90 or final_ratio > 1.11:
                return None
            geom = compute_geometry_metrics(pts)
            if geom["overlap_pct"] > 18.0:
                return None
            smooth = analyze_turn_smoothness(wps, res["dist_m"])
            n_turns = int(smooth["n_turns"])
            geom["u_turns"] = sum(1 for w in wps if w.get("Turn") == "around")
            geom["wp_reversals"] = spurs["wp_reversals"]
            geom["geo_reversals"] = spurs["geo_reversals"]
            geom["mid_overlap_m"] = spurs["mid_overlap_m"]
            geom["zigzag_clusters"] = count_zigzag_clusters(wps)
            geom["short_turns"] = int(smooth["short_turns"])
            geom["micro_jogs"] = int(smooth["micro_jogs"])
            geom["avg_leg_m"] = float(smooth["avg_leg_m"])
            turns_per_km = n_turns / max(0.5, res["dist_m"] / 1000.0)

            attrs = self._trace_road_attributes(sess, pts, costing)
            score, metrics = score_candidate(
                dist_m=res["dist_m"],
                target_m=target_m,
                geom=geom,
                attrs=attrs,
                turns_per_km=turns_per_km,
                intensity_bucket=intensity_bucket,
                bearing_deg=bearing,
                recent_bearings=recent_bearings,
            )
            metrics["n_turns"] = n_turns
            return {
                "res": res,
                "geom": geom,
                "wps": wps,
                "n_turns": n_turns,
                "turns_per_km": turns_per_km,
                "score": score,
                "metrics": metrics,
                "bearing": bearing,
                "costing": costing,
                "is_clean": (
                    spurs["wp_reversals"] == 0
                    and spurs["geo_reversals"] == 0
                    and spurs["mid_overlap_m"] <= 75
                ),
            }

        # Stage 1: 360-degree /locate buitengebied radar (discovers non-deadend rural roads)
        sess_loc = requests.Session()
        sess_loc.headers.update({"User-Agent": USER_AGENT})
        ring_mult = 0.232 if target_m <= 6200.0 else (0.230 if target_m <= 11500.0 else 0.220)
        sectors = self._locate_rural_ring(
            sess_loc,
            start,
            ring_dist_m=target_m * ring_mult,
            preferred_bearing=preferred_bearing,
            n_sectors=16,
        )

        evaluated: list[dict[str, Any]] = []

        if len(sectors) >= 4:
            top_s = sectors[:10]
            raw_pairs: list[tuple[float, float, dict[str, Any], dict[str, Any], bool]] = []
            for i, s1 in enumerate(top_s):
                for s2 in top_s[i + 1 :]:
                    diff = abs(((s2["bearing"] - s1["bearing"] + 540.0) % 360.0) - 180.0)
                    if 40.0 <= diff <= 115.0:
                        cw_diff = (s2["bearing"] - s1["bearing"]) % 360.0
                        a, b_s = (s1, s2) if cw_diff <= 180.0 else (s2, s1)
                        mid_b = (a["bearing"] + ((b_s["bearing"] - a["bearing"]) % 360.0) / 2.0) % 360.0
                        span_bonus = 6.0 if 55.0 <= diff <= 95.0 else 0.0
                        # Small deterministic jitter via rng so "Nieuwe routes" varies within top rural pairs
                        j_val = rng.uniform(-2.5, 2.5)
                        raw_pairs.append(((a["q"] + b_s["q"]) / 2.0 + span_bonus + j_val, mid_b, a, b_s, True))
            raw_pairs.sort(key=lambda x: -x[0])

            # Pick 8 diverse pairs where no single sector dominates
            chosen_pairs: list[tuple[float, float, dict[str, Any], dict[str, Any], bool]] = []
            use_cnt: dict[float, int] = {}
            for p in raw_pairs:
                if len(chosen_pairs) >= 8:
                    break
                ba, bb = p[2]["bearing"], p[3]["bearing"]
                if use_cnt.get(ba, 0) >= 2 or use_cnt.get(bb, 0) >= 2:
                    continue
                chosen_pairs.append(p)
                use_cnt[ba] = use_cnt.get(ba, 0) + 1
                use_cnt[bb] = use_cnt.get(bb, 0) + 1
            for p in raw_pairs:
                if len(chosen_pairs) >= 8:
                    break
                if p not in chosen_pairs:
                    chosen_pairs.append(p)

            def _eval_rural_pair(
                pair: tuple[float, float, dict[str, Any], dict[str, Any], bool],
            ) -> dict[str, Any] | None:
                _, mid_b, sa, sb, forward = pair
                s1, s2 = (sa, sb) if forward else (sb, sa)
                p1 = (s1["lat"], s1["lon"])
                p2 = (s2["lat"], s2["lon"])
                sess = requests.Session()
                sess.headers.update({"User-Agent": USER_AGENT})
                costing = "bicycle"
                n_via = 2

                res = self._request_loop_via_points(
                    sess, start, [p1, p2], costing, intensity_bucket, bearing_deg=mid_b
                )
                if not res:
                    return None
                res, wps, spurs = _heal_if_spurred(sess, res, costing, n_via)

                # Radial distance adjustment if off ideal [+0.2%, +5.2%] band
                ratio = res["dist_m"] / target_m
                if (ratio < 1.000 or ratio > 1.055) and 0.60 <= ratio <= 1.75:
                    aim = 1.022 if ratio >= 1.0 else 1.032
                    sc = max(0.65, min(1.55, 0.15 + 0.85 * (aim / ratio)))
                    q1 = offset_latlon(start[0], start[1], haversine_m(start, p1) * sc, initial_bearing_deg(start, p1))
                    q2 = offset_latlon(start[0], start[1], haversine_m(start, p2) * sc, initial_bearing_deg(start, p2))
                    res2 = self._request_loop_via_points(
                        sess, start, [q1, q2], costing, intensity_bucket, bearing_deg=mid_b
                    )
                    if res2:
                        res2, wps2, spurs2 = _heal_if_spurred(sess, res2, costing, n_via)
                        cur_clean = (
                            spurs["wp_reversals"] == 0
                            and spurs["geo_reversals"] == 0
                            and spurs["mid_overlap_m"] <= 75
                        )
                        new_clean = (
                            spurs2["wp_reversals"] == 0
                            and spurs2["geo_reversals"] == 0
                            and spurs2["mid_overlap_m"] <= 75
                        )
                        if (new_clean and not cur_clean) or (
                            new_clean == cur_clean and _dist_loss(res2["dist_m"]) < _dist_loss(res["dist_m"])
                        ):
                            res, wps, spurs = res2, wps2, spurs2

                return _finalize_candidate(sess, res, wps, spurs, costing, mid_b)

            workers = 2 if fast_mode else 3
            with ThreadPoolExecutor(max_workers=workers) as pool:
                for item in pool.map(_eval_rural_pair, chosen_pairs):
                    if item is not None:
                        evaluated.append(item)

            # Stage 2: If fewer than `count` distinct clean rural routes in [+0%, +9.5%] qualify,
            # try counter-clockwise + gently scaled radial variations of the best rural pairs.
            clean_good = [
                c for c in evaluated
                if c["is_clean"]
                and target_m * 0.995 <= c["res"]["dist_m"] <= target_m * 1.095
                and c["metrics"].get("rural_pct", 0.0) >= 40.0
            ]
            need_stage2 = (len(evaluated) < count) if fast_mode else (len(clean_good) < count)
            if need_stage2 and chosen_pairs:
                stage2_pairs: list[tuple[float, float, dict[str, Any], dict[str, Any], bool]] = [
                    (q, mb, sa, sb, False) for q, mb, sa, sb, _ in chosen_pairs[:2]
                ]
                # Also try 2 slightly wider (1.14x) pairs when short runs dipped under target_m
                for q, mb, sa, sb, _ in chosen_pairs[:2]:
                    pa_w = offset_latlon(
                        start[0], start[1],
                        haversine_m(start, (sa["lat"], sa["lon"])) * 1.14,
                        initial_bearing_deg(start, (sa["lat"], sa["lon"])),
                    )
                    pb_w = offset_latlon(
                        start[0], start[1],
                        haversine_m(start, (sb["lat"], sb["lon"])) * 1.14,
                        initial_bearing_deg(start, (sb["lat"], sb["lon"])),
                    )
                    stage2_pairs.append((
                        q, mb,
                        {**sa, "lat": pa_w[0], "lon": pa_w[1]},
                        {**sb, "lat": pb_w[0], "lon": pb_w[1]},
                        True,
                    ))
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    for item in pool.map(_eval_rural_pair, stage2_pairs):
                        if item is not None:
                            evaluated.append(item)

        # Fallback to classic oval bearing sweep if /locate failed or yielded too few loops
        min_before_oval = max(2, count - 1) if fast_mode else count
        if len(evaluated) < min_before_oval:
            if preferred_bearing is not None:
                base_bearings = [
                    (preferred_bearing + off) % 360.0
                    for off in (0.0, -24.0, 24.0, -55.0, 55.0, 180.0)
                ]
            else:
                jitter = rng.uniform(-14.0, 14.0)
                base_bearings = [(d + jitter) % 360.0 for d in (0, 60, 120, 180, 240, 300)]

            def _eval_oval(bearing: float) -> dict[str, Any] | None:
                sess = requests.Session()
                sess.headers.update({"User-Agent": USER_AGENT})
                costing = "bicycle"
                cw = rng.choice([True, False])
                n_via = 2 if target_m <= 9500.0 else 3
                res = self._request_loop(
                    sess, start, target_m, bearing, costing, intensity_bucket, cw, n_via, scale=1.0, aspect=1.0
                )
                if not res:
                    return None
                res, wps, spurs = _heal_if_spurred(sess, res, costing, n_via)
                return _finalize_candidate(sess, res, wps, spurs, costing, bearing)

            with ThreadPoolExecutor(max_workers=3) as pool:
                for item in pool.map(_eval_oval, base_bearings[: max(3, 6 - len(evaluated))]):
                    if item is not None:
                        evaluated.append(item)

        if not evaluated:
            return []

        # Rank strictly prioritizing clean zero-spur routes, then highest quality score
        evaluated.sort(key=lambda x: (x["is_clean"], x["score"]), reverse=True)
        selected: list[dict[str, Any]] = []
        for cand in evaluated:
            if len(selected) >= count:
                break
            if any(
                track_similarity(cand["res"]["pts"], s["res"]["pts"]) >= 0.55
                for s in selected
            ):
                continue
            selected.append(cand)
        for cand in evaluated:
            if len(selected) >= count:
                break
            if cand not in selected:
                selected.append(cand)

        sess_el = requests.Session()
        sess_el.headers.update({"User-Agent": USER_AGENT})
        elev_results = self._fetch_elevations_batch(sess_el, [c["res"]["pts"] for c in selected])
        final_routes: list[GeneratedRoute] = []
        for cand, (elevs, gain_m) in zip(selected, elev_results):
            pts = cand["res"]["pts"]
            track = [
                {"Lat": round(pts[i][0], 6), "Lon": round(pts[i][1], 6), "Ele": elevs[i]}
                for i in range(len(pts))
            ]
            c_dir = compass_label_nl(cand["bearing"])
            km_str = f"{cand['res']['dist_m'] / 1000.0:.1f}".replace(".", ",")
            final_routes.append(
                GeneratedRoute(
                    label=f"{c_dir} · {km_str} km",
                    compass_dir=c_dir,
                    bearing_deg=round(cand["bearing"], 1),
                    costing=cand["costing"],
                    distance_m=round(cand["res"]["dist_m"], 1),
                    target_distance_m=round(target_m, 1),
                    elevation_gain_m=gain_m,
                    quality_score=cand["score"],
                    track=track,
                    waypoints=cand["wps"],
                    encoded_path=encode_polyline5(pts),
                    metrics=cand["metrics"],
                )
            )
        final_routes.sort(key=lambda r: r.quality_score, reverse=True)
        return final_routes

    def _request_arc_via_points(
        self,
        session: requests.Session,
        origin: tuple[float, float],
        dest: tuple[float, float],
        via_pts: list[tuple[float, float]],
        costing: str,
        intensity_bucket: str,
        *,
        origin_heading: float | None = None,
        via_radius_m: int = 180,
        heading_tolerance: int = 80,
        bearing_deg: float = 0.0,
    ) -> dict[str, Any] | None:
        """Route an open arc `origin -> via_pts -> dest` with smooth tangent headings."""
        if not via_pts:
            return None
        origin_loc: dict[str, Any] = {"lat": origin[0], "lon": origin[1], "type": "break"}
        if origin_heading is not None:
            origin_loc["heading"] = int(round(origin_heading)) % 360
            origin_loc["heading_tolerance"] = 95
        locs: list[dict[str, Any]] = [origin_loc]
        chain = [origin] + list(via_pts) + [dest]
        for idx in range(1, len(chain) - 1):
            b_in = initial_bearing_deg(chain[idx - 1], chain[idx])
            b_out = initial_bearing_deg(chain[idx], chain[idx + 1])
            tang = self._blend_bearings(b_in, b_out)
            locs.append({
                "lat": chain[idx][0],
                "lon": chain[idx][1],
                "type": "through",
                "radius": via_radius_m,
                "heading": int(round(tang)) % 360,
                "heading_tolerance": heading_tolerance,
                "minimum_reachability": 500,
            })
        locs.append({"lat": dest[0], "lon": dest[1], "type": "break"})
        body = {
            "locations": locs,
            "costing": costing,
            "costing_options": self._costing_options(costing, intensity_bucket),
            "directions_options": {"units": "kilometers", "language": "nl-NL"},
        }
        try:
            resp = session.post(f"{self.base_url}/route", json=body, timeout=self.timeout)
            if resp.status_code == 429:
                time.sleep(1.2)
                resp = session.post(f"{self.base_url}/route", json=body, timeout=self.timeout)
            if resp.status_code != 200:
                return None
            trip = resp.json().get("trip") or {}
            legs = trip.get("legs") or []
            if not legs:
                return None
            leg = legs[0]
            pts = decode_polyline6(leg.get("shape") or "")
            if len(pts) < 8:
                return None
            dist_m = float((trip.get("summary") or {}).get("length", 0.0)) * 1000.0
            return {
                "dist_m": dist_m,
                "pts": pts,
                "maneuvers": leg.get("maneuvers") or [],
                "bearing_deg": bearing_deg,
                "costing": costing,
            }
        except Exception as exc:
            logger.debug("Valhalla branch arc failed: %s", exc)
            return None

    def generate_branch_extension(
        self,
        split_lat: float,
        split_lon: float,
        home_lat: float,
        home_lon: float,
        target_solo_m: float,
        *,
        shared_prefix_pts: list[tuple[float, float]],
        shared_bearing_deg: float,
        split_heading_deg: float | None = None,
        intensity_bucket: str = "easy",
        seed: int | None = None,
    ) -> GeneratedRoute | None:
        """Generate a clean solo extension arc `P_split -> buitengebied -> Home`.

        Used on Joint Run days so the longer runner branches off directly at the point
        where their partner begins cooling down — never passing home twice, avoiding
        re-running roads from `shared_prefix_pts`, and hitting `target_solo_m` tightly.
        """
        rng = random.Random(seed)
        origin = (float(split_lat), float(split_lon))
        home = (float(home_lat), float(home_lon))
        solo_m = max(1200.0, float(target_solo_m))
        chord_m = haversine_m(origin, home)
        ring_dist_m = max(350.0, min(solo_m * 0.30, max(solo_m - chord_m, 900.0) * 0.30))

        sess_loc = requests.Session()
        sess_loc.headers.update({"User-Agent": USER_AGENT})
        opp_bearing = (float(shared_bearing_deg) + 180.0) % 360.0
        sectors = self._locate_rural_ring(
            sess_loc,
            home,
            ring_dist_m=ring_dist_m,
            preferred_bearing=opp_bearing,
            n_sectors=16,
        )

        # Build 6 candidate via-point pairs swung AWAY from the shared loop's compass sector
        candidates_spec: list[tuple[float, tuple[float, float], tuple[float, float]]] = []
        if len(sectors) >= 4:
            # Prefer sectors at least 55 deg away from shared_bearing_deg
            away = [
                s for s in sectors
                if abs(((s["bearing"] - shared_bearing_deg + 540.0) % 360.0) - 180.0) >= 55.0
            ]
            pool_s = away if len(away) >= 4 else sectors
            top_s = pool_s[:8]
            raw_pairs: list[tuple[float, float, dict[str, Any], dict[str, Any]]] = []
            for i, s1 in enumerate(top_s):
                for s2 in top_s[i + 1 :]:
                    diff = abs(((s2["bearing"] - s1["bearing"] + 540.0) % 360.0) - 180.0)
                    if 40.0 <= diff <= 125.0:
                        # Order via-points so the first one is closer to P_split and the second closer to Home
                        d1_o = haversine_m(origin, (s1["lat"], s1["lon"]))
                        d2_o = haversine_m(origin, (s2["lat"], s2["lon"]))
                        a, b_s = (s1, s2) if d1_o <= d2_o else (s2, s1)
                        mid_b = self._blend_bearings(a["bearing"], b_s["bearing"])
                        sep = abs(((mid_b - shared_bearing_deg + 540.0) % 360.0) - 180.0)
                        q = (a["q"] + b_s["q"]) / 2.0 + (sep / 180.0) * 18.0 + rng.uniform(-2.0, 2.0)
                        raw_pairs.append((q, mid_b, a, b_s))
            raw_pairs.sort(key=lambda x: -x[0])
            for _, mid_b, sa, sb in raw_pairs[:4]:
                candidates_spec.append((mid_b, (sa["lat"], sa["lon"]), (sb["lat"], sb["lon"])))

        if not candidates_spec:
            # Geometric fallback arcs away from shared_bearing_deg
            for off in (180.0, 130.0, -130.0, 95.0, -95.0):
                mb = (shared_bearing_deg + off) % 360.0
                p1 = offset_latlon(home[0], home[1], ring_dist_m, (mb - 32.0) % 360.0)
                p2 = offset_latlon(home[0], home[1], ring_dist_m, (mb + 32.0) % 360.0)
                if haversine_m(origin, p2) < haversine_m(origin, p1):
                    p1, p2 = p2, p1
                candidates_spec.append((mb, p1, p2))

        def _passes_home_mid(pts: list[tuple[float, float]]) -> bool:
            if len(pts) < 12:
                return False
            lo = max(2, int(len(pts) * 0.12))
            hi = min(len(pts) - 2, int(len(pts) * 0.85))
            for p in pts[lo:hi]:
                if haversine_m(p, home) < 125.0:
                    return True
            return False

        def _eval_arc(spec: tuple[float, tuple[float, float], tuple[float, float]]) -> dict[str, Any] | None:
            mid_b, p1, p2 = spec
            sess = requests.Session()
            sess.headers.update({"User-Agent": USER_AGENT})
            costing = "bicycle"
            res = self._request_arc_via_points(
                sess, origin, home, [p1, p2], costing, intensity_bucket,
                origin_heading=split_heading_deg, bearing_deg=mid_b,
            )
            if not res:
                return None

            # One radial distance correction so solo_m lands tightly in [-1%, +5%]
            ratio = res["dist_m"] / solo_m
            if (ratio < 0.985 or ratio > 1.055) and 0.55 <= ratio <= 1.85:
                aim = 1.020
                sc = max(0.55, min(1.65, 0.15 + 0.85 * (aim / ratio)))
                q1 = offset_latlon(home[0], home[1], haversine_m(home, p1) * sc, initial_bearing_deg(home, p1))
                q2 = offset_latlon(home[0], home[1], haversine_m(home, p2) * sc, initial_bearing_deg(home, p2))
                res2 = self._request_arc_via_points(
                    sess, origin, home, [q1, q2], costing, intensity_bucket,
                    origin_heading=split_heading_deg, bearing_deg=mid_b,
                )
                if res2 and abs(res2["dist_m"] / solo_m - 1.02) < abs(ratio - 1.02):
                    res = res2

            final_ratio = res["dist_m"] / solo_m
            if final_ratio < 0.82 or final_ratio > 1.14:
                return None

            pts = res["pts"]
            if haversine_m(pts[0], origin) > 150.0 or haversine_m(pts[-1], home) > 150.0:
                return None

            wps = build_turn_waypoints(pts, res["maneuvers"])
            spurs = detect_spurs_and_reversals(pts, wps)
            geom = compute_geometry_metrics(pts)
            smooth = analyze_turn_smoothness(wps, res["dist_m"])
            n_turns = int(smooth["n_turns"])
            turns_per_km = n_turns / max(0.5, res["dist_m"] / 1000.0)
            attrs = self._trace_road_attributes(sess, pts, costing)
            base_score, metrics = score_candidate(
                dist_m=res["dist_m"],
                target_m=solo_m,
                geom={
                    **geom,
                    "u_turns": sum(1 for w in wps if w.get("Turn") == "around"),
                    "wp_reversals": spurs["wp_reversals"],
                    "geo_reversals": spurs["geo_reversals"],
                    "mid_overlap_m": spurs["mid_overlap_m"],
                    "zigzag_clusters": count_zigzag_clusters(wps),
                    "short_turns": int(smooth["short_turns"]),
                    "micro_jogs": int(smooth["micro_jogs"]),
                    "avg_leg_m": float(smooth["avg_leg_m"]),
                },
                attrs=attrs,
                turns_per_km=turns_per_km,
                intensity_bucket=intensity_bucket,
                bearing_deg=mid_b,
            )

            # Strict anti-overlap with shared prefix + anti-pass-home-twice penalties!
            shared_sim = track_similarity(pts, shared_prefix_pts)
            passes_home = _passes_home_mid(pts)
            rank_score = base_score
            if shared_sim <= 0.08:
                rank_score += 20.0
            elif shared_sim <= 0.16:
                rank_score += 6.0 - (shared_sim - 0.08) * 100.0
            else:
                rank_score -= 30.0 + (shared_sim - 0.16) * 140.0
            if passes_home:
                rank_score -= 45.0
            if spurs["wp_reversals"] > 0 or spurs["geo_reversals"] > 0 or spurs["mid_overlap_m"] > 80:
                rank_score -= 22.0

            metrics["n_turns"] = n_turns
            metrics["shared_overlap_pct"] = round(shared_sim * 100.0, 1)
            return {
                "res": res,
                "wps": wps,
                "score": base_score,
                "rank_score": rank_score,
                "shared_sim": shared_sim,
                "passes_home": passes_home,
                "metrics": metrics,
                "bearing": mid_b,
                "costing": costing,
            }

        evaluated: list[dict[str, Any]] = []
        with ThreadPoolExecutor(max_workers=2) as pool:
            for item in pool.map(_eval_arc, candidates_spec):
                if item is not None:
                    evaluated.append(item)

        if not evaluated:
            return None

        evaluated.sort(key=lambda x: (not x["passes_home"], x["shared_sim"] <= 0.18, x["rank_score"]), reverse=True)
        best = evaluated[0]
        sess_el = requests.Session()
        sess_el.headers.update({"User-Agent": USER_AGENT})
        elevs, gain_m = self._fetch_elevations_batch(sess_el, [best["res"]["pts"]])[0]
        pts = best["res"]["pts"]
        track = [
            {"Lat": round(pts[i][0], 6), "Lon": round(pts[i][1], 6), "Ele": elevs[i]}
            for i in range(len(pts))
        ]
        c_dir = compass_label_nl(best["bearing"])
        km_str = f"{best['res']['dist_m'] / 1000.0:.1f}".replace(".", ",")
        return GeneratedRoute(
            label=f"{c_dir} · {km_str} km",
            compass_dir=c_dir,
            bearing_deg=round(best["bearing"], 1),
            costing=best["costing"],
            distance_m=round(best["res"]["dist_m"], 1),
            target_distance_m=round(solo_m, 1),
            elevation_gain_m=gain_m,
            quality_score=best["score"],
            track=track,
            waypoints=best["wps"],
            encoded_path=encode_polyline5(pts),
            metrics=best["metrics"],
        )
