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
from routing.models import GeneratedRoute, RouteExporter, StartLocation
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
        self.router = router or ValhallaRouter(base_url=valhalla_url or DEFAULT_VALHALLA_URL)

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

        target_m = float(distance_override_m or (w.estimated_distance_m if w else 7000))
        bucket = w.intensity_bucket if w else "easy"
        if start_lat is not None and start_lon is not None:
            start = StartLocation(
                lat=float(start_lat),
                lon=float(start_lon),
                name=(start_name or "Huidige locatie").strip()[:80],
            )
        else:
            start = self.resolve_start_location(athlete, preset_name=preset_name)
        recent_bearings = self.db.list_recent_route_bearings(athlete_id, limit=4)

        # Clean up any previously pushed (non-favorite) RunGo or Garmin routes for this date
        old_routes = self.db.list_workout_routes(athlete_id, scheduled_date)
        rg = self.rungo
        if rg and rg.configured_for(athlete_id):
            for old in old_routes:
                if old.get("rungo_route_id") and not old.get("is_favorite"):
                    try:
                        rg.delete(old["rungo_route_id"], athlete_id=athlete_id)
                    except Exception:
                        pass
        gm = self.garmin_exporter
        if gm and gm.is_available_for(athlete):
            for old in old_routes:
                if old.get("garmin_course_id") and not old.get("is_favorite"):
                    try:
                        gm.delete(old["garmin_course_id"], athlete_id=athlete_id)
                    except Exception:
                        pass

        candidates = self.router.generate_candidates(
            start_lat=start.lat,
            start_lon=start.lon,
            target_distance_m=target_m,
            intensity_bucket=bucket,
            count=count,
            seed=seed,
            recent_bearings=recent_bearings,
            preferred_bearing=preferred_bearing,
        )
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
        route_name = f"RC {wd_nl} {km_txt} km {rt.get('compass_dir') or loc}".strip()
        desc = f"RunCoach · {w.title} ({scheduled_date.isoformat()})" if w else f"RunCoach · {scheduled_date.isoformat()}"

        res = exp.push(
            self._dict_to_generated_route(rt),
            name=route_name,
            location=loc,
            description=desc,
            athlete_id=athlete_id,
        )
        self.db.select_workout_route(athlete_id, scheduled_date, rt["route_id"])
        if exporter_key == "rungo":
            self.db.set_workout_route_rungo(rt["route_id"], res.external_id, res.url)
        elif exporter_key == "garmin":
            self.db.set_workout_route_garmin(rt["route_id"], res.external_id, res.url)
            # Only clean up older past-day RunCoach courses AFTER the new upload succeeded,
            # and strictly when the athlete explicitly opted in via `garmin_cleanup_old_courses`.
            self.cleanup_past_garmin_courses(athlete, before_date=scheduled_date)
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
        if (
            not existing
            or abs(existing["target_distance_m"] - w.estimated_distance_m) > max(400.0, w.estimated_distance_m * 0.12)
        ):
            routes = self.generate_for_workout(athlete_id, scheduled_date, count=3)
            existing = routes[0] if routes else None
        if existing and athlete.preferences.rungo_auto_push:
            if self.is_rungo_enabled_for(athlete) and not existing.get("rungo_url"):
                existing = self.push_route(athlete_id, scheduled_date, exporter_key="rungo", route_id=existing["route_id"])
            if self.is_garmin_enabled_for(athlete) and not existing.get("garmin_course_url"):
                try:
                    existing = self.push_route(athlete_id, scheduled_date, exporter_key="garmin", route_id=existing["route_id"])
                except Exception:
                    pass
        return existing
