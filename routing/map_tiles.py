"""Background map images, fetched by this server and cached on disk.

The browser asks RunCoach for map tiles instead of tile.openstreetmap.org. That way the map also works in
privacy-focused browsers that never send a Referer (OpenStreetMap refuses those requests), and OpenStreetMap
doesn't see the visitor's IP address. Follows https://operations.osmfoundation.org/policies/tiles/: we identify
ourselves, honour the caching headers, revalidate expired tiles, and never fetch tiles nobody is looking at.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from pathlib import Path

import requests

from integrations import status

logger = logging.getLogger(__name__)

DEFAULT_TILE_URL = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
USER_AGENT = "RunCoach/1.0 (+https://github.com/maxjanssen96/runcoach-engine)"
MAX_ZOOM = 19
DEFAULT_TTL_S = 7 * 86400
MAX_CACHE_BYTES = 200 * 1024**2
PNG = b"\x89PNG\r\n\x1a\n"


class TileStore:
    def __init__(self, cache_dir: Path, url: str = DEFAULT_TILE_URL, max_bytes: int = MAX_CACHE_BYTES) -> None:
        self.cache_dir = Path(cache_dir)
        self.url = url or DEFAULT_TILE_URL
        self.max_bytes = max_bytes
        self._session = requests.Session()
        self._lock = threading.Lock()
        self._written = 0

    def get(self, z: int, x: int, y: int, referer: str = "") -> bytes | None:
        """PNG bytes, or None when the tile doesn't exist or can't be fetched and isn't cached."""
        if not 0 <= z <= MAX_ZOOM or not (0 <= x < 2**z and 0 <= y < 2**z):
            return None
        path = self.cache_dir / f"{z}_{x}_{y}.png"
        meta_path = path.with_suffix(".json")
        body, meta = None, {}
        try:
            body, meta = path.read_bytes(), json.loads(meta_path.read_text())
        except (OSError, ValueError):
            pass
        if body and time.time() < float(meta.get("expires", 0)):
            return body
        headers = {"User-Agent": USER_AGENT}
        if referer:
            headers["Referer"] = referer
        if body and meta.get("etag"):
            headers["If-None-Match"] = meta["etag"]
        try:
            resp = self._session.get(self.url.format(z=z, x=x, y=y), headers=headers, timeout=(5, 10))
        except requests.RequestException as exc:
            logger.warning("Map tile download failed: %s", exc)
            status.fail("tiles", problem=exc)
            return body
        if resp.status_code == 200 and resp.content.startswith(PNG):
            body = resp.content
        elif not (resp.status_code == 304 and body):
            logger.warning("Map tile server answered HTTP %s", resp.status_code)
            if resp.status_code != 404:
                status.fail("tiles", problem=f"HTTP {resp.status_code}")
            return body
        status.ok("tiles")
        age = re.search(r"max-age=(\d+)", resp.headers.get("Cache-Control", ""))
        meta = {
            "etag": resp.headers.get("ETag") or meta.get("etag", ""),
            "expires": time.time() + (int(age.group(1)) if age else DEFAULT_TTL_S),
        }
        self._write(path, body)
        self._write(meta_path, json.dumps(meta).encode())
        return body

    def _write(self, path: Path, data: bytes) -> None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f"{path.name}.{threading.get_ident()}.tmp")
            tmp.write_bytes(data)
            tmp.replace(path)
        except OSError as exc:
            logger.warning("Map tile cache not writable: %s", exc)
            return
        with self._lock:
            self._written += 1
            if self._written % 200 == 1:
                self._prune()

    def _prune(self) -> None:
        """Drop the oldest tiles once the cache is over its limit."""
        files = []
        for entry in os.scandir(self.cache_dir):
            try:
                files.append((entry.stat().st_mtime, entry.stat().st_size, entry.path))
            except OSError:
                continue
        total = sum(f[1] for f in files)
        if total <= self.max_bytes:
            return
        for _, size, name in sorted(files):
            if total <= self.max_bytes * 0.9:
                break
            Path(name).unlink(missing_ok=True)
            total -= size
