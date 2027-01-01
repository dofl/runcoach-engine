"""Sync logs, Garmin push bookkeeping, Web Push, coach chat and notifications repository."""

from __future__ import annotations

import logging
import sqlite3

from integrations.status import clean, elapsed_ms

logger = logging.getLogger(__name__)

SYNC_LOG_KEEP = 5000
_STATUS_COLUMNS = {"ok_at", "error_at", "error", "limited_since", "limited_until", "paused_until", "duration_ms", "note"}


class NotificationsMixin:
    def log_sync(
        self, component: str, status: str, message: str, athlete_id: str | None = None, duration_ms: int | None = None
    ) -> None:
        """Add one row to the action log. Never raises: logging must not break the action itself."""
        try:
            with self.connect() as conn:
                cur = conn.execute(
                    """
                    INSERT INTO sync_logs (athlete_id, component, status, message, duration_ms)
                    VALUES (?,?,?,?,?)
                    """,
                    (athlete_id, component, status, clean(message)[:1000], elapsed_ms() if duration_ms is None else duration_ms),
                )
                if cur.lastrowid and (int(cur.lastrowid) % 50 == 0):
                    conn.execute(
                        """
                        DELETE FROM sync_logs
                        WHERE id NOT IN (SELECT id FROM sync_logs ORDER BY id DESC LIMIT ?)
                           OR created_at < datetime('now', '-30 days')
                        """,
                        (SYNC_LOG_KEEP,),
                    )
        except sqlite3.Error as exc:
            logger.warning("Action %s not logged: %s", component, exc)

    def set_service_status(self, service: str, athlete_id: str = "", **fields: object) -> None:
        cols = [c for c in fields if c in _STATUS_COLUMNS]
        with self.connect() as conn:
            conn.execute(
                f"INSERT INTO service_status (service, athlete_id, {', '.join(cols)}) "
                f"VALUES (?,?,{','.join('?' * len(cols))}) ON CONFLICT(service, athlete_id) DO UPDATE SET "
                + ", ".join(f"{c} = excluded.{c}" for c in cols),
                (service, athlete_id, *(fields[c] for c in cols)),
            )

    def delete_service_status(self, service: str, athlete_id: str = "") -> None:
        with self.connect() as conn:
            conn.execute("DELETE FROM service_status WHERE service = ? AND athlete_id = ?", (service, athlete_id))

    def get_service_status(self, service: str, athlete_id: str = "") -> dict | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM service_status WHERE service = ? AND athlete_id = ?", (service, athlete_id)
            ).fetchone()
        return dict(row) if row else None

    def list_service_status(self) -> dict[tuple[str, str], dict]:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM service_status").fetchall()
        return {(r["service"], r["athlete_id"]): dict(r) for r in rows}

    def list_actions(self, limit: int = 50, problems_only: bool = False) -> list[dict]:
        where = "WHERE status IN ('error', 'fallback', 'warning') OR message LIKE '%beperkt ons%' " if problems_only else ""
        with self.connect() as conn:
            rows = conn.execute(f"SELECT * FROM sync_logs {where}ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    def get_garmin_pushes(self, athlete_id: str) -> dict[str, dict]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT scheduled_date, workout_id, digest, schedule_id FROM garmin_pushes WHERE athlete_id = ?",
                (athlete_id,),
            ).fetchall()
        return {
            r["scheduled_date"]: {
                "workout_id": r["workout_id"],
                "digest": r["digest"],
                "schedule_id": r["schedule_id"],
            }
            for r in rows
        }

    def set_garmin_push(
        self,
        athlete_id: str,
        scheduled_date: str,
        workout_id: str,
        digest: str,
        schedule_id: str = "",
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO garmin_pushes (athlete_id, scheduled_date, workout_id, digest, schedule_id)
                VALUES (?,?,?,?,?)
                ON CONFLICT(athlete_id, scheduled_date) DO UPDATE SET
                    workout_id=excluded.workout_id, digest=excluded.digest,
                    schedule_id=excluded.schedule_id, pushed_at=CURRENT_TIMESTAMP
                """,
                (athlete_id, scheduled_date, workout_id, digest, schedule_id),
            )

    def delete_garmin_push(self, athlete_id: str, scheduled_date: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "DELETE FROM garmin_pushes WHERE athlete_id = ? AND scheduled_date = ?",
                (athlete_id, scheduled_date),
            )

    def last_sync_log(self, athlete_id: str, component: str) -> dict | None:
        """Most recent sync_logs row for one athlete + component (e.g. 'watch_push'), or None."""
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM sync_logs WHERE athlete_id = ? AND component = ? ORDER BY id DESC LIMIT 1",
                (athlete_id, component),
            ).fetchone()
        return dict(row) if row else None

    def prune_sync_logs(self, keep_last: int = SYNC_LOG_KEEP, max_age_days: int = 30) -> int:
        with self.connect() as conn:
            cur = conn.execute(
                """
                DELETE FROM sync_logs
                WHERE id NOT IN (SELECT id FROM sync_logs ORDER BY id DESC LIMIT ?)
                   OR created_at < datetime('now', ?)
                """,
                (max(100, int(keep_last)), f"-{max(1, int(max_age_days))} days"),
            )
            return int(cur.rowcount or 0)

    def recent_sync_logs(self, limit: int = 20) -> list[dict]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM sync_logs ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]

    def upsert_push_subscription(
        self,
        athlete_id: str,
        endpoint: str,
        p256dh: str = "",
        auth: str = "",
        user_agent: str = "",
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO push_subscriptions (athlete_id, endpoint, p256dh, auth, user_agent)
                VALUES (?,?,?,?,?)
                ON CONFLICT(endpoint) DO UPDATE SET
                    athlete_id = excluded.athlete_id,
                    p256dh = excluded.p256dh,
                    auth = excluded.auth,
                    user_agent = excluded.user_agent
                """,
                (athlete_id, endpoint, p256dh, auth, user_agent[:200]),
            )

    def delete_push_subscription(self, endpoint: str) -> None:
        with self.connect() as conn:
            conn.execute("DELETE FROM push_subscriptions WHERE endpoint = ?", (endpoint,))

    def list_push_subscriptions(self, athlete_id: str) -> list[dict]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT id, athlete_id, endpoint, p256dh, auth, user_agent, created_at "
                "FROM push_subscriptions WHERE athlete_id = ? ORDER BY id DESC",
                (athlete_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def add_coach_message(self, athlete_id: str, role: str, content: str) -> int:
        with self.connect() as conn:
            cur = conn.execute(
                "INSERT INTO coach_messages (athlete_id, role, content) VALUES (?,?,?)",
                (athlete_id, role, content),
            )
            return int(cur.lastrowid or 0)

    def list_coach_messages(self, athlete_id: str, limit: int = 40) -> list[dict]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT id, role, content, created_at FROM coach_messages "
                "WHERE athlete_id = ? ORDER BY id DESC LIMIT ?",
                (athlete_id, limit),
            ).fetchall()
        return [dict(r) for r in reversed(rows)]

    def clear_coach_messages(self, athlete_id: str) -> None:
        with self.connect() as conn:
            conn.execute("DELETE FROM coach_messages WHERE athlete_id = ?", (athlete_id,))

    def add_notification(
        self,
        athlete_id: str,
        title: str,
        body: str,
        kind: str = "info",
        url: str = "/?tab=notifications",
    ) -> int:
        with self.connect() as conn:
            cur = conn.execute(
                "INSERT INTO app_notifications (athlete_id, kind, title, body, url) VALUES (?,?,?,?,?)",
                (athlete_id, kind, title, body, url),
            )
            return int(cur.lastrowid or 0)

    def list_notifications(self, athlete_id: str, limit: int = 25) -> list[dict]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT id, kind, title, body, url, is_read, created_at FROM app_notifications "
                "WHERE athlete_id = ? ORDER BY id DESC LIMIT ?",
                (athlete_id, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def mark_notifications_read(self, athlete_id: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE app_notifications SET is_read = 1 WHERE athlete_id = ? AND is_read = 0",
                (athlete_id,),
            )

    def count_unread_notifications(self, athlete_id: str) -> int:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM app_notifications WHERE athlete_id = ? AND is_read = 0",
                (athlete_id,),
            ).fetchone()
        return int(row["c"]) if row else 0
