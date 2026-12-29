"""Valhalla (OpenStreetMap) loop generator, road-attribute auditor & turn-cue builder."""

from __future__ import annotations

import ipaddress
import logging
import math
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from urllib.parse import urlparse

import requests
from requests.adapters import HTTPAdapter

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
    point_to_track_min_dist_m,
    prune_spurs_from_track,
    segment_min_dist_to_point_m,
    signed_turn_angle_deg,
    track_bearing_around,
    track_similarity,
)
from routing.models import GeneratedRoute
from routing.osm_features import LocalOsmEnvIndex
from routing.scoring import analyze_turn_smoothness, count_zigzag_clusters, score_candidate

logger = logging.getLogger(__name__)

DEFAULT_VALHALLA_URL = "https://valhalla1.openstreetmap.de"
USER_AGENT = "RunCoach/1.0 (+self-hosted-adaptive-running-coach)"


def _is_local_url(url: str) -> bool:
    """Return True when `url` points to a local/LAN/Docker Valhalla instance (no public rate limit)."""
    raw = (url or "").strip()
    if not raw:
        return False
    host = (urlparse(raw).hostname or "").strip().lower()
    if not host:
        return False
    if host in ("localhost", "valhalla") or host.endswith((".local", ".internal", ".lan", ".home", ".thuis")):
        return True
    try:
        ip = ipaddress.ip_address(host)
        return bool(ip.is_private or ip.is_loopback or ip.is_link_local)
    except ValueError:
        # Single-label Docker Compose service name without dots (e.g. http://valhalla-nl:8002)
        return "." not in host


def _sample_exclude_points(
    pts: list[tuple[float, float]],
    *,
    max_pts: int = 8,
    avoid_pts: tuple[tuple[float, float], ...] = (),
    min_clear_m: float = 185.0,
    min_spacing_m: float = 160.0,
) -> list[tuple[float, float]]:
    """Sample interior points along `pts` suitable for Valhalla `exclude_locations`."""
    if len(pts) < 6 or max_pts <= 0:
        return []
    cum = cumulative_distances_m(pts)
    total = cum[-1]
    if total < 450.0:
        return []
    candidates: list[tuple[float, float]] = []
    # Walk from 12% to 88% of track length
    lo_d = total * 0.12
    hi_d = total * 0.88
    for p, d in zip(pts, cum):
        if d < lo_d or d > hi_d:
            continue
        if any(haversine_m(p, ap) < min_clear_m for ap in avoid_pts):
            continue
        if candidates and haversine_m(p, candidates[-1]) < min_spacing_m:
            continue
        candidates.append(p)
    if len(candidates) <= max_pts:
        return candidates
    step = len(candidates) / float(max_pts)
    return [candidates[int(i * step)] for i in range(max_pts)]


def _extract_spur_excludes(
    pts: list[tuple[float, float]],
    clean_res: list[tuple[float, float]],
    wps: list[dict[str, Any]],
    *,
    avoid_pts: tuple[tuple[float, float], ...] = (),
    max_pts: int = 4,
    min_clear_m: float = 120.0,
) -> list[tuple[float, float]]:
    """Extract dead-end / spur tip coordinates to feed into Valhalla `exclude_locations`.

    Combines explicit U-turn waypoint tips (`Turn == 'around'` or `|angle| >= 145 deg`)
    with points from `pts` that were pruned away from `clean_res` (> 40 m off the clean
    body), so re-routing actively avoids entering the dead-end spur again.
    """
    raw: list[tuple[float, tuple[float, float]]] = []
    for w in wps:
        if w.get("type") != "turn":
            continue
        ang = abs(float(w.get("angle", 0.0)))
        if w.get("Turn") == "around" or ang >= 145.0:
            p = (float(w["wLat"]), float(w["wLon"]))
            raw.append((1000.0 + ang, p))
    if len(pts) >= 6 and len(clean_res) >= 6:
        step = max(1, len(pts) // 90)
        for p in pts[2:-2:step]:
            d_off = point_to_track_min_dist_m(p, clean_res, step_m=30.0)
            if d_off >= 40.0:
                raw.append((d_off, p))
    if not raw:
        return []
    raw.sort(key=lambda x: -x[0])
    chosen: list[tuple[float, float]] = []
    for _, p in raw:
        if len(chosen) >= max_pts:
            break
        if any(haversine_m(p, ap) < min_clear_m for ap in avoid_pts):
            continue
        if any(haversine_m(p, cp) < 110.0 for cp in chosen):
            continue
        chosen.append(p)
    return chosen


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
    """Collapse noisy split-crossing chicanes & duplicate same-street split turns into clean cues."""
    if len(waypoints) <= 3:
        return waypoints
    out: list[dict[str, Any]] = [waypoints[0]]
    turns = waypoints[1:-1]
    i = 0
    while i < len(turns):
        if i + 1 < len(turns):
            w1 = turns[i]
            w2 = turns[i + 1]
            # Never swallow or merge an explicit Joint Run split cue
            if not w1.get("joint_split") and not w2.get("joint_split"):
                gap_m = float(w2["dist"]) - float(w1["dist"])
                s1 = str(w1.get("Street1") or "").strip().lower()
                s2 = str(w2.get("Street1") or "").strip().lower()
                same_or_unnamed = (s1 == s2) or (not s1) or (not s2)
                a1 = float(w1.get("angle", 0.0))
                a2 = float(w2.get("angle", 0.0))
                opposite = (a1 * a2) < 0.0
                same_dir = (a1 * a2) > 0.0
                if same_or_unnamed and ((gap_m <= 75.0 and opposite) or (gap_m <= 55.0 and same_dir)):
                    b_before, _ = track_bearing_around(pts, cum, int(w1["trackIndex"]), window_m=32.0)
                    _, b_after = track_bearing_around(pts, cum, int(w2["trackIndex"]), window_m=32.0)
                    net_ang = signed_turn_angle_deg(b_before, b_after)
                    if abs(net_ang) < 35.0 and opposite:
                        i += 2
                        continue
                    merged = dict(w1)
                    merged["angle"] = round(net_ang, 2)
                    merged["heading"] = round(b_after, 2)
                    if abs(net_ang) >= 165.0 or w1.get("Turn") == "around" or w2.get("Turn") == "around":
                        merged["Turn"] = "around"
                    else:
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
    """Client & multi-candidate loop generator backed by Valhalla (self-hosted local or FOSSGIS)."""

    _LOCATE_CACHE_TTL_SEC = 3600.0
    _LOCATE_CACHE_MAX = 64
    _COVERAGE_CACHE_TTL_SEC = 300.0
    _COVERAGE_FAIL_TTL_SEC = 30.0

    def __init__(
        self,
        base_url: str = DEFAULT_VALHALLA_URL,
        timeout: int = 12,
        *,
        fallback_url: str | None = None,
        osm_env: LocalOsmEnvIndex | None = None,
    ) -> None:
        self.base_url = (base_url or DEFAULT_VALHALLA_URL).rstrip("/")
        self.is_local = _is_local_url(self.base_url)
        if fallback_url is not None:
            fb = fallback_url.strip().rstrip("/")
            self.fallback_url: str | None = fb if (fb and fb != self.base_url) else None
        else:
            self.fallback_url = DEFAULT_VALHALLA_URL if self.is_local else None
        self.osm_env = osm_env
        self.timeout = timeout
        self._session = requests.Session()
        self._session.headers.update({"User-Agent": USER_AGENT})
        adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16)
        self._session.mount("https://", adapter)
        self._session.mount("http://", adapter)
        self._cache_lock = threading.Lock()
        self._locate_cache: dict[tuple[str, float, float, int, int], tuple[float, list[dict[str, Any]]]] = {}
        self._health_lock = threading.Lock()
        self._coverage_cache: dict[tuple[float, float], tuple[float, bool]] = {}

    def _is_local_covered(self, lat: float, lon: float) -> bool:
        """Check via a fast cached `/locate` probe (~4 ms) whether local Valhalla is up & covers `(lat, lon)`.

        Works automatically with ANY regional `.osm.pbf` extract (no hardcoded country bounds):
        returns True when the local server responds with nearby road edges, and False when
        unreachable or when `(lat, lon)` lies outside the local tileset (e.g. traveling abroad).
        """
        if not self.is_local:
            return False
        cell = (round(lat, 1), round(lon, 1))
        now = time.monotonic()
        with self._health_lock:
            hit = self._coverage_cache.get(cell)
            if hit:
                ts, ok = hit
                ttl = self._COVERAGE_CACHE_TTL_SEC if ok else self._COVERAGE_FAIL_TTL_SEC
                if (now - ts) < ttl:
                    return ok
        ok_now = False
        try:
            r = self._session.post(
                f"{self.base_url}/locate",
                json={"locations": [{"lat": lat, "lon": lon}], "costing": "bicycle"},
                timeout=1.5,
            )
            if r.status_code == 200:
                payload = r.json()
                if isinstance(payload, list) and payload and payload[0].get("edges"):
                    ok_now = True
        except Exception:
            ok_now = False
        with self._health_lock:
            if len(self._coverage_cache) >= 64:
                self._coverage_cache.clear()
            self._coverage_cache[cell] = (now, ok_now)
        return ok_now

    def _resolve_backend(self, lat: float, lon: float) -> tuple[str, bool]:
        """Choose local self-hosted Valhalla (when reachable & covering `(lat, lon)`) or fallback."""
        if not self.is_local:
            return (self.base_url, False)
        if self._is_local_covered(lat, lon):
            return (self.base_url, True)
        if self.fallback_url:
            logger.info(
                "Using Valhalla fallback %s for (%.4f, %.4f)",
                self.fallback_url,
                lat,
                lon,
            )
            return (self.fallback_url, False)
        return (self.base_url, True)

    def _post_json(
        self,
        endpoint: str,
        body: dict[str, Any],
        *,
        session: requests.Session | None = None,
        timeout: int | None = None,
        base_url: str | None = None,
        local_fast: bool = False,
    ) -> Any | None:
        """POST JSON to Valhalla with pooled keep-alive & 429/5xx exponential backoff retry."""
        sess = session or self._session
        root = (base_url or self.base_url).rstrip("/")
        url = f"{root}/{endpoint.lstrip('/')}"
        req_timeout = timeout or (6 if local_fast else self.timeout)
        max_attempts = 2 if local_fast else 3
        for attempt in range(max_attempts):
            try:
                resp = sess.post(url, json=body, timeout=req_timeout)
                if resp.status_code in (429, 502, 503, 504) and attempt < max_attempts - 1:
                    time.sleep((0.15 if local_fast else 1.1) * (attempt + 1))
                    continue
                if resp.status_code != 200:
                    return None
                return resp.json()
            except Exception as exc:
                if attempt < max_attempts - 1:
                    time.sleep((0.15 if local_fast else 0.8) * (attempt + 1))
                    continue
                logger.debug("Valhalla /%s failed: %s", endpoint, exc)
                return None
        return None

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
                "walkway_factor": 0.60,
                "sidewalk_factor": 2.60,
                "alley_factor": 24.0,
                "driveway_factor": 40.0,
                "step_penalty": 120,
                "maneuver_penalty": 38,
                "service_penalty": 65,
                "service_factor": 3.0,
                "use_living_streets": 0.05,
                "use_hills": 0.15 if is_fast else 0.25,
                "max_hiking_difficulty": 0 if is_fast else 1,
                "walking_speed": 10.0,
                "use_ferry": 0.0,
                "use_tracks": 0.15 if is_fast else 0.80,
            }
        }

    @staticmethod
    def _blend_bearings(b1: float, b2: float) -> float:
        x = math.cos(math.radians(b1)) + math.cos(math.radians(b2))
        y = math.sin(math.radians(b1)) + math.sin(math.radians(b2))
        return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0

    def _isochrone_multi_ring_probes(
        self,
        session: requests.Session | None,
        start: tuple[float, float],
        road_dists_m: list[float],
        n_sectors: int = 16,
        *,
        base_url: str | None = None,
        local_fast: bool = False,
    ) -> list[list[tuple[float, float, float]]]:
        """Sample `n_sectors` compass probes on 1..N road-distance `/isochrone` contours in ONE call.

        Returns one probe list `[(bearing, lat, lon), ...]` per requested distance in
        `road_dists_m`. Adapts naturally to railways, canals, and highways.
        """
        if not road_dists_m:
            return []
        dists_km = [round(max(0.4, min(25.0, d / 1000.0)), 2) for d in road_dists_m]
        unique_km = sorted(set(dists_km))
        data = self._post_json(
            "isochrone",
            {
                "locations": [{"lat": start[0], "lon": start[1]}],
                "costing": "bicycle",
                "contours": [{"distance": dk} for dk in unique_km],
                "polygons": False,
                "denoise": 0.2,
                "generalize": 60,
            },
            session=session,
            base_url=base_url,
            local_fast=local_fast,
        )
        if not isinstance(data, dict):
            return [[] for _ in road_dists_m]
        feats = data.get("features") or []
        if not feats:
            return [[] for _ in road_dists_m]

        feat_pts_by_contour: list[tuple[float, list[tuple[float, float]]]] = []
        for f in feats:
            props = f.get("properties") or {}
            c_val = float(props.get("contour", 0.0) or 0.0)
            raw_coords = (f.get("geometry") or {}).get("coordinates") or []
            pts: list[tuple[float, float]] = []
            if raw_coords and isinstance(raw_coords[0][0], (int, float)):
                pts = [(float(c[1]), float(c[0])) for c in raw_coords if len(c) >= 2]
            else:
                for line in raw_coords:
                    for c in line:
                        if len(c) >= 2:
                            pts.append((float(c[1]), float(c[0])))
            if len(pts) >= 8:
                feat_pts_by_contour.append((c_val, pts))

        if not feat_pts_by_contour:
            return [[] for _ in road_dists_m]

        step_deg = 360.0 / n_sectors
        half_w = step_deg * 0.55
        rings_out: list[list[tuple[float, float, float]]] = []
        for req_m, req_km in zip(road_dists_m, dists_km):
            # Match closest returned contour (handles float rounding & single-contour mock tests)
            _, pts = min(feat_pts_by_contour, key=lambda item: abs(item[0] - req_km))
            probes: list[tuple[float, float, float]] = []
            fallback_r = req_m * 0.72
            for k in range(n_sectors):
                b = (k * step_deg) % 360.0
                best_pt: tuple[float, float] | None = None
                best_dist = -1.0
                for p in pts:
                    pb = initial_bearing_deg(start, p)
                    if abs(((pb - b + 540.0) % 360.0) - 180.0) <= half_w:
                        d_here = haversine_m(start, p)
                        if d_here > best_dist:
                            best_dist = d_here
                            best_pt = p
                if best_pt is None:
                    best_pt = offset_latlon(start[0], start[1], fallback_r, b)
                probes.append((b, best_pt[0], best_pt[1]))
            rings_out.append(probes)
        return rings_out

    def _isochrone_ring_probes(
        self,
        session: requests.Session | None,
        start: tuple[float, float],
        road_dist_m: float,
        n_sectors: int = 16,
        *,
        base_url: str | None = None,
        local_fast: bool = False,
    ) -> list[tuple[float, float, float]]:
        """Sample `n_sectors` compass probes directly on a real road-distance `/isochrone` contour."""
        rings = self._isochrone_multi_ring_probes(
            session,
            start,
            [road_dist_m],
            n_sectors=n_sectors,
            base_url=base_url,
            local_fast=local_fast,
        )
        return rings[0] if rings else []

    @staticmethod
    def _pick_best_locate_edge(
        item: dict[str, Any],
        *,
        dist_weight: float = 0.015,
    ) -> tuple[dict[str, Any] | None, float, int]:
        """Select the highest-quality non-deadend, non-busy rural/cycleway edge from a /locate item."""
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
            q -= float(e.get("distance") or 0.0) * dist_weight
            if q > best_q:
                best_q = q
                best_e = e
        return best_e, best_q, n_edges

    def _snap_verified_vias(
        self,
        session: requests.Session | None,
        via_pts: list[tuple[float, float]],
        *,
        radius_m: int = 145,
        base_url: str | None = None,
        local_fast: bool = False,
    ) -> list[tuple[float, float]]:
        """Snap scaled via-points to nearby verified non-deadend roads via one fast `/locate` call.

        Uses stronger proximity weighting (`dist_weight=0.14`) so secant distance steps stay
        on the newly reached outer/inner road instead of snapping back to the previous road,
        while still filtering out dead-end farm lanes, driveways, and busy highways (~4 ms).
        """
        if not via_pts:
            return []
        locs = [{"lat": p[0], "lon": p[1], "radius": radius_m} for p in via_pts]
        data = self._post_json(
            "locate",
            {"locations": locs, "costing": "bicycle", "verbose": True},
            session=session,
            base_url=base_url,
            local_fast=local_fast,
        )
        if not isinstance(data, list) or len(data) != len(via_pts):
            return list(via_pts)
        snapped: list[tuple[float, float]] = []
        for orig, item in zip(via_pts, data):
            best_e, _, _ = self._pick_best_locate_edge(item, dist_weight=0.14)
            if best_e and "correlated_lat" in best_e and "correlated_lon" in best_e:
                snapped.append((float(best_e["correlated_lat"]), float(best_e["correlated_lon"])))
            else:
                snapped.append(orig)
        return snapped

    def _locate_multi_ring_anchors(
        self,
        session: requests.Session | None,
        start: tuple[float, float],
        target_m: float,
        preferred_bearing: float | None = None,
        n_sectors: int = 16,
        *,
        base_url: str | None = None,
    ) -> tuple[list[dict[str, Any]], list[tuple[float, float, float]]]:
        """Fetch 3 concentric road-distance isochrone rings in ONE call & snap inner+mid via ONE /locate.

        Returns `(anchors, outer_apex_probes)` where `anchors` contains verified non-deadend
        road anchors from both inner (`0.25 * target_m`) and mid (`0.32 * target_m`) road-distance
        contours, and `outer_apex_probes` (`0.40 * target_m`) feeds excluded-return synthesis.
        """
        eff_url = (base_url or self.base_url).rstrip("/")
        cache_key = (
            f"{eff_url}|mring",
            round(start[0], 4),
            round(start[1], 4),
            int(round(target_m / 250.0)),
            int(n_sectors),
        )
        now = time.monotonic()
        cached_raw: list[dict[str, Any]] | None = None
        outer_probes: list[tuple[float, float, float]] = []
        with self._cache_lock:
            hit = self._locate_cache.get(cache_key)
            if hit and (now - hit[0]) < self._LOCATE_CACHE_TTL_SEC:
                # Stored as [anchor_dicts..., {"_outer_probes": [...]}]
                cached_raw = [dict(s) for s in hit[1] if "_outer_probes" not in s]
                for s in hit[1]:
                    if "_outer_probes" in s:
                        outer_probes = list(s["_outer_probes"])

        if cached_raw is None:
            d_inner = target_m * (0.245 if target_m <= 4200.0 else (0.270 if target_m <= 6500.0 else 0.255))
            d_mid = target_m * (0.305 if target_m <= 4200.0 else (0.335 if target_m <= 6500.0 else 0.325))
            d_outer = target_m * 0.40
            iso_rings = self._isochrone_multi_ring_probes(
                session,
                start,
                [d_inner, d_mid, d_outer],
                n_sectors=n_sectors,
                base_url=eff_url,
                local_fast=True,
            )
            inner_probes = iso_rings[0] if len(iso_rings) > 0 else []
            mid_probes = iso_rings[1] if len(iso_rings) > 1 else []
            outer_probes = iso_rings[2] if len(iso_rings) > 2 else []
            if not mid_probes:
                # Fall back to standard single ring if /isochrone unavailable
                fallback = self._locate_rural_ring(
                    session,
                    start,
                    ring_dist_m=target_m * 0.22,
                    preferred_bearing=preferred_bearing,
                    n_sectors=n_sectors,
                    base_url=eff_url,
                    local_fast=True,
                    use_isochrone=False,
                )
                return fallback, outer_probes

            rad = int(min(340.0, max(150.0, target_m * 0.055)))
            locs: list[dict[str, Any]] = []
            meta: list[tuple[int, float]] = []
            for ring_idx, probes in ((0, inner_probes), (1, mid_probes)):
                for b, lat, lon in probes:
                    locs.append({"lat": lat, "lon": lon, "radius": rad})
                    meta.append((ring_idx, b))
            data = self._post_json(
                "locate",
                {"locations": locs, "costing": "bicycle", "verbose": True},
                session=session,
                base_url=eff_url,
                local_fast=True,
            )
            if not isinstance(data, list) or len(data) != len(meta):
                return [], outer_probes

            cached_raw = []
            for (ring_idx, b), item in zip(meta, data):
                best_e, best_q, n_edges = self._pick_best_locate_edge(item)
                if not best_e:
                    continue
                lat_c = float(best_e["correlated_lat"])
                lon_c = float(best_e["correlated_lon"])
                # Deduplicate identical snapped road across inner/mid rings
                if any(
                    haversine_m((lat_c, lon_c), (prev["lat"], prev["lon"])) < 90.0
                    for prev in cached_raw
                ):
                    continue
                cached_raw.append({
                    "bearing": b,
                    "ring": ring_idx,
                    "lat": lat_c,
                    "lon": lon_c,
                    "q": best_q,
                    "n_edges": n_edges,
                })
            if cached_raw and self.osm_env is not None and self.osm_env.available:
                bonuses = self.osm_env.sector_nature_bonuses(cached_raw)
                for s, bon in zip(cached_raw, bonuses):
                    s["q"] += bon
                    s["nature_bonus"] = bon
            if cached_raw:
                with self._cache_lock:
                    if len(self._locate_cache) >= self._LOCATE_CACHE_MAX:
                        oldest_k = min(self._locate_cache, key=lambda k: self._locate_cache[k][0])
                        self._locate_cache.pop(oldest_k, None)
                    store = [dict(s) for s in cached_raw] + [{"_outer_probes": list(outer_probes)}]
                    self._locate_cache[cache_key] = (now, store)

        anchors: list[dict[str, Any]] = []
        for s in cached_raw:
            item_s = dict(s)
            if preferred_bearing is not None:
                ang_diff = abs(((item_s["bearing"] - preferred_bearing + 540.0) % 360.0) - 180.0)
                if ang_diff <= 70.0:
                    item_s["q"] += 28.0 - (ang_diff / 70.0) * 14.0
                else:
                    item_s["q"] -= 25.0
            anchors.append(item_s)
        anchors.sort(key=lambda x: -x["q"])
        return anchors, outer_probes

    def _locate_rural_ring(
        self,
        session: requests.Session | None,
        start: tuple[float, float],
        ring_dist_m: float,
        preferred_bearing: float | None = None,
        n_sectors: int = 16,
        *,
        base_url: str | None = None,
        local_fast: bool = False,
        use_isochrone: bool = False,
    ) -> list[dict[str, Any]]:
        """Scan a 360-degree ring via Valhalla /locate to discover non-deadend rural roads.

        When `use_isochrone=True` (local N100 mode), probe coordinates are placed on the
        real road-distance `/isochrone` contour (`road_dist_m = ring_dist_m * 1.34`) instead
        of a fixed Euclidean circle so railway/canal barriers never skew anchor distances.
        Caches raw unweighted sector anchors in-memory (1h TTL) and enriches with local OSM
        forest/water bonuses when available.
        """
        eff_url = (base_url or self.base_url).rstrip("/")
        iso_tag = 1 if use_isochrone else 0
        cache_key = (
            f"{eff_url}|iso={iso_tag}",
            round(start[0], 4),
            round(start[1], 4),
            int(round(ring_dist_m / 65.0)),
            int(n_sectors),
        )
        now = time.monotonic()
        raw_sectors: list[dict[str, Any]] | None = None
        with self._cache_lock:
            hit = self._locate_cache.get(cache_key)
            if hit and (now - hit[0]) < self._LOCATE_CACHE_TTL_SEC:
                raw_sectors = [dict(s) for s in hit[1]]

        if raw_sectors is None:
            rad = int(min(380.0, max(160.0, ring_dist_m * 0.25)))
            locs: list[dict[str, Any]] = []
            bearings: list[float] = []
            iso_probes = (
                self._isochrone_ring_probes(
                    session,
                    start,
                    road_dist_m=ring_dist_m * 1.34,
                    n_sectors=n_sectors,
                    base_url=eff_url,
                    local_fast=local_fast,
                )
                if use_isochrone
                else []
            )
            if iso_probes:
                for b, lat, lon in iso_probes:
                    locs.append({"lat": lat, "lon": lon, "radius": rad})
                    bearings.append(b)
            else:
                step_deg = 360.0 / n_sectors
                for k in range(n_sectors):
                    b = (k * step_deg) % 360.0
                    lat, lon = offset_latlon(start[0], start[1], ring_dist_m, b)
                    locs.append({"lat": lat, "lon": lon, "radius": rad})
                    bearings.append(b)
            data = self._post_json(
                "locate",
                {"locations": locs, "costing": "bicycle", "verbose": True},
                session=session,
                base_url=eff_url,
                local_fast=local_fast,
            )
            if not isinstance(data, list) or len(data) != len(bearings):
                return []

            raw_sectors = []
            for b, item in zip(bearings, data):
                best_e, best_q, n_edges = self._pick_best_locate_edge(item)
                if best_e:
                    raw_sectors.append({
                        "bearing": b,
                        "lat": float(best_e["correlated_lat"]),
                        "lon": float(best_e["correlated_lon"]),
                        "q": best_q,
                        "n_edges": n_edges,
                    })
            if raw_sectors and self.osm_env is not None and self.osm_env.available:
                bonuses = self.osm_env.sector_nature_bonuses(raw_sectors)
                for s, bon in zip(raw_sectors, bonuses):
                    s["q"] += bon
                    s["nature_bonus"] = bon
            if raw_sectors:
                with self._cache_lock:
                    if len(self._locate_cache) >= self._LOCATE_CACHE_MAX:
                        oldest_k = min(self._locate_cache, key=lambda k: self._locate_cache[k][0])
                        self._locate_cache.pop(oldest_k, None)
                    self._locate_cache[cache_key] = (now, [dict(s) for s in raw_sectors])

        sectors: list[dict[str, Any]] = []
        for s in raw_sectors:
            item_s = dict(s)
            if preferred_bearing is not None:
                ang_diff = abs(((item_s["bearing"] - preferred_bearing + 540.0) % 360.0) - 180.0)
                if ang_diff <= 70.0:
                    item_s["q"] += 28.0 - (ang_diff / 70.0) * 14.0
                else:
                    item_s["q"] -= 25.0
            sectors.append(item_s)
        sectors.sort(key=lambda x: -x["q"])
        return sectors

    def locate_rural_ring(
        self,
        start_lat: float,
        start_lon: float,
        ring_dist_m: float,
        preferred_bearing: float | None = None,
        n_sectors: int = 16,
    ) -> list[dict[str, Any]]:
        """Public cached 360-degree rural anchor scan (reusable across Joint Run branches)."""
        active_url, using_local = self._resolve_backend(float(start_lat), float(start_lon))
        return self._locate_rural_ring(
            self._session,
            (float(start_lat), float(start_lon)),
            ring_dist_m=float(ring_dist_m),
            preferred_bearing=preferred_bearing,
            n_sectors=n_sectors,
            base_url=active_url,
            local_fast=using_local,
            use_isochrone=using_local,
        )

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
        exclude_locations: list[tuple[float, float]] | None = None,
        base_url: str | None = None,
        local_fast: bool = False,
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
        body: dict[str, Any] = {
            "locations": locs,
            "costing": costing,
            "costing_options": self._costing_options(costing, intensity_bucket),
            "directions_options": {"units": "kilometers", "language": "nl-NL"},
        }
        if exclude_locations:
            body["exclude_locations"] = [
                {"lat": round(p[0], 6), "lon": round(p[1], 6)} for p in exclude_locations[:16]
            ]
        data = self._post_json("route", body, session=session, base_url=base_url, local_fast=local_fast)
        if not data:
            return None
        trip = data.get("trip") or {}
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
            "shape": str(leg.get("shape") or ""),
            "maneuvers": leg.get("maneuvers") or [],
            "bearing_deg": bearing_deg,
            "costing": costing,
        }

    def _synthesize_excluded_loop(
        self,
        session: requests.Session,
        start: tuple[float, float],
        apex: tuple[float, float],
        target_m: float,
        costing: str,
        intensity_bucket: str,
        bearing_deg: float,
        *,
        base_url: str | None = None,
        local_fast: bool = False,
    ) -> dict[str, Any] | None:
        """Build an organic non-overlapping loop via Outbound -> exclude_locations -> Excluded Return.

        Routes `Start -> Apex` into a scenic rural sector, extracts interior points along
        the outbound leg into `exclude_locations`, and routes `Apex -> Start` avoiding
        those exact outbound roads. Only used when running against fast local Valhalla.
        """
        out_body: dict[str, Any] = {
            "locations": [
                {"lat": start[0], "lon": start[1], "type": "break"},
                {"lat": apex[0], "lon": apex[1], "type": "break", "radius": 180, "minimum_reachability": 500},
            ],
            "costing": costing,
            "costing_options": self._costing_options(costing, intensity_bucket),
            "directions_options": {"units": "kilometers", "language": "nl-NL"},
        }
        out_data = self._post_json("route", out_body, session=session, base_url=base_url, local_fast=local_fast)
        if not out_data:
            return None
        out_trip = out_data.get("trip") or {}
        out_legs = out_trip.get("legs") or []
        if not out_legs:
            return None
        out_pts = decode_polyline6(out_legs[0].get("shape") or "")
        out_dist = float((out_trip.get("summary") or {}).get("length", 0.0)) * 1000.0
        if len(out_pts) < 8 or out_dist < target_m * 0.25 or out_dist > target_m * 0.65:
            return None

        excludes = _sample_exclude_points(
            out_pts,
            max_pts=8,
            avoid_pts=(start, out_pts[-1]),
            min_clear_m=185.0,
            min_spacing_m=max(140.0, out_dist / 9.0),
        )
        if not excludes:
            return None

        # Place a gentle lateral via-point perpendicular to the outbound leg so return arcs cleanly around
        mid_pt = out_pts[len(out_pts) // 2]
        out_hdg = initial_bearing_deg(start, out_pts[-1])
        lat_dist = max(220.0, min(950.0, target_m * 0.12))
        raw_sides = [
            offset_latlon(mid_pt[0], mid_pt[1], lat_dist, (out_hdg + side) % 360.0)
            for side in (90.0, -90.0)
        ]
        if local_fast:
            raw_sides = self._snap_verified_vias(
                session, raw_sides, radius_m=240, base_url=base_url, local_fast=True
            )
        best_res: dict[str, Any] | None = None
        best_loss = 999.0
        for side_via in raw_sides:
            ret_body: dict[str, Any] = {
                "locations": [
                    {"lat": out_pts[-1][0], "lon": out_pts[-1][1], "type": "break"},
                    {"lat": side_via[0], "lon": side_via[1], "type": "through", "radius": 180, "minimum_reachability": 500},
                    {"lat": start[0], "lon": start[1], "type": "break"},
                ],
                "exclude_locations": [{"lat": round(p[0], 6), "lon": round(p[1], 6)} for p in excludes],
                "costing": costing,
                "costing_options": self._costing_options(costing, intensity_bucket),
                "directions_options": {"units": "kilometers", "language": "nl-NL"},
            }
            ret_data = self._post_json("route", ret_body, session=session, base_url=base_url, local_fast=local_fast)
            if not ret_data:
                continue
            ret_trip = ret_data.get("trip") or {}
            ret_legs = ret_trip.get("legs") or []
            if not ret_legs:
                continue
            ret_pts = decode_polyline6(ret_legs[0].get("shape") or "")
            ret_dist = float((ret_trip.get("summary") or {}).get("length", 0.0)) * 1000.0
            if len(ret_pts) < 8:
                continue
            tot_dist = out_dist + ret_dist
            ratio = tot_dist / target_m
            if ratio < 0.85 or ratio > 1.18:
                continue
            loss = abs(ratio - 1.022) + (0.45 if ratio < 0.998 else 0.0)
            if loss < best_loss:
                best_loss = loss
                off_idx = len(out_pts) - 1
                out_mans = [dict(m) for m in (out_legs[0].get("maneuvers") or []) if int(m.get("type", 0)) not in (4, 5, 6)]
                ret_mans = []
                for rm in (ret_legs[0].get("maneuvers") or []):
                    m_copy = dict(rm)
                    m_copy["begin_shape_index"] = int(m_copy.get("begin_shape_index", 0)) + off_idx
                    if int(m_copy.get("type", 0)) in (1, 2, 3):
                        # Convert return-leg start into an explicit turn maneuver at the apex
                        m_copy["type"] = 10
                    ret_mans.append(m_copy)
                best_res = {
                    "dist_m": tot_dist,
                    "pts": out_pts + ret_pts[1:],
                    "maneuvers": out_mans + ret_mans,
                    "bearing_deg": bearing_deg,
                    "costing": costing,
                }
        return best_res

    def _reroute_clean_body(
        self,
        session: requests.Session,
        start: tuple[float, float],
        clean_res: list[tuple[float, float]],
        costing: str,
        intensity_bucket: str,
        bearing_deg: float,
        n_via: int = 2,
        *,
        exclude_locations: list[tuple[float, float]] | None = None,
        base_url: str | None = None,
        local_fast: bool = False,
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
        body: dict[str, Any] = {
            "locations": locs,
            "costing": costing,
            "costing_options": self._costing_options(costing, intensity_bucket),
            "directions_options": {"units": "kilometers", "language": "nl-NL"},
        }
        if exclude_locations:
            body["exclude_locations"] = [
                {"lat": round(p[0], 6), "lon": round(p[1], 6)} for p in exclude_locations[:16]
            ]
        data = self._post_json("route", body, session=session, base_url=base_url, local_fast=local_fast)
        if not data:
            return None
        trip = data.get("trip") or {}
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
            "shape": str(leg.get("shape") or ""),
            "maneuvers": leg.get("maneuvers") or [],
            "bearing_deg": bearing_deg,
            "costing": costing,
        }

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
        base_url: str | None = None,
        local_fast: bool = False,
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
        data = self._post_json("route", body, session=session, base_url=base_url, local_fast=local_fast)
        if not data:
            return None
        trip = data.get("trip") or {}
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
            "shape": str(leg.get("shape") or ""),
            "maneuvers": leg.get("maneuvers") or [],
            "bearing_deg": bearing_deg,
            "costing": costing,
        }

    def _trace_road_attributes(
        self,
        session: requests.Session,
        pts: list[tuple[float, float]],
        costing: str,
        *,
        encoded_shape: str | None = None,
        base_url: str | None = None,
        local_fast: bool = False,
    ) -> dict[str, Any]:
        attrs_list = [
            "edge.road_class",
            "edge.use",
            "edge.surface",
            "edge.length",
            "edge.density",
            "node.type",
            "node.intersecting_edges.road_class",
        ]
        if encoded_shape and local_fast:
            body: dict[str, Any] = {
                "encoded_polyline": encoded_shape,
                "costing": costing,
                "shape_match": "map_snap",
                "filters": {"attributes": attrs_list, "action": "include"},
            }
        else:
            step = max(1, len(pts) // 80)
            sample = pts[::step]
            if sample[-1] != pts[-1]:
                sample.append(pts[-1])
            body = {
                "shape": [{"lat": p[0], "lon": p[1]} for p in sample],
                "costing": costing,
                "shape_match": "walk_or_snap",
                "filters": {"attributes": attrs_list, "action": "include"},
            }
        data = self._post_json("trace_attributes", body, session=session, base_url=base_url, local_fast=local_fast)
        if not data:
            return {}
        try:
            edges = data.get("edges") or []
            if not edges:
                return {}
            tot = busy = cycle_foot = quiet_road = rural = residential = paved = unpaved = 0.0
            dens_sum = high_dens = 0.0
            traffic_signals = 0
            busy_crossings = 0
            prev_busy_cross = False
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
                end_node = e.get("end_node") or {}
                if end_node.get("type") == "traffic_signal":
                    traffic_signals += 1
                is_busy_edge = rc in ("motorway", "trunk", "primary", "secondary")
                if is_busy_edge:
                    busy += seg_len
                    prev_busy_cross = False
                else:
                    crosses_busy = any(
                        str(ie.get("road_class") or "") in ("motorway", "trunk", "primary", "secondary")
                        for ie in (end_node.get("intersecting_edges") or [])
                    )
                    if crosses_busy and not prev_busy_cross:
                        busy_crossings += 1
                    prev_busy_cross = crosses_busy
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
                "traffic_signals": traffic_signals,
                "busy_crossings": busy_crossings,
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
        *,
        base_url: str | None = None,
        local_fast: bool = False,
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
            data = self._post_json(
                "height",
                {"shape": combined_shape, "range": False},
                session=session,
                timeout=max(8, self.timeout - 2),
                base_url=base_url,
                local_fast=local_fast,
            )
            if isinstance(data, dict):
                h_list = data.get("height") or []
                if len(h_list) == len(combined_shape):
                    all_raw_h = h_list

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

    def fetch_elevations_for_routes(self, routes: list[GeneratedRoute]) -> None:
        """Populate track elevations & elevation_gain_m for multiple routes in a single /height call."""
        if not routes:
            return
        pts_list = [[(float(p["Lat"]), float(p["Lon"])) for p in r.track] for r in routes]
        ref_pt = next((pts[0] for pts in pts_list if pts), None)
        active_url, using_local = (
            self._resolve_backend(ref_pt[0], ref_pt[1]) if ref_pt else (self.base_url, self.is_local)
        )
        elev_results = self._fetch_elevations_batch(
            self._session, pts_list, base_url=active_url, local_fast=using_local
        )
        for rt, (elevs, gain_m) in zip(routes, elev_results):
            if len(elevs) == len(rt.track):
                for p, ele in zip(rt.track, elevs):
                    p["Ele"] = ele
                rt.elevation_gain_m = gain_m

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
        recent_tracks: list[list[tuple[float, float]]] | None = None,
    ) -> list[GeneratedRoute]:
        """Generate and rank the top `count` distinct, spur-free rural running loops."""
        rng = random.Random(seed)
        start = (float(start_lat), float(start_lon))
        target_m = max(1400.0, float(target_distance_m))
        active_url, using_local = self._resolve_backend(start[0], start[1])

        def _dist_loss(d_m: float) -> float:
            r = d_m / target_m
            aim_r = 1.024 if using_local else 1.028
            return abs(r - aim_r) + (0.90 if r < 1.000 else 0.0)

        def _is_spur_clean(spurs: dict[str, int]) -> bool:
            return (
                spurs["wp_reversals"] == 0
                and spurs["geo_reversals"] == 0
                and spurs["mid_overlap_m"] <= 125
            )

        def _heal_if_spurred(
            sess: requests.Session,
            res: dict[str, Any],
            costing: str,
            n_via: int,
        ) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, int]]:
            wps = build_turn_waypoints(res["pts"], res["maneuvers"])
            spurs = detect_spurs_and_reversals(res["pts"], wps)
            if not _is_spur_clean(spurs):
                clean_res = prune_spurs_from_track(res["pts"])
                spur_excludes = (
                    _extract_spur_excludes(
                        res["pts"], clean_res, wps, avoid_pts=(start,), max_pts=4
                    )
                    if using_local
                    else []
                )
                healed = self._reroute_clean_body(
                    sess,
                    start,
                    clean_res,
                    costing,
                    intensity_bucket,
                    res["bearing_deg"],
                    n_via=n_via,
                    exclude_locations=spur_excludes or None,
                    base_url=active_url,
                    local_fast=using_local,
                )
                if not healed and spur_excludes:
                    healed = self._reroute_clean_body(
                        sess,
                        start,
                        clean_res,
                        costing,
                        intensity_bucket,
                        res["bearing_deg"],
                        n_via=n_via,
                        base_url=active_url,
                        local_fast=using_local,
                    )
                if healed and healed["dist_m"] >= target_m * (0.72 if using_local else 0.78):
                    wps_h = build_turn_waypoints(healed["pts"], healed["maneuvers"])
                    spurs_h = detect_spurs_and_reversals(healed["pts"], wps_h)
                    cur_bad = (spurs["wp_reversals"] + spurs["geo_reversals"], spurs["mid_overlap_m"])
                    new_bad = (spurs_h["wp_reversals"] + spurs_h["geo_reversals"], spurs_h["mid_overlap_m"])
                    if new_bad < cur_bad:
                        return healed, wps_h, spurs_h
            return res, wps, spurs

        traced_lock = threading.Lock()
        traced_pts: list[list[tuple[float, float]]] = []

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

            # Skip redundant /trace_attributes HTTP call if near-identical track was already traced
            with traced_lock:
                if any(track_similarity(pts, prev) >= 0.86 for prev in traced_pts):
                    return None
                traced_pts.append(pts)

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

            attrs = self._trace_road_attributes(
                sess,
                pts,
                costing,
                encoded_shape=res.get("shape") or None,
                base_url=active_url,
                local_fast=using_local,
            )
            env_metrics = (
                self.osm_env.evaluate_track(pts)
                if (self.osm_env is not None and self.osm_env.available)
                else None
            )
            recent_ov: float | None = None
            if recent_tracks:
                sims = [track_similarity(pts, rt_pts) for rt_pts in recent_tracks if len(rt_pts) >= 4]
                if sims:
                    recent_ov = max(sims)

            score, metrics = score_candidate(
                dist_m=res["dist_m"],
                target_m=target_m,
                geom=geom,
                attrs=attrs,
                turns_per_km=turns_per_km,
                intensity_bucket=intensity_bucket,
                bearing_deg=bearing,
                recent_bearings=recent_bearings,
                env_metrics=env_metrics,
                recent_track_overlap=recent_ov,
            )
            metrics["n_turns"] = n_turns
            metrics["backend"] = "local" if using_local else "fossgis"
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
                "is_clean": _is_spur_clean(spurs),
            }

        # Stage 1: Cached 360-degree /locate buitengebied radar
        # Local N100: ONE multi-contour /isochrone + ONE 32-pt /locate -> verified inner & mid rings + outer apexes!
        outer_apex_probes: list[tuple[float, float, float]] = []
        if using_local:
            sectors, outer_apex_probes = self._locate_multi_ring_anchors(
                self._session,
                start,
                target_m=target_m,
                preferred_bearing=preferred_bearing,
                n_sectors=16,
                base_url=active_url,
            )
        else:
            ring_mult = 0.205 if target_m <= 4200.0 else (0.226 if target_m <= 11500.0 else 0.215)
            sectors = self._locate_rural_ring(
                self._session,
                start,
                ring_dist_m=target_m * ring_mult,
                preferred_bearing=preferred_bearing,
                n_sectors=16,
                base_url=active_url,
                local_fast=False,
                use_isochrone=False,
            )

        evaluated: list[dict[str, Any]] = []

        if len(sectors) >= 4:
            top_s = sectors[: (22 if using_local else 10)]
            raw_pairs: list[tuple[float, float, dict[str, Any], dict[str, Any], bool]] = []
            for i, s1 in enumerate(top_s):
                for s2 in top_s[i + 1 :]:
                    diff = abs(((s2["bearing"] - s1["bearing"] + 540.0) % 360.0) - 180.0)
                    if 40.0 <= diff <= 112.0:
                        cw_diff = (s2["bearing"] - s1["bearing"]) % 360.0
                        a, b_s = (s1, s2) if cw_diff <= 180.0 else (s2, s1)
                        mid_b = (a["bearing"] + ((b_s["bearing"] - a["bearing"]) % 360.0) / 2.0) % 360.0
                        pa = (a["lat"], a["lon"])
                        pb = (b_s["lat"], b_s["lon"])
                        e_perim = haversine_m(start, pa) + haversine_m(pa, pb) + haversine_m(pb, start)
                        est_ratio = (e_perim * 1.35) / target_m
                        # Favor pairs whose Euclidean triangle perimeter naturally matches target_m
                        if 0.88 <= est_ratio <= 1.12:
                            perim_bonus = 9.0
                        elif 0.78 <= est_ratio <= 1.24:
                            perim_bonus = 3.0 - 15.0 * abs(est_ratio - 1.0)
                        else:
                            perim_bonus = -14.0 * abs(est_ratio - 1.0)
                        span_bonus = 5.0 if 50.0 <= diff <= 90.0 else 0.0
                        j_val = rng.uniform(-2.0, 2.0)
                        raw_pairs.append(((a["q"] + b_s["q"]) / 2.0 + span_bonus + perim_bonus + j_val, mid_b, a, b_s, True))
            raw_pairs.sort(key=lambda x: -x[0])

            # Pick diverse pairs spread across distinct compass bearings (broader search on local N100!)
            if using_local:
                max_stage1 = 10 if fast_mode else 16
            else:
                max_stage1 = 5 if fast_mode else 6
            chosen_pairs: list[tuple[float, float, dict[str, Any], dict[str, Any], bool]] = []
            use_cnt: dict[float, int] = {}
            chosen_mids: list[float] = []

            def _ang_diff(b1: float, b2: float) -> float:
                return abs(((b1 - b2 + 540.0) % 360.0) - 180.0)

            for min_sep in (28.0, 14.0, 0.0):
                for p in raw_pairs:
                    if len(chosen_pairs) >= max_stage1:
                        break
                    if p in chosen_pairs:
                        continue
                    mb = p[1]
                    ba, bb = p[2]["bearing"], p[3]["bearing"]
                    if min_sep > 0.0 and (use_cnt.get(ba, 0) >= 2 or use_cnt.get(bb, 0) >= 2):
                        continue
                    if min_sep > 0.0 and any(_ang_diff(mb, cm) < min_sep for cm in chosen_mids):
                        continue
                    chosen_pairs.append(p)
                    chosen_mids.append(mb)
                    use_cnt[ba] = use_cnt.get(ba, 0) + 1
                    use_cnt[bb] = use_cnt.get(bb, 0) + 1
                if len(chosen_pairs) >= max_stage1:
                    break

            def _eval_rural_pair(
                pair: tuple[float, float, dict[str, Any], dict[str, Any], bool],
                costing: str = "bicycle",
            ) -> dict[str, Any] | None:
                _, mid_b, sa, sb, forward = pair
                s1, s2 = (sa, sb) if forward else (sb, sa)
                p1 = (s1["lat"], s1["lon"])
                p2 = (s2["lat"], s2["lon"])
                sess = self._session
                n_via = 2

                # First call always uses exact verified /locate rural road coordinates
                res = self._request_loop_via_points(
                    sess,
                    start,
                    [p1, p2],
                    costing,
                    intensity_bucket,
                    bearing_deg=mid_b,
                    base_url=active_url,
                    local_fast=using_local,
                )
                if not res:
                    return None
                res, wps, spurs = _heal_if_spurred(sess, res, costing, n_via)

                # Local mode: bracketed secant distance convergence (up to 3 fast steps -> hits +0.5..+4.2%!)
                # Remote FOSSGIS: single lean adjustment step to respect 1 req/s rate limit
                aim = 1.025 if using_local else 1.032
                d1_0 = haversine_m(start, p1)
                d2_0 = haversine_m(start, p2)
                b1_0 = initial_bearing_deg(start, p1)
                b2_0 = initial_bearing_deg(start, p2)
                if using_local:
                    best_res, best_wps, best_spurs = res, wps, spurs
                    lo_sc: float | None = None
                    hi_sc: float | None = None
                    cur_sc = 1.0
                    same_road_streak = 0
                    last_ratio = res["dist_m"] / target_m
                    if last_ratio < aim:
                        lo_sc = cur_sc
                    else:
                        hi_sc = cur_sc
                    for _ in range(3):
                        br = best_res["dist_m"] / target_m
                        if 1.005 <= br <= 1.045 and _is_spur_clean(best_spurs):
                            break
                        if last_ratio < 0.45 or last_ratio > 2.10:
                            break
                        if lo_sc is not None and hi_sc is not None:
                            next_sc = 0.5 * (lo_sc + hi_sc)
                        elif same_road_streak > 0:
                            # Previous nudge snapped back to the same street: jump boldly to adjacent rural road!
                            jump = 0.13 * same_road_streak
                            next_sc = cur_sc + (jump if last_ratio < aim else -jump)
                        else:
                            raw_delta = 0.95 * (aim / max(0.35, last_ratio) - 1.0)
                            # Ensure under-target loops step out far enough to cross to the next road
                            if last_ratio < 1.000 and raw_delta < 0.08:
                                raw_delta = 0.085
                            next_sc = cur_sc * (1.0 + raw_delta)
                        next_sc = max(0.50, min(1.78, next_sc))
                        if abs(next_sc - cur_sc) < 0.020:
                            break
                        q1 = offset_latlon(start[0], start[1], d1_0 * next_sc, b1_0)
                        q2 = offset_latlon(start[0], start[1], d2_0 * next_sc, b2_0)
                        # Snap scaled via-points to nearby verified non-deadend roads (~4ms on N100)
                        # with tight radius so secant advances cleanly without dead-end farm lanes!
                        q1, q2 = self._snap_verified_vias(
                            sess, [q1, q2], radius_m=140, base_url=active_url, local_fast=True
                        )
                        res2 = self._request_loop_via_points(
                            sess,
                            start,
                            [q1, q2],
                            costing,
                            intensity_bucket,
                            via_radius_m=95,
                            bearing_deg=mid_b,
                            base_url=active_url,
                            local_fast=True,
                        )
                        if not res2:
                            break
                        res2, wps2, spurs2 = _heal_if_spurred(sess, res2, costing, n_via)
                        prev_d = last_ratio * target_m
                        if abs(res2["dist_m"] - prev_d) < target_m * 0.012:
                            same_road_streak += 1
                        else:
                            same_road_streak = 0
                        cur_sc = next_sc
                        last_ratio = res2["dist_m"] / target_m
                        if last_ratio < aim:
                            lo_sc = cur_sc if (lo_sc is None or cur_sc > lo_sc) else lo_sc
                        else:
                            hi_sc = cur_sc if (hi_sc is None or cur_sc < hi_sc) else hi_sc
                        b_clean = _is_spur_clean(best_spurs)
                        n_clean = _is_spur_clean(spurs2)
                        if (n_clean and not b_clean) or (
                            n_clean == b_clean and _dist_loss(res2["dist_m"]) < _dist_loss(best_res["dist_m"])
                        ):
                            best_res, best_wps, best_spurs = res2, wps2, spurs2
                    res, wps, spurs = best_res, best_wps, best_spurs
                else:
                    ratio = res["dist_m"] / target_m
                    if (ratio < 1.000 or ratio > 1.055) and 0.55 <= ratio <= 1.85:
                        if 0.94 <= ratio <= 1.095:
                            sc_one = max(0.72, min(1.38, 1.0 + 1.55 * (aim / ratio - 1.0)))
                            move_first = (d1_0 >= d2_0) if ratio > aim else (d1_0 <= d2_0)
                            if move_first:
                                q1 = offset_latlon(start[0], start[1], d1_0 * sc_one, b1_0)
                                q2 = p2
                            else:
                                q1 = p1
                                q2 = offset_latlon(start[0], start[1], d2_0 * sc_one, b2_0)
                        else:
                            sc = max(0.60, min(1.58, 0.12 + 0.88 * (aim / ratio)))
                            q1 = offset_latlon(start[0], start[1], d1_0 * sc, b1_0)
                            q2 = offset_latlon(start[0], start[1], d2_0 * sc, b2_0)
                        res2 = self._request_loop_via_points(
                            sess,
                            start,
                            [q1, q2],
                            costing,
                            intensity_bucket,
                            bearing_deg=mid_b,
                            base_url=active_url,
                            local_fast=False,
                        )
                        if res2:
                            res2, wps2, spurs2 = _heal_if_spurred(sess, res2, costing, n_via)
                            cur_clean = _is_spur_clean(spurs)
                            new_clean = _is_spur_clean(spurs2)
                            if (new_clean and not cur_clean) or (
                                new_clean == cur_clean and _dist_loss(res2["dist_m"]) < _dist_loss(res["dist_m"])
                            ):
                                res, wps, spurs = res2, wps2, spurs2

                return _finalize_candidate(sess, res, wps, spurs, costing, mid_b)

            workers = 4 if using_local else (2 if fast_mode else 3)
            with ThreadPoolExecutor(max_workers=workers) as pool:
                for item in pool.map(_eval_rural_pair, chosen_pairs):
                    if item is not None:
                        evaluated.append(item)

            # Phase 3 Local Mode: for easy/long runs, also test top 5 rural pairs on tuned `pedestrian`
            # runner costing (unlocks forest paths, footpaths & ignores one-way bike restrictions!)
            if using_local and intensity_bucket == "easy" and chosen_pairs:
                ped_pairs = chosen_pairs[: (3 if fast_mode else 5)]
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    for item in pool.map(lambda pr: _eval_rural_pair(pr, costing="pedestrian"), ped_pairs):
                        if item is not None:
                            evaluated.append(item)

            # Phase 3 Local Mode: synthesize organic Outbound + Excluded-Return loops using real
            # road-distance `/isochrone` apex points (guaranteed reachable & 0% overlap return!)
            if using_local and not fast_mode:
                apex_probes = outer_apex_probes or self._isochrone_ring_probes(
                    self._session,
                    start,
                    road_dist_m=target_m * 0.40,
                    n_sectors=16,
                    base_url=active_url,
                    local_fast=True,
                )
                probe_by_b = {round(b, 1): (lat, lon) for b, lat, lon in apex_probes}
                apex_sectors: list[dict[str, Any]] = []
                for s in sectors:
                    if len(apex_sectors) >= 4:
                        break
                    if any(_ang_diff(s["bearing"], a["bearing"]) < 45.0 for a in apex_sectors):
                        continue
                    apex_sectors.append(s)

                def _eval_excluded_apex(args: tuple[dict[str, Any], str]) -> dict[str, Any] | None:
                    sec, use_cost = args
                    sess = self._session
                    raw_apex = probe_by_b.get(round(sec["bearing"], 1)) or offset_latlon(
                        start[0], start[1], target_m * 0.36, sec["bearing"]
                    )
                    apex = self._snap_verified_vias(
                        sess, [raw_apex], radius_m=240, base_url=active_url, local_fast=True
                    )[0]
                    res = self._synthesize_excluded_loop(
                        sess,
                        start,
                        apex,
                        target_m,
                        use_cost,
                        intensity_bucket,
                        sec["bearing"],
                        base_url=active_url,
                        local_fast=True,
                    )
                    if not res:
                        return None
                    res, wps, spurs = _heal_if_spurred(sess, res, use_cost, 2)
                    return _finalize_candidate(sess, res, wps, spurs, use_cost, sec["bearing"])

                apex_jobs: list[tuple[dict[str, Any], str]] = [(s, "bicycle") for s in apex_sectors]
                if intensity_bucket == "easy":
                    apex_jobs.extend((s, "pedestrian") for s in apex_sectors[:2])
                with ThreadPoolExecutor(max_workers=4) as pool:
                    for item in pool.map(_eval_excluded_apex, apex_jobs):
                        if item is not None:
                            evaluated.append(item)

            def _distinct_good(min_score: float = 65.0) -> list[dict[str, Any]]:
                out: list[dict[str, Any]] = []
                for c in sorted(evaluated, key=lambda x: (x["is_clean"], x["score"]), reverse=True):
                    if (
                        c["is_clean"]
                        and target_m * 0.985 <= c["res"]["dist_m"] <= target_m * 1.085
                        and c["score"] >= min_score
                    ):
                        if not any(track_similarity(c["res"]["pts"], s["res"]["pts"]) >= 0.55 for s in out):
                            out.append(c)
                return out

            distinct_clean = _distinct_good(65.0)
            need_stage2 = (len(_distinct_good(45.0)) < count) if fast_mode else (len(distinct_clean) < count)
            if need_stage2 and raw_pairs:
                # Pick genuinely UNUSED pairs in fresh compass directions (never waste calls reversing duplicates!)
                covered_bearings = [c["bearing"] for c in distinct_clean]
                if using_local:
                    stage2_limit = 4 if fast_mode else 6
                else:
                    stage2_limit = 2 if (fast_mode or len(distinct_clean) >= 2) else 3
                stage2_pairs: list[tuple[float, float, dict[str, Any], dict[str, Any], bool]] = []
                for min_sep in (28.0, 0.0):
                    for p in raw_pairs:
                        if len(stage2_pairs) >= stage2_limit:
                            break
                        if p in chosen_pairs or p in stage2_pairs:
                            continue
                        mb = p[1]
                        if min_sep > 0.0 and any(_ang_diff(mb, cb) < min_sep for cb in covered_bearings):
                            continue
                        stage2_pairs.append(p)
                        covered_bearings.append(mb)
                    if len(stage2_pairs) >= stage2_limit:
                        break
                if stage2_pairs:
                    with ThreadPoolExecutor(max_workers=workers) as pool:
                        for item in pool.map(_eval_rural_pair, stage2_pairs):
                            if item is not None:
                                evaluated.append(item)

        # Fallback to classic oval bearing sweep only if fewer than 2 clean distinct loops (or < count total)
        good_distinct: list[dict[str, Any]] = []
        for c in sorted(evaluated, key=lambda x: (x["is_clean"], x["score"]), reverse=True):
            if c["is_clean"] and c["score"] >= 45.0:
                if not any(track_similarity(c["res"]["pts"], s["res"]["pts"]) >= 0.55 for s in good_distinct):
                    good_distinct.append(c)
        min_clean_needed = min(count if using_local else 2, count)
        if len(good_distinct) < min_clean_needed or len(evaluated) < count:
            if preferred_bearing is not None:
                base_bearings = [
                    (preferred_bearing + off) % 360.0
                    for off in (0.0, -24.0, 24.0, -55.0, 55.0, 180.0)
                ]
            else:
                jitter = rng.uniform(-14.0, 14.0)
                base_bearings = [(d + jitter) % 360.0 for d in (0, 60, 120, 180, 240, 300)]

            # Prefer directions not already covered by a clean candidate
            covered_b = [c["bearing"] for c in good_distinct]
            fresh_bearings = [
                b for b in base_bearings
                if all(abs(((b - cb + 540.0) % 360.0) - 180.0) >= 32.0 for cb in covered_b)
            ] or base_bearings

            def _eval_oval(bearing: float) -> dict[str, Any] | None:
                sess = self._session
                costing = "bicycle"
                cw = rng.choice([True, False])
                n_via = 2 if target_m <= 9500.0 else 3
                res = self._request_loop(
                    sess,
                    start,
                    target_m,
                    bearing,
                    costing,
                    intensity_bucket,
                    cw,
                    n_via,
                    scale=1.0,
                    aspect=1.0,
                    base_url=active_url,
                    local_fast=using_local,
                )
                if not res:
                    return None
                res, wps, spurs = _heal_if_spurred(sess, res, costing, n_via)
                ratio = res["dist_m"] / target_m
                if (ratio < 0.995 or ratio > 1.065) and 0.60 <= ratio <= 1.75:
                    sc = max(0.65, min(1.50, 0.12 + 0.88 * (1.030 / ratio)))
                    res2 = self._request_loop(
                        sess,
                        start,
                        target_m,
                        bearing,
                        costing,
                        intensity_bucket,
                        cw,
                        n_via,
                        scale=sc,
                        aspect=1.0,
                        base_url=active_url,
                        local_fast=using_local,
                    )
                    if res2:
                        res2, wps2, spurs2 = _heal_if_spurred(sess, res2, costing, n_via)
                        if (_is_spur_clean(spurs2) and not _is_spur_clean(spurs)) or (
                            _is_spur_clean(spurs2) == _is_spur_clean(spurs)
                            and _dist_loss(res2["dist_m"]) < _dist_loss(res["dist_m"])
                        ):
                            res, wps, spurs = res2, wps2, spurs2
                return _finalize_candidate(sess, res, wps, spurs, costing, bearing)

            needed_ovals = min(len(fresh_bearings), max(2, count - len(good_distinct)))
            with ThreadPoolExecutor(max_workers=4 if using_local else (2 if fast_mode else 3)) as pool:
                for item in pool.map(_eval_oval, fresh_bearings[:needed_ovals]):
                    if item is not None:
                        evaluated.append(item)

        if not evaluated:
            return []

        # Quality-aware diversity selection: prefer distinct clean >=62 routes (<0.55, then <0.68)
        # before ever falling back to low-scoring or spurred routes just for lower similarity!
        evaluated.sort(key=lambda x: (x["is_clean"], x["score"]), reverse=True)
        selected: list[dict[str, Any]] = []
        for sim_cap, min_sc, req_clean in (
            (0.55, 62.0, True),
            (0.68, 62.0, True),
            (0.55, 0.0, False),
            (0.80, 0.0, False),
        ):
            for cand in evaluated:
                if len(selected) >= count:
                    break
                if cand in selected:
                    continue
                if req_clean and (not cand["is_clean"] or cand["score"] < min_sc):
                    continue
                if any(
                    track_similarity(cand["res"]["pts"], s["res"]["pts"]) >= sim_cap
                    for s in selected
                ):
                    continue
                selected.append(cand)
            if len(selected) >= count:
                break

        elev_results = self._fetch_elevations_batch(
            self._session,
            [c["res"]["pts"] for c in selected],
            base_url=active_url,
            local_fast=using_local,
        )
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
        exclude_locations: list[tuple[float, float]] | None = None,
        base_url: str | None = None,
        local_fast: bool = False,
    ) -> dict[str, Any] | None:
        """Route an open arc `origin -> via_pts -> dest` with smooth tangent headings & optional anti-overlap excludes."""
        if not via_pts:
            return None
        origin_loc: dict[str, Any] = {"lat": origin[0], "lon": origin[1], "type": "break"}
        if origin_heading is not None:
            origin_loc["heading"] = int(round(origin_heading)) % 360
            origin_loc["heading_tolerance"] = 112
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
        body: dict[str, Any] = {
            "locations": locs,
            "costing": costing,
            "costing_options": self._costing_options(costing, intensity_bucket),
            "directions_options": {"units": "kilometers", "language": "nl-NL"},
        }
        if exclude_locations:
            body["exclude_locations"] = [
                {"lat": round(p[0], 6), "lon": round(p[1], 6)} for p in exclude_locations[:16]
            ]
        data = self._post_json("route", body, session=session, base_url=base_url, local_fast=local_fast)
        if not data and exclude_locations:
            # Clean fallback without excludes if road graph has a single narrow bridge/bottleneck
            body.pop("exclude_locations", None)
            data = self._post_json("route", body, session=session, base_url=base_url, local_fast=local_fast)
        if not data:
            return None
        trip = data.get("trip") or {}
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
            "shape": str(leg.get("shape") or ""),
            "maneuvers": leg.get("maneuvers") or [],
            "bearing_deg": bearing_deg,
            "costing": costing,
        }

    def _reroute_clean_arc(
        self,
        session: requests.Session,
        origin: tuple[float, float],
        dest: tuple[float, float],
        clean_res: list[tuple[float, float]],
        costing: str,
        intensity_bucket: str,
        bearing_deg: float,
        origin_heading: float | None = None,
        *,
        exclude_locations: list[tuple[float, float]] | None = None,
        base_url: str | None = None,
        local_fast: bool = False,
    ) -> dict[str, Any] | None:
        """Re-route open arc `origin -> clean arc body -> dest` after pruning dead-end spurs."""
        n = len(clean_res)
        if n < 14:
            return None
        origin_loc: dict[str, Any] = {"lat": origin[0], "lon": origin[1], "type": "break"}
        if origin_heading is not None:
            origin_loc["heading"] = int(round(origin_heading)) % 360
            origin_loc["heading_tolerance"] = 112
        locs: list[dict[str, Any]] = [origin_loc]
        for f in (0.33, 0.67):
            idx = max(2, min(n - 3, int(n * f)))
            p = clean_res[idx]
            hdg = initial_bearing_deg(clean_res[idx - 2], clean_res[idx + 2])
            locs.append({
                "lat": p[0],
                "lon": p[1],
                "type": "through",
                "radius": 70,
                "heading": int(round(hdg)) % 360,
                "heading_tolerance": 65,
                "minimum_reachability": 500,
            })
        locs.append({"lat": dest[0], "lon": dest[1], "type": "break"})
        body: dict[str, Any] = {
            "locations": locs,
            "costing": costing,
            "costing_options": self._costing_options(costing, intensity_bucket),
            "directions_options": {"units": "kilometers", "language": "nl-NL"},
        }
        if exclude_locations:
            body["exclude_locations"] = [
                {"lat": round(p[0], 6), "lon": round(p[1], 6)} for p in exclude_locations[:16]
            ]
        data = self._post_json("route", body, session=session, base_url=base_url, local_fast=local_fast)
        if not data and exclude_locations:
            body.pop("exclude_locations", None)
            data = self._post_json("route", body, session=session, base_url=base_url, local_fast=local_fast)
        if not data:
            return None
        trip = data.get("trip") or {}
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
            "shape": str(leg.get("shape") or ""),
            "maneuvers": leg.get("maneuvers") or [],
            "bearing_deg": bearing_deg,
            "costing": costing,
        }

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
        rural_sectors: list[dict[str, Any]] | None = None,
        skip_elevation: bool = False,
    ) -> GeneratedRoute | None:
        """Generate a clean rural solo extension arc `P_split -> buitengebied -> Home`.

        Uses countryside-first, non-overlapping sector selection, hard `exclude_locations`
        along the shared prefix to prevent road reuse, spur healing, smooth split
        departure headings, and strict home-avoidance / cleanliness gates.
        """
        rng = random.Random(seed)
        origin = (float(split_lat), float(split_lon))
        home = (float(home_lat), float(home_lon))
        active_url, using_local = self._resolve_backend(home[0], home[1])
        solo_m = max(1200.0, float(target_solo_m))
        chord_m = haversine_m(origin, home)
        ring_dist_m = max(400.0, min(solo_m * 0.28, max(solo_m - chord_m * 0.6, 1100.0) * 0.28))

        # Build hard anti-overlap exclude points along the shared prefix (staying clear of P_split & Home)
        shared_excludes = _sample_exclude_points(
            shared_prefix_pts,
            max_pts=8,
            avoid_pts=(origin, home),
            min_clear_m=190.0,
            min_spacing_m=180.0,
        )

        if using_local:
            # Local N100: use cached 2-ring road-distance isochrone anchors around Home
            # (stretches short branches into green buitengebied without overshooting long branches!)
            mult_b = 1.19 if solo_m <= 4200.0 else 1.13
            branch_target_m = max(solo_m * mult_b, solo_m + chord_m * 0.42)
            sectors, _ = self._locate_multi_ring_anchors(
                self._session,
                home,
                target_m=branch_target_m,
                preferred_bearing=None,
                n_sectors=16,
                base_url=active_url,
            )
            if not sectors and rural_sectors is not None:
                sectors = [dict(s) for s in rural_sectors]
        elif rural_sectors is not None:
            sectors = [dict(s) for s in rural_sectors]
        else:
            sectors = self._locate_rural_ring(
                self._session,
                home,
                ring_dist_m=ring_dist_m,
                preferred_bearing=None,
                n_sectors=16,
                base_url=active_url,
                local_fast=using_local,
            )

        # Build diverse countryside-first arc specs (7 on fast local N100, 3 on remote FOSSGIS)
        max_specs = 7 if using_local else 3
        candidates_spec: list[tuple[float, tuple[float, float], tuple[float, float], float]] = []
        if len(sectors) >= 4:
            # Score every sector by intrinsic rural+nature quality + distance away from shared prefix
            scored_s: list[dict[str, Any]] = []
            for s in sectors:
                sp = (float(s["lat"]), float(s["lon"]))
                min_d = point_to_track_min_dist_m(sp, shared_prefix_pts, step_m=55.0)
                adj_q = float(s["q"])
                if min_d < 140.0:
                    adj_q -= 42.0
                elif min_d < 260.0:
                    adj_q -= 18.0
                elif min_d >= 320.0:
                    adj_q += 12.0
                scored_s.append({**s, "adj_q": adj_q, "min_d_shared": min_d})
            scored_s.sort(key=lambda x: -x["adj_q"])
            top_s = scored_s[: (20 if using_local else 10)]

            raw_pairs: list[tuple[float, float, tuple[float, float], tuple[float, float], float]] = []
            for i, s1 in enumerate(top_s):
                for s2 in top_s[i + 1 :]:
                    diff = abs(((s2["bearing"] - s1["bearing"] + 540.0) % 360.0) - 180.0)
                    if not (35.0 <= diff <= 135.0):
                        continue
                    p1_raw = (float(s1["lat"]), float(s1["lon"]))
                    p2_raw = (float(s2["lat"]), float(s2["lon"]))
                    # Order via-points so first is closer to P_split and second closer to Home
                    if haversine_m(origin, p2_raw) < haversine_m(origin, p1_raw):
                        a, b_s = s2, s1
                        p1, p2 = p2_raw, p1_raw
                    else:
                        a, b_s = s1, s2
                        p1, p2 = p1_raw, p2_raw

                    mid_b = self._blend_bearings(a["bearing"], b_s["bearing"])
                    b_to_p1 = initial_bearing_deg(origin, p1)
                    dep_turn = (
                        abs(signed_turn_angle_deg(split_heading_deg, b_to_p1))
                        if split_heading_deg is not None
                        else 45.0
                    )
                    home_clear = segment_min_dist_to_point_m(origin, p1, home)

                    # Pre-scale only if Euclidean arc length is far off target solo_m
                    e_arc = haversine_m(origin, p1) + haversine_m(p1, p2) + haversine_m(p2, home)
                    est_road = e_arc * 1.34
                    if est_road > solo_m * 1.25 or est_road < solo_m * 0.72:
                        sc_pre = max(0.68, min(1.45, (solo_m * 1.032) / max(1.0, est_road)))
                        p1 = offset_latlon(home[0], home[1], haversine_m(home, p1) * sc_pre, initial_bearing_deg(home, p1))
                        p2 = offset_latlon(home[0], home[1], haversine_m(home, p2) * sc_pre, initial_bearing_deg(home, p2))
                        b_to_p1 = initial_bearing_deg(origin, p1)
                        dep_turn = (
                            abs(signed_turn_angle_deg(split_heading_deg, b_to_p1))
                            if split_heading_deg is not None
                            else 45.0
                        )
                        home_clear = segment_min_dist_to_point_m(origin, p1, home)

                    pair_q = (a["adj_q"] + b_s["adj_q"]) / 2.0
                    if dep_turn <= 105.0:
                        pair_q += 12.0
                    elif dep_turn <= 125.0:
                        pair_q += 2.0
                    else:
                        # Strongly discourage backwards departures that would cause a split U-turn!
                        pair_q -= 45.0
                    if home_clear < 165.0:
                        pair_q -= 28.0
                    # Keep compass separation modest on local N100 because `exclude_locations`
                    # already prevents road reuse — letting branches stay in green countryside!
                    sep = abs(((mid_b - shared_bearing_deg + 540.0) % 360.0) - 180.0)
                    sep_cap = 4.0 if using_local else 10.0
                    pair_q += min(sep_cap, (sep / 120.0) * sep_cap) + rng.uniform(-1.5, 1.5)
                    raw_pairs.append((pair_q, mid_b, p1, p2, dep_turn))

            raw_pairs.sort(key=lambda x: -x[0])
            used_mids: list[float] = []
            for _, mid_b, p1, p2, dep_turn in raw_pairs:
                if len(candidates_spec) >= max_specs:
                    break
                if any(abs(((mid_b - um + 540.0) % 360.0) - 180.0) < 28.0 for um in used_mids):
                    continue
                candidates_spec.append((mid_b, p1, p2, dep_turn))
                used_mids.append(mid_b)
            for _, mid_b, p1, p2, dep_turn in raw_pairs:
                if len(candidates_spec) >= max_specs:
                    break
                if (mid_b, p1, p2, dep_turn) not in candidates_spec:
                    candidates_spec.append((mid_b, p1, p2, dep_turn))

        if not candidates_spec:
            for off in (95.0, -95.0, 150.0):
                mb = (shared_bearing_deg + off) % 360.0
                p1 = offset_latlon(home[0], home[1], ring_dist_m, (mb - 30.0) % 360.0)
                p2 = offset_latlon(home[0], home[1], ring_dist_m, (mb + 30.0) % 360.0)
                if haversine_m(origin, p2) < haversine_m(origin, p1):
                    p1, p2 = p2, p1
                b_to_p1 = initial_bearing_deg(origin, p1)
                dep_turn = (
                    abs(signed_turn_angle_deg(split_heading_deg, b_to_p1))
                    if split_heading_deg is not None
                    else 45.0
                )
                candidates_spec.append((mb, p1, p2, dep_turn))

        def _passes_home_mid(pts: list[tuple[float, float]]) -> bool:
            if len(pts) < 12:
                return False
            lo = max(2, int(len(pts) * 0.12))
            hi = min(len(pts) - 2, int(len(pts) * 0.85))
            for p in pts[lo:hi]:
                if haversine_m(p, home) < 125.0:
                    return True
            return False

        def _heal_arc_if_spurred(
            sess: requests.Session,
            res: dict[str, Any],
            costing: str,
            orig_hdg: float | None,
        ) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, int]]:
            wps = build_turn_waypoints(res["pts"], res["maneuvers"])
            spurs = detect_spurs_and_reversals(res["pts"], wps)
            if spurs["wp_reversals"] > 0 or spurs["geo_reversals"] > 0 or spurs["mid_overlap_m"] > 125:
                clean_res = prune_spurs_from_track(res["pts"])
                spur_excl = (
                    _extract_spur_excludes(
                        res["pts"], clean_res, wps, avoid_pts=(origin, home), max_pts=4
                    )
                    if using_local
                    else []
                )
                comb_excl = list(shared_excludes) + spur_excl
                healed = self._reroute_clean_arc(
                    sess,
                    origin,
                    home,
                    clean_res,
                    costing,
                    intensity_bucket,
                    res["bearing_deg"],
                    origin_heading=orig_hdg,
                    exclude_locations=comb_excl,
                    base_url=active_url,
                    local_fast=using_local,
                )
                if healed and healed["dist_m"] >= solo_m * (0.72 if using_local else 0.75):
                    wps_h = build_turn_waypoints(healed["pts"], healed["maneuvers"])
                    spurs_h = detect_spurs_and_reversals(healed["pts"], wps_h)
                    cur_bad = (spurs["wp_reversals"] + spurs["geo_reversals"], spurs["mid_overlap_m"])
                    new_bad = (spurs_h["wp_reversals"] + spurs_h["geo_reversals"], spurs_h["mid_overlap_m"])
                    if new_bad < cur_bad:
                        return healed, wps_h, spurs_h
            return res, wps, spurs

        def _eval_arc(
            spec: tuple[float, tuple[float, float], tuple[float, float], float],
            costing: str = "bicycle",
        ) -> dict[str, Any] | None:
            mid_b, p1, p2, dep_turn = spec
            sess = self._session
            # Always keep departure heading aligned with incoming split direction (tolerance ±112 deg)
            # so Valhalla can turn left/right/straight smoothly at P_split WITHOUT making a 180° U-turn!
            eff_orig_hdg = (
                split_heading_deg
                if split_heading_deg is not None
                else initial_bearing_deg(origin, p1)
            )
            res = self._request_arc_via_points(
                sess,
                origin,
                home,
                [p1, p2],
                costing,
                intensity_bucket,
                origin_heading=eff_orig_hdg,
                bearing_deg=mid_b,
                exclude_locations=shared_excludes,
                base_url=active_url,
                local_fast=using_local,
            )
            if not res:
                return None
            res, wps, spurs = _heal_arc_if_spurred(sess, res, costing, eff_orig_hdg)

            def _arc_dist_loss(d_m: float) -> float:
                r = d_m / solo_m
                aim_r = 1.026 if using_local else 1.035
                return abs(r - aim_r) + (0.95 if r < 1.000 else 0.0)

            # Local mode: bracketed secant convergence (up to 3 fast steps -> exact +0.5..+4.2% total!)
            aim = 1.026 if using_local else 1.038
            d1_h = haversine_m(home, p1)
            d2_h = haversine_m(home, p2)
            b1_h = initial_bearing_deg(home, p1)
            b2_h = initial_bearing_deg(home, p2)
            if using_local:
                best_res, best_wps, best_spurs = res, wps, spurs
                lo_sc: float | None = None
                hi_sc: float | None = None
                cur_sc = 1.0
                arc_same_streak = 0
                last_ratio = res["dist_m"] / solo_m
                if last_ratio < aim:
                    lo_sc = cur_sc
                else:
                    hi_sc = cur_sc
                for _ in range(3):
                    br = best_res["dist_m"] / solo_m
                    b_clean = (
                        best_spurs["wp_reversals"] == 0
                        and best_spurs["geo_reversals"] == 0
                        and best_spurs["mid_overlap_m"] <= 125
                    )
                    if 1.005 <= br <= 1.048 and b_clean:
                        break
                    if last_ratio < 0.45 or last_ratio > 2.15:
                        break
                    if lo_sc is not None and hi_sc is not None:
                        next_sc = 0.5 * (lo_sc + hi_sc)
                    elif arc_same_streak > 0:
                        jump = 0.13 * arc_same_streak
                        next_sc = cur_sc + (jump if last_ratio < aim else -jump)
                    else:
                        raw_delta = 0.96 * (aim / max(0.35, last_ratio) - 1.0)
                        if last_ratio < 1.000 and raw_delta < 0.08:
                            raw_delta = 0.085
                        next_sc = cur_sc * (1.0 + raw_delta)
                    next_sc = max(0.48, min(1.85, next_sc))
                    if abs(next_sc - cur_sc) < 0.020:
                        break
                    q1 = offset_latlon(home[0], home[1], d1_h * next_sc, b1_h)
                    q2 = offset_latlon(home[0], home[1], d2_h * next_sc, b2_h)
                    q1, q2 = self._snap_verified_vias(
                        sess, [q1, q2], radius_m=140, base_url=active_url, local_fast=True
                    )
                    res2 = self._request_arc_via_points(
                        sess,
                        origin,
                        home,
                        [q1, q2],
                        costing,
                        intensity_bucket,
                        origin_heading=eff_orig_hdg,
                        via_radius_m=95,
                        bearing_deg=mid_b,
                        exclude_locations=shared_excludes,
                        base_url=active_url,
                        local_fast=True,
                    )
                    if not res2:
                        break
                    res2, wps2, spurs2 = _heal_arc_if_spurred(sess, res2, costing, eff_orig_hdg)
                    prev_d = last_ratio * solo_m
                    if abs(res2["dist_m"] - prev_d) < solo_m * 0.012:
                        arc_same_streak += 1
                    else:
                        arc_same_streak = 0
                    cur_sc = next_sc
                    last_ratio = res2["dist_m"] / solo_m
                    if last_ratio < aim:
                        lo_sc = cur_sc if (lo_sc is None or cur_sc > lo_sc) else lo_sc
                    else:
                        hi_sc = cur_sc if (hi_sc is None or cur_sc < hi_sc) else hi_sc
                    n_clean = (
                        spurs2["wp_reversals"] == 0
                        and spurs2["geo_reversals"] == 0
                        and spurs2["mid_overlap_m"] <= 125
                    )
                    if (n_clean and not b_clean) or (
                        n_clean == b_clean and _arc_dist_loss(res2["dist_m"]) < _arc_dist_loss(best_res["dist_m"])
                    ):
                        best_res, best_wps, best_spurs = res2, wps2, spurs2
                res, wps, spurs = best_res, best_wps, best_spurs
            else:
                ratio = res["dist_m"] / solo_m
                if (ratio < 1.005 or ratio > 1.062) and 0.55 <= ratio <= 1.85:
                    if 0.94 <= ratio <= 1.095:
                        sc_one = max(0.72, min(1.40, 1.0 + 1.55 * (aim / ratio - 1.0)))
                        q1 = p1
                        q2 = offset_latlon(home[0], home[1], d2_h * sc_one, b2_h)
                    else:
                        sc = max(0.58, min(1.65, 0.10 + 0.90 * (aim / ratio)))
                        q1 = offset_latlon(home[0], home[1], d1_h * sc, b1_h)
                        q2 = offset_latlon(home[0], home[1], d2_h * sc, b2_h)
                    res2 = self._request_arc_via_points(
                        sess,
                        origin,
                        home,
                        [q1, q2],
                        costing,
                        intensity_bucket,
                        origin_heading=eff_orig_hdg,
                        bearing_deg=mid_b,
                        exclude_locations=shared_excludes,
                        base_url=active_url,
                        local_fast=False,
                    )
                    if res2:
                        res2, wps2, spurs2 = _heal_arc_if_spurred(sess, res2, costing, eff_orig_hdg)
                        cur_clean = spurs["wp_reversals"] == 0 and spurs["geo_reversals"] == 0 and spurs["mid_overlap_m"] <= 80
                        new_clean = spurs2["wp_reversals"] == 0 and spurs2["geo_reversals"] == 0 and spurs2["mid_overlap_m"] <= 80
                        if (new_clean and not cur_clean) or (
                            new_clean == cur_clean and _arc_dist_loss(res2["dist_m"]) < _arc_dist_loss(res["dist_m"])
                        ):
                            res, wps, spurs = res2, wps2, spurs2

            final_ratio = res["dist_m"] / solo_m
            min_r = 0.91 if using_local else 0.88
            max_r = 1.13 if using_local else 1.14
            if final_ratio < min_r or final_ratio > max_r:
                return None

            pts = res["pts"]
            if haversine_m(pts[0], origin) > 150.0 or haversine_m(pts[-1], home) > 150.0:
                return None

            shared_sim = track_similarity(pts, shared_prefix_pts)
            passes_home = _passes_home_mid(pts)
            # Check actual stitched departure turn at P_split to prevent split-point U-turns!
            split_uturn = False
            if split_heading_deg is not None and len(pts) >= 3:
                ext_cum = cumulative_distances_m(pts)
                _, dep_hdg = track_bearing_around(pts, ext_cum, 0, window_m=30.0)
                if abs(signed_turn_angle_deg(split_heading_deg, dep_hdg)) >= 135.0:
                    split_uturn = True
            # Skip wasted /trace_attributes HTTP call on arcs that would be rejected anyway
            if passes_home or shared_sim > 0.30:
                return None
            geom = compute_geometry_metrics(pts)
            smooth = analyze_turn_smoothness(wps, res["dist_m"])
            n_turns = int(smooth["n_turns"])
            turns_per_km = n_turns / max(0.5, res["dist_m"] / 1000.0)
            attrs = self._trace_road_attributes(
                sess,
                pts,
                costing,
                encoded_shape=res.get("shape") or None,
                base_url=active_url,
                local_fast=using_local,
            )
            env_metrics = (
                self.osm_env.evaluate_track(pts)
                if (self.osm_env is not None and self.osm_env.available)
                else None
            )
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
                env_metrics=env_metrics,
            )

            is_clean_arc = (
                not split_uturn
                and spurs["wp_reversals"] == 0
                and spurs["geo_reversals"] == 0
                and spurs["mid_overlap_m"] <= 125
            )
            rank_score = base_score
            if split_uturn:
                rank_score -= 48.0
            if shared_sim <= 0.08:
                rank_score += 20.0
            elif shared_sim <= 0.16:
                rank_score += 6.0 - (shared_sim - 0.08) * 100.0
            else:
                rank_score -= 32.0 + (shared_sim - 0.16) * 150.0
            if passes_home:
                rank_score -= 55.0
            if not is_clean_arc:
                rank_score -= 26.0

            metrics["n_turns"] = n_turns
            metrics["shared_overlap_pct"] = round(shared_sim * 100.0, 1)
            metrics["backend"] = "local" if using_local else "fossgis"
            return {
                "res": res,
                "wps": wps,
                "score": base_score,
                "rank_score": rank_score,
                "shared_sim": shared_sim,
                "passes_home": passes_home,
                "is_clean": is_clean_arc,
                "metrics": metrics,
                "bearing": mid_b,
                "costing": costing,
            }

        evaluated: list[dict[str, Any]] = []
        if using_local:
            # Local N100 Valhalla: evaluate all 7 countryside specs in parallel (+ top 2 pedestrian on easy!)
            with ThreadPoolExecutor(max_workers=4) as pool:
                for item in pool.map(_eval_arc, candidates_spec):
                    if item is not None:
                        evaluated.append(item)
                if intensity_bucket == "easy" and candidates_spec:
                    for item in pool.map(lambda sp: _eval_arc(sp, costing="pedestrian"), candidates_spec[:3]):
                        if item is not None:
                            evaluated.append(item)
        else:
            # Remote FOSSGIS: evaluate top-2 first, short-circuit 3rd when an A+ branch is already found
            first_batch = candidates_spec[:2]
            rest_batch = candidates_spec[2:]
            with ThreadPoolExecutor(max_workers=2) as pool:
                for item in pool.map(_eval_arc, first_batch):
                    if item is not None:
                        evaluated.append(item)

            has_great_branch = any(
                not e["passes_home"] and e["is_clean"] and e["shared_sim"] <= 0.14 and e["score"] >= 70.0
                for e in evaluated
            )
            if rest_batch and not has_great_branch:
                for spec in rest_batch:
                    item = _eval_arc(spec)
                    if item is not None:
                        evaluated.append(item)

        if not evaluated:
            return None

        evaluated.sort(
            key=lambda x: (not x["passes_home"], x["shared_sim"] <= 0.18, x["is_clean"], x["rank_score"]),
            reverse=True,
        )
        best = evaluated[0]
        # Reject genuinely broken or severely off-target branches so caller retries split / falls back
        if best["passes_home"] or best["shared_sim"] > 0.30:
            return None
        if best["score"] < 35.0 or (not best["is_clean"] and best["score"] < 48.0):
            return None

        pts = best["res"]["pts"]
        if skip_elevation:
            elevs, gain_m = [25.0] * len(pts), 0.0
        else:
            elevs, gain_m = self._fetch_elevations_batch(
                self._session, [pts], base_url=active_url, local_fast=using_local
            )[0]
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
