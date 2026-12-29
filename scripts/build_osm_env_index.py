#!/usr/bin/env python3
"""Build compact 200m-grid SQLite index (`osm_env.sqlite`) from a local `.osm.pbf`.

Extracts three runner-relevant environmental layers directly from OSM PBF using
`osmium-tool` (C++ speed, zero third-party Python dependencies):
  - FLAG_GREEN (1): forests, woods, parks, heaths, nature reserves, meadows
  - FLAG_WATER (2): rivers, canals, streams, lakes, waterways
  - FLAG_LIT   (4): highways explicitly tagged `lit=yes`

Usage:
    python3 build_osm_env_index.py /opt/valhalla/custom_files/netherlands-latest.osm.pbf /tmp/osm_env.sqlite
"""

from __future__ import annotations

import json
import math
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

CELL_LAT_DEG = 0.0018
CELL_LON_DEG = 0.0029

FLAG_GREEN = 1
FLAG_WATER = 2
FLAG_LIT = 4


def _cell(lat: float, lon: float) -> tuple[int, int]:
    return (int(math.floor(lat / CELL_LAT_DEG)), int(math.floor(lon / CELL_LON_DEG)))


def _add_coord(cells: dict[tuple[int, int], int], lon: float, lat: float, flag: int) -> None:
    k = _cell(lat, lon)
    cells[k] = cells.get(k, 0) | flag


def _add_linestring(cells: dict[tuple[int, int], int], coords: list, flag: int) -> None:
    if not coords:
        return
    prev = None
    for pt in coords:
        lon, lat = float(pt[0]), float(pt[1])
        _add_coord(cells, lon, lat, flag)
        if prev is not None:
            # Interpolate long segments (> ~180m) so every crossed 200m cell is marked
            dlat = lat - prev[1]
            dlon = lon - prev[0]
            steps = max(int(abs(dlat) / CELL_LAT_DEG), int(abs(dlon) / CELL_LON_DEG))
            if 1 < steps <= 80:
                for s in range(1, steps):
                    t = s / steps
                    _add_coord(cells, prev[0] + dlon * t, prev[1] + dlat * t, flag)
        prev = (lon, lat)


def _add_polygon(cells: dict[tuple[int, int], int], rings: list, flag: int) -> None:
    if not rings:
        return
    outer = rings[0]
    _add_linestring(cells, outer, flag)
    if len(outer) < 3:
        return
    # Also fill interior bounding box cells for moderate-sized forests/parks/lakes
    gxs = [int(math.floor(float(p[1]) / CELL_LAT_DEG)) for p in outer]
    gys = [int(math.floor(float(p[0]) / CELL_LON_DEG)) for p in outer]
    min_gx, max_gx = min(gxs), max(gxs)
    min_gy, max_gy = min(gys), max(gys)
    # Fill interior via fast scanline only if polygon spans > 1 cell and <= 150x150 cells (~30x30 km)
    if (max_gx - min_gx) >= 2 and (max_gy - min_gy) >= 2 and (max_gx - min_gx) <= 150 and (max_gy - min_gy) <= 150:
        poly = [(float(p[0]), float(p[1])) for p in outer]
        n = len(poly)
        for gx in range(min_gx + 1, max_gx):
            lat_c = (gx + 0.5) * CELL_LAT_DEG
            xs: list[float] = []
            j = n - 1
            for i in range(n):
                xi, yi = poly[i]
                xj, yj = poly[j]
                if (yi > lat_c) != (yj > lat_c):
                    x_int = xi + (lat_c - yi) * (xj - xi) / (yj - yi)
                    xs.append(x_int)
                j = i
            xs.sort()
            for k in range(0, len(xs) - 1, 2):
                y0 = int(math.floor(xs[k] / CELL_LON_DEG))
                y1 = int(math.floor(xs[k + 1] / CELL_LON_DEG))
                for gy in range(max(min_gy, y0), min(max_gy, y1) + 1):
                    key = (gx, gy)
                    cells[key] = cells.get(key, 0) | flag


def _ingest_geojsonseq(pbf_path: Path, filter_args: list[str], flag: int, cells: dict[tuple[int, int], int], tmp_dir: Path, tag_label: str) -> int:
    t0 = time.time()
    filtered = tmp_dir / f"{tag_label}.osm.pbf"
    subprocess.run(
        ["osmium", "tags-filter", "-O", str(pbf_path), *filter_args, "-o", str(filtered)],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    proc = subprocess.Popen(
        ["osmium", "export", "-f", "geojsonseq", "--geometry-types=linestring,polygon", str(filtered)],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        bufsize=1024 * 1024,
    )
    count = 0
    assert proc.stdout is not None
    for line in proc.stdout:
        s = line.lstrip("\x1e").strip()
        if not s:
            continue
        try:
            feat = json.loads(s)
        except Exception:
            continue
        geom = feat.get("geometry") or {}
        gtype = geom.get("type")
        coords = geom.get("coordinates")
        if not coords:
            continue
        count += 1
        if gtype == "LineString":
            _add_linestring(cells, coords, flag)
        elif gtype == "MultiLineString":
            for ls in coords:
                _add_linestring(cells, ls, flag)
        elif gtype == "Polygon":
            _add_polygon(cells, coords, flag)
        elif gtype == "MultiPolygon":
            for poly in coords:
                _add_polygon(cells, poly, flag)
    proc.wait()
    filtered.unlink(missing_ok=True)
    print(f"[{tag_label}] {count:,} features -> {len(cells):,} total cells in {time.time()-t0:.1f}s", flush=True)
    return count


def build_index(pbf_path: Path, out_db: Path) -> None:
    t_start = time.time()
    cells: dict[tuple[int, int], int] = {}
    with tempfile.TemporaryDirectory(prefix="osm_env_") as td:
        tmp = Path(td)
        _ingest_geojsonseq(
            pbf_path,
            [
                "wra/landuse=forest,recreation_ground",
                "wra/natural=wood,heath,wetland",
                "wra/leisure=park,nature_reserve",
            ],
            FLAG_GREEN,
            cells,
            tmp,
            "green",
        )
        _ingest_geojsonseq(
            pbf_path,
            [
                "w/waterway=river,canal,stream",
                "wra/natural=water",
            ],
            FLAG_WATER,
            cells,
            tmp,
            "water",
        )
        _ingest_geojsonseq(
            pbf_path,
            [
                "w/lit=yes",
            ],
            FLAG_LIT,
            cells,
            tmp,
            "lit",
        )

    out_db.parent.mkdir(parents=True, exist_ok=True)
    tmp_db = out_db.with_suffix(".sqlite.tmp")
    if tmp_db.exists():
        tmp_db.unlink()
    conn = sqlite3.connect(str(tmp_db))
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
    conn.executemany(
        "INSERT INTO env_cells (gx, gy, flags) VALUES (?,?,?)",
        ((gx, gy, fl) for (gx, gy), fl in cells.items()),
    )
    conn.executemany(
        "INSERT INTO meta (key, value) VALUES (?,?)",
        [
            ("built_at", datetime.now(timezone.utc).isoformat()),
            ("source_pbf", pbf_path.name),
            ("cell_count", str(len(cells))),
            ("cell_lat_deg", str(CELL_LAT_DEG)),
            ("cell_lon_deg", str(CELL_LON_DEG)),
        ],
    )
    conn.commit()
    conn.close()
    tmp_db.replace(out_db)
    size_mb = out_db.stat().st_size / (1024 * 1024)
    print(f"DONE: {out_db} ({size_mb:.1f} MB, {len(cells):,} cells) in {time.time()-t_start:.1f}s", flush=True)


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(f"Gebruik: {sys.argv[0]} <input.osm.pbf> <output.sqlite>")
    build_index(Path(sys.argv[1]), Path(sys.argv[2]))
