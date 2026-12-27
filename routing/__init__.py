"""Modular automated running route service & pluggable exporter layer."""

from __future__ import annotations

from routing.exporters import (
    GarminCourseExporter,
    GpxExporter,
    RouteExportError,
    RunGoExporter,
    TcxExporter,
    build_gpx_xml,
    build_tcx_xml,
)
from routing.geometry import (
    compass_label_nl,
    compute_geometry_metrics,
    cumulative_distances_m,
    decode_polyline6,
    encode_polyline5,
    haversine_m,
    initial_bearing_deg,
    offset_latlon,
    resample_track,
    signed_turn_angle_deg,
)
from routing.models import GeneratedRoute, RouteExporter, RouteExportResult, StartLocation
from routing.scoring import count_zigzag_clusters, score_candidate
from routing.service import RouteService
from routing.valhalla import DEFAULT_VALHALLA_URL, ValhallaRouter, build_turn_waypoints

__all__ = [
    "DEFAULT_VALHALLA_URL",
    "GarminCourseExporter",
    "GeneratedRoute",
    "GpxExporter",
    "RouteExportError",
    "RouteExporter",
    "RouteExportResult",
    "RouteService",
    "RunGoExporter",
    "StartLocation",
    "TcxExporter",
    "ValhallaRouter",
    "build_gpx_xml",
    "build_tcx_xml",
    "build_turn_waypoints",
    "compass_label_nl",
    "compute_geometry_metrics",
    "count_zigzag_clusters",
    "cumulative_distances_m",
    "decode_polyline6",
    "encode_polyline5",
    "haversine_m",
    "initial_bearing_deg",
    "offset_latlon",
    "resample_track",
    "score_candidate",
    "signed_turn_angle_deg",
]
