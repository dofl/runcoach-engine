"""Valhalla (OpenStreetMap) loop generator, road-attribute auditor & turn-cue builder."""

from __future__ import annotations

import logging
import math
import random
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

import requests

from routing.geometry import (
    compass_label_nl,
    compute_geometry_metrics,
    cumulative_distances_m,
    decode_polyline6,
    encode_polyline5,
    haversine_m,
    offset_latlon,
    signed_turn_angle_deg,
    track_bearing_around,
)
from routing.models import GeneratedRoute
from routing.scoring import count_zigzag_clusters, score_candidate

logger = logging.getLogger(__name__)

DEFAULT_VALHALLA_URL = "https://valhalla1.openstreetmap.de"
USER_AGENT = "RunCoach/1.0 (+self-hosted-adaptive-running-coach)"


def _classify_turn(valhalla_type: int, angle_deg: float) -> str | None:
    """Map Valhalla maneuver type + geometric turn angle to normalized turn labels."""
    if valhalla_type in (12, 13):
        return "around"
    if valhalla_type == 11:
        return "sharp right"
    if valhalla_type == 14:
        return "sharp left"
    if valhalla_type == 10:
        return "right"
    if valhalla_type == 15:
        return "left"
    if valhalla_type == 9:
        return "slight right" if abs(angle_deg) < 55.0 else "right"
    if valhalla_type == 16:
        return "slight left" if abs(angle_deg) < 55.0 else "left"
    if valhalla_type == 26:
        if angle_deg <= -135.0 or angle_deg >= 135.0:
            return "around"
        if angle_deg <= -40.0:
            return "left"
        if angle_deg >= 40.0:
            return "right"
        if angle_deg <= -18.0:
            return "slight left"
        if angle_deg >= 18.0:
            return "slight right"
        return None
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
            if gap_m <= 55.0 and same_or_unnamed and opposite:
                b_before, _ = track_bearing_around(pts, cum, int(w1["trackIndex"]), window_m=30.0)
                _, b_after = track_bearing_around(pts, cum, int(w2["trackIndex"]), window_m=30.0)
                net_ang = signed_turn_angle_deg(b_before, b_after)
                if abs(net_ang) < 32.0:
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

        if turn_str in ("slight left", "slight right") and abs(ang) < 24.0 and (not street or street == last_street):
            i += 1
            continue

        if (dist_here - last_wp_dist) < 28.0 and abs(ang) < 65.0:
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
                    "use_roads": 0.20 if is_fast else 0.15,
                    "avoid_bad_surfaces": 0.75 if is_fast else 0.45,
                    "use_hills": 0.15 if is_fast else 0.25,
                    "use_ferry": 0.0,
                    "maneuver_penalty": 12 if is_fast else 8,
                }
            }
        return {
            "pedestrian": {
                "walkway_factor": 0.72,
                "sidewalk_factor": 0.88,
                "alley_factor": 5.0,
                "driveway_factor": 15.0,
                "step_penalty": 90,
                "use_hills": 0.15 if is_fast else 0.28,
                "max_hiking_difficulty": 0 if is_fast else 1,
                "walking_speed": 5.1,
                "use_ferry": 0.0,
                "use_tracks": 0.10 if is_fast else 0.45,
            }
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
    ) -> dict[str, Any] | None:
        aim_m = target_m * 1.032 * scale
        tortuosity = 1.27 if costing == "bicycle" else 1.29
        radius_m = max(250.0, aim_m / (2.0 * math.pi * tortuosity))

        center = offset_latlon(start[0], start[1], radius_m, bearing_deg)
        sign = 1.0 if clockwise else -1.0
        via_radius_m = int(min(320.0, max(110.0, radius_m * 0.22)))
        locs: list[dict[str, Any]] = [{"lat": start[0], "lon": start[1], "type": "break"}]

        for k in range(1, n_via + 1):
            frac = k / (n_via + 1)
            rel_ang = sign * (360.0 * frac)
            ang = (bearing_deg + 180.0 + rel_ang) % 360.0
            r_local = radius_m * (1.0 + (aspect - 1.0) * abs(math.sin(math.radians(rel_ang))))
            vp = offset_latlon(center[0], center[1], r_local, ang)
            locs.append({
                "lat": vp[0],
                "lon": vp[1],
                "type": "through",
                "radius": via_radius_m,
                "minimum_reachability": 120,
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
                "attributes": ["edge.road_class", "edge.use", "edge.surface", "edge.length"],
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
            tot = busy = cycle_foot = quiet_road = paved = unpaved = 0.0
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
                rc_map[rc] = rc_map.get(rc, 0.0) + seg_len
                surf_map[sf] = surf_map.get(sf, 0.0) + seg_len
                if rc in ("motorway", "trunk", "primary", "secondary"):
                    busy += seg_len
                if use in ("cycleway", "footway", "path", "pedestrian", "track"):
                    cycle_foot += seg_len
                if rc in ("unclassified", "residential", "service_other"):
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
    ) -> list[GeneratedRoute]:
        """Generate and rank the top `count` distinct running loops around (start_lat, start_lon)."""
        rng = random.Random(seed)
        start = (float(start_lat), float(start_lon))
        target_m = max(2000.0, float(target_distance_m))
        is_fast = intensity_bucket in ("hard", "moderate")

        if preferred_bearing is not None:
            base_bearings = [
                (preferred_bearing + off) % 360.0
                for off in (0.0, -22.0, 22.0, -50.0, 50.0, 180.0)
            ]
            backup_bearings = [(preferred_bearing + off) % 360.0 for off in (-85.0, 85.0)]
        else:
            jitter = rng.uniform(-16.0, 16.0)
            base_bearings = [(d + jitter) % 360.0 for d in (0, 60, 120, 180, 240, 300)]
            backup_bearings = [((d + jitter + 30.0) % 360.0) for d in (0, 180)]

        n_via = 2 if target_m <= 4800.0 else (3 if target_m <= 18500.0 else 4)

        tasks: list[tuple[float, str, bool, float]] = []
        for idx_b, b in enumerate(base_bearings):
            cw = rng.choice([True, False])
            aspect = rng.uniform(0.84, 1.16)
            costing = ("bicycle" if (idx_b % 3 != 2) else "pedestrian") if is_fast else ("bicycle" if (idx_b % 2 == 0) else "pedestrian")
            tasks.append((b, costing, cw, aspect))

        def _route_one(task: tuple[float, str, bool, float]) -> dict[str, Any] | None:
            bearing, costing, cw, aspect = task
            sess = requests.Session()
            sess.headers.update({"User-Agent": USER_AGENT})

            res = self._request_loop(
                sess, start, target_m, bearing, costing, intensity_bucket, cw, n_via, scale=1.0, aspect=aspect
            )
            if not res:
                return None

            def _dist_loss(d_m: float) -> float:
                r = d_m / target_m
                return abs(r - 1.028) + (0.35 if r < 1.0 else 0.0)

            if haversine_m(res["pts"][0], start) > 160.0 or haversine_m(res["pts"][-1], start) > 160.0:
                return None

            cur_scale = 1.0
            for _ in range(2):
                ratio = res["dist_m"] / target_m
                if 1.004 <= ratio <= 1.058:
                    break
                if ratio < 0.35 or ratio > 2.4:
                    break
                aim_ratio = 1.030 if ratio >= 1.0 else 1.038
                adj = 0.20 + 0.80 * (aim_ratio / ratio)
                cur_scale = max(0.55, min(1.85, cur_scale * adj))
                res2 = self._request_loop(
                    sess, start, target_m, bearing, costing, intensity_bucket, cw, n_via, scale=cur_scale, aspect=aspect
                )
                if not res2:
                    break
                if _dist_loss(res2["dist_m"]) < _dist_loss(res["dist_m"]):
                    res = res2
                elif ratio >= 1.0:
                    break

            pts = res["pts"]
            geom = compute_geometry_metrics(pts)
            if geom["overlap_pct"] > 12.0:
                return None
            wps = build_turn_waypoints(pts, res["maneuvers"])
            n_turns = max(0, len(wps) - 2)
            geom["u_turns"] = sum(1 for w in wps if w.get("Turn") == "around")
            geom["zigzag_clusters"] = count_zigzag_clusters(wps)
            turns_per_km = n_turns / max(0.5, res["dist_m"] / 1000.0)

            pre_score, _ = score_candidate(
                dist_m=res["dist_m"],
                target_m=target_m,
                geom=geom,
                attrs={},
                turns_per_km=turns_per_km,
                intensity_bucket=intensity_bucket,
                bearing_deg=bearing,
                recent_bearings=recent_bearings,
            )
            return {
                "res": res,
                "geom": geom,
                "wps": wps,
                "n_turns": n_turns,
                "turns_per_km": turns_per_km,
                "pre_score": pre_score,
                "bearing": bearing,
                "costing": costing,
            }

        routed: list[dict[str, Any]] = []
        with ThreadPoolExecutor(max_workers=3) as pool:
            futs = [pool.submit(_route_one, t) for t in tasks]
            for f in as_completed(futs):
                item = f.result()
                if item is not None:
                    routed.append(item)

        strong_cnt = sum(
            1 for c in routed
            if c["pre_score"] >= 78.0 and c["res"]["dist_m"] >= target_m and c["geom"].get("u_turns", 0) == 0
        )
        if strong_cnt < count and backup_bearings:
            extra_tasks = [
                (b, "bicycle" if is_fast else ("pedestrian" if i % 2 else "bicycle"), rng.choice([True, False]), rng.uniform(0.86, 1.14))
                for i, b in enumerate(backup_bearings)
            ]
            with ThreadPoolExecutor(max_workers=2) as pool:
                for item in pool.map(_route_one, extra_tasks):
                    if item is not None:
                        routed.append(item)

        if not routed:
            return []

        routed.sort(key=lambda x: x["pre_score"], reverse=True)
        shortlist = routed[: max(count + 2, 4)]

        def _enrich_one(cand: dict[str, Any]) -> dict[str, Any]:
            sess = requests.Session()
            sess.headers.update({"User-Agent": USER_AGENT})
            attrs = self._trace_road_attributes(sess, cand["res"]["pts"], cand["costing"])
            score, metrics = score_candidate(
                dist_m=cand["res"]["dist_m"],
                target_m=target_m,
                geom=cand["geom"],
                attrs=attrs,
                turns_per_km=cand["turns_per_km"],
                intensity_bucket=intensity_bucket,
                bearing_deg=cand["bearing"],
                recent_bearings=recent_bearings,
            )
            metrics["n_turns"] = cand["n_turns"]
            cand["score"] = score
            cand["metrics"] = metrics
            return cand

        evaluated: list[dict[str, Any]] = []
        with ThreadPoolExecutor(max_workers=3) as pool:
            for item in pool.map(_enrich_one, shortlist):
                evaluated.append(item)

        evaluated.sort(key=lambda x: x["score"], reverse=True)
        selected: list[dict[str, Any]] = []
        for cand in evaluated:
            if len(selected) >= count:
                break
            if any(
                abs(((cand["bearing"] - s["bearing"] + 540.0) % 360.0) - 180.0) < 40.0
                for s in selected
            ) and len(evaluated) > count:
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
