"""OpenStreetMap extract for the local route planner: one download per area, cached on disk.

Only a rounded box is sent to the Overpass API, never the exact start point. All route calculation then
happens on this machine (see ``routing/local_planner.py``).
"""

from __future__ import annotations

import gzip
import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

import requests

from integrations import status

logger = logging.getLogger(__name__)

DEFAULT_OVERPASS_URL = "https://overpass-api.de/api/interpreter"
USER_AGENT = "RunCoach/1.0 (+self-hosted-adaptive-running-coach)"
MAX_AGE_DAYS = 90
GRID_DEG = 0.05
RETRY_WAITS_S = (15, 30, 45)
# (max target distance, half height, half width, downloads per side) in metres / degrees
AREA_SIZES = ((12500.0, 0.08, 0.12, 1), (43000.0, 0.16, 0.25, 2))
MAX_TARGET_M = AREA_SIZES[-1][0]

# How much each kind of surroundings counts as "green" (0..1). Mown verges (landuse=grass) hardly count,
# otherwise a busy road with a grass strip would look like a green route.
NATURE_WEIGHT = {
    "forest": 1.0,
    "wood": 1.0,
    "nature_reserve": 0.95,
    "heath": 0.95,
    "park": 0.9,
    "water": 0.7,
    "recreation_ground": 0.6,
    "meadow": 0.6,
    "grassland": 0.6,
    "farmland": 0.55,
    "garden": 0.4,
    "grass": 0.2,
}
WOODS = {"forest", "wood"}
WILD = WOODS | {"nature_reserve", "heath"}  # real nature, as opposed to farmland or a city park
UGLY = {"industrial", "retail", "commercial"}
BUILT = UGLY | {"residential"}

_KEEP_TAGS = (
    "highway", "foot", "access", "service", "surface", "smoothness", "lit", "name",
)
_LAND = (
    '["leisure"~"^(park|nature_reserve|garden)$"]',
    '["landuse"~"^(forest|meadow|grass|recreation_ground|farmland|industrial|retail|commercial|residential)$"]',
    '["natural"~"^(wood|heath|water|grassland)$"]',
)
_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def search_radius(target_m: float) -> float:
    """How far from the start a loop may go. Long loops stay rounder, which keeps the map area manageable."""
    return min(0.52 * target_m, max(6500.0, 0.34 * target_m)) + 300


class AreaUnavailable(RuntimeError):
    """No map data for this area (offline, or the distance is too long for a local extract)."""


def build_query(south: float, west: float, north: float, east: float, detailed: bool = True) -> str:
    # Large areas skip service roads, pavements along roads and small green patches
    skip = "" if detailed else '["highway"!="service"]["footway"!~"^(sidewalk|crossing)$"]'
    land = "".join(f"way{f};" for f in _LAND) + "".join(f'rel["type"="multipolygon"]{f};' for f in _LAND)
    if not detailed:
        land = land.replace("|garden", "").replace("|grass|", "|")
    return (
        f"[out:json][timeout:120][bbox:{south:.4f},{west:.4f},{north:.4f},{east:.4f}];"
        'way["highway"]["highway"!~"^(motorway|motorway_link|trunk|trunk_link|construction|proposed|raceway|'
        'bus_guideway|busway|corridor|elevator|platform|services)$"]["area"!="yes"]'
        f"{skip}->.w;"
        ".w out body;.w >;out skel qt;"
        f'({land}way["waterway"~"^(river|canal|stream)$"];way["highway"~"^(motorway|trunk)$"];);out geom;'
        'rel["route"~"^(foot|hiking|walking|running|fitness_trail)$"];out body;'
        'node["highway"="traffic_signals"];out skel qt;'
        'node["place"~"^(suburb|neighbourhood|quarter|village|hamlet)$"]["name"];out body;'
    )


def _coords(geometry: list[dict[str, float] | None]) -> list[list[float]]:
    return [[round(g["lat"], 6), round(g["lon"], 6)] for g in geometry if g]


def compact(payload: dict[str, Any]) -> dict[str, Any]:
    """Reduce an Overpass response to what the planner needs."""
    nodes: dict[int, list[float]] = {}
    ways: list[dict[str, Any]] = []
    land: list[dict[str, Any]] = []
    lines: list[dict[str, Any]] = []
    hiking: set[int] = set()
    signals: set[int] = set()
    places: list[dict[str, Any]] = []
    for e in payload.get("elements", []):
        t = e.get("tags") or {}
        if e["type"] == "node":
            if "place" in t and "name" in t:  # only used to name routes
                places.append({"kind": t["place"], "name": t["name"], "lat": e["lat"], "lon": e["lon"]})
            elif e["id"] in nodes:
                # Second occurrence from the traffic_signals query (skeleton node)
                signals.add(e["id"])
            else:
                nodes[e["id"]] = [e["lat"], e["lon"]]
                if t.get("highway") == "traffic_signals":
                    signals.add(e["id"])
        elif e["type"] == "relation" and "route" in t:
            hiking.update(m["ref"] for m in e.get("members", []) if m.get("type") == "way")
        elif "geometry" in e or e["type"] == "relation":
            rings = (
                [_coords(e["geometry"])]
                if e["type"] == "way"
                else [_coords(m["geometry"]) for m in e.get("members", []) if m.get("geometry")]
            )
            if t.get("highway") in ("motorway", "trunk"):
                lines += [{"kind": "noise", "pts": r} for r in rings]
            elif t.get("waterway") or t.get("natural") == "water":
                lines += [{"kind": "water", "pts": r} for r in rings]
            else:
                kind = t.get("leisure") or t.get("landuse") or t.get("natural")
                if kind in NATURE_WEIGHT or kind in BUILT:
                    land.append({"kind": kind, "rings": rings, **({"name": t["name"]} if t.get("name") else {})})
        elif e["type"] == "way" and "highway" in t and "nodes" in e:
            ways.append({"id": e["id"], "tags": {k: t[k] for k in _KEEP_TAGS if k in t}, "nodes": e["nodes"]})
    for w in ways:
        w["hike"] = w["id"] in hiking
    return {
        "nodes": {str(k): v for k, v in nodes.items()},
        "ways": ways,
        "land": land,
        "lines": lines,
        "signals": sorted(signals),
        "places": places,
    }


REFRESH_RETRY_S = 900  # after a failed refresh, use the cached copy without waiting for the server again


class OsmAreaStore:
    """Fetches, caches and returns map areas. Stale data is used when a refresh fails."""

    def __init__(self, cache_dir: Path, url: str = DEFAULT_OVERPASS_URL, timeout: int = 150) -> None:
        self.cache_dir = Path(cache_dir)
        self.url = url
        self.timeout = timeout
        self._retry_at: dict[Path, float] = {}

    @staticmethod
    def _read(path: Path) -> dict[str, Any]:
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            return json.load(fh)

    def _path(self, lat: float, lon: float, size: tuple[float, float, float, int]) -> tuple[float, float, Path]:
        c_lat, c_lon = round(round(lat / GRID_DEG) * GRID_DEG, 2), round(round(lon / GRID_DEG) * GRID_DEG, 2)
        return c_lat, c_lon, self.cache_dir / f"area_{c_lat:.2f}_{c_lon:.2f}_{int(size[1] * 100)}.json.gz"

    def get_if_cached(self, lat: float, lon: float, target_m: float) -> dict[str, Any] | None:
        """The stored map of an area downloaded before (of either size), however old. Never downloads."""
        wanted = sorted(AREA_SIZES, key=lambda s: target_m > s[0])
        size = next((s for s in wanted if self._path(lat, lon, s)[2].is_file()), None)
        return self._read(self._path(lat, lon, size)[2]) if size else None

    def get(self, lat: float, lon: float, target_m: float) -> dict[str, Any]:
        size = next((s for s in AREA_SIZES if target_m <= s[0]), None)
        if size is None:
            raise AreaUnavailable(f"Routes kunnen maximaal {MAX_TARGET_M / 1000:.0f} km lang zijn.")
        c_lat, c_lon, path = self._path(lat, lon, size)
        with _locks_guard:
            lock = _locks.setdefault(str(path), threading.Lock())
        with lock:
            cached = path.is_file()
            if cached and time.time() - path.stat().st_mtime < MAX_AGE_DAYS * 86400:
                data = self._read(path)
                if "places" in data:
                    return data
                del data  # saved before traffic lights and names were included: download again
            if not cached or time.time() >= self._retry_at.get(path, 0.0):
                try:
                    data = self._download(c_lat, c_lon, *size[1:])
                    self._write(path, data)
                    return data
                except Exception as exc:
                    if not cached:
                        logger.warning("OSM area download failed: %s", exc)
                        raise AreaUnavailable(
                            "De kaart van dit gebied kon niet worden opgehaald. Probeer het later opnieuw."
                        ) from exc
                    logger.warning("OSM area refresh failed, using the cached copy: %s", exc)
                    self._retry_at[path] = time.time() + REFRESH_RETRY_S
            return self._read(path)

    def _download(self, lat: float, lon: float, half_h: float, half_w: float, parts: int) -> dict[str, Any]:
        """Fetch the box, in parts for a large area so memory use and server load stay low."""
        area: dict[str, Any] = {"nodes": {}, "ways": [], "land": [], "lines": [], "signals": [], "places": []}
        seen: set[int] = set()
        sig_seen: set[int] = set()
        dh, dw = 2 * half_h / parts, 2 * half_w / parts
        for i in range(parts):
            for j in range(parts):
                s, w = lat - half_h + i * dh, lon - half_w + j * dw
                part = self._fetch(build_query(s, w, s + dh, w + dw, detailed=parts == 1))
                area["nodes"].update(part["nodes"])
                area["ways"] += [x for x in part["ways"] if x["id"] not in seen]
                seen.update(x["id"] for x in part["ways"])
                area["land"] += part["land"]
                area["lines"] += part["lines"]
                sig_seen.update(part.get("signals") or ())
                area["places"] += [x for x in part["places"] if x not in area["places"]]
        area["signals"] = sorted(sig_seen)
        if not area["ways"]:
            raise RuntimeError("geen wegen in dit gebied")
        return area

    @status.track("overpass")
    def _fetch(self, query: str) -> dict[str, Any]:
        for wait in (*RETRY_WAITS_S, None):
            resp = requests.post(
                self.url, data={"data": query}, headers={"User-Agent": USER_AGENT}, timeout=self.timeout
            )
            if resp.status_code not in (429, 504) or wait is None:
                break
            time.sleep(wait)  # shared public server: busy, or too many requests from us
        resp.raise_for_status()
        payload = resp.json()
        if payload.get("remark"):  # Overpass reports timeouts / memory limits with HTTP 200
            raise RuntimeError(str(payload["remark"])[:200])
        return compact(payload)

    def _write(self, path: Path, data: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(f".{os.getpid()}.tmp")
        with gzip.open(tmp, "wt", encoding="utf-8", compresslevel=5) as fh:
            json.dump(data, fh, separators=(",", ":"))
        tmp.replace(path)
