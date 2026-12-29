"""Turn-by-turn cues: classify, filter and smooth maneuvers into waypoints for the exporters."""

from __future__ import annotations

from typing import Any

from routing.geometry import cumulative_distances_m, haversine_m, signed_turn_angle_deg, track_bearing_around, initial_bearing_deg


def _classify_turn(maneuver_type: int, angle_deg: float) -> str | None:
    """Map a maneuver type + geometric turn angle to normalized turn labels."""
    if maneuver_type in (12, 13):
        return "around"
    if maneuver_type == 26:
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
    if maneuver_type == 11:
        return "sharp right" if abs(angle_deg) >= 105.0 else "right"
    if maneuver_type == 14:
        return "sharp left" if abs(angle_deg) >= 105.0 else "left"
    if maneuver_type == 10:
        return "right" if abs(angle_deg) >= 38.0 else "slight right"
    if maneuver_type == 15:
        return "left" if abs(angle_deg) >= 38.0 else "slight left"
    if maneuver_type == 9:
        return "slight right" if abs(angle_deg) < 55.0 else "right"
    if maneuver_type == 16:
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
    """Convert maneuvers into clean, noise-filtered turn-by-turn waypoints."""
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
