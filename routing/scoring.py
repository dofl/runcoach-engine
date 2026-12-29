"""Multi-factor route quality scoring, buitengebied preference & turn-smoothness checks."""

from __future__ import annotations

from typing import Any


def count_zigzag_clusters(waypoints: list[dict[str, Any]]) -> int:
    """Count dense turn clusters (>=4 turns in 380m, or >=3 turns on same street in 450m)."""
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


def analyze_turn_smoothness(
    waypoints: list[dict[str, Any]],
    dist_m: float,
) -> dict[str, float | int]:
    """Compute leg length, short-turn count (<140m) and rapid opposite-sign jogs (<220m)."""
    turns = [w for w in waypoints if w.get("type") == "turn"]
    n_turns = len(turns)
    short_turns = 0
    micro_jogs = 0
    for i in range(1, n_turns):
        gap = float(turns[i]["dist"]) - float(turns[i - 1]["dist"])
        if gap < 140.0:
            short_turns += 1
        a1 = float(turns[i - 1].get("angle", 0.0))
        a2 = float(turns[i].get("angle", 0.0))
        if gap < 220.0 and (a1 * a2) < 0.0 and abs(a1) >= 40.0 and abs(a2) >= 40.0:
            micro_jogs += 1
    avg_leg_m = dist_m / max(1, n_turns) if dist_m > 0 else 0.0
    return {
        "n_turns": n_turns,
        "short_turns": short_turns,
        "micro_jogs": micro_jogs,
        "avg_leg_m": round(avg_leg_m, 0),
    }


def score_candidate(
    dist_m: float,
    target_m: float,
    geom: dict[str, float],
    attrs: dict[str, Any],
    turns_per_km: float,
    intensity_bucket: str,
    bearing_deg: float,
    recent_bearings: list[float] | None = None,
    env_metrics: dict[str, float] | None = None,
    recent_track_overlap: float | None = None,
) -> tuple[float, dict[str, Any]]:
    """Compute a 0-100 quality score for a candidate running loop.

    Scoring breakdown (100 pts):
    - Distance accuracy (28 pts): asymmetric bias — slightly longer (+0.5% to +5.5%)
      scores full points; under-distance (< 0%) is penalized sharply.
    - Cleanliness (22 pts): penalizes backtracking/spurs, hairpins, U-turns, and
      dense neighborhood zigzag clusters.
    - Buitengebied, road safety & surface (30 pts): strongly favors rural country roads,
      cycleways & low-density areas over dense residential neighborhoods, avoids busy
      primary/secondary roads, and matches paved % to workout intensity.
    - Smoothness & flow (15 pts): rewards long flowing straights (<= 2.6 turns/km),
      penalizes unnecessary short turns (<140m) and side-street jogs, plus loop roundness.
    - Novelty (5 pts): gently varies compass direction across good rural sectors.
    """
    diff_pct = ((dist_m / max(1.0, target_m)) - 1.0) * 100.0
    is_fast = intensity_bucket in ("hard", "moderate")

    # 1. Distance accuracy (28 pts): smooth transition at 0% (no cliff at -0.1%) while
    # preserving strong asymmetric bias favoring >= target (+0.5% to +5.5% full points)
    if 0.5 <= diff_pct <= 5.5:
        dist_score = 28.0
    elif 0.0 <= diff_pct < 0.5:
        dist_score = 26.5 + (diff_pct / 0.5) * 1.5
    elif 5.5 < diff_pct <= 9.0:
        dist_score = max(13.0, 28.0 - (diff_pct - 5.5) * 3.8)
    elif diff_pct > 9.0:
        dist_score = max(0.0, 13.0 - (diff_pct - 9.0) * 2.5)
    elif -1.5 <= diff_pct < 0.0:
        dist_score = max(11.5, 26.5 + diff_pct * 10.0)
    else:
        dist_score = max(-25.0, 11.5 + (diff_pct + 1.5) * 8.0)

    # 2. Overlap / Spur / Hairpin / Reversal / U-turn / Zigzag cleanliness (22 pts)
    ov = float(geom.get("overlap_pct", 0.0))
    hp = float(geom.get("hairpins", 0.0))
    u_turns = int(geom.get("u_turns", 0))
    wp_reversals = int(geom.get("wp_reversals", u_turns))
    geo_reversals = int(geom.get("geo_reversals", 0))
    mid_overlap_m = int(geom.get("mid_overlap_m", 0))
    zigzags = int(geom.get("zigzag_clusters", 0))
    if ov <= 2.5:
        spur_score = 22.0
    elif ov <= 6.0:
        spur_score = 22.0 - (ov - 2.5) * 3.0
    else:
        spur_score = max(-15.0, 11.5 - (ov - 6.0) * 3.5)
    spur_score -= hp * 5.0
    spur_score -= max(u_turns, wp_reversals) * 20.0
    spur_score -= geo_reversals * 10.0
    if mid_overlap_m > 75:
        spur_score -= min(28.0, (mid_overlap_m - 75) * 0.12)
    spur_score -= zigzags * 5.0

    # 3. Buitengebied preference, road safety & surface match (30 pts)
    has_attrs = bool(attrs)
    busy = float(attrs.get("busy_road_pct", 0.0))
    paved = float(attrs.get("paved_pct", 95.0))
    cycle_foot = float(attrs.get("cycle_foot_pct", 15.0))
    rural_pct = float(attrs.get("rural_pct", 20.0 if not has_attrs else 0.0))
    residential_pct = float(attrs.get("residential_pct", 30.0 if not has_attrs else 0.0))
    avg_density = float(attrs.get("avg_density", 6.0))
    high_density_pct = float(attrs.get("high_density_pct", 0.0))
    quiet = float(attrs.get("quiet_road_pct", rural_pct))

    road_score = 10.0
    road_score -= busy * 2.8
    road_score += min(14.0, rural_pct * 0.19)
    road_score += min(3.0, cycle_foot * 0.08)

    if has_attrs:
        if avg_density <= 5.6:
            road_score += min(3.5, (5.8 - avg_density) * 2.2)
        elif avg_density > 6.2:
            road_score -= min(10.0, (avg_density - 6.2) * 4.5)
        if high_density_pct > 20.0:
            road_score -= min(5.0, (high_density_pct - 20.0) * 0.15)
        if residential_pct > 26.0:
            road_score -= (residential_pct - 26.0) * 0.42

    if is_fast:
        if paved < 94.0:
            road_score -= (94.0 - paved) * 0.55
    else:
        if paved < 60.0:
            road_score -= (60.0 - paved) * 0.30

    # Optional local OSM nature/water enrichment bonus (+0..+3.5 pts within the 30-pt cap)
    nature_pct = float((env_metrics or {}).get("nature_pct", 0.0))
    water_pct = float((env_metrics or {}).get("water_pct", 0.0))
    lit_pct = float((env_metrics or {}).get("lit_pct", 0.0))
    if env_metrics:
        if nature_pct >= 20.0:
            road_score += min(2.5, (nature_pct - 20.0) * 0.05)
        if water_pct >= 8.0:
            road_score += min(1.0, (water_pct - 8.0) * 0.04)

    # Penalize traffic lights and crossings over busy primary/secondary/trunk roads (kills running flow)
    traffic_signals = int(attrs.get("traffic_signals", 0)) if has_attrs else 0
    busy_crossings = int(attrs.get("busy_crossings", 0)) if has_attrs else 0
    if traffic_signals > 0:
        road_score -= min(8.0, traffic_signals * 2.0)
    if busy_crossings > 0:
        road_score -= min(6.0, busy_crossings * 1.2)

    road_score = max(-15.0, min(30.0, road_score))

    # 4. Smoothness & Flow: low turns/km, few short turns/jogs, loop roundness (15 pts)
    ideal_hi = 2.4 if is_fast else 2.7
    if turns_per_km <= ideal_hi:
        turn_score = 7.0 if turns_per_km >= 0.8 else 6.5
    else:
        turn_score = max(-3.0, 7.0 - (turns_per_km - ideal_hi) * 2.8)

    short_turns = int(geom.get("short_turns", 0))
    micro_jogs = int(geom.get("micro_jogs", 0))
    avg_leg_m = float(geom.get("avg_leg_m", dist_m / max(1.0, turns_per_km * max(0.5, dist_m / 1000.0))))
    smooth_score = 4.0
    if short_turns > 2:
        smooth_score -= (short_turns - 2) * 1.1
    smooth_score -= micro_jogs * 1.8
    if avg_leg_m >= 380.0:
        smooth_score += 0.5
    smooth_score = max(-6.0, min(4.5, smooth_score))

    rnd = float(geom.get("roundness", 0.5))
    if rnd < 0.24:
        round_score = -4.0 + (rnd / 0.24) * 4.0
    else:
        round_score = min(4.0, (rnd - 0.24) / 0.42 * 4.0)
    flow_score = turn_score + smooth_score + round_score

    # 5. Novelty vs recent bearings & recent selected route tracks (5 pts)
    nov_score = 5.0
    if recent_bearings:
        min_ang_diff = min(
            abs(((bearing_deg - rb + 540.0) % 360.0) - 180.0)
            for rb in recent_bearings[:3]
        )
        if min_ang_diff < 38.0:
            nov_score = 1.5 + (min_ang_diff / 38.0) * 3.5
    if recent_track_overlap is not None and recent_track_overlap > 0.35:
        track_nov = max(0.5, 5.0 - (recent_track_overlap - 0.35) * 9.0)
        nov_score = min(nov_score, track_nov)

    total = round(max(0.0, min(100.0, dist_score + spur_score + road_score + flow_score + nov_score)), 1)
    breakdown = {
        "diff_pct": round(diff_pct, 1),
        "overlap_pct": ov,
        "mid_overlap_m": mid_overlap_m,
        "hairpins": int(hp),
        "u_turns": max(u_turns, wp_reversals),
        "geo_reversals": geo_reversals,
        "zigzag_clusters": zigzags,
        "short_turns": short_turns,
        "micro_jogs": micro_jogs,
        "avg_leg_m": int(round(avg_leg_m)),
        "roundness": rnd,
        "turns_per_km": round(turns_per_km, 2),
        "busy_road_pct": busy,
        "paved_pct": paved,
        "cycle_foot_pct": cycle_foot,
        "rural_pct": round(rural_pct, 1),
        "residential_pct": round(residential_pct, 1),
        "avg_density": round(avg_density, 1),
        "high_density_pct": round(high_density_pct, 1),
        "quiet_road_pct": quiet,
        "traffic_signals": traffic_signals,
        "busy_crossings": busy_crossings,
        "nature_pct": round(nature_pct, 1) if env_metrics else None,
        "water_pct": round(water_pct, 1) if env_metrics else None,
        "lit_pct": round(lit_pct, 1) if env_metrics else None,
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
