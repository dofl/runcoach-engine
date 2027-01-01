"""Workout route candidates, selected routes, favorites & RunGo sync repository."""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import date
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from routing.models import GeneratedRoute


class RoutesMixin:
    def _row_to_route_dict(self, r: sqlite3.Row) -> dict[str, Any]:
        return {
            "route_id": r["route_id"],
            "athlete_id": r["athlete_id"],
            "scheduled_date": r["scheduled_date"],
            "option_index": int(r["option_index"]),
            "label": r["label"],
            "compass_dir": r["compass_dir"] or "",
            "bearing_deg": float(r["bearing_deg"]),
            "costing": r["costing"] or "pedestrian",
            "distance_m": float(r["distance_m"]),
            "target_distance_m": float(r["target_distance_m"]),
            "elevation_gain_m": float(r["elevation_gain_m"]),
            "quality_score": float(r["quality_score"]),
            "start_lat": float(r["start_lat"]),
            "start_lon": float(r["start_lon"]),
            "start_name": r["start_name"] or "",
            "track": json.loads(r["track_json"]) if r["track_json"] else [],
            "waypoints": json.loads(r["waypoints_json"]) if r["waypoints_json"] else [],
            "encoded_path": r["encoded_path"] or "",
            "metrics": json.loads(r["metrics_json"]) if r["metrics_json"] else {},
            "rungo_route_id": r["rungo_route_id"] or "",
            "rungo_url": r["rungo_url"] or "",
            "garmin_course_id": r["garmin_course_id"] or "" if "garmin_course_id" in r.keys() else "",
            "garmin_course_url": r["garmin_course_url"] or "" if "garmin_course_url" in r.keys() else "",
            "is_selected": bool(r["is_selected"]),
            "is_favorite": bool(r["is_favorite"]),
            "created_at": r["created_at"],
        }

    def replace_workout_routes(
        self,
        athlete_id: str,
        scheduled_date: date,
        routes: list[GeneratedRoute],
        start_lat: float,
        start_lon: float,
        start_name: str = "",
    ) -> list[dict[str, Any]]:
        """Replace non-favorite generated candidates for (athlete_id, scheduled_date)."""
        d_iso = scheduled_date.isoformat()
        with self.connect() as conn:
            # Preserve any previously uploaded RunGo IDs for cleanup by caller if needed
            conn.execute(
                """
                DELETE FROM workout_routes
                WHERE athlete_id = ? AND scheduled_date = ? AND is_favorite = 0
                """,
                (athlete_id, d_iso),
            )
            # Clear is_selected on any surviving favorites so exactly one route is selected
            if routes:
                conn.execute(
                    """
                    UPDATE workout_routes SET is_selected = 0
                    WHERE athlete_id = ? AND scheduled_date = ?
                    """,
                    (athlete_id, d_iso),
                )
            created_ids: list[str] = []
            for idx, rt in enumerate(routes):
                rid = f"rt-{uuid.uuid4().hex[:10]}"
                created_ids.append(rid)
                conn.execute(
                    """
                    INSERT INTO workout_routes (
                        route_id, athlete_id, scheduled_date, option_index, label,
                        compass_dir, bearing_deg, costing, distance_m, target_distance_m,
                        elevation_gain_m, quality_score, start_lat, start_lon, start_name,
                        track_json, waypoints_json, encoded_path, metrics_json,
                        rungo_route_id, rungo_url, is_selected, is_favorite
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, '', '', ?, 0)
                    """,
                    (
                        rid,
                        athlete_id,
                        d_iso,
                        idx,
                        rt.label,
                        rt.compass_dir,
                        float(rt.bearing_deg),
                        rt.costing,
                        float(rt.distance_m),
                        float(rt.target_distance_m),
                        float(rt.elevation_gain_m),
                        float(rt.quality_score),
                        float(start_lat),
                        float(start_lon),
                        start_name,
                        json.dumps(rt.track, separators=(",", ":")),
                        json.dumps(rt.waypoints, separators=(",", ":")),
                        rt.encoded_path,
                        json.dumps(rt.metrics, separators=(",", ":")),
                        1 if idx == 0 else 0,
                    ),
                )
        return self.list_workout_routes(athlete_id, scheduled_date)

    def list_workout_routes(self, athlete_id: str, scheduled_date: date) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM workout_routes
                WHERE athlete_id = ? AND scheduled_date = ?
                ORDER BY is_selected DESC, option_index ASC, created_at DESC
                """,
                (athlete_id, scheduled_date.isoformat()),
            ).fetchall()
        return [self._row_to_route_dict(r) for r in rows]

    def get_workout_route(self, route_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM workout_routes WHERE route_id = ?",
                (route_id,),
            ).fetchone()
        return self._row_to_route_dict(row) if row else None

    def get_selected_workout_route(self, athlete_id: str, scheduled_date: date) -> dict[str, Any] | None:
        routes = self.list_workout_routes(athlete_id, scheduled_date)
        if not routes:
            return None
        for r in routes:
            if r["is_selected"]:
                return r
        return routes[0]

    def select_workout_route(self, athlete_id: str, scheduled_date: date, route_id: str) -> dict[str, Any] | None:
        d_iso = scheduled_date.isoformat()
        with self.connect() as conn:
            conn.execute(
                "UPDATE workout_routes SET is_selected = 0 WHERE athlete_id = ? AND scheduled_date = ?",
                (athlete_id, d_iso),
            )
            conn.execute(
                "UPDATE workout_routes SET is_selected = 1 WHERE athlete_id = ? AND scheduled_date = ? AND route_id = ?",
                (athlete_id, d_iso, route_id),
            )
        return self.get_workout_route(route_id)

    def set_workout_route_rungo(self, route_id: str, rungo_route_id: str, rungo_url: str) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE workout_routes
                SET rungo_route_id = ?, rungo_url = ?, is_selected = 1
                WHERE route_id = ?
                """,
                (rungo_route_id, rungo_url, route_id),
            )

    def set_workout_route_garmin(self, route_id: str, garmin_course_id: str, garmin_course_url: str) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE workout_routes
                SET garmin_course_id = ?, garmin_course_url = ?, is_selected = 1
                WHERE route_id = ?
                """,
                (garmin_course_id, garmin_course_url, route_id),
            )

    def clear_workout_route_garmin(self, route_id: str) -> None:
        """Clear stored Garmin course metadata without altering route selection state."""
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE workout_routes
                SET garmin_course_id = '', garmin_course_url = ''
                WHERE route_id = ?
                """,
                (route_id,),
            )

    def update_workout_route_metrics(self, route_id: str, metrics: dict[str, Any]) -> None:
        """Update the stored JSON metrics blob for an existing workout route."""
        with self.connect() as conn:
            conn.execute(
                "UPDATE workout_routes SET metrics_json = ? WHERE route_id = ?",
                (json.dumps(metrics, separators=(",", ":")), route_id),
            )

    def delete_non_favorite_workout_routes(self, athlete_id: str, scheduled_date: date) -> int:
        """Delete non-favorite generated route candidates for `(athlete_id, scheduled_date)`."""
        with self.connect() as conn:
            cur = conn.execute(
                """
                DELETE FROM workout_routes
                WHERE athlete_id = ? AND scheduled_date = ? AND is_favorite = 0
                """,
                (athlete_id, scheduled_date.isoformat()),
            )
            return int(cur.rowcount or 0)

    def list_garmin_course_ids(self, athlete_id: str | None = None) -> set[str]:
        """Every Garmin course a stored route (of one runner, or of any) still points to."""
        sql = "SELECT garmin_course_id FROM workout_routes WHERE garmin_course_id != ''"
        with self.connect() as conn:
            if athlete_id is None:
                rows = conn.execute(sql).fetchall()
            else:
                rows = conn.execute(f"{sql} AND athlete_id = ?", (athlete_id,)).fetchall()
        return {str(r["garmin_course_id"]) for r in rows}

    def list_favorite_garmin_course_ids(self) -> set[str]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT garmin_course_id FROM workout_routes WHERE is_favorite = 1 AND garmin_course_id != ''"
            ).fetchall()
        return {str(r["garmin_course_id"]) for r in rows}

    def forget_garmin_course(self, garmin_course_id: str) -> None:
        """A course that no longer exists on Garmin Connect: no stored route may point to it."""
        with self.connect() as conn:
            conn.execute(
                "UPDATE workout_routes SET garmin_course_id = '', garmin_course_url = '' WHERE garmin_course_id = ?",
                (garmin_course_id,),
            )

    def list_rungo_route_ids(self, athlete_id: str | None = None) -> set[str]:
        """Every RunGo route a stored route (of one runner, or of any) still points to."""
        sql = "SELECT rungo_route_id FROM workout_routes WHERE rungo_route_id != ''"
        with self.connect() as conn:
            if athlete_id is None:
                rows = conn.execute(sql).fetchall()
            else:
                rows = conn.execute(f"{sql} AND athlete_id = ?", (athlete_id,)).fetchall()
        return {str(r["rungo_route_id"]) for r in rows}

    def list_favorite_rungo_route_ids(self) -> set[str]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT rungo_route_id FROM workout_routes WHERE is_favorite = 1 AND rungo_route_id != ''"
            ).fetchall()
        return {str(r["rungo_route_id"]) for r in rows}

    def forget_rungo_route(self, rungo_route_id: str) -> None:
        """A route that no longer exists in RunGo: no stored route may point to it (selection stays)."""
        with self.connect() as conn:
            conn.execute(
                "UPDATE workout_routes SET rungo_route_id = '', rungo_url = '' WHERE rungo_route_id = ?",
                (rungo_route_id,),
            )

    def toggle_workout_route_favorite(self, route_id: str) -> bool:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT is_favorite FROM workout_routes WHERE route_id = ?",
                (route_id,),
            ).fetchone()
            if not row:
                return False
            new_val = 0 if row["is_favorite"] else 1
            conn.execute(
                "UPDATE workout_routes SET is_favorite = ? WHERE route_id = ?",
                (new_val, route_id),
            )
            return bool(new_val)

    def list_recent_route_bearings(self, athlete_id: str, limit: int = 5) -> list[float]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT bearing_deg FROM workout_routes
                WHERE athlete_id = ? AND is_selected = 1
                ORDER BY scheduled_date DESC, created_at DESC
                LIMIT ?
                """,
                (athlete_id, limit),
            ).fetchall()
        return [float(r["bearing_deg"]) for r in rows]

    def list_recent_selected_paths(
        self,
        athlete_id: str,
        *,
        exclude_date: date | None = None,
        limit: int = 4,
    ) -> list[str]:
        """Return recent selected `encoded_path` strings (for track-level route novelty)."""
        with self.connect() as conn:
            if exclude_date is not None:
                rows = conn.execute(
                    """
                    SELECT encoded_path FROM workout_routes
                    WHERE athlete_id = ? AND is_selected = 1
                      AND scheduled_date != ? AND encoded_path != ''
                    ORDER BY scheduled_date DESC, created_at DESC
                    LIMIT ?
                    """,
                    (athlete_id, exclude_date.isoformat(), limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT encoded_path FROM workout_routes
                    WHERE athlete_id = ? AND is_selected = 1 AND encoded_path != ''
                    ORDER BY scheduled_date DESC, created_at DESC
                    LIMIT ?
                    """,
                    (athlete_id, limit),
                ).fetchall()
        return [str(r["encoded_path"]) for r in rows if r["encoded_path"]]

    def list_favorite_routes(self, athlete_id: str, limit: int = 12) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM workout_routes
                WHERE athlete_id = ? AND is_favorite = 1
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (athlete_id, limit),
            ).fetchall()
        return [self._row_to_route_dict(r) for r in rows]

    # --- GPS history of past runs (input for the local route planner) ---

    def save_run_track(self, athlete_id: str, external_id: str, run_date: date, path: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO run_tracks (athlete_id, external_id, run_date, path) VALUES (?,?,?,?)",
                (athlete_id, external_id, run_date.isoformat(), path),
            )

    def list_run_track_ids(self, athlete_id: str) -> set[str]:
        with self.connect() as conn:
            rows = conn.execute("SELECT external_id FROM run_tracks WHERE athlete_id = ?", (athlete_id,)).fetchall()
        return {r["external_id"] for r in rows}

    def list_run_tracks(self, athlete_id: str) -> list[tuple[date, str]]:
        """(run date, Polyline5) of every run with GPS."""
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT run_date, path FROM run_tracks WHERE athlete_id = ? AND path != '' ORDER BY run_date",
                (athlete_id,),
            ).fetchall()
        return [(date.fromisoformat(r["run_date"]), r["path"]) for r in rows]

    def delete_run_tracks(self, athlete_id: str) -> int:
        with self.connect() as conn:
            return int(conn.execute("DELETE FROM run_tracks WHERE athlete_id = ?", (athlete_id,)).rowcount or 0)

    def list_selected_route_paths(
        self, athlete_id: str, start_date: date, end_date: date, exclude_date: date
    ) -> list[tuple[date, str]]:
        """(date, Polyline5) of the routes chosen for other days in a period."""
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT scheduled_date, encoded_path FROM workout_routes
                WHERE athlete_id = ? AND is_selected = 1 AND encoded_path != ''
                  AND scheduled_date BETWEEN ? AND ? AND scheduled_date != ?
                """,
                (athlete_id, start_date.isoformat(), end_date.isoformat(), exclude_date.isoformat()),
            ).fetchall()
        return [(date.fromisoformat(r["scheduled_date"]), r["encoded_path"]) for r in rows]
