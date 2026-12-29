"""Local OSM nature, water & street-lighting spatial grid index (`data/osm_env.sqlite`).

Built offline from the local `netherlands-latest.osm.pbf` extract on CT 106 using
`osmium-tool`, quantized into ~200 m x 200 m grid cells (~10-20 MB SQLite file,
< 2 ms per route query, 0 MB idle RAM). Gracefully becomes a no-op if the optional
SQLite file is absent (e.g. unit tests or non-NL vacation runs).
"""

from __future__ import annotations

import logging
import math
import sqlite3
import threading
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# Grid resolution: ~200 m latitude (0.0018 deg) x ~200 m longitude at 52N (0.0029 deg)
CELL_LAT_DEG = 0.0018
CELL_LON_DEG = 0.0029

# Bitmask flags stored per grid cell (INTEGER)
FLAG_GREEN = 1   # forest, wood, heath, park, nature_reserve, meadow, grassland
FLAG_WATER = 2   # river, canal, stream, lake, water
FLAG_LIT = 4     # highway=* with lit=yes


def cell_key(lat: float, lon: float) -> tuple[int, int]:
    """Quantize `(lat, lon)` into integer `(gx, gy)` grid coordinates (~200 m cells)."""
    return (int(math.floor(lat / CELL_LAT_DEG)), int(math.floor(lon / CELL_LON_DEG)))


class LocalOsmEnvIndex:
    """Thread-safe read-only reader for `osm_env.sqlite` grid cells."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self.db_path = Path(db_path) if db_path else None
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None
        self._available: bool | None = None

    @property
    def available(self) -> bool:
        if self._available is not None:
            return self._available
        if not self.db_path or not self.db_path.is_file():
            self._available = False
            return False
        try:
            conn = self._get_conn()
            if conn is None:
                self._available = False
                return False
            row = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='env_cells'"
            ).fetchone()
            self._available = bool(row)
        except Exception as exc:
            logger.debug("LocalOsmEnvIndex unavailable at %s: %s", self.db_path, exc)
            self._available = False
        return self._available

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None

    def _get_conn(self) -> sqlite3.Connection | None:
        if not self.db_path or not self.db_path.is_file():
            return None
        with self._lock:
            if self._conn is None:
                uri = f"file:{self.db_path}?mode=ro"
                conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
                conn.execute("PRAGMA cache_size=-4000")  # ~4 MB read cache max
                conn.execute("PRAGMA temp_store=MEMORY")
                self._conn = conn
            return self._conn

    def _query_bbox(self, min_gx: int, max_gx: int, min_gy: int, max_gy: int) -> dict[tuple[int, int], int]:
        conn = self._get_conn()
        if conn is None:
            return {}
        with self._lock:
            rows = conn.execute(
                """
                SELECT gx, gy, flags FROM env_cells
                WHERE gx BETWEEN ? AND ? AND gy BETWEEN ? AND ?
                """,
                (min_gx, max_gx, min_gy, max_gy),
            ).fetchall()
        return {(int(r[0]), int(r[1])): int(r[2]) for r in rows}

    def score_points_batch(self, pts: list[tuple[float, float]]) -> list[dict[str, bool]]:
        """Lookup `(green, water, lit)` flags for a batch of `(lat, lon)` points in ONE SQL query."""
        if not pts or not self.available:
            return [{"green": False, "water": False, "lit": False} for _ in pts]
        keys = [cell_key(p[0], p[1]) for p in pts]
        gxs = [k[0] for k in keys]
        gys = [k[1] for k in keys]
        # Expand by 1 cell (~200 m) only to catch adjacent waterfronts
        cells = self._query_bbox(min(gxs) - 1, max(gxs) + 1, min(gys) - 1, max(gys) + 1)
        out: list[dict[str, bool]] = []
        for gx, gy in keys:
            c0 = cells.get((gx, gy), 0)
            has_green = bool(c0 & FLAG_GREEN)
            has_water = bool(c0 & FLAG_WATER)
            if not has_water:
                for dx, dy in ((-1, 0), (1, 0), (0, -1), (0, 1)):
                    if cells.get((gx + dx, gy + dy), 0) & FLAG_WATER:
                        has_water = True
                        break
            out.append({
                "green": has_green,
                "water": has_water,
                "lit": bool(c0 & FLAG_LIT),
            })
        return out

    def evaluate_track(self, pts: list[tuple[float, float]]) -> dict[str, float]:
        """Return `nature_pct`, `water_pct`, `lit_pct` (0-100) along a route polyline."""
        if not pts or not self.available:
            return {}
        step = max(1, len(pts) // 80)
        sample = pts[::step]
        if sample[-1] != pts[-1]:
            sample.append(pts[-1])
        flags = self.score_points_batch(sample)
        n = max(1, len(flags))
        green_n = sum(1 for f in flags if f["green"] or f["water"])
        water_n = sum(1 for f in flags if f["water"])
        lit_n = sum(1 for f in flags if f["lit"])
        return {
            "nature_pct": round((green_n / n) * 100.0, 1),
            "water_pct": round((water_n / n) * 100.0, 1),
            "lit_pct": round((lit_n / n) * 100.0, 1),
        }

    def sector_nature_bonuses(self, sectors: list[dict[str, Any]]) -> list[float]:
        """Return gentle sector quality bonuses (+0..+12) for /locate anchors near green/water."""
        if not sectors or not self.available:
            return [0.0 for _ in sectors]
        pts = [(float(s["lat"]), float(s["lon"])) for s in sectors]
        flags = self.score_points_batch(pts)
        bonuses: list[float] = []
        for f in flags:
            b = 0.0
            if f["green"]:
                b += 8.5
            if f["water"]:
                b += 4.5
            bonuses.append(b)
        return bonuses


def create_empty_env_db(db_path: str | Path) -> sqlite3.Connection:
    """Create (or reset) an `osm_env.sqlite` database with the compact grid schema."""
    p = Path(db_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    if p.exists():
        p.unlink()
    conn = sqlite3.connect(str(p))
    conn.execute("PRAGMA journal_mode=OFF")
    conn.execute("PRAGMA synchronous=OFF")
    conn.execute(
        """
        CREATE TABLE env_cells (
            gx INTEGER NOT NULL,
            gy INTEGER NOT NULL,
            flags INTEGER NOT NULL,
            PRIMARY KEY (gx, gy)
        ) WITHOUT ROWID
        """
    )
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
    return conn
