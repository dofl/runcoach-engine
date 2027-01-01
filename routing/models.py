"""Domain models and exporter protocols for the RunCoach routing service."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from models import Athlete


@dataclass(frozen=True)
class StartLocation:
    lat: float
    lon: float
    name: str = "Start"


@dataclass
class GeneratedRoute:
    """A scored, turn-by-turn running loop ready for UI preview and export."""

    label: str
    compass_dir: str
    bearing_deg: float
    costing: str
    distance_m: float
    target_distance_m: float
    elevation_gain_m: float
    quality_score: float
    track: list[dict[str, float]]  # [{"Lat": ..., "Lon": ..., "Ele": ...}]
    waypoints: list[dict[str, Any]]
    encoded_path: str
    metrics: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RouteExportResult:
    """Result returned by a push-capable RouteExporter (e.g. RunGo)."""

    exporter_key: str
    external_id: str
    url: str
    extra: dict[str, Any] = field(default_factory=dict)
    warning: str = ""  # saved, but not everything arrived (e.g. not on the watch)


class RouteExporter(Protocol):
    """Pluggable export/push destination for generated running routes.

    File exporters (GPX, TCX) implement ``serialize(...)``; optional cloud/app
    exporters (such as RunGo for Apple Watch voice navigation) additionally set
    ``supports_push = True`` and implement ``push(...)`` and ``delete(...)``.
    """

    key: str
    label: str
    supports_push: bool
    file_extension: str
    content_type: str

    def is_available_for(self, athlete: Athlete) -> bool: ...

    def serialize(self, route: GeneratedRoute, name: str, description: str = "") -> bytes: ...

    def push(
        self,
        route: GeneratedRoute,
        name: str,
        *,
        location: str = "",
        description: str = "",
        athlete_id: str = "",
    ) -> RouteExportResult: ...

    def delete(self, external_id: str, *, athlete_id: str = "") -> bool: ...
