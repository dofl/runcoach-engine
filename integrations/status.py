"""What the app really did with its connections and jobs, for the admin page "Systeemstatus".

Recording never calls a service, never raises and stores no secrets: a failure is kept as a short code.
"""

from __future__ import annotations

import logging
import re
import time
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator

log = logging.getLogger(__name__)

# Without a time from the service itself, wait this long before asking a rate-limited Garmin again
PAUSE_MINUTES = 60
MAX_PAUSE_SEC = 24 * 3600
_OK_EVERY_SEC = 60.0  # map tiles come in dozens: one "it works" per minute is enough

_db: Any = None
_recent_ok: dict[tuple[str, str, str], float] = {}
_started: ContextVar[float | None] = ContextVar("rc_action_started", default=None)

ERRORS = {
    "rate": "Te veel aanvragen: de dienst beperkt ons tijdelijk.",
    "auth": "Inloggen geweigerd. Koppel opnieuw.",
    "network": "Geen verbinding of het duurde te lang.",
    "server": "Storing bij de dienst zelf.",
    "credit": "Het tegoed is op of de limiet is bereikt.",
    "other": "Er ging iets mis. Details staan in het serverlogboek.",
}


def configure(db: Any) -> None:
    """The database for code that has none at hand (weather, map and elevation downloads)."""
    global _db
    _db = db


_REDACT = (
    (re.compile(r"(?:https?|webcal)://\S+", re.I), "(link)"),
    (re.compile(r"\burl: \S+", re.I), "url: (link)"),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "(e-mail)"),
    (re.compile(r"\{.*\}", re.S), "{…}"),  # an error body can hold anything, health values too
    (re.compile(r"-?\b\d{1,3}\.\d{3,}"), "…"),  # coordinates
    (re.compile(r"\b(bearer|apikey|api[_ -]?key|token|secret|password)\b(\s*[=:]\s*|\s+)\S*\d\S*", re.I), r"\1 …"),
    (re.compile(r"(?<![\w-])(?=[\w-]*\d)[\w-]{20,}"), "…"),  # keys and tokens
)


def clean(text: object) -> str:
    """An external error text without links, addresses, coordinates and keys."""
    out = str(text)
    for pattern, repl in _REDACT:
        out = pattern.sub(repl, out)
    return out


def classify(problem: object) -> str:
    text = f"{type(problem).__name__} {problem}" if isinstance(problem, BaseException) else str(problem)
    for code, pattern in (
        ("rate", r"\b429\b|rate.?limit|too.?many|beperkt ons|te veel aanvragen"),
        ("auth", r"\b40[13]\b|geweigerd|unauthorized|forbidden|authenticat"),
        ("network", r"timed? ?out|timeout|connection|max retries|getaddrinfo|name resolution|geen verbinding"),
        ("server", r"\b5\d\d\b"),
        ("credit", r"\b402\b|tegoed"),
    ):
        if re.search(pattern, text, re.I):
            return code
    return "other"


def is_rate_limit(exc: BaseException) -> bool:
    return classify(exc) == "rate"


def utc(when: datetime | None = None) -> str:
    """Same form as SQLite's CURRENT_TIMESTAMP."""
    return (when or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def parse_utc(text: str | None) -> datetime | None:
    try:
        return datetime.strptime(str(text), "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _retry_seconds(retry_after: object) -> int | None:
    try:
        secs = int(float(str(retry_after).strip()))
    except (TypeError, ValueError, OverflowError):
        return None
    return min(secs, MAX_PAUSE_SEC) if secs > 0 else None


def ok(service: str, athlete_id: str = "", *, db: Any = None, duration_ms: int | None = None) -> None:
    db = db or _db
    if db is None:
        return
    try:
        key = (str(db.db_path), service, athlete_id)
        if duration_ms is None and time.monotonic() - _recent_ok.get(key, -_OK_EVERY_SEC) < _OK_EVERY_SEC:
            return
        db.set_service_status(
            service, athlete_id, ok_at=utc(), limited_since=None, limited_until=None, paused_until=None, duration_ms=duration_ms
        )
        _recent_ok[key] = time.monotonic()
    except Exception as exc:
        log.warning("Status of %s not saved: %s", service, type(exc).__name__)


def fail(
    service: str,
    athlete_id: str = "",
    problem: object = "",
    *,
    db: Any = None,
    retry_after: object = None,
    duration_ms: int | None = None,
    code: str = "",
) -> None:
    db = db or _db
    if db is None:
        return
    try:
        _recent_ok.pop((str(db.db_path), service, athlete_id), None)
        code = code or classify(problem)
        now = datetime.now(timezone.utc)
        fields: dict[str, Any] = {"error_at": utc(now), "error": code, "duration_ms": duration_ms}
        if code == "rate":
            row = db.get_service_status(service, athlete_id) or {}
            secs = _retry_seconds(retry_after)
            fields["limited_since"] = row.get("limited_since") or utc(now)
            fields["limited_until"] = utc(now + timedelta(seconds=secs)) if secs else None
            if service.startswith("garmin") or service.startswith("rungo"):
                fields["paused_until"] = utc(now + timedelta(seconds=secs or PAUSE_MINUTES * 60))
        db.set_service_status(service, athlete_id, **fields)
    except Exception as exc:
        log.warning("Status of %s not saved: %s", service, type(exc).__name__)


def paused_until(service: str, athlete_id: str = "", *, db: Any = None) -> datetime | None:
    """Until when we leave a rate-limited service alone; None when it may be called."""
    try:
        row = (db or _db).get_service_status(service, athlete_id) or {}
        until = parse_utc(row.get("paused_until"))
        return until if until and until > datetime.now(timezone.utc) else None
    except Exception:
        return None


@contextmanager
def track(service: str, athlete_id: str = "", *, db: Any = None, skip: tuple[type[BaseException], ...] = ()) -> Iterator[None]:
    """Record how one use of a connection went; `skip` are errors that say nothing new about it."""
    try:
        yield
    except skip:
        raise
    except Exception as exc:
        response = getattr(exc, "response", None)
        fail(service, athlete_id, exc, db=db, retry_after=getattr(response, "headers", {}).get("Retry-After"))
        raise
    ok(service, athlete_id, db=db)


@contextmanager
def timed() -> Iterator[None]:
    """Log rows written inside this block get the time since its start."""
    token = _started.set(time.monotonic())
    try:
        yield
    finally:
        _started.reset(token)


def elapsed_ms() -> int | None:
    start = _started.get()
    return None if start is None else int((time.monotonic() - start) * 1000)


@contextmanager
def action(db: Any, component: str, athlete_id: str, done: str = "") -> Iterator[list[str]]:
    """Log one action with its result and duration. The yielded list takes a message for success."""
    message = [done]
    with timed():
        try:
            yield message
        except Exception as exc:
            _log(db, component, "error", f"{type(exc).__name__}: {exc}", athlete_id)
            raise
        _log(db, component, "ok", message[0], athlete_id)


def _log(db: Any, component: str, status: str, message: str, athlete_id: str) -> None:
    try:
        db.log_sync(component, status, message, athlete_id)
    except Exception as exc:
        log.warning("Action %s not logged: %s", component, type(exc).__name__)
