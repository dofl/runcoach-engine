"""Pure spherical geometry, polyline codecs, resampling & loop-shape metrics."""

from __future__ import annotations

import math

COMPASS_LABELS_NL: tuple[tuple[int, str], ...] = (
    (0, "Noord"),
    (45, "Noordoost"),
    (90, "Oost"),
    (135, "Zuidoost"),
    (180, "Zuid"),
    (225, "Zuidwest"),
    (270, "West"),
    (315, "Noordwest"),
)


def compass_label_nl(bearing_deg: float) -> str:
    b = bearing_deg % 360.0
    idx = int(((b + 22.5) % 360.0) // 45.0)
    return COMPASS_LABELS_NL[idx][1]


def haversine_m(p1: tuple[float, float], p2: tuple[float, float]) -> float:
    r = 6371000.0
    la1, lo1 = math.radians(p1[0]), math.radians(p1[1])
    la2, lo2 = math.radians(p2[0]), math.radians(p2[1])
    dla = la2 - la1
    dlo = lo2 - lo1
    a = math.sin(dla / 2.0) ** 2 + math.cos(la1) * math.cos(la2) * math.sin(dlo / 2.0) ** 2
    return 2.0 * r * math.asin(min(1.0, math.sqrt(a)))


def initial_bearing_deg(p1: tuple[float, float], p2: tuple[float, float]) -> float:
    la1, lo1 = math.radians(p1[0]), math.radians(p1[1])
    la2, lo2 = math.radians(p2[0]), math.radians(p2[1])
    dlo = lo2 - lo1
    x = math.sin(dlo) * math.cos(la2)
    y = math.cos(la1) * math.sin(la2) - math.sin(la1) * math.cos(la2) * math.cos(dlo)
    return (math.degrees(math.atan2(x, y)) + 360.0) % 360.0


def signed_turn_angle_deg(b_in: float, b_out: float) -> float:
    """Signed turn angle in (-180, 180]: negative = left, positive = right."""
    return (b_out - b_in + 540.0) % 360.0 - 180.0


def offset_latlon(lat: float, lon: float, dist_m: float, bearing_deg: float) -> tuple[float, float]:
    r = 6371000.0
    br = math.radians(bearing_deg)
    la1 = math.radians(lat)
    lo1 = math.radians(lon)
    dr = dist_m / r
    la2 = math.asin(math.sin(la1) * math.cos(dr) + math.cos(la1) * math.sin(dr) * math.cos(br))
    lo2 = lo1 + math.atan2(
        math.sin(br) * math.sin(dr) * math.cos(la1),
        math.cos(dr) - math.sin(la1) * math.sin(la2),
    )
    return (math.degrees(la2), math.degrees(lo2))


def decode_polyline6(encoded: str) -> list[tuple[float, float]]:
    """Decode Valhalla precision-6 encoded polyline into (lat, lon) pairs."""
    pts: list[tuple[float, float]] = []
    idx = 0
    lat = 0
    lon = 0
    n = len(encoded)
    while idx < n:
        for is_lon in (False, True):
            shift = 0
            result = 0
            while idx < n:
                b = ord(encoded[idx]) - 63
                idx += 1
                result |= (b & 0x1F) << shift
                shift += 5
                if b < 0x20:
                    break
            d = ~(result >> 1) if (result & 1) else (result >> 1)
            if is_lon:
                lon += d
            else:
                lat += d
        pts.append((lat / 1e6, lon / 1e6))
    return pts


def decode_polyline5(encoded: str) -> list[tuple[float, float]]:
    """Decode Google Polyline5 into (lat, lon) pairs."""
    pts: list[tuple[float, float]] = []
    idx = 0
    lat = 0
    lon = 0
    n = len(encoded)
    while idx < n:
        for is_lon in (False, True):
            shift = 0
            result = 0
            while idx < n:
                b = ord(encoded[idx]) - 63
                idx += 1
                result |= (b & 0x1F) << shift
                shift += 5
                if b < 0x20:
                    break
            d = ~(result >> 1) if (result & 1) else (result >> 1)
            if is_lon:
                lon += d
            else:
                lat += d
        pts.append((lat / 1e5, lon / 1e5))
    return pts


def encode_polyline5(pts: list[tuple[float, float]]) -> str:
    """Encode (lat, lon) points to Google Polyline5 (used by map preview & RunGo)."""
    out: list[str] = []
    prev_lat = 0
    prev_lon = 0
    for lat, lon in pts:
        ilat = int(round(lat * 1e5))
        ilon = int(round(lon * 1e5))
        for v in (ilat - prev_lat, ilon - prev_lon):
            sv = ~(v << 1) if v < 0 else (v << 1)
            while sv >= 0x20:
                out.append(chr((0x20 | (sv & 0x1F)) + 63))
                sv >>= 5
            out.append(chr(sv + 63))
        prev_lat, prev_lon = ilat, ilon
    return "".join(out)


def cumulative_distances_m(pts: list[tuple[float, float]]) -> list[float]:
    if not pts:
        return []
    cum = [0.0]
    for i in range(1, len(pts)):
        cum.append(cum[-1] + haversine_m(pts[i - 1], pts[i]))
    return cum


def resample_track(pts: list[tuple[float, float]], step_m: float = 25.0) -> list[tuple[float, float]]:
    if len(pts) < 2:
        return list(pts)
    res = [pts[0]]
    acc = 0.0
    for i in range(1, len(pts)):
        d = haversine_m(pts[i - 1], pts[i])
        acc += d
        if acc >= step_m:
            res.append(pts[i])
            acc = 0.0
    if res[-1] != pts[-1]:
        res.append(pts[-1])
    return res


def track_bearing_around(
    pts: list[tuple[float, float]], cum_m: list[float], idx: int, window_m: float = 30.0
) -> tuple[float, float]:
    """Compute smoothed incoming & outgoing bearings around pts[idx]."""
    n = len(pts)
    i_prev = idx
    while i_prev > 0 and (cum_m[idx] - cum_m[i_prev]) < window_m:
        i_prev -= 1
    if i_prev == idx and idx > 0:
        i_prev = idx - 1

    i_next = idx
    while i_next < n - 1 and (cum_m[i_next] - cum_m[idx]) < window_m:
        i_next += 1
    if i_next == idx and idx < n - 1:
        i_next = idx + 1

    b_in = initial_bearing_deg(pts[i_prev], pts[idx]) if i_prev != idx else 0.0
    b_out = initial_bearing_deg(pts[idx], pts[i_next]) if i_next != idx else b_in
    return b_in, b_out


def compute_geometry_metrics(pts: list[tuple[float, float]]) -> dict[str, float]:
    """Compute overlap/spur ratio, sharp hairpins, and loop convexity (isoperimetric quotient)."""
    res = resample_track(pts, step_m=25.0)
    n = len(res)
    if n < 10:
        return {"overlap_pct": 100.0, "hairpins": 0.0, "roundness": 0.0, "total_m": 0.0}

    # 1. Non-adjacent point revisit ratio (detects out-and-back spurs & retraced roads)
    # Ignore a natural home-street entry/exit stem (up to ~300m from start/finish)
    stem_pts = min(12, max(5, n // 12))
    revisits = 0
    for i in range(n):
        for j in range(i + 5, n):
            if i < stem_pts and j >= n - stem_pts:
                continue
            if haversine_m(res[i], res[j]) < 35.0:
                revisits += 1
                break
    overlap_pct = (revisits / n) * 100.0

    # 2. Sharp U-turn / hairpin spur detector (148-180 deg reversal over 50m window)
    hairpins = 0
    last_hp = -10
    for i in range(2, n - 2):
        if i - last_hp < 4:
            continue
        b1 = initial_bearing_deg(res[i - 2], res[i])
        b2 = initial_bearing_deg(res[i], res[i + 2])
        ang = abs(signed_turn_angle_deg(b1, b2))
        if ang >= 148.0:
            hairpins += 1
            last_hp = i

    # 3. Isoperimetric quotient (4 * pi * area / perimeter^2) in local meters (1.0 = circle)
    lat0 = math.radians(res[0][0])
    m_per_lat = 111132.92
    m_per_lon = 111412.84 * math.cos(lat0)
    xy = [((p[1] - res[0][1]) * m_per_lon, (p[0] - res[0][0]) * m_per_lat) for p in res]
    area2 = 0.0
    perim = 0.0
    for i in range(n):
        x1, y1 = xy[i]
        x2, y2 = xy[(i + 1) % n]
        area2 += x1 * y2 - x2 * y1
        if i < n - 1:
            perim += math.hypot(x2 - x1, y2 - y1)
    area = abs(area2) * 0.5
    roundness = (4.0 * math.pi * area) / (perim * perim) if perim > 10.0 else 0.0
    roundness = min(1.0, max(0.0, roundness))

    return {
        "overlap_pct": round(overlap_pct, 1),
        "hairpins": float(hairpins),
        "roundness": round(roundness, 3),
        "total_m": round(perim, 1),
    }


def detect_spurs_and_reversals(
    pts: list[tuple[float, float]],
    waypoints: list[dict[str, object]],
) -> dict[str, int]:
    """Detect mid-route U-turns, sharp reversals (>=148 deg), and double-back spur meters.

    Strictly ignores the natural home-street entry/exit stem (<= 275 m from start/finish)
    so any reported `mid_overlap_m` represents genuine mid-route backtracking/spurs.
    """
    wp_reversals = sum(
        1
        for w in waypoints
        if w.get("type") == "turn"
        and (w.get("Turn") == "around" or abs(float(w.get("angle", 0.0))) >= 152.0)
    )
    res = resample_track(pts, step_m=25.0)
    n = len(res)
    if n < 12:
        return {"wp_reversals": wp_reversals, "geo_reversals": 0, "mid_overlap_m": 0}

    geo_reversals = 0
    for win in (2, 4):
        last = -10
        for i in range(win, n - win):
            if i - last < win + 2:
                continue
            b1 = initial_bearing_deg(res[i - win], res[i])
            b2 = initial_bearing_deg(res[i], res[i + win])
            if abs(signed_turn_angle_deg(b1, b2)) >= 146.0:
                geo_reversals += 1
                last = i

    stem = min(11, max(4, n // 14))
    mid_ov_pts = 0
    for i in range(stem, n - stem):
        for j in range(i + 4, n - stem):
            if haversine_m(res[i], res[j]) < 34.0:
                mid_ov_pts += 1
                break

    return {
        "wp_reversals": wp_reversals,
        "geo_reversals": geo_reversals,
        "mid_overlap_m": mid_ov_pts * 25,
    }


def prune_spurs_from_track(pts: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Iteratively slice out mid-route dead-end spurs/lollipops to recover the clean loop body."""
    res = resample_track(pts, step_m=25.0)
    for _ in range(4):
        n = len(res)
        if n < 24:
            break
        stem = min(10, max(4, n // 14))
        best_pinch: tuple[int, int] | None = None
        best_span = 0
        for i in range(stem, n - stem - 4):
            max_j = min(n - stem, i + int(n * 0.44))
            for j in range(max_j - 1, i + 3, -1):
                if haversine_m(res[i], res[j]) < 62.0:
                    span = j - i
                    if span > best_span:
                        best_span = span
                        best_pinch = (i, j)
                    break
        if not best_pinch:
            break
        i, j = best_pinch
        res = res[: i + 1] + res[j + 1 :]
    return res


def track_similarity(
    pts_a: list[tuple[float, float]],
    pts_b: list[tuple[float, float]],
) -> float:
    """Return fraction [0..1] of core track A that runs within 50 m of core track B."""
    ra = resample_track(pts_a, step_m=60.0)
    rb = resample_track(pts_b, step_m=60.0)
    if len(ra) < 6 or len(rb) < 6:
        return 0.0
    core_a = ra[4:-4] if len(ra) > 10 else ra
    core_b = rb[4:-4] if len(rb) > 10 else rb
    if not core_a or not core_b:
        return 0.0
    shared = sum(1 for pa in core_a if any(haversine_m(pa, pb) < 50.0 for pb in core_b))
    return shared / len(core_a)


def point_to_track_min_dist_m(
    pt: tuple[float, float],
    track_pts: list[tuple[float, float]],
    step_m: float = 50.0,
) -> float:
    """Return minimum haversine distance (m) from `pt` to any point on `track_pts`."""
    if not track_pts:
        return 1e9
    sampled = resample_track(track_pts, step_m=step_m) if len(track_pts) > 20 else track_pts
    return min(haversine_m(pt, tp) for tp in sampled)


def segment_min_dist_to_point_m(
    p1: tuple[float, float],
    p2: tuple[float, float],
    target: tuple[float, float],
) -> float:
    """Approximate minimum distance (m) from `target` to straight segment `p1 -> p2`."""
    lat0 = math.radians(target[0])
    m_lat = 111132.92
    m_lon = 111412.84 * math.cos(lat0)
    x1, y1 = (p1[1] - target[1]) * m_lon, (p1[0] - target[0]) * m_lat
    x2, y2 = (p2[1] - target[1]) * m_lon, (p2[0] - target[0]) * m_lat
    dx, dy = x2 - x1, y2 - y1
    seg_len2 = dx * dx + dy * dy
    if seg_len2 < 1e-6:
        return math.hypot(x1, y1)
    t = max(0.0, min(1.0, -(x1 * dx + y1 * dy) / seg_len2))
    return math.hypot(x1 + t * dx, y1 + t * dy)
