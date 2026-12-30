"""Actively check every configured connection, for the admin page "Systeemstatus".

Every check is one small read: it sends nothing to a watch or a phone, never uses a password and costs no money.
Results are stored as `check:<key>` in `service_status`; a rate limit pauses `<key>` itself, for the app too.
Error texts of services are never stored or logged (they can hold links with a token in them), only a short code.
"""

from __future__ import annotations

import fcntl
import logging
import os
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import partial
from typing import Any, Callable, Iterator
from urllib.parse import quote

import requests

from coach.connection import API_VERSION, connection
from integrations import status
from integrations.calendar_ics import _is_safe_calendar_url
from integrations.intervals_icu import INTERVALS_API_BASE
from integrations.strava import STRAVA_API_BASE
from integrations.web_push import _b64url
from models import Athlete
from routing import elevation, map_tiles
from service import RunCoachService

log = logging.getLogger("runcoach.checks")

TIMEOUT = 10
USER_AGENT = elevation.USER_AGENT
BUTTON_COOLDOWN_SEC = 300

# key: (seconds between automatic checks, least seconds between two checks by the button, same at start-up)
_HOURLY = (3600, 0, 300)
SCHEDULE = {
    "garmin_read": (6 * 3600, 900, 3600),  # official API, which the sync already calls every half hour
    "garmin_push": (12 * 3600, 1800, 3 * 3600),  # unofficial login: twice a day finds a dead session soon enough
    "tiles": (24 * 3600, 3600, 24 * 3600),  # donated map server: as little as possible
    "database": (900, 0, 0),
    "disk": (900, 0, 0),
    "webpush": (900, 0, 0),
}
NOT_ESSENTIAL = ("weather", "overpass", "elevation", "tiles")  # the app keeps working without these


class CheckFailed(Exception):
    def __init__(self, code: str, note: str = "", retry_after: object = None):
        super().__init__(code)
        self.code, self.note, self.retry_after = code, note, retry_after


@dataclass(frozen=True)
class Target:
    key: str
    athlete_id: str = ""
    run: Callable[[], str | None] | None = None  # returns a note; None: cannot be checked safely


def schedule(key: str) -> tuple[int, int, int]:
    return SCHEDULE.get(key, _HOURLY)


def _request(url: str, *, method: str = "GET", gone: str = "other", **kwargs: Any) -> requests.Response:
    headers = {"User-Agent": USER_AGENT, **kwargs.pop("headers", {})}
    resp = requests.request(method, url, headers=headers, timeout=TIMEOUT, **kwargs)
    code = resp.status_code
    if code < 300:
        return resp
    if code == 429:
        raise CheckFailed("rate", retry_after=resp.headers.get("Retry-After"))
    if code == 404:
        raise CheckFailed(gone)
    raise CheckFailed("auth" if code in (401, 403) else "credit" if code == 402 else "server" if code >= 500 else "other")


# ------------------------------------------------------------------ per runner
def _garmin_read(service: RunCoachService, athlete: Athlete) -> None:
    service.garmin._get(athlete, "/activitylist-service/activities/search/activities", {"start": 0, "limit": 1})


def _garmin_push(service: RunCoachService, athlete: Athlete) -> None:
    if not service.garmin.push_library_available():
        raise CheckFailed("library")
    service.garmin.check_push(athlete)


def _intervals(athlete: Athlete) -> None:
    url = f"{INTERVALS_API_BASE}/athlete/{quote(athlete.intervals_athlete_id, safe='')}"
    _request(url, auth=("API_KEY", athlete.intervals_api_key), gone="auth")


def _strava(service: RunCoachService, athlete: Athlete) -> None:
    aid = athlete.athlete_id
    with service._process_lock(aid):  # a refresh replaces the token: not during a sync
        try:
            token = service.strava.ensure_valid_token(aid)
        except requests.HTTPError as exc:
            if getattr(exc.response, "status_code", None) in (400, 401):
                raise CheckFailed("auth") from None
            raise
    if not token:
        raise CheckFailed("auth")
    _request(f"{STRAVA_API_BASE}/athlete", headers={"Authorization": f"Bearer {token}"})


def _calendar(athlete: Athlete) -> None:
    url = athlete.external_calendar_ics_url.strip()
    if url.startswith("webcal://"):
        url = "https://" + url[len("webcal://") :]
    if not _is_safe_calendar_url(url):
        raise CheckFailed("gone")
    with _request(url, stream=True, gone="gone") as resp:
        if b"BEGIN:VCALENDAR" not in next(resp.iter_content(4096), b""):
            raise CheckFailed("gone")


def _webpush(service: RunCoachService, athlete: Athlete) -> str:
    """Local only: whether a message arrives can only be seen with the test button."""
    folder = service.settings.db_path.parent
    private, public = folder / "vapid_private.pem", folder / "vapid_public.txt"
    if not private.is_file() or not public.is_file():
        raise CheckFailed("keys")
    der = subprocess.run(
        ["openssl", "ec", "-in", str(private), "-pubout", "-outform", "DER"], capture_output=True, timeout=TIMEOUT
    )
    if der.returncode or _b64url(der.stdout[-65:]) != public.read_text(encoding="utf-8").strip():
        raise CheckFailed("keys")
    subs = service.db.list_push_subscriptions(athlete.athlete_id)
    if not all(s["endpoint"].startswith("https://") and s["p256dh"] and s["auth"] for s in subs):
        raise CheckFailed("subscription")
    return "Sleutels en aanmelding kloppen. Of een melding aankomt, zie je alleen met de testknop."


# ------------------------------------------------------------------ for everyone
def _coach(service: RunCoachService) -> str | None:
    conn = connection(service.settings)
    if conn is None:
        return None
    if conn.service == "anthropic":
        headers = {"x-api-key": conn.key, "anthropic-version": API_VERSION}
        _request(f"https://api.anthropic.com/v1/models/{quote(conn.model, safe='')}", headers=headers, gone="model")
        return "Je tegoed is hier niet te zien."
    resp = _request("https://openrouter.ai/api/v1/key", headers={"Authorization": f"Bearer {conn.key}"})
    left = (resp.json().get("data") or {}).get("limit_remaining")
    if left is None:
        return "Geen limiet op de sleutel. Het tegoed van je account is hier niet te zien."
    if float(left) <= 0:
        raise CheckFailed("credit")
    return f"Nog ${float(left):.2f} binnen de limiet van de sleutel."


def _telegram(service: RunCoachService) -> str:
    cfg = service.settings
    for token in {cfg.telegram_bot_token, *cfg.telegram_bot_tokens.values()} - {""}:
        _request(f"https://api.telegram.org/bot{token}/getMe", gone="auth")
    return ""


def _weather() -> None:
    # A fixed point in the ocean: the check needs no real place
    _request("https://api.open-meteo.com/v1/forecast", params={"latitude": 0, "longitude": 0, "current": "temperature_2m"})


def _overpass(url: str) -> None:
    _request(url.removesuffix("/interpreter") + "/status")  # free: takes no query slot


def _elevation() -> None:
    _request(f"{elevation.DEFAULT_TILE_URL}/N00/N00E000.hgt.gz", method="HEAD")


def _tiles(service: RunCoachService) -> None:
    # HEAD: no map image is downloaded (https://operations.osmfoundation.org/policies/tiles/)
    headers = {"User-Agent": map_tiles.USER_AGENT, "Referer": service.settings.public_base_url + "/"}
    _request(service.routing.tiles.url.format(z=0, x=0, y=0), method="HEAD", headers=headers)


def _database(service: RunCoachService) -> None:
    with service.db.connect() as conn:
        if conn.execute("PRAGMA quick_check(1)").fetchone()[0] != "ok":
            raise CheckFailed("broken")


def _disk(service: RunCoachService) -> str:
    usage = shutil.disk_usage(service.settings.db_path.parent)
    note = f"{usage.free / 1024**3:.1f} GB vrij".replace(".", ",")
    if usage.free < 500 * 1024**2:
        raise CheckFailed("full", note)
    if usage.free < 2 * 1024**3 or usage.free < usage.total * 0.05:
        raise CheckFailed("low", note)
    return note


def targets(service: RunCoachService) -> list[Target]:
    """Every configured connection, per runner where it applies."""
    found: list[Target] = []
    for a in service.db.list_athletes(active_only=True):
        aid = a.athlete_id
        for key, on, run in (
            ("garmin_read", service.garmin.read_configured(a), partial(_garmin_read, service, a)),
            ("garmin_push", service.garmin.push_configured(a), partial(_garmin_push, service, a)),
            ("intervals", service.intervals.is_configured(a), partial(_intervals, a)),
            ("strava", bool(service.db.get_oauth_token(aid, "strava")), partial(_strava, service, a)),
            ("calendar", bool(a.external_calendar_ics_url.strip()), partial(_calendar, a)),
            ("webpush", bool(service.db.list_push_subscriptions(aid)), partial(_webpush, service, a)),
            # Checking RunGo means logging in with the password, which opens a new session there: not done
            ("rungo", service.routing.is_rungo_enabled_for(a), None),
        ):
            if on:
                found.append(Target(key, aid, run))
    cfg = service.settings
    if connection(cfg) is not None:
        found.append(Target("coach", run=partial(_coach, service)))
    if cfg.telegram_bot_token or cfg.telegram_bot_tokens:
        found.append(Target("telegram", run=partial(_telegram, service)))
    overpass = cfg.overpass_url
    found += [
        Target("weather", run=_weather),
        # Another kind of Overpass address has no free status page
        Target("overpass", run=partial(_overpass, overpass) if overpass.endswith("/interpreter") else None),
        Target("elevation", run=_elevation),
        Target("tiles", run=partial(_tiles, service)),
        Target("database", run=partial(_database, service)),
        Target("disk", run=partial(_disk, service)),
    ]
    return found


# ------------------------------------------------------------------ running
def blocked_until(db: Any, key: str, athlete_id: str = "") -> datetime | None:
    """Until when a rate-limited service must be left alone."""
    row = db.get_service_status(key, athlete_id) or {}
    times = [status.parse_utc(row.get(c)) for c in ("paused_until", "limited_until")]
    now = datetime.now(timezone.utc)
    return max((t for t in times if t and t > now), default=None)


def _due(db: Any, t: Target, *, manual: bool, startup: bool) -> bool:
    row = db.get_service_status(f"check:{t.key}", t.athlete_id) or {}
    last = max((x for x in map(status.parse_utc, (row.get("ok_at"), row.get("error_at"))) if x), default=None)
    if not last or (row.get("error") == "rate" and not manual):
        return True
    every, button, start = schedule(t.key)
    gap = button if manual else start if startup else every - 60  # the scheduler's own runs are a bit uneven
    return (datetime.now(timezone.utc) - last).total_seconds() >= gap


def _run_one(db: Any, t: Target) -> None:
    started = time.monotonic()
    name = f"check:{t.key}"
    try:
        note = t.run()
    except Exception as exc:
        code = exc.code if isinstance(exc, CheckFailed) else status.classify(exc)
        log.warning("Check %s failed: %s (%s)", t.key, code, type(exc).__name__)
        if code == "rate" and not blocked_until(db, t.key, t.athlete_id):
            retry = getattr(exc, "retry_after", None)
            status.fail(t.key, t.athlete_id, db=db, code="rate", retry_after=retry)
            wait = status._retry_seconds(retry) or status.PAUSE_MINUTES * 60
            db.set_service_status(t.key, t.athlete_id, paused_until=status.utc(datetime.now(timezone.utc) + timedelta(seconds=wait)))
        fields = {"error_at": status.utc(), "error": code, "note": getattr(exc, "note", "")}
    else:
        fields = {"ok_at": status.utc(), "error": "", "note": note or ""}
        status.ok(t.key, t.athlete_id, db=db, duration_ms=0)  # clears an old rate limit
    db.set_service_status(name, t.athlete_id, duration_ms=int((time.monotonic() - started) * 1000), **fields)


@contextmanager
def _single_run(db: Any, wait: float = 0.0) -> Iterator[bool]:
    """False while another process or thread is checking; `wait`: try once more after this long."""
    fd = os.open(db.db_path.parent / ".runcoach_checks.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        for pause in (wait, 0.0):
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if not pause:
                    yield False
                    return
                time.sleep(pause)
        yield True
    finally:
        os.close(fd)


def running(db: Any) -> bool:
    with _single_run(db) as free:
        return not free


def run_checks(service: RunCoachService, *, manual: bool = False, startup: bool = False) -> int:
    """Run the checks that are due, side by side. Returns how many ran."""
    db = service.db
    with _single_run(db, wait=0.2) as free:
        if not free:
            return 0
        todo = [
            t for t in targets(service)
            if t.run and not blocked_until(db, t.key, t.athlete_id) and _due(db, t, manual=manual, startup=startup)
        ]
        with ThreadPoolExecutor(max_workers=8) as pool:
            jobs = [pool.submit(_run_one, db, t) for t in todo]
        for job in jobs:
            if job.exception():
                log.warning("A check result was not saved: %s", type(job.exception()).__name__)
        return len(todo)


def beat(db: Any) -> None:
    """The scheduler was here."""
    db.set_service_status("scheduler", "", ok_at=status.utc())


def forget(db: Any, key: str, athlete_id: str = "") -> None:
    """After (un)linking: the old result says nothing anymore, so check again at the next run."""
    db.delete_service_status(f"check:{key}", athlete_id)
