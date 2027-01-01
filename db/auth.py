"""Web user accounts and session persistence repository."""

from __future__ import annotations

import secrets
import time
import unicodedata

from db.base import hash_password, verify_password

TEMPORARY_PASSWORD_DAYS = 7
# A password from the admin is only valid for a while. updated_at is when it was given: every other change of it
# also changes password_state.
_EXPIRED = f"(password_state = 'temporary' AND updated_at <= datetime('now', '-{TEMPORARY_PASSWORD_DAYS} days'))"


def temporary_password() -> str:
    """65 random bits, easy to type: lower case, no look-alikes, and no vowels so it never spells a word."""
    return "-".join("".join(secrets.choice("bcdfghjkmnpqrstvwxyz") for _ in range(5)) for _ in range(3))


def name_key(name: str) -> str:
    """How a name is compared: capitals, extra spaces and the way an accent is typed make no difference."""
    return " ".join(unicodedata.normalize("NFKC", name).split()).casefold()


class AuthMixin:
    def upsert_user(
        self, username: str, athlete_id: str, password: str, is_admin: bool = False
    ) -> None:
        uname = username.strip().lower()
        pw_hash = hash_password(password)
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO users (username, athlete_id, password_hash, is_admin, updated_at)
                VALUES (?,?,?,?,CURRENT_TIMESTAMP)
                ON CONFLICT(username) DO UPDATE SET
                    athlete_id=excluded.athlete_id,
                    password_hash=excluded.password_hash,
                    is_admin=excluded.is_admin,
                    password_state='own',
                    updated_at=CURRENT_TIMESTAMP
                """,
                (uname, athlete_id, pw_hash, int(is_admin)),
            )

    def get_user(self, username: str) -> dict | None:
        with self.connect() as conn:
            row = conn.execute(
                f"SELECT *, {_EXPIRED} AS expired FROM users WHERE username = ?", (username.strip().lower(),)
            ).fetchone()
        return dict(row) if row else None

    def list_users(self) -> list[dict]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT username, athlete_id, is_admin, password_state FROM users ORDER BY username ASC"
            ).fetchall()
        return [dict(r) for r in rows]

    def login_accounts(self, login: str) -> list[dict]:
        """The accounts a login can mean: the runner with this name, or an older username. Username match first."""
        key = name_key(login)
        with self.connect() as conn:
            rows = conn.execute(
                f"SELECT u.*, {_EXPIRED.replace('updated_at', 'u.updated_at')} AS expired, a.name AS name"
                " FROM users u JOIN athletes a ON a.athlete_id = u.athlete_id"
                " ORDER BY u.is_admin DESC, u.username"
            ).fetchall()
        found = [dict(r) for r in rows if key and key in (r["username"].casefold(), name_key(r["name"]))]
        return sorted(found, key=lambda u: (u["expired"], u["username"].casefold() != key))

    def authenticate_login(self, login: str, password: str) -> dict | None:
        accounts = self.login_accounts(login)
        if not accounts:
            hash_password(password)  # just as slow as a wrong password, so the time tells nothing
        return next((u for u in accounts if verify_password(password, u["password_hash"])), None)

    def set_password(self, athlete_id: str, password: str) -> None:
        """A password set on the server: the same for every account of this runner, no forced change."""
        with self.connect() as conn:
            conn.execute(
                "UPDATE users SET password_hash = ?, password_state = 'own', updated_at = CURRENT_TIMESTAMP WHERE athlete_id = ?",
                (hash_password(password), athlete_id),
            )

    def change_password(self, user: dict, new_password: str, keep_session: str) -> bool:
        """Set a user's own password and end the other sessions. False when the account changed since `user` was read.

        Older usernames of the same person get it too, so an old password doesn't keep working under their name.
        An admin account is never changed from an account without admin rights, unless both still have the same
        temporary password.
        """
        pw_hash = hash_password(new_password)
        with self.connect() as conn:
            changed = conn.execute(
                """
                UPDATE users SET password_hash = ?, password_state = 'own', updated_at = CURRENT_TIMESTAMP
                WHERE username = ? AND password_hash = ?
                """,
                (pw_hash, user["username"], user["password_hash"]),
            ).rowcount
            if changed:
                # Also an account that still has the same temporary password: it would expire unnoticed.
                # Whoever knows that password can log in to it anyway.
                names = [r[0] for r in conn.execute(
                    "SELECT username FROM users WHERE athlete_id = ? AND (is_admin <= ?"
                    " OR (password_state = 'temporary' AND password_hash = ?))",
                    (user["athlete_id"], int(user["is_admin"]), user["password_hash"]),
                )]
                marks = ",".join("?" * len(names))
                conn.execute(
                    "UPDATE users SET password_hash = ?, password_state = 'own', updated_at = CURRENT_TIMESTAMP"
                    f" WHERE username IN ({marks})",
                    (pw_hash, *names),
                )
                conn.execute(f"DELETE FROM sessions WHERE session_token != ? AND username IN ({marks})", (keep_session, *names))
        return bool(changed)

    def give_temporary_password(self, username: str) -> str:
        """Give the runner of this username a new password that must be replaced at the next login.

        It goes for all their usernames and ends all their sessions.

        Returns '' when there is no such login (any more).
        """
        password = temporary_password()
        with self.connect() as conn:
            if not conn.execute(
                """
                UPDATE users SET password_hash = ?, password_state = 'temporary', updated_at = CURRENT_TIMESTAMP
                WHERE athlete_id = (SELECT athlete_id FROM users WHERE username = ?)
                """,
                (hash_password(password), username),
            ).rowcount:
                return ""
            conn.execute(
                """
                DELETE FROM sessions WHERE username IN (
                    SELECT username FROM users WHERE athlete_id = (SELECT athlete_id FROM users WHERE username = ?))
                """,
                (username,),
            )
        return password

    def authenticate_user(self, username: str, password: str) -> dict | None:
        user = self.get_user(username)
        if not user:
            hash_password(password)  # just as slow as a wrong password, so the time tells nothing
            return None
        if verify_password(password, user["password_hash"]):
            return user
        return None

    def create_session(self, username: str, ttl_days: int = 30, password_hash: str | None = None) -> str:
        """Start a session. With `password_hash`: only if that is still the password, otherwise return ''."""
        token = secrets.token_urlsafe(32)
        exp = int(time.time()) + ttl_days * 86400
        with self.connect() as conn:
            conn.execute(
                "DELETE FROM sessions WHERE expires_at < ?", (int(time.time()),)
            )
            uname = username.strip().lower()
            if password_hash is not None:
                created = conn.execute(
                    """
                    INSERT INTO sessions (session_token, username, expires_at)
                    SELECT ?, username, ? FROM users WHERE username = ? AND password_hash = ?
                    """,
                    (token, exp, uname, password_hash),
                ).rowcount
                return token if created else ""
            conn.execute(
                "INSERT INTO sessions (session_token, username, expires_at) VALUES (?,?,?)", (token, uname, exp)
            )
        return token

    def get_session_user(self, session_token: str) -> dict | None:
        if not session_token:
            return None
        now = int(time.time())
        with self.connect() as conn:
            row = conn.execute(
                f"""
                SELECT u.username, u.athlete_id, u.is_admin, u.password_state
                FROM sessions s
                JOIN users u ON u.username = s.username
                WHERE s.session_token = ? AND s.expires_at > ? AND NOT {_EXPIRED}
                """,
                (session_token, now),
            ).fetchone()
        if not row:
            return None
        return {
            "username": row["username"],
            "athlete_id": row["athlete_id"],
            "is_admin": bool(row["is_admin"]),
            "must_change_password": row["password_state"] == "temporary",
        }

    def delete_session(self, session_token: str) -> None:
        if not session_token:
            return
        with self.connect() as conn:
            conn.execute("DELETE FROM sessions WHERE session_token = ?", (session_token,))

    def delete_athlete_sessions(self, athlete_id: str) -> None:
        """Log out every account of this athlete."""
        with self.connect() as conn:
            conn.execute(
                "DELETE FROM sessions WHERE username IN (SELECT username FROM users WHERE athlete_id = ?)", (athlete_id,)
            )
