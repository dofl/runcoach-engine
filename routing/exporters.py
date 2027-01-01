"""Pluggable route exporters: universal GPX & TCX (Garmin/WorkOutDoors) + optional RunGo."""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable

import requests

from models import Athlete
from routing.geometry import cumulative_distances_m
from routing.models import GeneratedRoute, RouteExportResult

logger = logging.getLogger(__name__)

RUNGO_PARSE_URL = "https://parse.rungoapp.com/parse"
RUNGO_APP_ID = "yWtH23d6nLlIC13WwYaFMux2SIxARupJG1CHa25y"
RUNGO_JS_KEY = "PnPPWOPGHOYPHijtRwmZAEAf9SZi51TGhNjrT8fe"
RUNGO_ROUTE_BASE_URL = "https://routes.rungoapp.com/route"

_TCX_POINT_TYPES = {
    "left": "Left",
    "slight left": "Left",
    "sharp left": "Left",
    "right": "Right",
    "slight right": "Right",
    "sharp right": "Right",
    "straight": "Straight",
    "around": "Generic",
}

_TURN_NL = {
    "left": "Linksaf",
    "right": "Rechtsaf",
    "slight left": "Flauw links",
    "slight right": "Flauw rechts",
    "sharp left": "Scherp links",
    "sharp right": "Scherp rechts",
    "straight": "Rechtdoor",
    "around": "Omkeren",
}


class RouteExportError(RuntimeError):
    """Raised when an exporter fails to serialize or push a route."""


def build_gpx_xml(
    name: str,
    track: list[dict[str, float]],
    waypoints: list[dict[str, Any]] | None = None,
) -> str:
    """Serialize track (+ turn waypoints) to valid GPX 1.1 XML."""
    gpx = ET.Element(
        "gpx",
        {
            "version": "1.1",
            "creator": "RunCoach",
            "xmlns": "http://www.topografix.com/GPX/1/1",
        },
    )
    meta = ET.SubElement(gpx, "metadata")
    ET.SubElement(meta, "name").text = name

    for wp in (waypoints or []):
        if wp.get("type") != "turn":
            continue
        w_el = ET.SubElement(
            gpx,
            "wpt",
            {"lat": f"{float(wp['wLat']):.6f}", "lon": f"{float(wp['wLon']):.6f}"},
        )
        turn_lbl = str(wp.get("Turn") or "turn")
        street = str(wp.get("Street1") or "")
        ET.SubElement(w_el, "name").text = f"{turn_lbl} {street}".strip()
        if wp.get("joint_split"):
            ET.SubElement(w_el, "desc").text = "Splitsing samenloop: start solo vervolg"

    trk = ET.SubElement(gpx, "trk")
    ET.SubElement(trk, "name").text = name
    seg = ET.SubElement(trk, "trkseg")
    for pt in track:
        tp = ET.SubElement(
            seg,
            "trkpt",
            {"lat": f"{float(pt['Lat']):.6f}", "lon": f"{float(pt['Lon']):.6f}"},
        )
        if pt.get("Ele") is not None:
            ET.SubElement(tp, "ele").text = f"{float(pt['Ele']):.1f}"

    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(gpx, encoding="unicode")


def build_tcx_xml(
    name: str,
    track: list[dict[str, float]],
    waypoints: list[dict[str, Any]] | None = None,
    pace_sec_per_km: float = 360.0,
) -> str:
    """Serialize track + embedded turn-by-turn <CoursePoint> cues to Garmin TCX Course XML.

    Ideal for Garmin Connect (Forerunner/Fenix) and Apple Watch apps like WorkOutDoors
    that read native CoursePoints for spoken turn-by-turn navigation.
    """
    ns = "http://www.garmin.com/xmlschemas/TrainingCenterDatabase/v2"
    root = ET.Element("TrainingCenterDatabase", {"xmlns": ns})
    courses = ET.SubElement(root, "Courses")
    course = ET.SubElement(courses, "Course")
    ET.SubElement(course, "Name").text = name[:48]

    pts = [(float(p["Lat"]), float(p["Lon"])) for p in track]
    cum = cumulative_distances_m(pts)
    total_m = cum[-1] if cum else 0.0
    t0 = datetime(2026, 1, 1, 8, 0, 0, tzinfo=timezone.utc)
    speed_mps = 1000.0 / max(180.0, float(pace_sec_per_km))

    lap = ET.SubElement(course, "Lap")
    ET.SubElement(lap, "TotalTimeSeconds").text = f"{total_m / speed_mps:.1f}"
    ET.SubElement(lap, "DistanceMeters").text = f"{total_m:.1f}"
    if track:
        bp = ET.SubElement(lap, "BeginPosition")
        ET.SubElement(bp, "LatitudeDegrees").text = f"{float(track[0]['Lat']):.6f}"
        ET.SubElement(bp, "LongitudeDegrees").text = f"{float(track[0]['Lon']):.6f}"
        ep = ET.SubElement(lap, "EndPosition")
        ET.SubElement(ep, "LatitudeDegrees").text = f"{float(track[-1]['Lat']):.6f}"
        ET.SubElement(ep, "LongitudeDegrees").text = f"{float(track[-1]['Lon']):.6f}"
    ET.SubElement(lap, "Intensity").text = "Active"

    trk_el = ET.SubElement(course, "Track")
    for i, pt in enumerate(track):
        tp = ET.SubElement(trk_el, "Trackpoint")
        dt = t0 + timedelta(seconds=cum[i] / speed_mps)
        ET.SubElement(tp, "Time").text = dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        pos = ET.SubElement(tp, "Position")
        ET.SubElement(pos, "LatitudeDegrees").text = f"{float(pt['Lat']):.6f}"
        ET.SubElement(pos, "LongitudeDegrees").text = f"{float(pt['Lon']):.6f}"
        if pt.get("Ele") is not None:
            ET.SubElement(tp, "AltitudeMeters").text = f"{float(pt['Ele']):.1f}"
        ET.SubElement(tp, "DistanceMeters").text = f"{cum[i]:.1f}"

    for wp in (waypoints or []):
        if wp.get("type") != "turn":
            continue
        turn_raw = str(wp.get("Turn") or "").lower()
        turn_nl = _TURN_NL.get(turn_raw, "Afslag")
        street = str(wp.get("Street1") or "").strip()
        dist_here = float(wp.get("dist") or 0.0)
        dt = t0 + timedelta(seconds=dist_here / speed_mps)
        cp = ET.SubElement(course, "CoursePoint")
        if wp.get("joint_split"):
            cp_name = f"Solo {turn_nl}"[:20]
            cp_notes = f"Splitsing samenloop: {turn_nl} {street}".strip()
        else:
            cp_name = (f"{turn_nl} {street}" if street else turn_nl)[:20]
            cp_notes = f"{turn_nl} {street}".strip()
        ET.SubElement(cp, "Name").text = cp_name
        ET.SubElement(cp, "Time").text = dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        pos = ET.SubElement(cp, "Position")
        ET.SubElement(pos, "LatitudeDegrees").text = f"{float(wp['wLat']):.6f}"
        ET.SubElement(pos, "LongitudeDegrees").text = f"{float(wp['wLon']):.6f}"
        ET.SubElement(cp, "PointType").text = _TCX_POINT_TYPES.get(turn_raw, "Generic")
        ET.SubElement(cp, "Notes").text = cp_notes

    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode")


class GpxExporter:
    """Universal GPX 1.1 file exporter (always available for every watch platform)."""

    key = "gpx"
    label = "GPX"
    supports_push = False
    file_extension = "gpx"
    content_type = "application/gpx+xml; charset=utf-8"

    def is_available_for(self, athlete: Athlete) -> bool:
        return True

    def serialize(self, route: GeneratedRoute, name: str, description: str = "") -> bytes:
        return build_gpx_xml(name, route.track, route.waypoints).encode("utf-8")

    def push(
        self,
        route: GeneratedRoute,
        name: str,
        *,
        location: str = "",
        description: str = "",
        athlete_id: str = "",
    ) -> RouteExportResult:
        raise RouteExportError("GPX ondersteunt alleen bestandsdownload.")

    def delete(self, external_id: str, *, athlete_id: str = "") -> bool:
        return False


class TcxExporter:
    """Garmin Course / WorkOutDoors TCX exporter with embedded turn-by-turn CoursePoints."""

    key = "tcx"
    label = "TCX Course"
    supports_push = False
    file_extension = "tcx"
    content_type = "application/vnd.garmin.tcx+xml; charset=utf-8"

    def is_available_for(self, athlete: Athlete) -> bool:
        return True

    def serialize(self, route: GeneratedRoute, name: str, description: str = "") -> bytes:
        return build_tcx_xml(name, route.track, route.waypoints).encode("utf-8")

    def push(
        self,
        route: GeneratedRoute,
        name: str,
        *,
        location: str = "",
        description: str = "",
        athlete_id: str = "",
    ) -> RouteExportResult:
        raise RouteExportError("TCX ondersteunt alleen bestandsdownload.")

    def delete(self, external_id: str, *, athlete_id: str = "") -> bool:
        return False


class RunGoExporter:
    """Optional RunGo Parse REST exporter (primarily for Apple Watch voice navigation).

    Supports both a default account (RUNCOACH_RUNGO_EMAIL / RUNCOACH_RUNGO_PASSWORD)
    and per-athlete accounts (RUNCOACH_RUNGO_EMAIL_<ATHLETE_ID> /
    RUNCOACH_RUNGO_PASSWORD_<ATHLETE_ID>). Active for an athlete only when valid
    credentials exist for that athlete AND ``athlete.preferences.rungo_enabled`` is True.
    """

    key = "rungo"
    label = "RunGo"
    supports_push = True
    file_extension = "json"
    content_type = "application/json; charset=utf-8"

    def __init__(
        self,
        email: str = "",
        password: str = "",
        timeout: int = 20,
        accounts: dict[str, tuple[str, str]] | None = None,
    ) -> None:
        self.email = (email or os.environ.get("RUNCOACH_RUNGO_EMAIL") or "").strip()
        self.password = (password or os.environ.get("RUNCOACH_RUNGO_PASSWORD") or "").strip()
        self.accounts: dict[str, tuple[str, str]] = {
            k.strip().lower(): ((v[0] or "").strip(), (v[1] or "").strip())
            for k, v in (accounts or {}).items()
            if k.strip()
        }
        self.timeout = timeout
        self._lock = threading.Lock()
        self._sessions: dict[str, tuple[str, str]] = {}

    def credentials_for(self, athlete_id: str = "") -> tuple[str, str]:
        aid = (athlete_id or "").strip().lower()
        if aid and aid in self.accounts:
            em, pw = self.accounts[aid]
            return (em or self.email, pw or self.password)
        return (self.email, self.password)

    def configured_for(self, athlete_id: str = "") -> bool:
        em, pw = self.credentials_for(athlete_id)
        return bool(em and pw)

    @property
    def configured(self) -> bool:
        if self.email and self.password:
            return True
        return any(
            bool((em or self.email) and (pw or self.password))
            for em, pw in self.accounts.values()
        )

    def is_available_for(self, athlete: Athlete) -> bool:
        return self.configured_for(athlete.athlete_id) and bool(athlete.preferences.rungo_enabled)

    @staticmethod
    def build_native_json(route: GeneratedRoute, name: str, description: str = "") -> dict[str, Any]:
        elevs = [float(p.get("Ele", 0.0)) for p in route.track] or [0.0]
        wp_dist = (
            float(route.waypoints[-1].get("dist", route.distance_m))
            if route.waypoints
            else float(route.distance_m)
        )
        return {
            "meta": {
                "rating": 1,
                "description": description,
                "active": True,
                "hillrate": 1 if route.elevation_gain_m < 60 else 2,
                "elevation": round(sum(elevs) / len(elevs), 2),
                "terrainrate": 1 if route.metrics.get("paved_pct", 100.0) >= 85.0 else 2,
                "routeAltered": True,
                "tags": {},
                "runtype": "blank",
                "distance": round(wp_dist, 2),
                "name": name,
                "cost": "free",
            },
            "track": route.track,
            "waypoints": route.waypoints,
            "poi": [],
        }

    def serialize(self, route: GeneratedRoute, name: str, description: str = "") -> bytes:
        return json.dumps(self.build_native_json(route, name, description), separators=(",", ":")).encode("utf-8")

    def _base_headers(
        self,
        content_type: str = "application/json",
        session_token: str = "",
    ) -> dict[str, str]:
        h = {
            "X-Parse-Application-Id": RUNGO_APP_ID,
            "X-Parse-Javascript-Key": RUNGO_JS_KEY,
            "Content-Type": content_type,
        }
        if session_token:
            h["X-Parse-Session-Token"] = session_token
        return h

    def login(self, force: bool = False, athlete_id: str = "") -> tuple[str, str]:
        email, password = self.credentials_for(athlete_id)
        if not email or not password:
            raise RouteExportError("RunGo credentials niet geconfigureerd (RUNCOACH_RUNGO_EMAIL/PASSWORD).")
        cache_key = email.lower()
        with self._lock:
            cached = self._sessions.get(cache_key)
            if cached and not force:
                return cached
            resp = requests.post(
                f"{RUNGO_PARSE_URL}/login",
                headers=self._base_headers(),
                json={"username": email, "password": password},
                timeout=self.timeout,
            )
            if resp.status_code != 200:
                raise RouteExportError(f"RunGo login mislukt (HTTP {resp.status_code}): {resp.text[:200]}")
            data = resp.json()
            uid = str(data.get("objectId") or "")
            tok = str(data.get("sessionToken") or "")
            if not uid or not tok:
                raise RouteExportError("RunGo login gaf geen geldig userId/sessionToken terug.")
            self._sessions[cache_key] = (uid, tok)
            return uid, tok

    def _request_with_reauth(
        self,
        method: str,
        path: str,
        *,
        athlete_id: str = "",
        content_type: str = "application/json",
        json_body: dict[str, Any] | None = None,
        data: bytes | None = None,
        params: dict[str, Any] | None = None,
    ) -> requests.Response:
        _, tok = self.login(force=False, athlete_id=athlete_id)
        url = f"{RUNGO_PARSE_URL}{path}"
        resp = requests.request(
            method,
            url,
            headers=self._base_headers(content_type=content_type, session_token=tok),
            json=json_body,
            data=data,
            params=params,
            timeout=self.timeout,
        )
        if resp.status_code in (400, 401, 403) and '"code":209' in resp.text:
            _, tok = self.login(force=True, athlete_id=athlete_id)
            resp = requests.request(
                method,
                url,
                headers=self._base_headers(content_type=content_type, session_token=tok),
                json=json_body,
                data=data,
                params=params,
                timeout=self.timeout,
            )
        return resp

    def list_routes(self, limit: int = 20, athlete_id: str = "", skip: int = 0) -> list[dict[str, Any]]:
        uid, _ = self.login(athlete_id=athlete_id)
        params: dict[str, Any] = {"where": json.dumps({"creator": uid}), "order": "-createdAt", "limit": limit}
        if skip:
            params["skip"] = skip
        resp = self._request_with_reauth(
            "GET",
            "/classes/Route",
            athlete_id=athlete_id,
            params=params,
        )
        if resp.status_code != 200:
            raise RouteExportError(f"RunGo routes ophalen mislukt ({resp.status_code}): {resp.text[:200]}")
        return resp.json().get("results") or []

    def push(
        self,
        route: GeneratedRoute,
        name: str,
        *,
        location: str = "",
        description: str = "",
        athlete_id: str = "",
    ) -> RouteExportResult:
        if not route.track:
            raise RouteExportError("Route heeft geen GPS-punten.")
        uid, _ = self.login(athlete_id=athlete_id)

        safe_slug = re.sub(r"[^0-9A-Za-z_.-]+", "", re.sub(r"\W+", "_", name)).strip("_") or "runcoach_route"
        safe_slug = safe_slug[:48]

        rungo_json = self.build_native_json(route, name=name, description=description)
        r_jf = self._request_with_reauth(
            "POST",
            f"/files/{safe_slug}.json",
            athlete_id=athlete_id,
            content_type="text/plain",
            data=json.dumps(rungo_json, separators=(",", ":")).encode("utf-8"),
        )
        if r_jf.status_code not in (200, 201):
            raise RouteExportError(f"RunGo JSON upload mislukt ({r_jf.status_code}): {r_jf.text[:200]}")
        jf_obj = r_jf.json()

        today_iso = date.today().isoformat()
        gpx_bytes = build_gpx_xml(name, route.track, route.waypoints).encode("utf-8")
        r_gf = self._request_with_reauth(
            "POST",
            f"/files/{today_iso}_{safe_slug}.gpx",
            athlete_id=athlete_id,
            content_type="text/plain",
            data=gpx_bytes,
        )
        if r_gf.status_code not in (200, 201):
            raise RouteExportError(f"RunGo GPX upload mislukt ({r_gf.status_code}): {r_gf.text[:200]}")
        gf_obj = r_gf.json()

        start_pt = route.track[0]
        route_dist = int(round(float(rungo_json["meta"].get("distance", route.distance_m))))
        payload = {
            "name": name,
            "distance": route_dist,
            "start": {
                "__type": "GeoPoint",
                "latitude": float(start_pt["Lat"]),
                "longitude": float(start_pt["Lon"]),
            },
            "location": location or "",
            "description": description or "",
            "runtype": "user",
            "active": False,
            "cost": "free",
            "icons": ["ea"],
            "creator": uid,
            "jsonVersion": 2,
            "encodedPath": route.encoded_path,
            "jsonFile": {"__type": "File", "name": jf_obj["name"], "url": jf_obj["url"]},
            "origFile": {"__type": "File", "name": gf_obj["name"], "url": gf_obj["url"]},
            "ACL": {
                "*": {"read": True},
                "role:Admin": {"write": True},
                "role:Contributor": {"write": True},
                "role:Subscriber": {"read": True},
                uid: {"write": True},
            },
        }
        r_cr = self._request_with_reauth("POST", "/classes/Route", athlete_id=athlete_id, json_body=payload)
        if r_cr.status_code not in (200, 201):
            raise RouteExportError(f"RunGo Route opslaan mislukt ({r_cr.status_code}): {r_cr.text[:200]}")
        oid = str(r_cr.json().get("objectId") or "")
        if not oid:
            raise RouteExportError("RunGo Route gaf geen objectId terug.")
        return RouteExportResult(
            exporter_key=self.key,
            external_id=oid,
            url=f"{RUNGO_ROUTE_BASE_URL}/{oid}",
            extra={"json_url": str(jf_obj.get("url") or ""), "gpx_url": str(gf_obj.get("url") or "")},
        )

    def delete(self, external_id: str, *, athlete_id: str = "") -> bool:
        if not external_id:
            return False
        resp = self._request_with_reauth("DELETE", f"/classes/Route/{external_id}", athlete_id=athlete_id)
        if resp.status_code == 429:
            raise RouteExportError(f"RunGo route verwijderen mislukt (429): {resp.text[:200]}")
        return resp.status_code in (200, 204, 404)


class GarminCourseExporter:
    """Optional Garmin Connect Course exporter (sends routes directly to Garmin watches).

    Active for an athlete when ``athlete.watch_platform == "garmin"``, the optional
    ``garminconnect`` package is installed, and the athlete has completed the one-time
    Garmin Connect login under Instellingen -> Garmin Connect.
    """

    key = "garmin"
    label = "Garmin Connect"
    supports_push = True
    file_extension = "tcx"
    content_type = "application/vnd.garmin.tcx+xml; charset=utf-8"

    def __init__(self, garmin_client: Any = None, db: Any = None) -> None:
        self._garmin = garmin_client
        self._db = db

    def is_available_for(self, athlete: Athlete) -> bool:
        if not self._garmin or athlete.watch_platform != "garmin":
            return False
        return bool(self._garmin.push_library_available() and self._garmin.push_configured(athlete))

    def serialize(self, route: GeneratedRoute, name: str, description: str = "") -> bytes:
        return build_tcx_xml(name, route.track, route.waypoints).encode("utf-8")

    def push(
        self,
        route: GeneratedRoute,
        name: str,
        *,
        location: str = "",
        description: str = "",
        athlete_id: str = "",
    ) -> RouteExportResult:
        if not self._garmin or not self._db:
            raise RouteExportError("Garmin Connect exporter is niet geconfigureerd.")
        athlete = self._db.get_athlete(athlete_id) if athlete_id else None
        if not athlete:
            raise RouteExportError(f"Onbekende atleet: {athlete_id}")
        try:
            uploaded = self._garmin.upload_course(athlete, name=name, track=route.track)
        except Exception as exc:
            raise RouteExportError(str(exc)) from exc
        cid, url = uploaded
        return RouteExportResult(
            exporter_key=self.key, external_id=cid, url=url, warning=getattr(uploaded, "warning", "")
        )

    def delete(self, external_id: str, *, athlete_id: str = "") -> bool:
        if not external_id or not self._garmin or not self._db or not athlete_id:
            return False
        athlete = self._db.get_athlete(athlete_id)
        if not athlete:
            return False
        return bool(self._garmin.delete_course(athlete, external_id))

    def delete_unneeded(
        self,
        athlete: Athlete,
        judge: Callable[[set[str]], Callable[[str, str], bool]],
        on_deleted: Callable[[str, str], None],
    ) -> int:
        if not self._garmin:
            return 0
        return self._garmin.delete_unneeded_courses(athlete, judge, on_deleted)

    def delete_stale(
        self, athlete: Athlete, name_prefix: str, keep_ids: set[str], before_id: str, hands_off: set[str]
    ) -> list[str]:
        if not self._garmin:
            return []
        return self._garmin.delete_stale_courses(athlete, name_prefix, keep_ids, before_id, hands_off)
