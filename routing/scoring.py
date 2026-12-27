"""Multi-factor route quality scoring & dense turn-cluster detection."""

from __future__ import annotations

from typing import Any


def count_zigzag_clusters(waypoints: list[dict[str, Any]]) -> int:
    """Count dense turn clusters (>=4 turns in 380m OR >=3 turns on same street in 450m)."""
    turns = [w for w in waypoints if w.get("type") == "turn"]
    if len(turns) < 3:
        return 0
    clusters = 0
    i = 0
    while i < len(turns):
        d0 = float(turns[i]["dist"])
        st0 = str(turns[i].get("Street1") or "").strip().lower()
        in_380 = 1
        same_st_450 = 1 if st0 else 0
        j = i + 1
        while j < len(turns) and (float(turns[j]["dist"]) - d0) <= 450.0:
            dj = float(turns[j]["dist"]) - d0
            if dj <= 380.0:
                in_380 += 1
            if st0 and str(turns[j].get("Street1") or "").strip().lower() == st0:
                same_st_450 += 1
            j += 1
        if in_380 >= 4 or same_st_450 >= 3:
            clusters += 1
            i = max(i + 1, j - 1)
        else:
            i += 1
    return clusters


def score_candidate(
    dist_m: float,
    target_m: float,
    geom: dict[str, float],
    attrs: dict[str, Any],
    turns_per_km: float,
    intensity_bucket: str,
    bearing_deg: float,
    recent_bearings: list[float] | None = None,
) -> tuple[float, dict[str, Any]]:
    """Compute a 0-100 quality score for a candidate running loop.

    Scoring breakdown:
    - Distance accuracy (30 pts): asymmetric bias — slightly longer (+0.5% to +5.5%)
      scores full points; under-distance (< 0%) is penalized sharply.
    - Cleanliness (25 pts): penalizes backtracking/spurs, hairpins, U-turns, and
      dense neighborhood zigzag clusters.
    - Road safety & surface (25 pts): heavily penalizes primary/secondary/trunk roads,
      rewards cycleways/footpaths/quiet rural roads, and matches paved % to workout type.
    - Flow (12 pts): rewards natural turn rhythm (1.5-4.2 turns/km) and loop roundness.
    - Novelty (8 pts): encourages varying compass direction relative to recent runs.
    """
    diff_pct = ((dist_m / max(1.0, target_m)) - 1.0) * 100.0
    is_fast = intensity_bucket in ("hard", "moderate")

    # 1. Distance accuracy (30 pts)
    if 0.5 <= diff_pct <= 5.5:
        dist_score = 30.0
    elif 0.0 <= diff_pct < 0.5:
        dist_score = 27.0 + (diff_pct / 0.5) * 3.0
    elif 5.5 < diff_pct <= 9.0:
        dist_score = max(14.0, 30.0 - (diff_pct - 5.5) * 4.0)
    elif diff_pct > 9.0:
        dist_score = max(0.0, 14.0 - (diff_pct - 9.0) * 2.5)
    elif -1.5 <= diff_pct < 0.0:
        dist_score = max(4.0, 22.0 + diff_pct * 12.0)
    else:
        dist_score = max(-25.0, 4.0 + (diff_pct + 1.5) * 8.0)

    # 2. Overlap / Spur / Hairpin / U-turn / Zigzag cleanliness (25 pts)
    ov = float(geom.get("overlap_pct", 0.0))
    hp = float(geom.get("hairpins", 0.0))
    u_turns = int(geom.get("u_turns", 0))
    zigzags = int(geom.get("zigzag_clusters", 0))
    if ov <= 2.5:
        spur_score = 25.0
    elif ov <= 6.0:
        spur_score = 25.0 - (ov - 2.5) * 3.0
    else:
        spur_score = max(-15.0, 14.5 - (ov - 6.0) * 3.5)
    spur_score -= hp * 5.0
    spur_score -= u_turns * 16.0
    spur_score -= zigzags * 4.5

    # 3. Road quality, safety & surface match (25 pts)
    busy = float(attrs.get("busy_road_pct", 0.0))
    paved = float(attrs.get("paved_pct", 95.0))
    cycle_foot = float(attrs.get("cycle_foot_pct", 25.0))
    quiet = float(attrs.get("quiet_road_pct", 60.0))

    road_score = 18.0
    road_score -= busy * 2.6
    road_score += min(4.0, cycle_foot * 0.10)
    road_score += min(3.0, quiet * 0.04)

    if is_fast:
        if paved < 95.0:
            road_score -= (95.0 - paved) * 0.55
    else:
        if paved < 65.0:
            road_score -= (65.0 - paved) * 0.35
    road_score = max(-10.0, min(25.0, road_score))

    # 4. Flow: Turn rhythm + Loop roundness (12 pts)
    ideal_lo = 1.2 if is_fast else 1.5
    ideal_hi = 3.6 if is_fast else 4.2
    if ideal_lo <= turns_per_km <= ideal_hi:
        turn_score = 7.0
    elif turns_per_km < ideal_lo:
        turn_score = 6.0
    else:
        turn_score = max(0.0, 7.0 - (turns_per_km - ideal_hi) * 2.2)

    rnd = float(geom.get("roundness", 0.5))
    if rnd < 0.24:
        round_score = -4.0 + (rnd / 0.24) * 4.0
    else:
        round_score = min(5.0, (rnd - 0.24) / 0.42 * 5.0)
    flow_score = turn_score + round_score

    # 5. Novelty vs recent bearings (8 pts)
    nov_score = 8.0
    if recent_bearings:
        min_ang_diff = min(
            abs(((bearing_deg - rb + 540.0) % 360.0) - 180.0)
            for rb in recent_bearings[:3]
        )
        if min_ang_diff < 45.0:
            nov_score = 2.0 + (min_ang_diff / 45.0) * 6.0

    total = round(max(0.0, min(100.0, dist_score + spur_score + road_score + flow_score + nov_score)), 1)
    breakdown = {
        "diff_pct": round(diff_pct, 1),
        "overlap_pct": ov,
        "hairpins": int(hp),
        "u_turns": u_turns,
        "zigzag_clusters": zigzags,
        "roundness": rnd,
        "turns_per_km": round(turns_per_km, 2),
        "busy_road_pct": busy,
        "paved_pct": paved,
        "cycle_foot_pct": cycle_foot,
        "quiet_road_pct": quiet,
        "road_classes": attrs.get("road_classes") or {},
        "surfaces": attrs.get("surfaces") or {},
        "subscores": {
            "distance": round(dist_score, 1),
            "cleanliness": round(spur_score, 1),
            "road_quality": round(road_score, 1),
            "flow": round(flow_score, 1),
            "novelty": round(nov_score, 1),
        },
    }
    return total, breakdown
