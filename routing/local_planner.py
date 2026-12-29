"""Local running-loop planner: own graph search on an OpenStreetMap extract, tuned per athlete and workout.

Every street gets a cost factor based on surroundings (woods, parks, water, country lanes), traffic, surface,
lighting after sunset, the athlete's own run history and how recently a street was used. A loop is a set of via
points joined by a turn-aware shortest-path search; the best, clearly different loops are returned.

Nothing is sent to a routing service: the start point and the run history stay on this machine.
"""

from __future__ import annotations

import heapq
import math
import random
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from routing.elevation import ElevationStore, HeightField, hill_factor, hill_penalty
from routing.geometry import compass_label_nl, detect_spurs_and_reversals, encode_polyline5
from routing.models import GeneratedRoute
from routing.osm_area import BUILT, NATURE_WEIGHT, UGLY, WILD, WOODS, AreaUnavailable, OsmAreaStore, search_radius
from routing.turns import build_turn_waypoints

XY = tuple[float, float]
Cell = tuple[int, int]

STYLE_GREEN, STYLE_MIXED, STYLE_PAVED = "green", "mixed", "paved"
ROUTE_STYLES: dict[str, str] = {
    STYLE_GREEN: "Groen: bos, park, water en landweg",
    STYLE_MIXED: "Gemengd",
    STYLE_PAVED: "Verhard en verlicht",
}

CELL = 20.0
MIN_HOME_AREA_M2 = 1_000_000
CLEAN_CHECK_S = 10.0
# Choosing alternatives: (max overlap with a chosen route, max points below the best, max % next to itself, no U-turns)
PICK_STEPS = (
    (0.5, 25, 9, True),
    (0.5, 45, 15, True),
    (0.7, 45, 15, True),
    (0.7, 100, 100, True),
    (0.85, 100, 100, True),
    (0.85, 100, 100, False),
)
REST_DAYS = 21  # streets used in this window are avoided, for variety
BUSY = {"primary", "secondary", "tertiary"}
PATHS = {"path", "footway", "cycleway", "track", "bridleway", "pedestrian"}
UNPAVED = {"unpaved", "ground", "dirt", "earth", "grass", "sand", "mud", "gravel", "fine_gravel", "compacted",
           "pebblestone", "woodchips", "wood", "grass_paver"}
ROUGH = {"sand", "mud", "grass"}
COBBLES = {"sett", "cobblestone", "unhewn_cobblestone"}
CLASS_FACTOR = {
    "path": 0.95, "footway": 1.0, "cycleway": 0.92, "track": 0.95, "bridleway": 1.3, "pedestrian": 1.15,
    "unclassified": 1.05, "residential": 1.18, "living_street": 1.25, "service": 1.45, "road": 1.4, "steps": 6.0,
    "tertiary": 1.5, "secondary": 2.2, "primary": 3.5,
}


@dataclass(frozen=True)
class Profile:
    """turn / cross: metres a turn or busy crossing "costs"; nature / known: how strongly liked; soft: unpaved factor."""

    turn: float
    cross: float
    nature: float
    known: float
    soft: float
    turns_ok: float


KIND_PROFILES = {
    "easy": Profile(turn=55, cross=35, nature=0.35, known=0.15, soft=0.95, turns_ok=1.4),
    "long": Profile(turn=45, cross=35, nature=0.42, known=0.10, soft=0.95, turns_ok=1.4),
    "fast": Profile(turn=130, cross=90, nature=0.20, known=0.20, soft=1.9, turns_ok=0.9),
}


def profile_for(kind: str, style: str) -> Profile:
    p = KIND_PROFILES[kind]
    if style == STYLE_GREEN:
        soft = 1.4 if kind == "fast" else 0.9
        return Profile(p.turn, p.cross, 0.6, 0.05, soft, p.turns_ok + (0.3 if kind == "fast" else 0.0))
    if style == STYLE_PAVED:
        return Profile(p.turn, p.cross, 0.15, 0.2, 2.6, p.turns_ok)
    return p


# ---------------------------------------------------------------- plane geometry (metres around the start)
def _dist(a: XY, b: XY) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


def _bearing(a: XY, b: XY) -> float:
    return math.degrees(math.atan2(b[0] - a[0], b[1] - a[1]))


def _angle(a: float, b: float) -> float:
    """Signed difference in (-180, 180]; positive = right turn."""
    return (b - a + 540.0) % 360.0 - 180.0


def _cell(p: XY, size: float = CELL) -> Cell:
    return (math.floor(p[0] / size), math.floor(p[1] / size))


def _around(c: Cell, r: int = 1) -> list[Cell]:
    return [(c[0] + i, c[1] + j) for i in range(-r, r + 1) for j in range(-r, r + 1)]


def _densify(pts: list[XY], step: float) -> list[XY]:
    if not pts:
        return []
    out = [pts[0]]
    for a, b in zip(pts, pts[1:]):
        n = max(1, int(_dist(a, b) // step))
        out += [(a[0] + (b[0] - a[0]) * i / n, a[1] + (b[1] - a[1]) * i / n) for i in range(1, n + 1)]
    return out


def _length(pts: list[XY]) -> float:
    return sum(_dist(a, b) for a, b in zip(pts, pts[1:]))


def is_dark(day: date, hour: int, lat: float, lon: float, tz_name: str) -> bool:
    """True when the sun is down for (part of) a run starting at `hour` local time (simple solar formula)."""
    local = datetime(day.year, day.month, day.day, hour, tzinfo=ZoneInfo(tz_name))
    n = day.timetuple().tm_yday
    decl = math.radians(-23.44 * math.cos(2 * math.pi * (n + 10) / 365))
    for t in (local, local + timedelta(minutes=40)):
        utc = t.astimezone(timezone.utc)
        solar = utc.hour + utc.minute / 60 + lon / 15
        h = math.radians((solar - 12) * 15)
        la = math.radians(lat)
        if math.sin(la) * math.sin(decl) + math.cos(la) * math.cos(decl) * math.cos(h) < math.sin(math.radians(-4)):
            return True
    return False


@dataclass
class History:
    """Where an athlete ran: number of runs and days since the last run, per ~20 m cell."""

    runs: Counter[Cell] = field(default_factory=Counter)
    age: dict[Cell, int] = field(default_factory=dict)

    def add(self, pts: list[XY], days_ago: int, radius: float, *, count: bool = True) -> None:
        cells: set[Cell] = set()
        for a, b in zip(pts, pts[1:]):
            if _dist(a, b) < 120 and max(abs(a[0]), abs(a[1])) < radius:  # skip GPS gaps and far-away parts
                cells.update(_cell(p) for p in _densify([a, b], 10))
        wide = {x for c in cells for x in _around(c)}
        if count:
            self.runs.update(wide)
        for c in wide:
            self.age[c] = min(days_ago, self.age.get(c, 9999))


class Edge:
    __slots__ = ("id", "rev", "u", "v", "pts", "len", "hw", "name", "surface", "rough", "lit", "nature", "wood", "ugly",
                 "built", "noise", "wild", "home_area", "hike", "known", "age", "b0", "b1", "crossing", "hill")


class Surroundings:
    """20 m raster of land use around the start."""

    def __init__(self, area: dict[str, Any], to_xy, radius: float) -> None:
        self.nature: dict[Cell, float] = {}
        self.layers: dict[str, set[Cell]] = {k: set() for k in ("wood", "ugly", "built", "noise", "wild")}
        lim = math.ceil(radius / CELL)
        for shape in area["land"]:
            kind = shape["kind"]
            rings = [[to_xy(p) for p in r] for r in shape["rings"]]
            pts = [p for r in rings for p in r]
            if len(pts) < 4 or min(p[0] for p in pts) > radius or max(p[0] for p in pts) < -radius:
                continue
            weight = NATURE_WEIGHT.get(kind, 0.0)
            targets = [self.layers[n] for n, s in (("wood", WOODS), ("ugly", UGLY), ("built", BUILT), ("wild", WILD)) if kind in s]
            segs = [s for r in rings for s in zip(r, r[1:])]
            lo = max(-lim, math.floor(min(p[1] for p in pts) / CELL))
            hi = min(lim, math.floor(max(p[1] for p in pts) / CELL))
            for cy in range(lo, hi + 1):  # even-odd scanline fill; multipolygon rings need no assembly
                y = (cy + 0.5) * CELL
                xs = sorted(
                    a[0] + (y - a[1]) * (b[0] - a[0]) / (b[1] - a[1]) for a, b in segs if (a[1] > y) != (b[1] > y)
                )
                for x0, x1 in zip(xs[::2], xs[1::2]):
                    for cx in range(max(-lim, math.floor(x0 / CELL)), min(lim, math.floor(x1 / CELL)) + 1):
                        c = (cx, cy)
                        for t in targets:
                            t.add(c)
                        if weight > self.nature.get(c, 0.0):
                            self.nature[c] = weight
        for line in area["lines"]:
            pts = [p for p in (to_xy(q) for q in line["pts"])]
            noise = line["kind"] == "noise"
            for a, b in zip(pts, pts[1:]):
                if min(abs(a[0]), abs(b[0])) > radius + 200 or min(abs(a[1]), abs(b[1])) > radius + 200:
                    continue
                for p in _densify([a, b], CELL * 2 if noise else CELL):
                    if noise:
                        self.layers["noise"].update(_around(_cell(p), 5))
                    else:
                        for c in _around(_cell(p)):
                            self.nature[c] = max(NATURE_WEIGHT["water"], self.nature.get(c, 0.0))


    def wild_area_at(self, p: XY) -> set[Cell]:
        """The connected nature area within 500 m of `p` (gaps up to 60 m, like a road, are bridged)."""
        wild = self.layers["wild"]
        stack = [c for c in wild if _dist((c[0] * CELL, c[1] * CELL), p) < 500]
        seen = set(stack)
        while stack:
            for c in _around(stack.pop(), 3):
                if c in wild and c not in seen:
                    seen.add(c)
                    stack.append(c)
        return seen


class Graph:
    """Runnable street network within `radius` metres of the start."""

    def __init__(self, area: dict[str, Any], start: tuple[float, float], radius: float) -> None:
        self.start = start
        self.radius = radius
        self.ky = 111320.0
        self.kx = self.ky * math.cos(math.radians(start[0]))
        self.land = Surroundings(area, self.to_xy, radius)
        self.edges: list[Edge] = []
        self.out: dict[int, list[Edge]] = defaultdict(list)
        self.pos: dict[int, XY] = {}

        nodes: dict[int, XY] = {}
        for k, p in area["nodes"].items():
            q = self.to_xy(p)
            if abs(q[0]) < radius and abs(q[1]) < radius:
                nodes[int(k)] = q
        ways = [w for w in area["ways"] if any(n in nodes for n in w["nodes"])]
        used = Counter(n for w in ways for n in w["nodes"])
        busy_nodes = {n for w in ways if self._class(w) in BUSY for n in w["nodes"]}
        for w in ways:
            if self._allowed(w["tags"]):
                self._add_way(w, nodes, used, busy_nodes)
        self.main = self._largest_component()
        self.heights: HeightField | None = None
        # Start in or next to a nature area of some size: loops can stay inside it
        area_cells = self.land.wild_area_at((0.0, 0.0))
        self.has_home_area = len(area_cells) * CELL**2 >= MIN_HOME_AREA_M2
        for e in self.edges[::2]:
            cells = [_cell(q) for q in _densify(e.pts, 15)] if self.has_home_area else []
            e.home_area = self.edges[e.rev].home_area = sum(c in area_cells for c in cells) / max(1, len(cells))

    @staticmethod
    def _class(way: dict[str, Any]) -> str:
        return way["tags"]["highway"].replace("_link", "")

    @staticmethod
    def _allowed(t: dict[str, str]) -> bool:
        foot = t.get("foot")
        if foot in ("no", "private"):
            return False
        if t.get("access") in ("private", "no") and foot not in ("yes", "designated", "permissive"):
            return False
        return t.get("service") not in ("driveway", "parking_aisle", "drive-through")

    def to_xy(self, p) -> XY:
        return ((p[1] - self.start[1]) * self.kx, (p[0] - self.start[0]) * self.ky)

    def to_latlon(self, p: XY) -> tuple[float, float]:
        return (round(self.start[0] + p[1] / self.ky, 6), round(self.start[1] + p[0] / self.kx, 6))

    def _add_way(self, way: dict[str, Any], nodes: dict[int, XY], used: Counter[int], busy_nodes: set[int]) -> None:
        run: list[int] = []
        for n in [*way["nodes"], None]:  # split where the way leaves the area
            if n in nodes:
                run.append(n)
                continue
            cuts = [i for i, x in enumerate(run) if i in (0, len(run) - 1) or used[x] > 1]
            for i, j in zip(cuts, cuts[1:]):
                self._add_edge(way, run[i], run[j], [nodes[x] for x in run[i : j + 1]], busy_nodes)
            run = []

    def _add_edge(self, way: dict[str, Any], u: int, v: int, pts: list[XY], busy_nodes: set[int]) -> None:
        length = _length(pts)
        if length < 0.5 or u == v:
            return
        t, hw, land = way["tags"], self._class(way), self.land
        cells = [_cell(p) for p in _densify(pts, 15)]
        n = len(cells)
        frac = {k: sum(c in layer for c in cells) / n for k, layer in land.layers.items()}
        nature = sum(land.nature.get(c, 0.0) for c in cells) / n
        for a, b, p in ((u, v, pts), (v, u, pts[::-1])):
            e = Edge()
            e.id = len(self.edges)
            e.rev = e.id + 1 if a == u else e.id - 1
            e.u, e.v, e.pts, e.len, e.hw = a, b, p, length, hw
            e.name = t.get("name", "")
            s = t.get("surface", "")
            e.surface = s or ("ground" if hw in ("path", "track") and frac["wood"] > 0.5 else "")
            e.rough = s in ROUGH or t.get("smoothness") in ("bad", "very_bad", "horrible")
            e.lit = t.get("lit") == "yes" or (
                not t.get("lit") and hw not in ("path", "track", "bridleway") and frac["wood"] <= 0.4
            )
            e.nature, e.wood, e.ugly, e.built, e.noise = nature, frac["wood"], frac["ugly"], frac["built"], frac["noise"]
            e.wild = frac["wild"]
            e.hike = bool(way.get("hike"))
            e.known, e.age = 0.0, 9999
            e.hill = 0.0
            e.b0, e.b1 = _bearing(p[0], p[1]), _bearing(p[-2], p[-1])
            e.crossing = b in busy_nodes and hw not in BUSY
            self.edges.append(e)
            self.out[a].append(e)
        self.pos[u], self.pos[v] = pts[0], pts[-1]

    def apply_history(self, history: History) -> None:
        for e in self.edges[::2]:
            cells = [_cell(p) for p in _densify(e.pts, 15)]
            ages = sorted(history.age.get(c, 9999) for c in cells)
            r = self.edges[e.rev]
            e.known = r.known = sum(history.runs[c] for c in cells) / len(cells)
            e.age = r.age = ages[len(ages) // 2]

    def apply_heights(self, heights: HeightField | None) -> None:
        self.heights = heights
        if heights:
            heights.apply_to(self.edges)

    def _largest_component(self) -> set[int]:
        seen: set[int] = set()
        best: list[int] = []
        for s in self.out:
            if s in seen:
                continue
            seen.add(s)
            comp, stack = [], [s]
            while stack:
                x = stack.pop()
                comp.append(x)
                for e in self.out[x]:
                    if e.v not in seen:
                        seen.add(e.v)
                        stack.append(e.v)
            if len(comp) > len(best):
                best = comp
        return set(best)

    def nearest(self, p: XY) -> int:
        return min(self.main, key=lambda n: _dist(self.pos[n], p))


def edge_factor(e: Edge, p: Profile, style: str, dark: bool) -> float:
    f = CLASS_FACTOR.get(e.hw, 1.4) * (1 - p.nature * e.nature)
    f *= 1 + 0.55 * e.ugly
    if e.hike:
        f *= 0.88
    if e.known >= 2:
        f *= 1 - p.known * min(1.0, e.known / 8)
    if e.age <= REST_DAYS:
        f *= 1.45 - 0.3 * e.age / REST_DAYS
    if style == STYLE_GREEN:
        if e.built < 0.2 and e.hw in ("unclassified", "track", "path", "cycleway", "bridleway"):
            f *= 0.85  # country lane
        f *= 1 + 0.45 * e.built
    f *= 1 + 0.35 * e.noise  # along a motorway: only when there is no nicer way
    if e.surface in UNPAVED:
        f *= p.soft
    if e.rough:
        f *= 1.5
    if e.surface in COBBLES:
        f *= 1.3
    if dark and not e.lit:
        f *= 2.2
    return max(0.2, f)


@dataclass
class Loop:
    path: list[Edge]
    pts: list[XY]
    metrics: dict[str, float]
    score: float = 0.0


class LoopSearch:
    def __init__(self, g: Graph, history: History, kind: str, style: str, target_m: float, dark: bool,
                 rng: random.Random, preferred_bearing: float | None = None) -> None:
        self.g, self.history, self.kind, self.style, self.target, self.dark = g, history, kind, style, target_m, dark
        self.p = profile_for(kind, style)
        self.rng = rng
        self.preferred = preferred_bearing
        self.home = g.nearest((0.0, 0.0))
        self.h = g.pos[self.home]
        self.src, self.b_in = self.home, None  # a branch starts elsewhere, with a running direction
        self.avoid: set[int] = set()
        self.stay_inside = False  # search mode: keep the loop within the nature area at the start
        self._factor: dict[int, float] = {}
        self.anchors = self._anchors()
        self.wild = self._wild_anchors() if style == STYLE_GREEN else []
        self.inside = (
            [n for n in g.main if len(g.out[n]) >= 3 and min(e.home_area for e in g.out[n]) > 0.7]
            if style == STYLE_GREEN and g.has_home_area
            else []
        )

    def factor(self, e: Edge) -> float:
        f = self._factor.get(e.id)
        if f is None:
            f = edge_factor(e, self.p, self.style, self.dark) + hill_factor(e, self.kind)
            self._factor[e.id] = f
        return f

    # ------------------------------------------------------------ path search
    def leg(self, src: int, dst: int, used: set[int], b_in: float | None) -> list[Edge] | None:
        """Edge-based A*: turns and busy crossings cost metres; streets already in this loop are avoided."""
        g, goal, p = self.g, self.g.pos[dst], self.p
        best: dict[int, float] = {}
        prev: dict[int, int | None] = {}
        queue: list[tuple[float, float, int]] = []
        limit = self.target * 4

        def push(e: Edge, cost: float, frm: int | None, b: float | None) -> None:
            c = cost + e.len * self.factor(e) * (5.0 if e.id in used or e.rev in used else 1.0)
            if self.stay_inside:
                c += e.len * 2.5 * (1 - e.home_area)
            if b is not None:
                a = abs(_angle(b, e.b0))
                if a > 160:
                    c += 600
                elif a > 40:
                    c += p.turn if a > 60 else p.turn / 2
            if e.crossing:
                c += p.cross
            if c < best.get(e.id, math.inf):
                best[e.id] = c
                prev[e.id] = frm
                heapq.heappush(queue, (c + 0.2 * _dist(g.pos[e.v], goal), c, e.id))

        for e in g.out[src]:
            push(e, 0.0, None, b_in)
        while queue:
            _, c, i = heapq.heappop(queue)
            if c > best[i]:
                continue
            e = g.edges[i]
            if e.v == dst:
                path: list[Edge] = []
                k: int | None = i
                while k is not None:
                    path.append(g.edges[k])
                    k = prev[k]
                return path[::-1]
            if c > limit:
                return None
            for nx in g.out[e.v]:
                if nx.id != e.rev:
                    push(nx, c, i, e.b1)
        return None

    def loop(self, vias: list[int]) -> list[Edge] | None:
        used = set(self.avoid)
        path: list[Edge] = []
        src, b = self.src, self.b_in
        for dst in [*vias, self.home]:
            leg = self.leg(src, dst, used, b) if dst != src else None
            if not leg:
                return None
            path += leg
            used.update(e.id for e in leg)
            src, b = dst, leg[-1].b1
        return path

    # ------------------------------------------------------------ via points
    def _anchors(self) -> list[tuple[float, int, XY]]:
        """Junctions as (cost factor of the surrounding streets, node, position)."""
        out = []
        for n in self.g.main:
            q = self.g.pos[n]
            if 0.12 * self.target < _dist(q, self.h) < min(0.5 * self.target, self.g.radius) and len(self.g.out[n]) >= 3:
                fs = [self.factor(e) for e in self.g.out[n]]
                out.append((min(2.5, sum(fs) / len(fs)), n, q))
        return out

    def _wild_anchors(self) -> list[tuple[float, int, XY]]:
        """Junctions in green surroundings, with areas that were visited recently weighed down."""
        nature, age, out = self.g.land.nature, self.history.age, []
        for f, n, q in self.anchors:
            if f >= 1.3:
                continue
            cells = [_cell((q[0] + dx, q[1] + dy)) for dx in range(-240, 241, 80) for dy in range(-240, 241, 80)]
            w = sum(nature.get(c, 0.0) for c in cells) / len(cells)
            w *= 1 - 0.75 * sum(age.get(c, 9999) <= REST_DAYS for c in cells) / len(cells)
            if self.preferred is not None and abs(_angle(self.preferred, _bearing(self.h, q))) > 60:
                continue
            if w > 0.3:
                out.append((w, n, q))
        return out

    def _wild_vias(self) -> list[int] | None:
        """Vias clustered in one green area within reach: run there, loop, and return another way."""
        if len(self.wild) < 6:
            return None
        for _ in range(200):
            w = self.rng.choices(self.wild, weights=[x[0] ** 3 for x in self.wild], k=1)[0]
            near = [x for x in self.wild if 350 < _dist(x[2], w[2]) < 0.22 * self.target]
            if len(near) < 2:
                continue
            a, b = self.rng.choices(near, weights=[x[0] ** 2 for x in near], k=2)
            if _dist(a[2], b[2]) < 300:
                continue
            orders = ((w, a, b), (a, w, b), (w, b, a))
            lengths = [_length([self.h, *(x[2] for x in o), self.h]) for o in orders]
            k = lengths.index(min(lengths))
            if 0.72 < lengths[k] / self.target < 0.86:  # streets are longer than straight lines
                return [x[1] for x in orders[k]]
        return None

    def _inside_loop(self) -> list[Edge] | None:
        """Loop within the nature area at the start: vias around a random centre, in circular order."""
        rng, pos = self.rng, self.g.pos
        size = self.target * rng.uniform(0.09, 0.17)
        for _ in range(5):
            c = pos[rng.choice(self.inside)]
            near = [n for n in self.inside if _dist(pos[n], c) < 1.5 * size]
            if _dist(c, self.h) < 2.2 * size and len(near) >= 8:
                break
        else:
            return None
        count, turn = rng.choice([3, 4, 4, 5]), rng.uniform(0, 360)
        home_dir = _bearing(c, self.h)
        for _ in range(4):
            vias = []
            for i in range(count):
                b = math.radians(turn + i * 360 / count)
                goal = (c[0] + size * math.sin(b), c[1] + size * math.cos(b))
                vias.append(min(near, key=lambda n: _dist(pos[n], goal)))
            # Start with the via that follows the direction of home, so the way in and out don't cross
            vias.sort(key=lambda n: (_bearing(c, pos[n]) - home_dir) % 360)
            vias = [n for i, n in enumerate(vias) if n not in vias[:i] and n != self.home]
            if len(vias) < 2:
                return None
            self.stay_inside = True
            path = self.loop(vias)
            self.stay_inside = False
            if not path:
                return None
            ratio = sum(e.len for e in path) / self.target
            if 0.985 <= ratio <= 1.07:
                return path
            size *= max(0.6, min(1.5, 1.02 / ratio))
            near = [n for n in self.inside if _dist(pos[n], c) < 1.5 * size] or near
        return None

    def _ring_loop(self, index: int) -> list[Edge] | None:
        """Vias on a ring in one direction, with the ring size corrected until the distance fits."""
        rng = self.rng
        n_via = rng.choice([2, 2, 3]) if self.target < 7000 else rng.choice([2, 3, 3])
        if self.preferred is None:
            b0 = index * 137.5 + rng.uniform(-15, 15)
        else:
            b0 = self.preferred + rng.uniform(-35, 35)
        span = rng.uniform(55, 110) / (n_via - 1)
        ring = self.target * (0.25 if n_via == 2 else 0.23)
        for _ in range(4):
            vias: list[int] = []
            for i in range(n_via):
                b = math.radians(b0 + (i - (n_via - 1) / 2) * span)
                r = ring * (1.12 if 0 < i < n_via - 1 else 1.0)
                goal = (self.h[0] + r * math.sin(b), self.h[1] + r * math.cos(b))
                near = [(f + _dist(q, goal) / 500, n) for f, n, q in self.anchors
                        if abs(q[0] - goal[0]) < 450 and _dist(q, goal) < 450]
                if near:
                    vias.append(min(near)[1])
            if len(set(vias)) != n_via:
                return None
            path = self.loop(vias)
            if not path:
                return None
            ratio = sum(e.len for e in path) / self.target
            if 0.985 <= ratio <= 1.07:
                return path
            ring *= max(0.6, min(1.5, (1.02 / ratio) ** 0.9))
        return None

    def candidates(self, budget_s: float, max_tries: int) -> list[Loop]:
        found: list[Loop] = []
        seen: set[tuple[int, ...]] = set()
        end = time.monotonic() + budget_s
        for i in range(max_tries):
            if time.monotonic() > end:
                break
            path = None
            if self.inside and i % 4 != 0:
                path = self._inside_loop()
                if not path:
                    continue
            elif self.wild and i % 2 == 0:
                vias = self._wild_vias()
                path = self.loop(vias) if vias else None
                if path and not 0.985 <= sum(e.len for e in path) / self.target <= 1.07:
                    path = None
            if path is None and not (self.wild and i % 2 == 0) and not (self.inside and i % 4 != 0):
                path = self._ring_loop(i)
            if not path:
                continue
            key = tuple(sorted(e.id // 2 for e in path))
            if key not in seen:
                seen.add(key)
                pts = [path[0].pts[0], *(p for e in path for p in e.pts[1:])]
                found.append(Loop(path, pts, self.measure(path, pts)))
        return found

    def branch_candidates(self, budget_s: float, max_tries: int) -> list[Loop]:
        """Ways from `src` to home of the target length, without passing home halfway."""
        found: list[Loop] = []
        s = self.g.pos[self.src]
        if len(self.anchors) < 2:
            return found
        weights = [1 / f**2 for f, _, _ in self.anchors]
        end = time.monotonic() + budget_s
        stretch = 1.3  # streets are longer than straight lines; learned from the loops found so far
        for _ in range(max_tries):
            if time.monotonic() > end:
                break
            for _ in range(300):
                a, b = self.rng.choices(self.anchors, weights=weights, k=2)
                straight = _length([s, a[2], b[2], self.h])
                if a[1] != b[1] and 0.95 < straight * stretch / self.target < 1.08:
                    break
            else:
                stretch = max(1.0, stretch * 0.95)
                continue
            path = self.loop([a[1], b[1]])
            if not path:
                continue
            total = sum(e.len for e in path)
            stretch = 0.8 * stretch + 0.2 * max(1.0, min(2.0, total / straight))
            if not 0.95 <= total / self.target <= 1.10:
                continue
            pts = [path[0].pts[0], *(p for e in path for p in e.pts[1:])]
            walked = 0.0
            passes_home = False
            for p, q in zip(pts, pts[1:]):
                walked += _dist(p, q)
                passes_home |= walked < total - 400 and _dist(q, self.h) < 120
            if not passes_home:
                found.append(Loop(path, pts, self.measure(path, pts)))
        return found

    # ------------------------------------------------------------ quality
    def measure(self, path: list[Edge], pts: list[XY]) -> dict[str, float]:
        total = sum(e.len for e in path)

        def share(test) -> float:
            return round(100 * sum(e.len * float(test(e)) for e in path) / total, 1)

        turns, straight = _count_turns(pts)
        overlap, parallel = _repetition(pts)
        return {
            "diff_pct": round((total / self.target - 1) * 100, 1),
            "distance_m": round(total, 1),
            "green_pct": share(lambda e: e.nature),
            "wood_pct": share(lambda e: e.wood),
            "nature_pct": share(lambda e: e.wild),
            "built_pct": share(lambda e: e.built),
            "ugly_pct": share(lambda e: e.ugly),
            "noise_pct": share(lambda e: e.noise),
            "busy_road_pct": share(lambda e: e.hw in BUSY),
            "path_pct": share(lambda e: e.hw in PATHS),
            "paved_pct": round(100 - share(lambda e: e.surface in UNPAVED), 1),
            "unlit_pct": share(lambda e: not e.lit),
            "lit_pct": share(lambda e: e.lit),
            "known_pct": share(lambda e: e.known >= 2),
            "recent_pct": share(lambda e: e.age <= REST_DAYS),
            "overlap_pct": overlap,
            "parallel_pct": parallel,
            "turns_per_km": round(turns / (total / 1000), 2),
            "longest_leg_m": straight,
            **(self.g.heights.metrics(pts) if self.g.heights else {}),
        }

    def rank(self, loops: list[Loop]) -> list[Loop]:
        """Score 0-100. Green is judged against the best this area offers at this distance."""
        greens = sorted(x.metrics["green_pct"] for x in loops)
        best_green = greens[int(0.95 * (len(greens) - 1))] if greens else 0.0
        natures = sorted(x.metrics["nature_pct"] for x in loops)
        best_nature = natures[int(0.95 * (len(natures) - 1))] if natures else 0.0
        goal = {STYLE_GREEN: 60.0, STYLE_MIXED: 45.0}.get(self.style, 20.0)
        weight = {STYLE_GREEN: 1.3, STYLE_MIXED: 0.6}.get(self.style, 0.25)
        for x in loops:
            m = x.metrics
            s = 100.0
            s -= max(0.0, abs(m["diff_pct"] - 2.5) - 2.5) * 4
            s -= max(0.0, min(goal, best_green) - m["green_pct"]) * weight
            if self.style == STYLE_GREEN:
                s -= max(0.0, best_nature - m["nature_pct"]) * 0.5  # farmland is green, but nature goes first
            s -= max(0.0, m["turns_per_km"] - self.p.turns_ok) * (20 if self.kind == "fast" else 10)
            s -= m["overlap_pct"] * 1.3 + m["parallel_pct"] * 1.6
            s -= m["busy_road_pct"] * 0.6 + m["ugly_pct"] * 0.4 + m["noise_pct"] * 0.2
            s -= m["recent_pct"] * 0.5
            s -= hill_penalty(m, self.kind)
            if self.dark:
                s -= m["unlit_pct"] * 0.5
            if self.style == STYLE_PAVED or self.kind == "fast":
                s -= (100 - m["paved_pct"]) * (0.8 if self.style == STYLE_PAVED else 0.4)
            if self.kind == "fast":
                s += min(8.0, m["longest_leg_m"] / 150)
            x.score = round(max(0.0, min(100.0, s)), 1)
        return sorted(loops, key=lambda x: -x.score)


def _count_turns(pts: list[XY]) -> tuple[int, int]:
    """Real turns (> ~48 degrees over 70 m) and the longest stretch without one."""
    q = [pts[0]]
    for p in _densify(pts, 10):
        if _dist(q[-1], p) >= 35:
            q.append(p)
    at: list[int] = []
    last = -9
    for i in range(2, len(q) - 2):
        if abs(_angle(_bearing(q[i - 2], q[i]), _bearing(q[i], q[i + 2]))) > 48 and i - last >= 3:
            last = i
            at.append(i * 35)
    marks = [0, *at, len(q) * 35]
    return len(at), max(b - a for a, b in zip(marks, marks[1:]))


def _repetition(pts: list[XY]) -> tuple[float, float]:
    """(% on the same street twice, % running within 80 m of another part of the loop), ignoring the start area."""
    s = _densify(pts, 20)
    seen: dict[Cell, int] = {}
    double = 0
    for i, p in enumerate(s):
        c = _cell(p)
        double += any(i - seen.get(x, i) > 12 for x in _around(c))
        seen.setdefault(c, i)
    q = s[::2]
    step = max(1.0, _length(pts) / max(1, len(q) - 1))
    edge, gap = 350 / step, 300 / step
    grid: dict[Cell, list[int]] = defaultdict(list)
    for i, p in enumerate(q):
        grid[_cell(p, 80)].append(i)
    near = sum(
        any(
            abs(i - j) > gap and edge < j < len(q) - edge and _dist(q[i], q[j]) < 80
            for c in _around(_cell(q[i], 80))
            for j in grid.get(c, ())
        )
        for i in range(len(q))
        if edge < i < len(q) - edge
    )
    return round(100 * double / len(s), 1), round(100 * near / len(q), 1)


def similarity(a: list[XY], b: list[XY]) -> float:
    """Share of loop `b` that runs over loop `a`."""
    cells = {x for p in _densify(a, 20) for x in _around(_cell(p))}
    s = [_cell(p) for p in _densify(b, 20)]
    return sum(c in cells for c in s) / len(s)


def _maneuvers(g: Graph, path: list[Edge]) -> list[dict[str, Any]]:
    """Turns at real junctions, in the maneuver format `build_turn_waypoints` expects."""
    out = []
    idx = len(path[0].pts) - 1
    for a, b in zip(path, path[1:]):
        ang = _angle(a.b1, b.b0)
        if len(g.out[a.v]) >= 3 and abs(ang) >= 20:
            size = 2 if abs(ang) >= 115 else 1 if abs(ang) >= 45 else 0
            kind = ((9, 10, 11) if ang > 0 else (16, 15, 14))[size]
            out.append({"type": kind, "begin_shape_index": idx, "street_names": [b.name] if b.name else []})
        idx += len(b.pts) - 1
    return out


class PlannerSession:
    """Street network and run history around one start point; reused for several searches."""

    def __init__(
        self,
        graph: Graph,
        history: History,
        style: str,
        dark: bool,
        budget_s: float,
        max_tries: int,
        seed: int | None,
    ) -> None:
        self.g, self.history, self.style, self.dark = graph, history, style, dark
        self.budget_s, self.max_tries = budget_s, max_tries
        self.rng = random.Random(seed)

    def loops(
        self, target_m: float, kind: str, *, count: int = 3, preferred_bearing: float | None = None, budget_s: float | None = None
    ) -> list[GeneratedRoute]:
        """Up to `count` clearly different loops from the start, best first."""
        target_m = max(1400.0, float(target_m))
        search = LoopSearch(self.g, self.history, kind, self.style, target_m, self.dark, self.rng, preferred_bearing)
        budget = budget_s or self.budget_s
        loops = search.candidates(budget, self.max_tries)
        routes = self._pick(search.rank(loops), target_m, count)
        if loops and len(routes) < count:  # look a bit longer in areas with few options
            loops += search.candidates(budget / 2, self.max_tries)
            routes = self._pick(search.rank(loops), target_m, count)
        return routes

    def _pick(self, ranked: list[Loop], target_m: float, count: int) -> list[GeneratedRoute]:
        """The best loop plus alternatives; the demands on alternatives drop step by step until there are `count`."""
        chosen: list[Loop] = []
        built: dict[int, tuple[GeneratedRoute, bool]] = {}
        deadline = time.monotonic() + CLEAN_CHECK_S

        def build(x: Loop) -> tuple[GeneratedRoute, bool]:
            if id(x) not in built:
                if time.monotonic() > deadline:
                    return _to_route(self.g, x, target_m), False
                route = _to_route(self.g, x, target_m)
                built[id(x)] = route, _is_clean(route)
            return built[id(x)]

        for overlap, drop, parallel, clean in PICK_STEPS:
            for x in ranked:
                if len(chosen) == count:
                    break
                if chosen and (x.score < chosen[0].score - drop or x.metrics["parallel_pct"] > parallel):
                    continue
                if any(c is x or similarity(c.pts, x.pts) >= overlap for c in chosen):
                    continue
                if not clean or build(x)[1]:
                    chosen.append(x)
        picked = [(x, *build(x)) for x in chosen]
        picked[1:] = sorted(picked[1:], key=lambda r: (not r[2], -r[0].score))
        return [route for _, route, _ in picked]

    def branch(
        self,
        split: tuple[float, float],
        heading_deg: float,
        shared_prefix: list[tuple[float, float]],
        target_m: float,
        kind: str,
        *,
        budget_s: float = 8.0,
    ) -> GeneratedRoute | None:
        """Joint run: the longer runner's way home from the split point, avoiding the shared part."""
        g = self.g
        prefix = [g.to_xy(p) for p in shared_prefix]
        cells = {_cell(p) for p in _densify(prefix, 5)}
        search = LoopSearch(g, self.history, kind, self.style, target_m, self.dark, self.rng)
        search.src, search.b_in = g.nearest(g.to_xy(split)), heading_deg
        if search.src == search.home or _dist(g.pos[search.src], g.to_xy(split)) > 60:
            return None
        for e in g.edges:
            c = [_cell(p) for p in _densify(e.pts, 10)]
            if sum(x in cells for x in c) > 0.7 * len(c):
                search.avoid.add(e.id)
        ranked = search.rank(search.branch_candidates(budget_s, self.max_tries))
        for x in ranked:
            x.score = round(max(0.0, x.score - 60 * similarity(prefix, x.pts)), 1)
        ranked = [x for x in ranked if similarity(prefix, x.pts) < 0.35]
        routes = [_to_route(g, x, target_m) for x in sorted(ranked, key=lambda x: -x.score)[:40]]
        return next((r for r in routes if _is_clean(r)), routes[0] if routes else None)


class LocalPlanner:
    """Facade used by `RouteService`."""

    def __init__(
        self,
        store: OsmAreaStore,
        budget_s: float = 18.0,
        max_tries: int = 500,
        elevation: ElevationStore | None = None,
    ) -> None:
        self.store = store
        self.elevation = elevation
        self.budget_s = budget_s
        self.max_tries = max_tries

    def session(
        self,
        start: tuple[float, float],
        max_target_m: float,
        *,
        style: str,
        dark: bool = False,
        runs: list[tuple[int, list[tuple[float, float]]]] = (),
        planned: list[tuple[int, list[tuple[float, float]]]] = (),
        seed: int | None = None,
    ) -> PlannerSession:
        """Load the map around `start` for routes up to `max_target_m`.

        `runs` are past runs as (days ago, track); `planned` are routes already chosen for other days, which only
        count as recently used. Raises `AreaUnavailable` when there is no usable map.
        """
        max_target_m = max(1400.0, float(max_target_m))
        area = self.store.get(start[0], start[1], max_target_m)
        radius = search_radius(max_target_m)
        g = Graph(area, start, radius)
        del area
        if not g.main or _dist(g.pos[g.nearest((0.0, 0.0))], (0.0, 0.0)) > 400:
            raise AreaUnavailable("Geen looproutes gevonden bij dit startpunt.")
        history = History()
        for days_ago, track in runs:
            history.add([g.to_xy(p) for p in track], days_ago, radius)
        for days_ago, track in planned:
            history.add([g.to_xy(p) for p in track], days_ago, radius, count=False)
        g.apply_history(history)
        if self.elevation:
            g.apply_heights(self.elevation.around(start, radius))
        budget = self.budget_s * (1.0 if max_target_m <= 12500 else 1.7)
        return PlannerSession(g, history, style, dark, budget, self.max_tries, seed)

    def generate(
        self,
        start: tuple[float, float],
        target_m: float,
        *,
        kind: str,
        style: str,
        count: int = 3,
        preferred_bearing: float | None = None,
        **context: Any,
    ) -> list[GeneratedRoute]:
        """`session()` followed by `loops()`."""
        return self.session(start, target_m, style=style, **context).loops(
            target_m, kind, count=count, preferred_bearing=preferred_bearing
        )


def _is_clean(route: GeneratedRoute) -> bool:
    """No U-turns, sharp reversals or dead-end detours along the way."""
    pts = [(p["Lat"], p["Lon"]) for p in route.track]
    found = detect_spurs_and_reversals(pts, route.waypoints)
    route.metrics.update(found, u_turns=found["wp_reversals"])
    return not found["wp_reversals"] and not found["geo_reversals"] and found["mid_overlap_m"] <= 125


def _to_route(g: Graph, x: Loop, target_m: float) -> GeneratedRoute:
    pts = [g.to_latlon(p) for p in x.pts]
    ele = g.heights.heights(x.pts) if g.heights else [25.0] * len(pts)
    wps = build_turn_waypoints(pts, _maneuvers(g, x.path))
    n_turns = sum(w["type"] == "turn" for w in wps)
    mid = (sum(p[0] for p in x.pts) / len(x.pts), sum(p[1] for p in x.pts) / len(x.pts))
    bearing = _bearing((0.0, 0.0), mid) % 360
    total = x.metrics["distance_m"]
    direction = compass_label_nl(bearing)
    metrics = {**x.metrics, "n_turns": n_turns, "planner": "local"}
    return GeneratedRoute(
        label=f"{direction} · {total / 1000:.1f} km".replace(".", ","),
        compass_dir=direction,
        bearing_deg=round(bearing, 1),
        costing="local",
        distance_m=total,
        target_distance_m=round(target_m, 1),
        elevation_gain_m=x.metrics.get("climb_m", 0.0),
        quality_score=x.score,
        track=[{"Lat": a, "Lon": b, "Ele": h} for (a, b), h in zip(pts, ele)],
        waypoints=wps,
        encoded_path=encode_polyline5(pts),
        metrics=metrics,
    )
