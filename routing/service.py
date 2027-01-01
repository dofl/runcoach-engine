"""Decoupled RouteService orchestrating loop generation, persistence & pluggable exporters."""

from __future__ import annotations

import fcntl
import gc
import logging
import os
from contextlib import contextmanager, nullcontext
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Iterator

from config import Settings
from db import Database
from integrations import status
from integrations.garmin import is_app_course_name
from models import Athlete, PlannedWorkout
from routing.area_names import route_area_name
from routing.elevation import ElevationStore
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
from routing.local_planner import (
    LIGHTING_AUTO,
    LIGHTING_DARK,
    LIGHTING_DAYLIGHT,
    LIGHTING_LABELS,
    REST_DAYS,
    ROUTE_STYLES,
    STYLE_MIXED,
    VARIETIES,
    VARIETY_NORMAL,
    LocalPlanner,
    PlannerSession,
    _PLAN_LOCK,
    is_dark,
)
from routing.models import GeneratedRoute, RouteExporter, StartLocation
from routing.map_tiles import DEFAULT_TILE_URL, TileStore
from routing.osm_area import DEFAULT_OVERPASS_URL, OsmAreaStore

log = logging.getLogger("runcoach.routing")

COURSE_NAME_MAX = 48
RUNGO_LIST_PAGE = 500
RUNGO_RECENT_AGE = timedelta(minutes=10)


def course_name_prefix(day: date) -> str:
    """How the app's course names for one day begin, e.g. ``RC 31-12 ``."""
    return f"RC {day:%d-%m} "


def course_name(day: date, distance_m: float, place: str, compass_dir: str) -> str:
    """Name in the watch's course list: date, distance and the park or neighbourhood (else the direction)."""
    km = f"{distance_m / 1000.0:.1f}".replace(".", ",")
    return f"{course_name_prefix(day)}{km} km {place or compass_dir or ''}".strip()[:COURSE_NAME_MAX]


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
        exporters: list[RouteExporter] | None = None,
        garmin_client: Any = None,
    ) -> None:
        self.db = db
        self.settings = settings
        overpass_url = getattr(settings, "overpass_url", "") if settings else ""
        self.tiles = TileStore(db.db_path.parent / "tiles", getattr(settings, "tile_url", "") or DEFAULT_TILE_URL)
        self.planner = LocalPlanner(
            OsmAreaStore(db.db_path.parent / "osm", overpass_url or DEFAULT_OVERPASS_URL),
            elevation=ElevationStore(db.db_path.parent / "elevation"),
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

    @staticmethod
    def resolve_start_location(athlete: Athlete, preset_name: str = "") -> StartLocation:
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
        if athlete.shadow_mode:  # paused: what is on the watch stays
            return
        rg = self.rungo
        if rg and rg.configured_for(athlete.athlete_id):
            for old in old_routes:
                if old.get("rungo_route_id") and not old.get("is_favorite"):
                    try:
                        if rg.delete(old["rungo_route_id"], athlete_id=athlete.athlete_id):
                            self.db.forget_rungo_route(old["rungo_route_id"])
                            self._log_rungo_removed(athlete.athlete_id, old)
                    except Exception as exc:
                        log.warning("Old RunGo route not removed: %s", status.clean(exc))
        gm = self.garmin_exporter
        if gm and gm.is_available_for(athlete):
            for old in old_routes:
                if old.get("garmin_course_id") and not old.get("is_favorite"):
                    try:
                        if gm.delete(old["garmin_course_id"], athlete_id=athlete.athlete_id):
                            self.db.forget_garmin_course(old["garmin_course_id"])
                            self._log_course_removed(athlete.athlete_id, old)
                    except Exception:
                        pass

    def _log_course_removed(self, athlete_id: str, route: dict[str, Any]) -> None:
        day = date.fromisoformat(str(route["scheduled_date"]))
        name = (route.get("metrics") or {}).get("course_name") or course_name(
            day, route["distance_m"], "", route.get("compass_dir") or ""
        )
        self.db.log_sync("garmin_cleanup", "ok", f"Oude koers uit Garmin Connect verwijderd: {name}", athlete_id)

    def _log_rungo_removed(self, athlete_id: str, route: dict[str, Any], name: str = "") -> None:
        if not name:
            day = date.fromisoformat(str(route["scheduled_date"]))
            name = (route.get("metrics") or {}).get("course_name") or course_name(
                day, route["distance_m"], "", route.get("compass_dir") or ""
            )
        self.db.log_sync("rungo_cleanup", "ok", f"Oude route uit RunGo verwijderd: {name}", athlete_id)

    def _remove_stale_courses(self, athlete: Athlete, day: date, new_id: str) -> None:
        """Courses of this day that the app made but no route uses any more (e.g. an earlier delete failed)."""
        gm = self.garmin_exporter
        hands_off = self._course_ids_of_others(
            athlete.athlete_id, lambda a: a.shadow_mode or not a.preferences.garmin_cleanup_old_courses
        )
        try:
            with self._course_list_lock():
                removed = gm.delete_stale(
                    athlete, course_name_prefix(day), self.db.list_garmin_course_ids(), new_id, hands_off
                )
        except Exception as exc:
            log.warning("Old Garmin courses not removed: %s", status.clean(exc))
            return
        for name in removed:
            self.db.log_sync(
                "garmin_cleanup", "ok", f"Oude koers uit Garmin Connect verwijderd: {name}", athlete.athlete_id
            )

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
        dark: bool | None = None,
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

        needs_solo = (long_m - short_m) >= MIN_SOLO_EXTENSION_M
        # The map only has to cover the shared loop and the way home after the split
        session = self._planner_session(
            requester, scheduled_date, start, max(short_m, long_m - 0.6 * short_m), seed, dark
        )
        shared_candidates = session.loops(
            short_m, self._route_kind(short_w), count=count, preferred_bearing=preferred_bearing
        )
        if not shared_candidates:
            raise RuntimeError("Geen geschikte samenlooproutes gevonden. Probeer een andere richting of startplek.")

        paired_built: list[tuple[GeneratedRoute, GeneratedRoute]] = []
        fallback_solo_pool: list[GeneratedRoute] | None = None

        for idx, sh in enumerate(shared_candidates):
            solo_choice: GeneratedRoute | None = None
            split_idx: int | None = None
            if needs_solo:
                # Primary mode: Branch-out directly from P_split (where partner starts cooling down)
                # -> Longer runner NEVER passes home twice and explores fresh non-overlapping roads!
                target_split_m = estimate_shared_portion_m(short_w, long_w, sh.distance_m)
                s_idx, s_pt, actual_split_m, split_hdg = find_branch_split_point(sh, target_split_m)
                rem_branch_m = long_m - actual_split_m
                # When both run the short workout to the end, the split is at home: no branch, a second loop
                if target_split_m < sh.distance_m - 120.0 and rem_branch_m >= MIN_SOLO_EXTENSION_M:
                    sh_prefix_pts = [(float(p["Lat"]), float(p["Lon"])) for p in sh.track[: s_idx + 1]]
                    solo_choice = session.branch(s_pt, split_hdg, sh_prefix_pts, rem_branch_m, self._route_kind(long_w))
                    if solo_choice is not None:
                        split_idx = s_idx

                # Fallback to figure-8 second loop only if branch-out could not find a clean arc
                if solo_choice is None and (long_m - sh.distance_m) >= MIN_SOLO_EXTENSION_M:
                    if fallback_solo_pool is None:
                        avg_shared_m = sum(r.distance_m for r in shared_candidates) / len(shared_candidates)
                        solo_target_m = max(1400.0, long_m - avg_shared_m)
                        fallback_solo_pool = session.loops(
                            solo_target_m, self._route_kind(long_w), count=max(4, count + 1), budget_s=8.0
                        )
                    if fallback_solo_pool:
                        solo_choice = pick_best_solo_extension(sh, fallback_solo_pool, long_m)

            sh_rt, lg_rt = build_joint_route_pair(
                sh,
                solo_choice,
                short_athlete_name=short_ath.name,
                long_athlete_name=long_ath.name,
                long_target_distance_m=long_m,
                split_index_on_shared=split_idx,
            )
            sh_rt.metrics["dark"] = lg_rt.metrics["dark"] = session.dark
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
        short_routes = [p[0] for p in paired_built]
        long_routes = [p[1] for p in paired_built]

        # Clean up any previously pushed non-favorite cloud routes for BOTH partners
        self._cleanup_cloud_routes_for_date(short_ath, scheduled_date)
        self._cleanup_cloud_routes_for_date(long_ath, scheduled_date)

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

    @status.timed()
    def generate_for_workout(self, athlete_id: str, scheduled_date: date, **options: Any) -> list[dict[str, Any]]:
        """`_generate_for_workout`, with a failure written to the action log."""
        try:
            return self._generate_for_workout(athlete_id, scheduled_date, **options)
        except Exception as exc:
            self.db.log_sync("routing", "error", f"{exc}"[:500], athlete_id)
            raise

    def _generate_for_workout(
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
        dark: bool | None = None,
    ) -> list[dict[str, Any]]:
        """Generate `count` scored running loops for a planned workout and persist them.

        `dark` avoids unlit paths; None = decide from the date and the athlete's usual running hour.
        """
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
                    with _PLAN_LOCK:
                        try:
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
                                dark=dark,
                            )
                        finally:
                            gc.collect()

        target_m = float(distance_override_m or (w.estimated_distance_m if w else 7000))
        with _PLAN_LOCK:
            try:
                session = self._planner_session(athlete, scheduled_date, start, target_m, seed, dark)
                candidates = session.loops(target_m, self._route_kind(w), count=count, preferred_bearing=preferred_bearing)
                dark_flag = session.dark
            finally:
                session = None  # release graph before GC
                gc.collect()
        for c in candidates:
            c.metrics["dark"] = dark_flag
        if not candidates:
            raise RuntimeError("Geen geschikte hardlooproutes gevonden. Probeer een andere richting of startplek.")

        # Only now remove previously pushed (non-favorite) RunGo or Garmin routes for this date
        self._cleanup_cloud_routes_for_date(athlete, scheduled_date)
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

    @staticmethod
    def _route_kind(w: PlannedWorkout | None) -> str:
        if w and w.intensity_bucket in ("hard", "moderate"):
            return "fast"
        return "long" if w and w.workout_type.upper().startswith("LONG_RUN") else "easy"

    @staticmethod
    def expects_dark(athlete: Athlete, day: date, start: StartLocation, tz_name: str = "") -> bool:
        """Default dark/daylight mode from athlete preference (auto = usual running hour); overridable per workout."""
        prefs = athlete.preferences
        mode = prefs.route_lighting if prefs.route_lighting in LIGHTING_LABELS else LIGHTING_AUTO
        if mode == LIGHTING_DAYLIGHT:
            return False
        if mode == LIGHTING_DARK:
            return True
        hour = prefs.weekend_workout_hour if day.weekday() >= 5 else prefs.preferred_workout_hour
        return is_dark(day, hour, start.lat, start.lon, tz_name or "Europe/Amsterdam")

    def _planner_session(
        self,
        athlete: Athlete,
        scheduled_date: date,
        start: StartLocation,
        max_target_m: float,
        seed: int | None,
        dark: bool | None = None,
    ) -> PlannerSession:
        """Planner around `start` with this athlete's preference, run history and routes for other days."""
        prefs = athlete.preferences
        if dark is None:
            dark = self.expects_dark(athlete, scheduled_date, start, getattr(self.settings, "timezone", ""))
        aid = athlete.athlete_id
        runs = self.db.list_run_tracks(aid) if prefs.route_history else []
        other_days = self.db.list_selected_route_paths(
            aid, scheduled_date - timedelta(days=REST_DAYS), scheduled_date + timedelta(days=REST_DAYS), scheduled_date
        )
        return self.planner.session(
            (start.lat, start.lon),
            max_target_m,
            style=prefs.route_style if prefs.route_style in ROUTE_STYLES else STYLE_MIXED,
            variety=prefs.route_variety if prefs.route_variety in VARIETIES else VARIETY_NORMAL,
            dark=dark,
            runs=[(max(0, (scheduled_date - d).days), decode_polyline5(p)) for d, p in runs],
            planned=[(abs((scheduled_date - d).days), decode_polyline5(p)) for d, p in other_days],
            seed=seed,
        )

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

    @status.timed()
    def push_route(
        self,
        athlete_id: str,
        scheduled_date: date,
        exporter_key: str = "rungo",
        route_id: str | None = None,
        cleanup: bool = True,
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
                f"{exp.label} is niet ingeschakeld voor dit profiel (activeer onder Instellingen -> Horloge)."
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
        may_delete = not athlete.shadow_mode  # the clean-up settings only govern the wider clean-up

        w = self.db.get_workout_for_date(athlete_id, scheduled_date)
        km_txt = f"{rt['distance_m'] / 1000.0:.1f}".replace(".", ",")
        loc = rt.get("start_name") or athlete.weather_location or "Start"
        route_name = course_name(scheduled_date, rt["distance_m"], self._area_name(rt), rt.get("compass_dir") or "")
        joint = (rt.get("metrics") or {}).get("joint") or {}
        if joint.get("role") == "shared_plus_solo":
            sh_km = f"{float(joint.get('shared_distance_m') or 0.0) / 1000.0:.1f}".replace(".", ",")
            so_km = f"{float(joint.get('solo_distance_m') or 0.0) / 1000.0:.1f}".replace(".", ",")
            p_name = joint.get("partner_name") or "partner"
            desc = f"RunCoach Samenloop · {sh_km} km met {p_name} + {so_km} km solo ({scheduled_date.isoformat()})"
        elif joint.get("role") == "shared_only":
            p_name = joint.get("partner_name") or "partner"
            desc = f"RunCoach Samenloop met {p_name} ({scheduled_date.isoformat()})"
        else:
            desc = f"RunCoach · {w.title} ({scheduled_date.isoformat()})" if w else f"RunCoach · {scheduled_date.isoformat()}"

        with self._course_list_lock() if exporter_key == "garmin" else nullcontext():
            try:
                with status.track("rungo", athlete_id, db=self.db) if exporter_key == "rungo" else nullcontext():
                    res = exp.push(
                        self._dict_to_generated_route(rt),
                        name=route_name,
                        location=loc,
                        description=desc,
                        athlete_id=athlete_id,
                    )
            except Exception as exc:
                self.db.log_sync(f"{exporter_key}_push", "error", f"Route push: {exc}"[:500], athlete_id)
                raise
            self.select_route(athlete_id, scheduled_date, rt["route_id"])
            self.db.update_workout_route_metrics(rt["route_id"], {**(rt.get("metrics") or {}), "course_name": route_name})
            if exporter_key == "rungo":
                self.db.set_workout_route_rungo(rt["route_id"], res.external_id, res.url)
            elif exporter_key == "garmin":
                self.db.set_workout_route_garmin(rt["route_id"], res.external_id, res.url)
        # A previously pushed route of this date goes only after the new upload succeeded
        if exporter_key in ("rungo", "garmin") and may_delete:
            id_col = "rungo_route_id" if exporter_key == "rungo" else "garmin_course_id"
            for other in self.db.list_workout_routes(athlete_id, scheduled_date):
                if other["route_id"] != rt["route_id"] and other.get(id_col) and not other.get("is_favorite"):
                    try:
                        deleted = exp.delete(other[id_col], athlete_id=athlete_id)
                        if deleted:
                            if exporter_key == "rungo":
                                self.db.forget_rungo_route(other[id_col])  # keeps the selection
                                self._log_rungo_removed(athlete_id, other)
                            else:
                                self.db.clear_workout_route_garmin(other["route_id"])
                                self._log_course_removed(athlete_id, other)
                    except Exception:
                        pass
        if exporter_key == "rungo":
            if cleanup:  # a batch cleans up once, at the end
                self.cleanup_rungo_routes(athlete, keep_id=res.external_id)
        elif exporter_key == "garmin":
            # Only after the new upload succeeded
            if self._cleans_all_courses(athlete):
                if cleanup:  # a batch cleans up once, at the end
                    self.cleanup_garmin_courses(athlete, keep_id=res.external_id)
            elif athlete.preferences.garmin_cleanup_old_courses and not athlete.shadow_mode:
                # Without automatic push only replaced courses of this day go
                self._remove_stale_courses(athlete, scheduled_date, res.external_id)
        done = f"Route van {km_txt} km gestuurd naar {exp.label}."
        if exporter_key == "garmin":
            done = "Route klaargezet; komt na synchroniseren op je horloge."
        self.db.log_sync(
            f"{exporter_key}_push",
            "warning" if res.warning else "ok",
            res.warning or done,
            athlete_id,
        )
        pushed = self.db.get_workout_route(rt["route_id"]) or rt
        if res.warning:
            pushed["watch_warning"] = res.warning
        return pushed

    @contextmanager
    def _course_list_lock(self) -> Iterator[None]:
        """One Garmin upload or clean-up at a time, over all processes: runners can share an account, and
        another runner's clean-up doesn't know a new course until its id is stored."""
        fd = os.open(self.db.db_path.parent / "garmin_courses.lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def _area_name(self, route: dict[str, Any]) -> str:
        """Park or neighbourhood of a stored route, from the map it was made with. "" when unknown."""
        with _PLAN_LOCK:  # a map takes a lot of memory
            try:
                area = self.planner.store.get_if_cached(route["start_lat"], route["start_lon"], route["distance_m"])
                return route_area_name(area, route.get("track") or []) if area else ""
            except Exception as exc:
                log.warning("No area name for the route: %s", status.clean(exc))
                return ""

    def _cleans_all_courses(self, athlete: Athlete) -> bool:
        """The app manages this athlete's course list: automatic push and cleaning up are on, not paused."""
        prefs = athlete.preferences
        return bool(
            prefs.rungo_auto_push
            and prefs.garmin_cleanup_old_courses
            and not athlete.shadow_mode
            and self.is_garmin_enabled_for(athlete)
        )

    @staticmethod
    def push_window(athlete: Athlete, today: date) -> list[date]:
        """The days ahead whose routes belong on Garmin Connect and RunGo."""
        days = max(1, athlete.preferences.route_push_days)  # 0 = only tomorrow
        return [today + timedelta(days=i) for i in range(1, days + 1)]

    def _planned_run_days(self, athlete: Athlete, days: list[date]) -> list[date]:
        planned = self.db.list_planned_workouts(athlete.athlete_id, start_date=days[0], end_date=days[-1])
        return [w.scheduled_date for w in planned if w.status == "planned"]

    def _needed_course_ids(self, id_col: str = "garmin_course_id") -> set[str]:
        """Courses to keep: favorites, and the selected route of today and of every later day still planned.

        ``id_col="rungo_route_id"`` gives the same for RunGo.
        """
        today = date.today()
        keep = (
            self.db.list_favorite_rungo_route_ids() if id_col == "rungo_route_id"
            else self.db.list_favorite_garmin_course_ids()
        )
        for athlete in self.db.list_athletes(active_only=True):  # all: two profiles may share one Garmin account
            later = self.db.list_planned_workouts(athlete.athlete_id, start_date=today + timedelta(days=1))
            for day in [today, *(w.scheduled_date for w in later if w.status == "planned")]:
                route = self.db.get_selected_workout_route(athlete.athlete_id, day)
                if not route:
                    continue
                if route[id_col]:
                    keep.add(str(route[id_col]))
                else:
                    # The selected route is not pushed yet: keep every stored copy for that day
                    for other in self.db.list_workout_routes(athlete.athlete_id, day):
                        if other.get(id_col):
                            keep.add(str(other[id_col]))
        return keep

    def _course_ids_of_others(self, athlete_id: str, keeps_own: Callable[[Athlete], bool]) -> set[str]:
        """Stored courses of the other runners for whom ``keeps_own`` holds (inactive runners always)."""
        ids: set[str] = set()
        for other in self.db.list_athletes():
            if other.athlete_id != athlete_id and (not other.active or keeps_own(other)):
                ids |= self.db.list_garmin_course_ids(other.athlete_id)
        return ids

    def _course_judge(self, athlete_id: str, keep_id: str, listed: set[str]) -> Callable[[str, str], bool]:
        """Which of the ``listed`` courses may be deleted for this athlete."""
        keep = self._needed_course_ids() | {keep_id}
        others = self._course_ids_of_others(athlete_id, lambda a: not self._cleans_all_courses(a))
        # Shared with a runner who keeps their courses: a course without a stored route may be theirs
        shared = bool(listed & others)
        stored = self.db.list_garmin_course_ids(athlete_id if shared else None)

        def deletable(cid: str, name: str) -> bool:
            if cid in keep or cid in others:
                return False
            return cid in stored or (not shared and is_app_course_name(name))

        return deletable

    def cleanup_garmin_courses(self, athlete: Athlete, keep_id: str = "") -> int:
        """Delete the app's courses on Garmin Connect that are no longer needed. Never raises.

        ``keep_id``: the course just uploaded, also when its day has no planned run.
        """
        gm = self.garmin_exporter
        if not gm:
            return 0

        def record(cid: str, name: str) -> None:
            self.db.forget_garmin_course(cid)
            self.db.log_sync("garmin_cleanup", "ok", f"Oude koers uit Garmin Connect verwijderd: {name}", aid)

        aid = athlete.athlete_id
        try:
            athlete = self.db.get_athlete(aid)  # the settings may have changed since the job started
            if not athlete or not athlete.active or not self._cleans_all_courses(athlete):
                return 0
            if status.paused_until("garmin_push", aid, db=self.db):
                return 0
            with self._course_list_lock():
                removed = gm.delete_unneeded(athlete, lambda listed: self._course_judge(aid, keep_id, listed), record)
            if removed:
                word = "oude koers" if removed == 1 else "oude koersen"
                self.db.log_sync("garmin_cleanup", "ok", f"{removed} {word} opgeruimd", aid)
        except Exception as exc:
            log.warning("Old Garmin courses not removed: %s", status.clean(exc))
            self.db.log_sync("garmin_cleanup", "error", f"Koersen opruimen: {exc}"[:500], aid)
            return 0
        return removed

    def _cleans_all_rungo(self, athlete: Athlete) -> bool:
        """The app manages this athlete's RunGo list: automatic push and cleaning up are on, not paused."""
        prefs = athlete.preferences
        return bool(
            prefs.rungo_auto_push
            and prefs.rungo_cleanup_old_routes
            and not athlete.shadow_mode
            and self.is_rungo_enabled_for(athlete)
        )

    @staticmethod
    def _created_recently(value: object, now: datetime) -> bool:
        """True when a RunGo createdAt is so new that its id may not be stored yet."""
        if not value:
            return False
        try:
            created = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return False
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        return now - created < RUNGO_RECENT_AGE

    def cleanup_rungo_routes(self, athlete: Athlete, keep_id: str = "") -> int:
        """Delete the app's routes in RunGo that are no longer needed. Never raises.

        ``keep_id``: the route just uploaded, also when its day has no planned run.
        """
        rg = self.rungo
        aid = athlete.athlete_id
        removed = failed = 0
        try:
            athlete = self.db.get_athlete(aid)  # the settings may have changed since the job started
            if not rg or not athlete or not athlete.active or not self._cleans_all_rungo(athlete):
                return 0
            if status.paused_until("rungo", aid, db=self.db):
                return 0
            listed: list[dict[str, Any]] = []
            seen: set[str] = set()
            skip = 0
            while True:
                with status.track("rungo", aid, db=self.db):
                    page = rg.list_routes(limit=RUNGO_LIST_PAGE, skip=skip, athlete_id=aid)
                fresh = [r for r in page if str(r.get("objectId") or "") not in seen]
                listed.extend(fresh)
                seen.update(str(r.get("objectId") or "") for r in fresh)
                if len(page) < RUNGO_LIST_PAGE or not fresh:
                    break
                skip += RUNGO_LIST_PAGE
            # Judge only after the list was read, so a route pushed in the meantime is kept
            keep = self._needed_course_ids("rungo_route_id") | {keep_id}
            account = rg.credentials_for(aid)[0].lower()
            others: set[str] = set()  # stored routes of runners who keep theirs
            shared = False
            for other in self.db.list_athletes():
                if other.athlete_id == aid:
                    continue
                ids = self.db.list_rungo_route_ids(other.athlete_id)
                if not other.active or not self._cleans_all_rungo(other):
                    others |= ids
                if rg.credentials_for(other.athlete_id)[0].lower() == account:
                    shared = shared or bool(ids) or other.preferences.rungo_enabled
            # Shared account: a route without a stored id of this runner may be someone else's
            stored = self.db.list_rungo_route_ids(aid if shared else None)
            now = datetime.now(timezone.utc)
            for route in listed:
                rid, name = str(route.get("objectId") or ""), str(route.get("name") or "")
                if not rid or rid in keep or rid in others:
                    continue
                if self._created_recently(route.get("createdAt"), now):
                    continue
                if rid not in stored and (shared or not is_app_course_name(name)):
                    continue
                try:
                    with status.track("rungo", aid, db=self.db):
                        deleted = rg.delete(rid, athlete_id=aid)
                except Exception as exc:
                    log.warning("RunGo delete %s failed: %s", rid, status.clean(exc))
                    failed += 1
                    if status.is_rate_limit(exc) or failed >= 2:
                        break
                    continue
                if not deleted:
                    failed += 1
                    if failed >= 2:
                        break
                    continue
                failed = 0
                self.db.forget_rungo_route(rid)
                self._log_rungo_removed(aid, {}, name or rid)
                removed += 1
            if removed:
                word = "oude route" if removed == 1 else "oude routes"
                self.db.log_sync("rungo_cleanup", "ok", f"{removed} {word} in RunGo opgeruimd", aid)
        except Exception as exc:
            log.warning("Old RunGo routes not removed: %s", status.clean(exc))
            self.db.log_sync("rungo_cleanup", "error", f"Routes in RunGo opruimen mislukt: {status.clean(exc)}"[:500], aid)
        return removed

    @staticmethod
    def route_fits(route: dict[str, Any], workout: PlannedWorkout) -> bool:
        """False when the distance of the workout changed too much since this route was made."""
        wanted = workout.estimated_distance_m
        return abs(route["target_distance_m"] - wanted) <= max(300.0, wanted * 0.06)

    def refresh_stale_routes(self, athlete_id: str, dates: list[date]) -> int:
        """Regenerate existing routes whose distance no longer fits, keeping the chosen start place."""
        refreshed = 0
        for d in dates:
            existing = self.db.get_selected_workout_route(athlete_id, d)
            if not existing:
                continue
            w = self.db.get_workout_for_date(athlete_id, d)
            if not w or w.status != "planned":
                continue
            if self.route_fits(existing, w):
                continue
            try:
                if self.ensure_route_for_date(athlete_id, d, cleanup=False):
                    refreshed += 1
            except Exception as exc:
                log.warning("Auto-regenerate route failed for %s on %s: %s", athlete_id, d, exc)
        athlete = self.db.get_athlete(athlete_id)
        if refreshed and athlete:
            self.cleanup_garmin_courses(athlete)
            self.cleanup_rungo_routes(athlete)
        return refreshed

    def ensure_route_for_date(
        self, athlete_id: str, scheduled_date: date, *, rungo: bool = True, garmin: bool = True, cleanup: bool = True
    ) -> dict[str, Any] | None:
        """Ensure a planned run has a route and auto-push to RunGo and/or Garmin Connect.

        Garmin and RunGo only get days up to the end of the athlete's window. Nothing is sent while paused.
        """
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
            if not p_rt or not self.route_fits(p_rt, partner_w):
                partner_stale = True
        if (
            not existing
            or is_joint != existing_is_joint
            or partner_stale
            or not self.route_fits(existing, w)
        ):
            # A changed distance needs a new route, from the start the athlete picked for this day
            start = {k: existing[k] for k in ("start_lat", "start_lon", "start_name")} if existing else {}
            if existing:
                start["dark"] = (existing.get("metrics") or {}).get("dark")
            routes = self.generate_for_workout(athlete_id, scheduled_date, count=3, **start)
            existing = routes[0] if routes else None
        if existing and athlete.preferences.rungo_auto_push and not athlete.shadow_mode:
            in_window = scheduled_date <= self.push_window(athlete, date.today())[-1]
            if rungo and in_window and self.is_rungo_enabled_for(athlete) and not existing.get("rungo_url"):
                try:
                    existing = self.push_route(
                        athlete_id, scheduled_date, exporter_key="rungo", route_id=existing["route_id"], cleanup=cleanup
                    )
                except Exception as exc:
                    log.warning("Route push failed: %s", status.clean(exc))  # already in the action log
            if garmin and in_window and self.is_garmin_enabled_for(athlete) and not existing.get("garmin_course_url"):
                try:
                    existing = self.push_route(
                        athlete_id, scheduled_date, exporter_key="garmin", route_id=existing["route_id"], cleanup=cleanup
                    )
                except Exception as exc:
                    log.warning("Route push failed: %s", status.clean(exc))  # already in the action log
        return existing

    def pushed_exporters(self, athlete: Athlete, scheduled_date: date) -> list[str]:
        """Push targets that already hold a route of this date, with automatic push on and not paused."""
        if athlete.shadow_mode or not athlete.preferences.rungo_auto_push:
            return []
        routes = self.db.list_workout_routes(athlete.athlete_id, scheduled_date)
        keys: list[str] = []
        if self.is_garmin_enabled_for(athlete) and any(r.get("garmin_course_id") for r in routes):
            keys.append("garmin")
        if self.is_rungo_enabled_for(athlete) and any(r.get("rungo_route_id") for r in routes):
            keys.append("rungo")
        return keys

    def is_auto_pushed(self, athlete: Athlete, scheduled_date: date) -> bool:
        """True when automatic push is on and a route for this date is already on Garmin Connect or RunGo."""
        return bool(self.pushed_exporters(athlete, scheduled_date))

    def replace_pushed_route(self, athlete_id: str, scheduled_date: date, keys: list[str] | None = None) -> None:
        """Replace the course or route after the athlete picked another one (best effort).

        Give ``keys`` (from ``pushed_exporters``) when the stored routes that were sent are already gone.
        """
        athlete = self.db.get_athlete(athlete_id)
        if not athlete:
            return
        for exporter_key in self.pushed_exporters(athlete, scheduled_date) if keys is None else keys:
            try:
                self.push_route(athlete_id, scheduled_date, exporter_key=exporter_key)
            except Exception as exc:
                log.warning("Route not replaced: %s", status.clean(exc))  # already in the action log

    def push_route_window(self) -> dict[str, list[date]]:
        """Evening job: routes for the planned runs in each athlete's window, then clean up.

        Only athletes with automatic route push on and not paused.
        Returns ``{athlete_id: days whose route is ready}``. Safe to repeat: pushed routes are left as they are.
        """
        today = date.today()
        ready: dict[str, list[date]] = {}
        athletes = [
            a for a in self.db.list_athletes(active_only=True)
            if not a.shadow_mode and a.preferences.rungo_auto_push
            and (self.is_garmin_enabled_for(a) or self.is_rungo_enabled_for(a))
        ]
        for athlete in athletes:
            aid = athlete.athlete_id
            failed = rungo_failed = 0  # per service: a day without a route says nothing about the other
            for day in self._planned_run_days(athlete, self.push_window(athlete, today)):
                # Stop instead of hammering a service when it limits us or keeps refusing
                garmin = self.is_garmin_enabled_for(athlete) and not (
                    failed >= 2 or status.paused_until("garmin_push", aid, db=self.db)
                )
                rungo = self.is_rungo_enabled_for(athlete) and not (
                    rungo_failed >= 2 or status.paused_until("rungo", aid, db=self.db)
                )
                if not garmin and not rungo:
                    break
                try:
                    rt = self.ensure_route_for_date(aid, day, rungo=rungo, garmin=garmin, cleanup=False)
                except Exception as exc:
                    self.db.log_sync("route_push", "error", f"{day:%d-%m}: {exc}"[:500], aid)
                    continue
                if not rt:
                    continue
                if garmin:
                    failed = 0 if rt.get("garmin_course_url") else failed + 1
                if rungo:
                    rungo_failed = 0 if rt.get("rungo_url") else rungo_failed + 1
                if rt.get("garmin_course_url") or rt.get("rungo_url"):
                    ready.setdefault(aid, []).append(day)
        # After all pushes: a joint run can remake the partner's route
        for athlete in athletes:
            self.cleanup_garmin_courses(athlete)
            self.cleanup_rungo_routes(athlete)
        return ready
