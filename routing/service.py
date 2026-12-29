"""Decoupled RouteService orchestrating loop generation, persistence & pluggable exporters."""

from __future__ import annotations

from datetime import date
from typing import Any

from config import Settings
from db import Database
from models import Athlete
from routing.exporters import (
    GarminCourseExporter,
    GpxExporter,
    RouteExportError,
    RunGoExporter,
    TcxExporter,
)
from routing.geometry import decode_polyline5
from routing.joint import (
    MIN_SOLO_EXTENSION_M,
    build_joint_route_pair,
    estimate_shared_portion_m,
    find_branch_split_point,
    pick_best_solo_extension,
)
from routing.models import GeneratedRoute, RouteExporter, StartLocation
from routing.osm_features import LocalOsmEnvIndex
from routing.valhalla import DEFAULT_VALHALLA_URL, ValhallaRouter


class RouteService:
    """Standalone routing domain service (mirrors `coach.service.CoachService`).

    Keeps routing, quality scoring, GPX/TCX file generation and optional cloud
    exporters (such as RunGo for Apple Watch voice navigation) completely decoupled
    from training-load physiology and Flask HTTP handling.
    """

    def __init__(
        self,
        db: Database,
        settings: Settings | None = None,
        *,
        router: ValhallaRouter | None = None,
        exporters: list[RouteExporter] | None = None,
        garmin_client: Any = None,
    ) -> None:
        self.db = db
        self.settings = settings
        valhalla_url = getattr(settings, "valhalla_base_url", "") if settings else ""
        fallback_url = getattr(settings, "valhalla_fallback_url", DEFAULT_VALHALLA_URL) if settings else DEFAULT_VALHALLA_URL
        osm_env_path = getattr(settings, "osm_env_db_path", None) if settings else None
        osm_env = LocalOsmEnvIndex(osm_env_path) if osm_env_path else None
        self.router = router or ValhallaRouter(
            base_url=valhalla_url or DEFAULT_VALHALLA_URL,
            fallback_url=fallback_url or DEFAULT_VALHALLA_URL,
            osm_env=osm_env,
        )

        if exporters is not None:
            exp_list = list(exporters)
        else:
            rg_email = getattr(settings, "rungo_email", "") if settings else ""
            rg_pass = getattr(settings, "rungo_password", "") if settings else ""
            rg_accounts = getattr(settings, "rungo_accounts", None) if settings else None
            exp_list = [
                GpxExporter(),
                TcxExporter(),
                RunGoExporter(email=rg_email, password=rg_pass, accounts=rg_accounts),
                GarminCourseExporter(garmin_client=garmin_client, db=db),
            ]
        self._exporters: dict[str, RouteExporter] = {e.key: e for e in exp_list}

    @property
    def rungo(self) -> RunGoExporter | None:
        exp = self._exporters.get("rungo")
        return exp if isinstance(exp, RunGoExporter) else None

    @property
    def garmin_exporter(self) -> GarminCourseExporter | None:
        exp = self._exporters.get("garmin")
        return exp if isinstance(exp, GarminCourseExporter) else None

    @property
    def rungo_configured(self) -> bool:
        rg = self.rungo
        return bool(rg and rg.configured)

    def rungo_configured_for(self, athlete: Athlete) -> bool:
        rg = self.rungo
        return bool(rg and rg.configured_for(athlete.athlete_id))

    def get_exporter(self, key: str) -> RouteExporter | None:
        return self._exporters.get((key or "").strip().lower())

    def available_exporters(self, athlete: Athlete) -> list[RouteExporter]:
        return [e for e in self._exporters.values() if e.is_available_for(athlete)]

    def is_rungo_enabled_for(self, athlete: Athlete) -> bool:
        rg = self.rungo
        return bool(rg and rg.is_available_for(athlete))

    def is_garmin_enabled_for(self, athlete: Athlete) -> bool:
        gm = self.garmin_exporter
        return bool(gm and gm.is_available_for(athlete))

    def resolve_start_location(self, athlete: Athlete, preset_name: str = "") -> StartLocation:
        """Resolve start (lat, lon, name) from explicit preset, saved preferences, or weather coords."""
        prefs = athlete.preferences
        if preset_name:
            for p in prefs.route_presets:
                if str(p.get("name", "")).strip().lower() == preset_name.strip().lower():
                    return StartLocation(
                        lat=float(p["lat"]),
                        lon=float(p["lon"]),
                        name=str(p.get("name") or preset_name),
                    )
        if prefs.route_start_lat is not None and prefs.route_start_lon is not None:
            return StartLocation(
                lat=float(prefs.route_start_lat),
                lon=float(prefs.route_start_lon),
                name=prefs.route_start_name or athlete.weather_location or "Start",
            )
        return StartLocation(
            lat=float(athlete.weather_lat),
            lon=float(athlete.weather_lon),
            name=athlete.weather_location or "Start",
        )

    @staticmethod
    def _dict_to_generated_route(rt: dict[str, Any]) -> GeneratedRoute:
        return GeneratedRoute(
            label=rt["label"],
            compass_dir=rt.get("compass_dir") or "",
            bearing_deg=float(rt.get("bearing_deg") or 0.0),
            costing=rt.get("costing") or "pedestrian",
            distance_m=float(rt["distance_m"]),
            target_distance_m=float(rt["target_distance_m"]),
            elevation_gain_m=float(rt.get("elevation_gain_m") or 0.0),
            quality_score=float(rt.get("quality_score") or 0.0),
            track=rt.get("track") or [],
            waypoints=rt.get("waypoints") or [],
            encoded_path=rt.get("encoded_path") or "",
            metrics=rt.get("metrics") or {},
        )

    def _cleanup_cloud_routes_for_date(self, athlete: Athlete, scheduled_date: date) -> None:
        """Delete previously pushed non-favorite RunGo/Garmin cloud routes for a date."""
        old_routes = self.db.list_workout_routes(athlete.athlete_id, scheduled_date)
        rg = self.rungo
        if rg and rg.configured_for(athlete.athlete_id):
            for old in old_routes:
                if old.get("rungo_route_id") and not old.get("is_favorite"):
                    try:
                        rg.delete(old["rungo_route_id"], athlete_id=athlete.athlete_id)
                    except Exception:
                        pass
        gm = self.garmin_exporter
        if gm and gm.is_available_for(athlete):
            for old in old_routes:
                if old.get("garmin_course_id") and not old.get("is_favorite"):
                    try:
                        gm.delete(old["garmin_course_id"], athlete_id=athlete.athlete_id)
                    except Exception:
                        pass

    def clear_routes_for_date(self, athlete_id: str, scheduled_date: date) -> int:
        """Remove stale non-favorite local & cloud routes for `(athlete_id, scheduled_date)`."""
        athlete = self.db.get_athlete(athlete_id)
        if athlete:
            self._cleanup_cloud_routes_for_date(athlete, scheduled_date)
        return self.db.delete_non_favorite_workout_routes(athlete_id, scheduled_date)

    def select_route(self, athlete_id: str, scheduled_date: date, route_id: str) -> dict[str, Any] | None:
        """Select a workout route option and mirror selection to a linked Joint Run partner."""
        rt = self.db.select_workout_route(athlete_id, scheduled_date, route_id)
        if not rt:
            return None
        joint = (rt.get("metrics") or {}).get("joint") or {}
        partner_id = str(joint.get("partner_id") or "").strip()
        partner_route_id = str(joint.get("partner_route_id") or "").strip()
        if partner_id and partner_route_id:
            if self.db.get_joint_partner_for_date(athlete_id, scheduled_date) == partner_id:
                partner_rt = self.db.get_workout_route(partner_route_id)
                if (
                    partner_rt
                    and partner_rt["athlete_id"] == partner_id
                    and partner_rt["scheduled_date"] == scheduled_date.isoformat()
                ):
                    self.db.select_workout_route(partner_id, scheduled_date, partner_route_id)
        return rt

    def _generate_joint_for_workout(
        self,
        requester: Athlete,
        partner: Athlete,
        req_w: Any,
        partner_w: Any,
        scheduled_date: date,
        *,
        start: StartLocation,
        count: int = 3,
        preferred_bearing: float | None = None,
        seed: int | None = None,
    ) -> list[dict[str, Any]]:
        """Generate synchronized figure-8 routes for a Joint Run day.

        - Shorter runner receives `count` clean shared loops matching their planned distance.
        - Longer runner receives `count` paired figure-8 routes starting with the EXACT same
          shared loop followed by a non-overlapping solo continuation loop to hit their full
          planned distance (or the identical shared loop when distances are within 1.2 km).
        """
        req_dist = float(req_w.estimated_distance_m or 5000.0)
        par_dist = float(partner_w.estimated_distance_m or 5000.0)
        if abs(req_dist - par_dist) < 50.0:
            # Tie-breaker: slower runner (lower VDOT) acts as shared-loop owner
            req_is_short = float(requester.vdot) <= float(partner.vdot)
        else:
            req_is_short = req_dist < par_dist

        if req_is_short:
            short_ath, short_w = requester, req_w
            long_ath, long_w = partner, partner_w
        else:
            short_ath, short_w = partner, partner_w
            long_ath, long_w = requester, req_w

        short_m = max(1800.0, float(short_w.estimated_distance_m or 5000.0))
        long_m = max(short_m, float(long_w.estimated_distance_m or short_m))

        # Clean up any previously pushed non-favorite cloud routes for BOTH partners
        self._cleanup_cloud_routes_for_date(short_ath, scheduled_date)
        self._cleanup_cloud_routes_for_date(long_ath, scheduled_date)

        recent_bearings = self.db.list_recent_route_bearings(requester.athlete_id, limit=4)
        recent_tracks = [
            decode_polyline5(ep)
            for ep in self.db.list_recent_selected_paths(
                requester.athlete_id, exclude_date=scheduled_date, limit=4
            )
            if ep
        ]
        needs_solo = (long_m - short_m) >= MIN_SOLO_EXTENSION_M

        # Run shared-loop generation first, then branch extensions sequentially
        # (avoids public Valhalla HTTP 429 bursts while keeping shared loops high-quality).
        gen_kwargs: dict[str, Any] = {
            "start_lat": start.lat,
            "start_lon": start.lon,
            "target_distance_m": short_m,
            "intensity_bucket": short_w.intensity_bucket or "easy",
            "count": count,
            "seed": seed,
            "recent_bearings": recent_bearings,
            "preferred_bearing": preferred_bearing,
        }
        if recent_tracks:
            gen_kwargs["recent_tracks"] = recent_tracks
        try:
            shared_candidates = self.router.generate_candidates(**gen_kwargs)
        except TypeError:
            gen_kwargs.pop("recent_tracks", None)
            shared_candidates = self.router.generate_candidates(**gen_kwargs)
        if not shared_candidates:
            raise RuntimeError("Kon geen geschikte samenlooproutes genereren via OpenStreetMap/Valhalla.")

        short_routes: list[GeneratedRoute] = []
        long_routes: list[GeneratedRoute] = []
        fallback_solo_pool: list[GeneratedRoute] | None = None

        # Pre-fetch ONE cached 360-degree rural ring around Start for remote FOSSGIS branch extensions
        # (local N100 router builds a cached 2-ring isochrone anchor pool inside generate_branch_extension)
        is_local_router = bool(getattr(self.router, "is_local", False))
        shared_branch_sectors: list[dict[str, Any]] | None = None
        if needs_solo and not is_local_router and hasattr(self.router, "locate_rural_ring"):
            est_rem = max(1200.0, long_m - short_m * 0.85)
            ring_d = max(400.0, min(est_rem * 0.28, max(est_rem - 450.0, 1100.0) * 0.28))
            try:
                shared_branch_sectors = self.router.locate_rural_ring(
                    start.lat, start.lon, ring_dist_m=ring_d, n_sectors=16
                )
            except Exception:
                shared_branch_sectors = None

        pending_pairs: list[tuple[GeneratedRoute, GeneratedRoute | None, int | None]] = []
        branch_needing_elev: list[GeneratedRoute] = []

        # Pass 1: Primary mode — branch-out directly from P_split (where partner starts cooling down)
        # -> Longer runner NEVER passes home twice and explores fresh non-overlapping roads!
        for idx, sh in enumerate(shared_candidates):
            solo_choice: GeneratedRoute | None = None
            split_idx: int | None = None
            if needs_solo:
                target_split_m = estimate_shared_portion_m(short_w, long_w, sh.distance_m)
                can_branch = target_split_m < (sh.distance_m - 120.0)
                if can_branch and hasattr(self.router, "generate_branch_extension"):
                    # Local N100 mode: if primary split point produces a U-turn/reversal or weak score,
                    # try up to 2 nearby distinct intersections along the shared loop (~150ms extra)!
                    split_offsets = (0.0, -240.0, 200.0) if is_local_router else (0.0,)
                    tried_s_idx: list[int] = []
                    best_branch_rank: tuple[bool, float] | None = None
                    for off_i, off_m in enumerate(split_offsets):
                        cand_target_m = target_split_m + off_m
                        s_idx, s_pt, actual_split_m, split_hdg = find_branch_split_point(sh, cand_target_m)
                        if any(abs(s_idx - prev_i) <= 3 for prev_i in tried_s_idx):
                            continue
                        tried_s_idx.append(s_idx)
                        rem_branch_m = long_m - actual_split_m
                        if rem_branch_m < MIN_SOLO_EXTENSION_M:
                            continue
                        sh_prefix_pts = [(float(p["Lat"]), float(p["Lon"])) for p in sh.track[: s_idx + 1]]
                        kwargs_branch: dict[str, Any] = {
                            "split_lat": s_pt[0],
                            "split_lon": s_pt[1],
                            "home_lat": start.lat,
                            "home_lon": start.lon,
                            "target_solo_m": rem_branch_m,
                            "shared_prefix_pts": sh_prefix_pts,
                            "shared_bearing_deg": sh.bearing_deg,
                            "split_heading_deg": split_hdg,
                            "intensity_bucket": long_w.intensity_bucket or "easy",
                            "seed": ((seed + 97 + idx + off_i * 17) if seed is not None else None),
                        }
                        try:
                            cand_solo = self.router.generate_branch_extension(
                                **kwargs_branch,
                                rural_sectors=shared_branch_sectors,
                                skip_elevation=True,
                            )
                        except TypeError:
                            cand_solo = self.router.generate_branch_extension(**kwargs_branch)
                        if cand_solo is None:
                            continue
                        if not is_local_router:
                            solo_choice = cand_solo
                            split_idx = s_idx
                            break
                        # Evaluate actual stitched cleanliness (catches split-junction U-turns too!)
                        _, preview_lg = build_joint_route_pair(
                            sh,
                            cand_solo,
                            short_athlete_name=short_ath.name,
                            long_athlete_name=long_ath.name,
                            long_target_distance_m=long_m,
                            split_index_on_shared=s_idx,
                        )
                        pm = preview_lg.metrics or {}
                        cand_clean = (
                            int(pm.get("u_turns", 0)) == 0
                            and int(pm.get("geo_reversals", 0)) == 0
                            and int(pm.get("mid_overlap_m", 0)) <= 125
                        )
                        cand_rank = (cand_clean, float(preview_lg.quality_score))
                        if best_branch_rank is None or cand_rank > best_branch_rank:
                            best_branch_rank = cand_rank
                            solo_choice = cand_solo
                            split_idx = s_idx
                        # Stop immediately if first split point already produced a clean, strong branch
                        if cand_clean and float(preview_lg.quality_score) >= 68.0:
                            break
                    if solo_choice is not None:
                        branch_needing_elev.append(solo_choice)
            pending_pairs.append((sh, solo_choice, split_idx))

        # Pass 2: Expensive figure-8 fallback ONLY if fewer than 2 clean branch pairs were found
        # (never waste +35s generating a mediocre figure-8 #3 when 2 clean branch-outs already exist!)
        if needs_solo:
            branch_ok = sum(1 for _, solo, _ in pending_pairs if solo is not None)
            if branch_ok < min(2, len(pending_pairs)):
                avg_shared_m = sum(r.distance_m for r in shared_candidates) / len(shared_candidates)
                solo_target_m = max(1400.0, long_m - avg_shared_m)
                fallback_solo_pool = self.router.generate_candidates(
                    start_lat=start.lat,
                    start_lon=start.lon,
                    target_distance_m=solo_target_m,
                    intensity_bucket=long_w.intensity_bucket or "easy",
                    count=count,
                    seed=((seed + 211) if seed is not None else None),
                    fast_mode=True,
                )
                if fallback_solo_pool:
                    patched: list[tuple[GeneratedRoute, GeneratedRoute | None, int | None]] = []
                    for sh, solo, sp_i in pending_pairs:
                        if solo is None and (long_m - sh.distance_m) >= MIN_SOLO_EXTENSION_M:
                            solo = pick_best_solo_extension(sh, fallback_solo_pool, long_m)
                        patched.append((sh, solo, sp_i))
                    pending_pairs = patched
            elif branch_ok < len(pending_pairs):
                # Keep only the clean branch pairs (skip the unbranched shared loop whose distance misses long_m)
                pending_pairs = [p for p in pending_pairs if p[1] is not None]

        # Fetch elevation for all branch arcs in ONE single batched /height HTTP call
        if branch_needing_elev and hasattr(self.router, "fetch_elevations_for_routes"):
            try:
                self.router.fetch_elevations_for_routes(branch_needing_elev)
            except Exception:
                pass

        paired_built: list[tuple[GeneratedRoute, GeneratedRoute]] = []
        for sh, solo_choice, split_idx in pending_pairs:
            sh_rt, lg_rt = build_joint_route_pair(
                sh,
                solo_choice,
                short_athlete_name=short_ath.name,
                long_athlete_name=long_ath.name,
                long_target_distance_m=long_m,
                split_index_on_shared=split_idx,
            )
            paired_built.append((sh_rt, lg_rt))

        # Rank paired options by combined quality for BOTH runners (clean, on-target branch-outs first!)
        def _pair_rank(pair: tuple[GeneratedRoute, GeneratedRoute]) -> tuple[bool, bool, float]:
            s_r, l_r = pair
            s_m = s_r.metrics or {}
            l_m = l_r.metrics or {}
            both_clean = (
                int(l_m.get("u_turns", 0)) == 0
                and int(l_m.get("geo_reversals", 0)) == 0
                and int(l_m.get("mid_overlap_m", 0)) <= 125
                and int(s_m.get("u_turns", 0)) == 0
            )
            on_target = float(l_m.get("diff_pct", 0.0)) >= -1.5 and l_r.quality_score >= 45.0
            is_branch = (l_m.get("joint") or {}).get("mode") == "branch"
            bonus = 4.0 if (needs_solo and is_branch) else 0.0
            # Blend weighted average with min-score so one weak partner never slips to #1
            blended = (
                0.35 * s_r.quality_score
                + 0.45 * l_r.quality_score
                + 0.20 * min(s_r.quality_score, l_r.quality_score)
                + bonus
            )
            return (both_clean, on_target, blended)

        paired_built.sort(key=_pair_rank, reverse=True)
        for sh_rt, lg_rt in paired_built:
            short_routes.append(sh_rt)
            long_routes.append(lg_rt)

        short_saved = self.db.replace_workout_routes(
            athlete_id=short_ath.athlete_id,
            scheduled_date=scheduled_date,
            routes=short_routes,
            start_lat=start.lat,
            start_lon=start.lon,
            start_name=start.name,
        )
        long_saved = self.db.replace_workout_routes(
            athlete_id=long_ath.athlete_id,
            scheduled_date=scheduled_date,
            routes=long_routes,
            start_lat=start.lat,
            start_lon=start.lon,
            start_name=start.name,
        )

        # Cross-link option_index i between short & long athlete so selecting an option syncs both!
        short_by_idx = {r["option_index"]: r for r in short_saved if not r.get("is_favorite")}
        long_by_idx = {r["option_index"]: r for r in long_saved if not r.get("is_favorite")}
        for opt_idx, s_row in short_by_idx.items():
            l_row = long_by_idx.get(opt_idx)
            if not l_row:
                continue
            s_m = dict(s_row.get("metrics") or {})
            s_j = dict(s_m.get("joint") or {})
            s_j["partner_id"] = long_ath.athlete_id
            s_j["partner_route_id"] = l_row["route_id"]
            s_m["joint"] = s_j
            self.db.update_workout_route_metrics(s_row["route_id"], s_m)

            l_m = dict(l_row.get("metrics") or {})
            l_j = dict(l_m.get("joint") or {})
            l_j["partner_id"] = short_ath.athlete_id
            l_j["partner_route_id"] = s_row["route_id"]
            l_m["joint"] = l_j
            self.db.update_workout_route_metrics(l_row["route_id"], l_m)

        short_final = self.db.list_workout_routes(short_ath.athlete_id, scheduled_date)
        long_final = self.db.list_workout_routes(long_ath.athlete_id, scheduled_date)
        self.db.log_sync(
            "routing",
            "ok",
            f"{len(short_routes)} samenlooproutes gegenereerd met {long_ath.name} voor "
            f"{scheduled_date.isoformat()} ({short_m/1000:.1f} km samen)",
            short_ath.athlete_id,
        )
        self.db.log_sync(
            "routing",
            "ok",
            f"{len(long_routes)} samenlooproutes gegenereerd met {short_ath.name} voor "
            f"{scheduled_date.isoformat()} ({short_m/1000:.1f} km samen + solo tot {long_m/1000:.1f} km)",
            long_ath.athlete_id,
        )
        return short_final if requester.athlete_id == short_ath.athlete_id else long_final

    def generate_for_workout(
        self,
        athlete_id: str,
        scheduled_date: date,
        *,
        count: int = 3,
        preferred_bearing: float | None = None,
        preset_name: str = "",
        seed: int | None = None,
        distance_override_m: float | None = None,
        start_lat: float | None = None,
        start_lon: float | None = None,
        start_name: str = "",
    ) -> list[dict[str, Any]]:
        """Generate `count` scored running loops for a planned workout and persist them."""
        athlete = self.db.get_athlete(athlete_id)
        if not athlete:
            raise ValueError(f"Onbekende atleet: {athlete_id}")
        w = self.db.get_workout_for_date(athlete_id, scheduled_date)
        if not w and distance_override_m is None:
            raise ValueError(f"Geen geplande training op {scheduled_date.isoformat()}")

        if start_lat is not None and start_lon is not None:
            start = StartLocation(
                lat=float(start_lat),
                lon=float(start_lon),
                name=(start_name or "Huidige locatie").strip()[:80],
            )
        else:
            start = self.resolve_start_location(athlete, preset_name=preset_name)

        # Joint Run ("Samenloopdag"): automatically generate synchronized paired routes!
        if distance_override_m is None and w is not None:
            partner_id = self.db.get_joint_partner_for_date(athlete_id, scheduled_date)
            if partner_id:
                partner = self.db.get_athlete(partner_id)
                partner_w = self.db.get_workout_for_date(partner_id, scheduled_date) if partner else None
                if partner and partner_w and partner_w.status in ("planned", "completed"):
                    return self._generate_joint_for_workout(
                        requester=athlete,
                        partner=partner,
                        req_w=w,
                        partner_w=partner_w,
                        scheduled_date=scheduled_date,
                        start=start,
                        count=count,
                        preferred_bearing=preferred_bearing,
                        seed=seed,
                    )

        target_m = float(distance_override_m or (w.estimated_distance_m if w else 7000))
        bucket = w.intensity_bucket if w else "easy"
        recent_bearings = self.db.list_recent_route_bearings(athlete_id, limit=4)
        recent_tracks = [
            decode_polyline5(ep)
            for ep in self.db.list_recent_selected_paths(
                athlete_id, exclude_date=scheduled_date, limit=4
            )
            if ep
        ]

        # Clean up any previously pushed (non-favorite) RunGo or Garmin routes for this date
        self._cleanup_cloud_routes_for_date(athlete, scheduled_date)

        solo_kwargs: dict[str, Any] = {
            "start_lat": start.lat,
            "start_lon": start.lon,
            "target_distance_m": target_m,
            "intensity_bucket": bucket,
            "count": count,
            "seed": seed,
            "recent_bearings": recent_bearings,
            "preferred_bearing": preferred_bearing,
        }
        if recent_tracks:
            solo_kwargs["recent_tracks"] = recent_tracks
        try:
            candidates = self.router.generate_candidates(**solo_kwargs)
        except TypeError:
            solo_kwargs.pop("recent_tracks", None)
            candidates = self.router.generate_candidates(**solo_kwargs)
        if not candidates:
            raise RuntimeError("Kon geen geschikte hardlooproutes genereren via OpenStreetMap/Valhalla.")

        saved = self.db.replace_workout_routes(
            athlete_id=athlete_id,
            scheduled_date=scheduled_date,
            routes=candidates,
            start_lat=start.lat,
            start_lon=start.lon,
            start_name=start.name,
        )
        self.db.log_sync(
            "routing",
            "ok",
            f"{len(saved)} routes gegenereerd voor {scheduled_date.isoformat()} "
            f"({target_m/1000:.1f} km, beste score {saved[0]['quality_score']:.0f}/100)",
            athlete_id,
        )
        return saved

    def export_file(
        self,
        athlete_id: str,
        scheduled_date: date,
        exporter_key: str,
        route_id: str | None = None,
    ) -> tuple[bytes, str, str]:
        """Serialize a stored workout route via a file exporter (`gpx` or `tcx`).

        Returns ``(file_bytes, content_type, filename)``.
        """
        exp = self.get_exporter(exporter_key)
        if not exp:
            raise ValueError(f"Onbekende exporter: {exporter_key}")
        rt = (
            self.db.get_workout_route(route_id)
            if route_id
            else self.db.get_selected_workout_route(athlete_id, scheduled_date)
        )
        if not rt or rt["athlete_id"] != athlete_id:
            raise ValueError("Route niet gevonden.")
        gen = self._dict_to_generated_route(rt)
        name = f"RunCoach {rt['label']} ({scheduled_date.isoformat()})"
        fname = f"runcoach_{scheduled_date.isoformat()}_{rt['distance_m']/1000.0:.1f}km.{exp.file_extension}"
        return exp.serialize(gen, name=name), exp.content_type, fname

    def push_route(
        self,
        athlete_id: str,
        scheduled_date: date,
        exporter_key: str = "rungo",
        route_id: str | None = None,
    ) -> dict[str, Any]:
        """Push the selected workout route to a configured push-capable exporter (e.g. RunGo)."""
        athlete = self.db.get_athlete(athlete_id)
        if not athlete:
            raise ValueError(f"Onbekende atleet: {athlete_id}")
        exp = self.get_exporter(exporter_key)
        if not exp or not exp.supports_push:
            raise RouteExportError(f"Exporter '{exporter_key}' ondersteunt geen automatische push.")
        if not exp.is_available_for(athlete):
            raise RouteExportError(
                f"{exp.label} is niet ingeschakeld voor dit profiel (activeer onder Instellingen -> Hardlooproutes)."
            )

        rt = (
            self.db.get_workout_route(route_id)
            if route_id
            else self.db.get_selected_workout_route(athlete_id, scheduled_date)
        )
        if not rt or rt["athlete_id"] != athlete_id:
            raise ValueError("Route niet gevonden.")

        # Idempotent return if already pushed to this exporter
        if exporter_key == "rungo" and rt.get("rungo_route_id") and rt.get("rungo_url"):
            self.db.select_workout_route(athlete_id, scheduled_date, rt["route_id"])
            return rt
        if exporter_key == "garmin" and rt.get("garmin_course_id") and rt.get("garmin_course_url"):
            self.db.select_workout_route(athlete_id, scheduled_date, rt["route_id"])
            return rt

        # Clean up any previously pushed non-favorite cloud route for this date
        if exporter_key in ("rungo", "garmin"):
            id_col = "rungo_route_id" if exporter_key == "rungo" else "garmin_course_id"
            for other in self.db.list_workout_routes(athlete_id, scheduled_date):
                if other["route_id"] != rt["route_id"] and other.get(id_col) and not other.get("is_favorite"):
                    try:
                        deleted = exp.delete(other[id_col], athlete_id=athlete_id)
                        if deleted:
                            if exporter_key == "rungo":
                                self.db.set_workout_route_rungo(other["route_id"], "", "")
                            else:
                                self.db.clear_workout_route_garmin(other["route_id"])
                    except Exception:
                        pass

        w = self.db.get_workout_for_date(athlete_id, scheduled_date)
        km_txt = f"{rt['distance_m'] / 1000.0:.1f}".replace(".", ",")
        wd_nl = ["Ma", "Di", "Wo", "Do", "Vr", "Za", "Zo"][scheduled_date.weekday()]
        loc = rt.get("start_name") or athlete.weather_location or "Start"
        joint = (rt.get("metrics") or {}).get("joint") or {}
        if joint.get("role") == "shared_plus_solo":
            sh_km = f"{float(joint.get('shared_distance_m') or 0.0) / 1000.0:.1f}".replace(".", ",")
            so_km = f"{float(joint.get('solo_distance_m') or 0.0) / 1000.0:.1f}".replace(".", ",")
            p_name = joint.get("partner_name") or "partner"
            route_name = f"RC {wd_nl} {km_txt} km {rt.get('compass_dir') or loc}".strip()
            desc = f"RunCoach Samenloop · {sh_km} km met {p_name} + {so_km} km solo ({scheduled_date.isoformat()})"
        elif joint.get("role") == "shared_only":
            p_name = joint.get("partner_name") or "partner"
            route_name = f"RC {wd_nl} {km_txt} km {rt.get('compass_dir') or loc}".strip()
            desc = f"RunCoach Samenloop met {p_name} ({scheduled_date.isoformat()})"
        else:
            route_name = f"RC {wd_nl} {km_txt} km {rt.get('compass_dir') or loc}".strip()
            desc = f"RunCoach · {w.title} ({scheduled_date.isoformat()})" if w else f"RunCoach · {scheduled_date.isoformat()}"

        res = exp.push(
            self._dict_to_generated_route(rt),
            name=route_name,
            location=loc,
            description=desc,
            athlete_id=athlete_id,
        )
        self.select_route(athlete_id, scheduled_date, rt["route_id"])
        if exporter_key == "rungo":
            self.db.set_workout_route_rungo(rt["route_id"], res.external_id, res.url)
        elif exporter_key == "garmin":
            self.db.set_workout_route_garmin(rt["route_id"], res.external_id, res.url)
            # Only clean up older past-day RunCoach courses AFTER the new upload succeeded,
            # and strictly when the athlete explicitly opted in via `garmin_cleanup_old_courses`.
            # Tomorrow's course is pushed the evening before: today's course may still be needed.
            self.cleanup_past_garmin_courses(athlete, before_date=min(scheduled_date, date.today()))
        self.db.log_sync(
            f"{exporter_key}_push",
            "ok",
            f"Route '{route_name}' ({km_txt} km) gepusht naar {exp.label} ({res.external_id})",
            athlete_id,
        )
        return self.db.get_workout_route(rt["route_id"]) or rt

    def cleanup_past_garmin_courses(self, athlete: Athlete, before_date: date) -> int:
        """Delete older non-favorite RunCoach-created Garmin courses from past dates.

        SAFETY INVARIANTS (do not weaken!):
        1. Strictly OPT-IN: returns 0 immediately unless ``athlete.preferences.garmin_cleanup_old_courses``
           is explicitly ``True`` (defaults to ``False`` for all athletes so upgrading users
           never unexpectedly lose courses).
        2. RunCoach-owned IDs ONLY: iterates exclusively over ``garmin_course_id`` values
           that RunCoach itself recorded in ``workout_routes``; NEVER enumerates or deletes
           courses created manually in Garmin Connect.
        3. Past & non-favorite ONLY: strictly ``scheduled_date < before_date`` and
           ``is_favorite = 0``. Favorites, today's route, and future routes are never deleted.
        """
        if not athlete.preferences.garmin_cleanup_old_courses:
            return 0
        gm = self.garmin_exporter
        if not gm or not gm.is_available_for(athlete):
            return 0
        removed = 0
        for old in self.db.list_past_garmin_courses(athlete.athlete_id, before_date):
            cid = old.get("garmin_course_id") or ""
            if not cid or old.get("is_favorite"):
                continue
            try:
                if gm.delete(cid, athlete_id=athlete.athlete_id):
                    self.db.clear_workout_route_garmin(old["route_id"])
                    removed += 1
            except Exception:
                pass
        if removed:
            self.db.log_sync(
                "garmin_cleanup",
                "ok",
                f"{removed} oude RunCoach-koers(en) opgeruimd uit Garmin Connect.",
                athlete.athlete_id,
            )
        return removed

    def ensure_route_for_date(self, athlete_id: str, scheduled_date: date) -> dict[str, Any] | None:
        """Ensure a planned run has a route and auto-push to RunGo and/or Garmin Connect."""
        athlete = self.db.get_athlete(athlete_id)
        if not athlete:
            return None
        w = self.db.get_workout_for_date(athlete_id, scheduled_date)
        if not w or w.status != "planned":
            return None
        existing = self.db.get_selected_workout_route(athlete_id, scheduled_date)
        partner_id = self.db.get_joint_partner_for_date(athlete_id, scheduled_date)
        partner_w = self.db.get_workout_for_date(partner_id, scheduled_date) if partner_id else None
        is_joint = bool(partner_id and partner_w and partner_w.status in ("planned", "completed"))
        existing_is_joint = bool(((existing.get("metrics") or {}).get("joint")) if existing else False)
        partner_stale = False
        if is_joint and existing and partner_id and partner_w is not None:
            j_meta = (existing.get("metrics") or {}).get("joint") or {}
            p_rid = str(j_meta.get("partner_route_id") or "").strip()
            p_rt = self.db.get_workout_route(p_rid) if p_rid else self.db.get_selected_workout_route(partner_id, scheduled_date)
            if not p_rt or abs(p_rt["target_distance_m"] - partner_w.estimated_distance_m) > max(
                300.0, partner_w.estimated_distance_m * 0.06
            ):
                partner_stale = True
        if (
            not existing
            or is_joint != existing_is_joint
            or partner_stale
            or abs(existing["target_distance_m"] - w.estimated_distance_m) > max(300.0, w.estimated_distance_m * 0.06)
        ):
            routes = self.generate_for_workout(athlete_id, scheduled_date, count=3)
            existing = routes[0] if routes else None
        if existing and athlete.preferences.rungo_auto_push:
            if self.is_rungo_enabled_for(athlete) and not existing.get("rungo_url"):
                existing = self.push_route(athlete_id, scheduled_date, exporter_key="rungo", route_id=existing["route_id"])
            if self.is_garmin_enabled_for(athlete) and not existing.get("garmin_course_url"):
                try:
                    existing = self.push_route(athlete_id, scheduled_date, exporter_key="garmin", route_id=existing["route_id"])
                except Exception as exc:
                    self.db.log_sync("garmin_push", "error", f"Route push: {exc}"[:500], athlete_id)
        return existing

    def is_auto_pushed(self, athlete: Athlete, scheduled_date: date) -> bool:
        """True when automatic push is on and a route for this date is already on Garmin Connect."""
        return bool(
            athlete.preferences.rungo_auto_push
            and self.is_garmin_enabled_for(athlete)
            and any(r.get("garmin_course_id") for r in self.db.list_workout_routes(athlete.athlete_id, scheduled_date))
        )

    def replace_pushed_route(self, athlete_id: str, scheduled_date: date) -> None:
        """Replace the course on Garmin Connect after the athlete picked another route (best effort)."""
        try:
            self.push_route(athlete_id, scheduled_date, exporter_key="garmin")
        except Exception as exc:
            self.db.log_sync("garmin_push", "error", f"Route vervangen: {exc}"[:500], athlete_id)

    def push_routes_for_date(self, scheduled_date: date) -> dict[str, str]:
        """Prepare and push the route of every athlete who enabled automatic route push.

        Returns ``{athlete_id: route label}`` for the routes that are ready on Garmin Connect / RunGo.
        Safe to repeat: a route that was already pushed is left as it is.
        """
        ready: dict[str, str] = {}
        for athlete in self.db.list_athletes(active_only=True):
            if athlete.shadow_mode or not athlete.preferences.rungo_auto_push:
                continue
            if not (self.is_garmin_enabled_for(athlete) or self.is_rungo_enabled_for(athlete)):
                continue
            try:
                rt = self.ensure_route_for_date(athlete.athlete_id, scheduled_date)
            except Exception as exc:
                self.db.log_sync("route_push", "error", str(exc)[:500], athlete.athlete_id)
                continue
            if rt and (rt.get("garmin_course_url") or rt.get("rungo_url")):
                ready[athlete.athlete_id] = str(rt["label"])
        return ready
