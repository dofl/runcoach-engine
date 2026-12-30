"""Terrain heights for the local route planner: one download per 1x1 degree tile, cached on disk.

Source: the public Terrain Tiles dataset (skadi/HGT: gzipped big-endian int16, 1 arc second). A request only
reveals the 1-degree tile, never the start point. The heights are a surface model in whole metres with noise
from trees and buildings, so they are averaged over ~200 m and small ups and downs are not counted as climbing.
The numbers behind these choices are in ``docs/ROUTING.md``.
"""

from __future__ import annotations

import gzip
import logging
import math
import os
import sys
import threading
import time
from array import array
from itertools import accumulate
from pathlib import Path
from typing import Any

import requests

from integrations import status

logger = logging.getLogger(__name__)

XY = tuple[float, float]

DEFAULT_TILE_URL = "https://s3.amazonaws.com/elevation-tiles-prod/skadi"
USER_AGENT = "RunCoach/1.0 (+self-hosted-adaptive-running-coach)"
PER_DEG = 3600  # samples per degree
ROW = PER_DEG + 1  # a tile repeats the first row / column of its neighbours
TILE_BYTES = ROW * ROW * 2
VOID = -32768
RETRY_AFTER_S = 900.0  # pause after a failed download
DOWNLOAD_LIMIT_S = 60.0
M_PER_DEG = 111320.0  # same plane as local_planner.Graph

SMOOTH_M = 100.0  # half width of the averaging window
MIN_CLIMB_M = 3.0  # ups and downs smaller than this are noise
STEP_M = 20.0
GRADE_SPAN_M = 100.0

FREE_GRADE = 0.03  # false slopes in flat country stay below this
STEEP_GRADE = 0.05  # each extra 5% makes a climbed metre count once more
MAX_GRADE = 0.20
# Extra "cost metres" per climbed metre above the free grade.
HILL_COST = {"fast": 30.0, "easy": 8.0, "long": 4.0}
# Score points: per m/km above FREE_GAIN, per % of the steepest 100 m above FREE_MAX_GRADE, and at most.
HILL_SCORE = {"fast": (2.0, 1.0, 30.0), "easy": (0.4, 0.2, 8.0), "long": (0.2, 0.1, 4.0)}
FREE_GAIN, FREE_MAX_GRADE = 4.0, 4.0


def tile_name(lat: int, lon: int) -> str:
    """Name of the tile whose south-west corner is (lat, lon)."""
    return f"{'N' if lat >= 0 else 'S'}{abs(lat):02d}{'E' if lon >= 0 else 'W'}{abs(lon):03d}"


def _fill_voids(rows: list[array]) -> bool:
    """Replace voids by the nearest sample in the row, else by the next row. False when there is no data at all."""
    good: array | None = None
    empty: list[int] = []
    for i, row in enumerate(rows):
        if VOID in row:
            known = [k for k, v in enumerate(row) if v != VOID]
            if not known:
                if good is None:
                    empty.append(i)
                else:
                    rows[i] = good
                continue
            j = 0
            for k in range(len(row)):
                while j + 1 < len(known) and abs(known[j + 1] - k) <= abs(known[j] - k):
                    j += 1
                row[k] = row[known[j]]
        good = row
    for i in empty:
        if good is not None:
            rows[i] = next(r for r in rows[i + 1 :] if VOID not in r)
    return good is not None


def _smooth(rows: list[array], nr: int, nc: int) -> list[array]:
    """Moving average over (2 nr + 1) x (2 nc + 1) samples; edge samples are repeated outside the window."""
    w, last = 2 * nc + 1, len(rows) - 1
    sums = []
    for r in rows:
        acc = list(accumulate([*[r[0]] * nc, *r, *[r[-1]] * nc], initial=0))
        sums.append(array("i", [b - a for a, b in zip(acc, acc[w:])]))
    total = [sum(c) for c in zip(*(sums[min(last, max(0, i))] for i in range(-nr, nr + 1)))]
    k = 1.0 / (w * (2 * nr + 1))
    out = []
    for i in range(len(rows)):
        out.append(array("f", [t * k for t in total]))
        new, old = sums[min(last, i + nr + 1)], sums[max(0, i - nr)]
        total = [t + a - b for t, a, b in zip(total, new, old)]
    return out


def clean_profile(z: list[float], min_climb: float = MIN_CLIMB_M) -> list[float]:
    """Remove ups and downs smaller than `min_climb`, so the sum of all rises is the real climb.

    Turning points are only accepted after a move of `min_climb` the other way; in between the profile is made
    monotone. A closed loop is handled as a ring: start and finish keep the same height.
    """
    lo, hi = min(z), max(z)
    if hi - lo < min_climb:
        return [sum(z) / len(z)] * len(z)
    if z[0] == z[-1]:
        k = z.index(lo)
        ring = _clean_open([*z[k:-1], *z[: k + 1]], min_climb)
        n = len(z) - 1
        return [ring[(i - k) % n] for i in range(n + 1)]
    return _clean_open(z, min_climb)


def _clean_open(z: list[float], min_climb: float) -> list[float]:
    turns: list[int] = []
    lo = hi = 0
    up: bool | None = None
    for i, v in enumerate(z):
        if v > z[hi]:
            hi = i
        if v < z[lo]:
            lo = i
        if up is not False and z[hi] - v >= min_climb:  # confirmed top
            turns.append(hi)
            up, lo = False, i
        elif up is not True and v - z[lo] >= min_climb:  # confirmed bottom
            turns.append(lo)
            up, hi = True, i
    turns.append(hi if up else lo)
    out = [z[turns[0]]] * len(z)
    for a, b in zip(turns, turns[1:]):
        pick = max if z[b] > z[a] else min
        out[a : b + 1] = accumulate(z[a : b + 1], pick)
    out[turns[-1] :] = [z[turns[-1]]] * (len(z) - turns[-1])
    return out


class HeightField:
    """Smoothed heights around the start, looked up in metres east / north of it."""

    def __init__(self, rows: list[array], row0: float, col0: float, kx: float) -> None:
        """`row0`, `col0`: position of the start in `rows`; `kx`: metres per degree of longitude."""
        ns, ew = M_PER_DEG / PER_DEG, kx / PER_DEG
        self.rows = _smooth(rows, round(SMOOTH_M / ns - 0.5), round(SMOOTH_M / ew - 0.5))
        self.row0, self.col0 = row0, col0
        self.per_x, self.per_y = 1 / ew, 1 / ns
        self.max_r, self.max_c = len(rows) - 1.001, len(rows[0]) - 1.001

    def at(self, p: XY) -> float:
        """Bilinear height in metres; points outside the window get the height of its edge."""
        r = min(self.max_r, max(0.0, self.row0 - p[1] * self.per_y))
        c = min(self.max_c, max(0.0, self.col0 + p[0] * self.per_x))
        i, j = int(r), int(c)
        a, b, fr, fc = self.rows[i], self.rows[i + 1], r - i, c - j
        return (a[j] * (1 - fc) + a[j + 1] * fc) * (1 - fr) + (b[j] * (1 - fc) + b[j + 1] * fc) * fr

    def apply_to(self, edges: list[Any]) -> None:
        """Set `hill` (steepness-weighted climb in metres) on planner edges, stored as forward / reverse pairs."""
        for e in edges[::2]:
            d, z, _ = self._sample(e.pts)
            up = down = 0.0
            for d0, d1, z0, z1 in zip(d, d[1:], z, z[1:]):
                length, dz = d1 - d0, z1 - z0
                grade = min(MAX_GRADE, abs(dz) / length) if length > 0 else 0.0
                if grade > FREE_GRADE:
                    cost = (grade - FREE_GRADE) * length * (1 + grade / STEEP_GRADE)
                    if dz > 0:
                        up += cost
                    else:
                        down += cost
            e.hill, edges[e.rev].hill = up, down

    def _sample(self, pts: list[XY]) -> tuple[list[float], list[float], list[int]]:
        """Distances and heights at most `STEP_M` apart, and the index of every original point."""
        d, z, index = [0.0], [self.at(pts[0])], [0]
        for a, b in zip(pts, pts[1:]):
            dx, dy, start = b[0] - a[0], b[1] - a[1], d[-1]
            length = math.hypot(dx, dy)
            n = max(1, math.ceil(length / STEP_M))
            for i in range(1, n + 1):
                d.append(start + length * i / n)
                z.append(self.at((a[0] + dx * i / n, a[1] + dy * i / n)))
            index.append(len(z) - 1)
        return d, z, index

    def heights(self, pts: list[XY]) -> list[float]:
        """Cleaned height of every route point."""
        _, z, index = self._sample(pts)
        clean = clean_profile(z)
        return [round(clean[i], 1) for i in index]

    def metrics(self, pts: list[XY]) -> dict[str, float]:
        """Climb of a route: total gain, gain per km and the steepest 100 m (up or down)."""
        d, z, _ = self._sample(pts)
        z = clean_profile(z)
        gain = sum(max(0.0, b - a) for a, b in zip(z, z[1:]))
        steepest, i = 0.0, 0
        for j in range(len(d)):
            while i + 1 < j and d[j] - d[i + 1] >= GRADE_SPAN_M:
                i += 1
            if d[j] - d[i] >= GRADE_SPAN_M:
                steepest = max(steepest, abs(z[j] - z[i]) / (d[j] - d[i]))
        return {
            "climb_m": round(gain, 1),
            "climb_per_km": round(gain / max(0.1, d[-1] / 1000), 1),
            "max_grade_pct": round(100 * steepest, 1),
        }


def hill_factor(e: Any, kind: str) -> float:
    """Extra cost per metre of street, in the direction of this edge."""
    return HILL_COST[kind] * e.hill / e.len


def hill_penalty(metrics: dict[str, float], kind: str) -> float:
    """Score points lost to climbing; 0 when the heights are unknown."""
    per_gain, per_grade, most = HILL_SCORE[kind]
    gain = max(0.0, metrics.get("climb_per_km", 0.0) - FREE_GAIN)
    grade = max(0.0, metrics.get("max_grade_pct", 0.0) - FREE_MAX_GRADE)
    return min(most, gain * per_gain + grade * per_grade)


class ElevationStore:
    """Fetches and caches tiles. Heights are optional: `around` returns None when they can't be loaded."""

    def __init__(self, cache_dir: Path, url: str = DEFAULT_TILE_URL) -> None:
        self.cache_dir = Path(cache_dir)
        self.url = url.rstrip("/")
        self._guard = threading.Lock()
        self._locks: dict[str, threading.Lock] = {}
        self._failed: dict[str, float] = {}

    def around(self, start: tuple[float, float], radius: float) -> HeightField | None:
        """Heights within `radius` metres of the start, or None (logged) when a tile is missing."""
        try:
            kx = M_PER_DEG * math.cos(math.radians(start[0]))
            row, col = (90 - start[0]) * PER_DEG, (start[1] + 180) * PER_DEG  # sample grid of the whole world
            nr = math.ceil((radius + SMOOTH_M) / M_PER_DEG * PER_DEG) + 1
            nc = math.ceil((radius + SMOOTH_M) / kx * PER_DEG) + 1
            r0, c0 = math.floor(row) - nr, math.floor(col) - nc
            rows = self._window(r0, math.floor(row) + nr + 1, c0, math.floor(col) + nc + 1)
            if not _fill_voids(rows):
                raise ValueError("no heights in this area")
            return HeightField(rows, row - r0, col - c0, kx)
        except Exception as exc:
            logger.warning("Elevation unavailable, planning without height differences: %s", exc)
            return None

    def _window(self, r0: int, r1: int, c0: int, c1: int) -> list[array]:
        """Samples of rows r0..r1 and columns c0..c1 (inclusive) of the world grid, from one or more tiles."""
        rows = [array("h") for _ in range(r0, r1 + 1)]
        for tr in range(r0 // PER_DEG, r1 // PER_DEG + 1):
            a, b = max(r0, tr * PER_DEG), min(r1, tr * PER_DEG + PER_DEG - 1)
            for tc in range(c0 // PER_DEG, c1 // PER_DEG + 1):
                left, right = max(c0, tc * PER_DEG), min(c1, tc * PER_DEG + PER_DEG - 1)
                name = tile_name(89 - tr, (tc % 360) - 180)
                part = self._read(name, a - tr * PER_DEG, b - a + 1, left - tc * PER_DEG, right - left + 1)
                for i, samples in enumerate(part, a - r0):
                    rows[i].extend(samples)
        return rows

    def _read(self, name: str, row: int, n_rows: int, col: int, n_cols: int) -> list[array]:
        """Part of one tile. The file is unpacked as a stream, so only the needed samples are kept in memory."""
        path = self._tile(name)
        out = []
        try:
            with gzip.open(path, "rb") as fh:
                fh.seek(row * ROW * 2)
                for _ in range(n_rows):
                    line = fh.read(ROW * 2)
                    samples = array("h", line[col * 2 : (col + n_cols) * 2])
                    if len(samples) != n_cols:
                        raise EOFError("tile too short")
                    if sys.byteorder == "little":
                        samples.byteswap()
                    out.append(samples)
        except Exception:
            path.unlink(missing_ok=True)  # damaged on disk: download it again next time
            raise
        return out

    def _tile(self, name: str) -> Path:
        path = self.cache_dir / f"{name}.hgt.gz"
        with self._guard:
            lock = self._locks.setdefault(name, threading.Lock())
        with lock:
            if path.is_file():
                return path
            if time.monotonic() - self._failed.get(name, -math.inf) < RETRY_AFTER_S:
                raise RuntimeError(f"tile {name} failed recently, not trying again yet")
            try:
                self._download(name, path)
            except Exception:
                self._failed[name] = time.monotonic()
                raise
            self._failed.pop(name, None)
        return path

    @status.track("elevation")
    def _download(self, name: str, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(f".{os.getpid()}.tmp")
        end = time.monotonic() + DOWNLOAD_LIMIT_S
        try:
            url = f"{self.url}/{name[:3]}/{name}.hgt.gz"
            with requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=(10, 20), stream=True) as resp:
                resp.raise_for_status()
                with open(tmp, "wb") as fh:
                    for chunk in resp.iter_content(1 << 16):
                        fh.write(chunk)
                        if time.monotonic() > end:
                            raise TimeoutError(f"download of tile {name} takes too long")
            size = 0
            with gzip.open(tmp, "rb") as fh:  # checks the CRC as well
                while size <= TILE_BYTES and (chunk := fh.read(1 << 18)):
                    size += len(chunk)
            if size != TILE_BYTES:
                raise ValueError(f"tile {name} has an unexpected size")
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)
