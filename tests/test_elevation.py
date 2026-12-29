"""Elevation: tiles, cache, smoothing and the effect of hills on local routes. Offline, with synthetic tiles."""

from __future__ import annotations

import gzip
import math
import random
import sys
import tempfile
import unittest
from array import array
from pathlib import Path
from unittest.mock import MagicMock, patch

from routing import elevation
from routing.elevation import (
    HILL_COST, ROW, VOID, ElevationStore, HeightField, _fill_voids, _smooth, clean_profile, hill_penalty, tile_name,
)
from routing.local_planner import KIND_PROFILES, Graph, History, LocalPlanner, LoopSearch
from tests.test_local_planner import HOME, FakeStore

KX = 111320.0 * math.cos(math.radians(HOME[0]))


def tile_bytes(height, rows=range(0), cols=range(0), base: int = 0) -> bytes:
    """Gzipped HGT tile of `base` metres, with height(row, col) inside the given block."""
    flat = array("h", [base]) * ROW
    out = []
    for r in range(ROW):
        line = flat
        if r in rows:
            line = flat[:]
            for c in cols:
                line[c] = height(r, c)
        if sys.byteorder == "little":
            line = line[:]
            line.byteswap()
        out.append(line.tobytes())
    return gzip.compress(b"".join(out), 1)


def response(content: bytes) -> MagicMock:
    resp = MagicMock(iter_content=lambda size: [content[i : i + size] for i in range(0, len(content), size)])
    resp.__enter__.return_value = resp
    return resp


def field(height, half: int = 200) -> HeightField:
    """Field around HOME from height(x, y) in metres."""
    sx, sy = KX / 3600, 111320 / 3600
    span = range(-half, half + 1)
    rows = [array("h", [round(height(c * sx, -r * sy)) for c in span]) for r in span]
    return HeightField(rows, half, half, KX)


class TileTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name) / "elevation"
        self.store = ElevationStore(self.dir)

    def put(self, name: str, data: bytes) -> None:
        self.dir.mkdir(exist_ok=True)
        (self.dir / f"{name}.hgt.gz").write_bytes(data)

    def test_names(self) -> None:
        self.assertEqual([tile_name(52, 5), tile_name(-1, -30), tile_name(0, 0)], ["N52E005", "S01W030", "N00E000"])

    def test_parsing_orientation_and_bilinear_lookup(self) -> None:
        # Height rises 1 m per sample to the east and 2 m per sample to the south; the first row is the north edge.
        block = range(1700, 1901)
        self.put("N52E005", tile_bytes(lambda r, c: (c - 1700) + 2 * (r - 1700) - 300, block, block))
        start = (53 - 1800 / 3600, 5 + 1800 / 3600)
        with patch("routing.elevation.requests.get") as get:
            f = self.store.around(start, 500)
            get.assert_not_called()
        kx = 111320 * math.cos(math.radians(start[0])) / 3600
        ky = 111320 / 3600
        self.assertAlmostEqual(f.at((0, 0)), 0, places=2)  # a plane is not changed by averaging
        self.assertAlmostEqual(f.at((10 * kx, 0)), 10, places=2)
        self.assertAlmostEqual(f.at((0, 10 * ky)), -20, places=2)
        self.assertAlmostEqual(f.at((2.5 * kx, -3.25 * ky)), 9, places=2)

    def test_area_over_four_tiles_has_no_seam(self) -> None:
        near, far = range(0, 100), range(3500, ROW)
        for name, rows, cols, r0, c0 in (
            ("N52E005", far, near, 0, 3600), ("N52E004", far, far, 0, 0),
            ("N51E005", near, near, 3600, 3600), ("N51E004", near, far, 3600, 0),
        ):
            self.put(name, tile_bytes(lambda r, c, r0=r0, c0=c0: (r + r0 - 3600) + (c + c0 - 3600), rows, cols))
        f = self.store.around((52.0, 5.0), 800)
        for i in range(-20, 21):
            self.assertAlmostEqual(f.at((i * KX / 3600, 0)), i, places=1)
            self.assertAlmostEqual(f.at((0, -i * 111320 / 3600)), i, places=1)

    def test_voids_are_filled_from_neighbours(self) -> None:
        v = VOID
        rows = [array("h", r) for r in ([v, v, v], [v, 4, v], [v, v, v], [1, v, 9])]
        self.assertTrue(_fill_voids(rows))
        self.assertEqual([list(r) for r in rows], [[4, 4, 4], [4, 4, 4], [4, 4, 4], [1, 9, 9]])
        self.assertFalse(_fill_voids([array("h", [v, v])]))
        self.put("N52E005", tile_bytes(None, base=VOID))
        self.assertIsNone(self.store.around((52.5, 5.5), 500))

    def test_smoothing_is_a_plain_average(self) -> None:
        rows = [array("h", [0] * 7) for _ in range(7)]
        rows[3][3] = 45
        out = _smooth(rows, 1, 2)
        self.assertAlmostEqual(out[3][3], 3)
        self.assertAlmostEqual(out[4][5], 3)
        self.assertAlmostEqual(out[5][3], 0)
        self.assertAlmostEqual(sum(map(sum, out)), 45, places=3)

    def test_downloaded_once_and_only_the_tile_name_is_sent(self) -> None:
        with patch("routing.elevation.requests.get", return_value=response(tile_bytes(None, base=7))) as get:
            self.assertAlmostEqual(self.store.around((52.51234, 5.56789), 500).at((0, 0)), 7, places=3)
            self.assertIsNotNone(ElevationStore(self.dir).around((52.4, 5.4), 500))
        get.assert_called_once()
        self.assertTrue(get.call_args[0][0].endswith("/N52/N52E005.hgt.gz"))
        self.assertNotIn("1234", str(get.call_args))
        self.assertEqual([p.name for p in self.dir.iterdir()], ["N52E005.hgt.gz"])

    def test_failed_download_gives_none_and_a_pause(self) -> None:
        clock = [1000.0]
        with (
            patch("routing.elevation.requests.get", side_effect=OSError("offline")) as get,
            patch("routing.elevation.time.monotonic", side_effect=lambda: clock[0]),
            self.assertLogs("routing.elevation", "WARNING"),
        ):
            self.assertIsNone(self.store.around((52.5, 5.5), 500))
            self.assertIsNone(self.store.around((52.5, 5.5), 500))
            self.assertEqual(get.call_count, 1)
            clock[0] += elevation.RETRY_AFTER_S + 1
            self.assertIsNone(self.store.around((52.5, 5.5), 500))
            self.assertEqual(get.call_count, 2)

    def test_damaged_data_is_not_kept(self) -> None:
        good = tile_bytes(None)
        for bad in (b"<html>", good[: len(good) // 2], gzip.compress(b"short")):
            with patch("routing.elevation.requests.get", return_value=response(bad)):
                with self.assertLogs("routing.elevation", "WARNING"):
                    self.assertIsNone(ElevationStore(self.dir).around((52.5, 5.5), 500))
            self.assertEqual(list(self.dir.iterdir()), [])
        self.put("N52E005", good[: len(good) // 2])
        with self.assertLogs("routing.elevation", "WARNING"):
            self.assertIsNone(self.store.around((52.05, 5.5), 500))
        self.assertEqual(list(self.dir.iterdir()), [])


class ProfileTests(unittest.TestCase):
    LOOP = [(1500 * math.sin(math.radians(a)), 1500 * math.cos(math.radians(a))) for a in range(0, 360, 5)]
    LOOP.append(LOOP[0])

    def test_flat_with_noise_has_almost_no_climb(self) -> None:
        rng = random.Random(1)
        noise = [rng.gauss(0, 2.5) for _ in range(401 * 401)]
        it = iter(noise)
        f = field(lambda x, y: 5 + next(it))
        raw = sum(max(0.0, b - a) for a, b in zip(noise[:470], noise[1:471]))  # ~9.4 km of raw samples
        self.assertGreater(raw, 300)
        self.assertLess(f.metrics(self.LOOP)["climb_m"], 3.1)

    def test_real_hill_keeps_its_height(self) -> None:
        rng = random.Random(1)
        f = field(lambda x, y: 60 * math.exp(-((x - 1500) ** 2 + y**2) / (2 * 500**2)) + rng.gauss(0, 2.5))
        m = f.metrics(self.LOOP)
        self.assertAlmostEqual(m["climb_m"], 60, delta=6)
        self.assertAlmostEqual(m["climb_per_km"], m["climb_m"] / 9.4, delta=0.2)
        self.assertAlmostEqual(m["max_grade_pct"], 7, delta=2)  # steepest slope of this hill is 7.3%
        ele = f.heights(self.LOOP)
        self.assertEqual((len(ele), ele[0]), (len(self.LOOP), ele[-1]))
        self.assertAlmostEqual(sum(max(0.0, b - a) for a, b in zip(ele, ele[1:])), m["climb_m"], delta=2)

    def test_clean_profile(self) -> None:
        def gain(z) -> float:
            return sum(max(0.0, b - a) for a, b in zip(z, z[1:]))

        self.assertEqual(gain(clean_profile([0, 2, 0, 2, 0])), 0)
        self.assertEqual(gain(clean_profile([0, 5, 4, 10, 8, 12, 3, 5, 0])), 12)
        self.assertEqual(clean_profile([5, 10, 0, 1, 0, 5]), [5, 10, 0, 1, 1, 5])  # loop that starts halfway a hill
        self.assertEqual(clean_profile([0, 1, 10, 9, 10, 2]), [0, 1, 10, 9, 9, 2])  # not a loop
        self.assertEqual(clean_profile([1, 0, 10, 9]), [0, 0, 10, 10])


class PlannerTests(unittest.TestCase):
    def plan(self, height, kind: str = "fast", style: str = "mixed"):
        store = MagicMock()
        store.around.return_value = field(height) if height else None
        planner = LocalPlanner(FakeStore(), budget_s=60, max_tries=30, elevation=store)
        return planner.generate(HOME, 5000, kind=kind, style=style, seed=1)

    def test_fast_leg_goes_around_a_hill_and_steep_costs_more(self) -> None:
        def height(x: float, y: float) -> float:
            return 40 * math.exp(-(x**2 + (y - 900) ** 2) / (2 * 220**2))

        g = Graph(FakeStore().get(*HOME, 5000), HOME, 2900)
        far = g.nearest((0, 1800))

        def climb(kind: str) -> float:
            search = LoopSearch(g, History(), kind, "mixed", 5000, False, random.Random(1))
            leg = search.leg(search.home, far, set(), None)
            return field(height).metrics([leg[0].pts[0], *(p for e in leg for p in e.pts[1:])])["climb_m"]

        self.assertGreater(climb("fast"), 30)  # straight over the top while the heights are unknown
        g.apply_heights(field(height))
        self.assertLess(climb("fast"), 10)

        def hill(grade: float) -> tuple[float, float]:
            g.apply_heights(field(lambda x, y: grade * y))
            e = next(e for e in g.edges if e.b0 == 0 and abs(e.pts[0][0]) < 1 and abs(e.pts[0][1]) < 1)
            return e.hill, g.edges[e.rev].hill

        self.assertEqual(hill(0.0), (0.0, 0.0))
        up, down = hill(0.05)
        self.assertGreater(up, 0)
        self.assertAlmostEqual(down, 0, places=1)  # direction matters
        self.assertGreater(hill(0.10)[0], 3 * up)

    def test_fast_route_avoids_the_hilly_side(self) -> None:
        def height(x: float, y: float) -> float:  # waves of 30 m in the west, flat in the east
            return 15 - 15 * math.cos(x / 95) if x < 0 else 0

        blind, aware = self.plan(None, style="paved")[0], self.plan(height, style="paved")[0]
        pts = [((p["Lon"] - HOME[1]) * KX, (p["Lat"] - HOME[0]) * 111320.0) for p in blind.track]
        self.assertGreater(field(height).metrics(pts)["climb_m"], 60)
        self.assertLess(aware.elevation_gain_m, 15)

    def test_route_has_heights_and_flat_land_changes_nothing(self) -> None:
        without = self.plan(None)
        self.assertEqual([r.elevation_gain_m for r in without], [0.0] * len(without))
        self.assertNotIn("climb_m", without[0].metrics)
        flat = self.plan(lambda x, y: 3)
        self.assertEqual([(r.encoded_path, r.quality_score) for r in flat],
                         [(r.encoded_path, r.quality_score) for r in without])
        self.assertEqual({p["Ele"] for p in flat[0].track}, {3.0})
        hilly = self.plan(lambda x, y: 100 + 0.03 * x)[0]
        ele = [p["Ele"] for p in hilly.track]
        self.assertGreater(hilly.elevation_gain_m, 5)
        self.assertAlmostEqual(max(ele) - min(ele), hilly.elevation_gain_m, delta=5)
        self.assertEqual(hilly.metrics["climb_m"], hilly.elevation_gain_m)

    def test_penalty_depends_on_kind(self) -> None:
        self.assertEqual(set(HILL_COST), set(KIND_PROFILES))
        m = {"climb_per_km": 14.0, "max_grade_pct": 9.0}
        fast, easy, long = (hill_penalty(m, k) for k in ("fast", "easy", "long"))
        self.assertTrue(fast > easy > long > 0)
        self.assertEqual(hill_penalty({}, "fast"), 0)
        self.assertEqual(hill_penalty({"climb_per_km": 2.0, "max_grade_pct": 3.0}, "fast"), 0)


if __name__ == "__main__":
    unittest.main()
