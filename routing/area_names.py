"""A short name for where a route goes, from the local map: a park or wood, else a neighbourhood."""

from __future__ import annotations

import math
import re
from typing import Any

PLACE_MAX = 15  # the watch wraps a course name over two lines: "RC 31-12 9,9 km " takes 16
GREEN_KINDS = {"forest", "wood", "nature_reserve", "heath", "park", "recreation_ground"}
MIN_SHARE, MIN_INSIDE_M = 0.25, 1500.0
STEP_M = 25.0
# How far from a place node (the centre of the neighbourhood) a point still belongs to it, in metres
PLACE_REACH_M = {"neighbourhood": 800.0, "quarter": 1100.0, "suburb": 1500.0, "hamlet": 600.0, "village": 1200.0}
# Words that can go when a name is too long: "Landgoed Voorbeeld" -> "Voorbeeld"
_GENERIC = re.compile(r"^(natuurgebied|natuurreservaat|natuurpark|landgoed|stadspark|wandelpark|park|de|het)\s+", re.I)

XY = tuple[float, float]


def short_name(name: str) -> str:
    """The name as it fits in a course name, or "" when it can't be used. Never cuts a word."""
    name = " ".join(re.sub(r"\([^)]*\)", " ", name or "").split())
    if any(c.isdigit() or c in '<>&"\\' or not c.isprintable() for c in name):
        return ""
    while len(name) > PLACE_MAX and _GENERIC.match(name):
        name = _GENERIC.sub("", name)
    return name[:1].upper() + name[1:] if len(name) <= PLACE_MAX else ""


def _projector(origin: XY):
    lat0, lon0 = origin
    kx = 111_320.0 * math.cos(math.radians(lat0))
    return lambda lat, lon: ((lon - lon0) * kx, (lat - lat0) * 110_540.0)


def _samples(pts: list[XY]) -> list[XY]:
    out = []
    for a, b in zip(pts, pts[1:]):
        n = max(1, math.ceil(math.dist(a, b) / STEP_M))
        out += [(a[0] + (b[0] - a[0]) * (i + 0.5) / n, a[1] + (b[1] - a[1]) * (i + 0.5) / n) for i in range(n)]
    return out


def _inside(p: XY, segments: list[tuple[XY, XY]]) -> bool:
    """Even-odd rule, so the loose outer and inner lines of a multipolygon need no assembly."""
    x, y = p
    hits = 0
    for a, b in segments:
        if (a[1] > y) != (b[1] > y) and x < a[0] + (y - a[1]) * (b[0] - a[0]) / (b[1] - a[1]):
            hits += 1
    return hits % 2 == 1


def _green_name(area: dict[str, Any], to_xy, samples: list[XY], total: float) -> str:
    """The smallest named park or wood that holds a fair part of the route."""
    inside: dict[str, set[int]] = {}
    size: dict[str, float] = {}
    xs, ys = [p[0] for p in samples], [p[1] for p in samples]
    for shape in area.get("land", []):
        name = short_name(shape.get("name", ""))
        if not name or shape.get("kind") not in GREEN_KINDS:
            continue
        rings = [[to_xy(*q) for q in ring] for ring in shape["rings"]]
        pts = [p for ring in rings for p in ring]
        if len(pts) < 3:
            continue
        x0, x1 = min(p[0] for p in pts), max(p[0] for p in pts)
        y0, y1 = min(p[1] for p in pts), max(p[1] for p in pts)
        if x0 > max(xs) or x1 < min(xs) or y0 > max(ys) or y1 < min(ys):
            continue
        segments = [s for ring in rings for s in zip(ring, ring[1:])]
        hits = {i for i, p in enumerate(samples) if x0 <= p[0] <= x1 and y0 <= p[1] <= y1 and _inside(p, segments)}
        if hits:
            inside.setdefault(name, set()).update(hits)
            size[name] = size.get(name, 0.0) + (x1 - x0) * (y1 - y0)
    step = total / len(samples)
    good = [n for n, hits in inside.items() if len(hits) * step >= min(MIN_INSIDE_M, MIN_SHARE * total)]
    return min(good, key=lambda n: (size[n], n), default="")


def _nearest_place(places: list[tuple[XY, str, str]], p: XY, kinds: set[str]) -> str:
    near = [
        (math.dist(p, xy), name) for xy, kind, name in places if kind in kinds and math.dist(p, xy) <= PLACE_REACH_M[kind]
    ]
    return min(near, default=(0.0, ""))[1]


def route_area_name(area: dict[str, Any], track: list[dict[str, float]]) -> str:
    """A park or wood the route spends time in, else the neighbourhood halfway or at the start, else "".

    A village only counts when the route runs out to another one than it starts in: the own village
    would give every route the same name.
    """
    if len(track) < 2:
        return ""
    to_xy = _projector((track[0]["Lat"], track[0]["Lon"]))
    samples = _samples([to_xy(p["Lat"], p["Lon"]) for p in track])
    total = sum(math.dist(to_xy(a["Lat"], a["Lon"]), to_xy(b["Lat"], b["Lon"])) for a, b in zip(track, track[1:]))
    green = _green_name(area, to_xy, samples, total)
    if green:
        return green
    places = [
        (to_xy(x["lat"], x["lon"]), x["kind"], short_name(x["name"]))
        for x in area.get("places", [])
        if x.get("kind") in PLACE_REACH_M and short_name(x.get("name", ""))
    ]
    local = set(PLACE_REACH_M) - {"village"}
    start, halfway = samples[0], samples[len(samples) // 2]
    name = _nearest_place(places, halfway, local)
    if not name:
        village = _nearest_place(places, halfway, {"village"})
        if village != _nearest_place(places, start, {"village"}):
            name = village
    return name or _nearest_place(places, start, local)
