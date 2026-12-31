"""Shared Flask runtime state, authentication, CSRF and response helpers."""

from __future__ import annotations

import ipaddress
import threading
from collections import defaultdict
from pathlib import Path
from urllib.parse import urlparse

from flask import Response, current_app, make_response, redirect, request

from service import RunCoachService

SESSION_COOKIE = "rc_session"
LOGIN_WINDOW_SEC = 600
LOGIN_MAX_PER_IP = 10
LOGIN_USERNAME_BUSY = 30  # failures for one username, from all addresses together
LOGIN_MAX_PER_IP_WHEN_BUSY = 3
LOGIN_MAX_TRACKED = 500
STATIC_DIR = Path(__file__).resolve().parent / "static"
STATIC_FILES: dict[str, str] = {
    "app.css": "text/css; charset=utf-8",
    "app.js": "application/javascript; charset=utf-8",
    "leaflet.css": "text/css; charset=utf-8",
    "leaflet.js": "application/javascript; charset=utf-8",
    "sw.js": "application/javascript; charset=utf-8",
    "apple-touch-icon.jpg": "image/jpeg",
    "icon-192.png": "image/png",
    "icon-512.png": "image/png",
    "icon-maskable-512.png": "image/png",
    "badge-96.png": "image/png",
    "manifest.json": "application/manifest+json; charset=utf-8",
}


class WebAppState:
    """Thread-safe in-memory state attached to the Flask application."""

    def __init__(self, service: RunCoachService):
        self.service = service
        self.state_lock = threading.Lock()
        self.failed_logins: dict[str, list[float]] = {}  # per client address
        self.failed_usernames: dict[str, list[float]] = {}
        self.chat_rate_limits: dict[str, list[float]] = defaultdict(list)
        self.oauth_states: dict[str, tuple[str, float]] = {}  # nonce -> (athlete_id, expires_ts)
        self._web_push = None

    def get_web_push(self):
        if self._web_push is None:
            from integrations.web_push import WebPushManager

            self._web_push = WebPushManager(
                self.service.db,
                self.service.settings.db_path.parent,
                subject=self.service.settings.vapid_subject,
            )
        return self._web_push


def get_state() -> WebAppState:
    return current_app.extensions["runcoach_state"]


def get_service() -> RunCoachService:
    return get_state().service


def client_ip() -> str:
    """The client's address. Only take from headers what a proxy wrote: the client can send anything itself."""
    header = get_service().settings.client_ip_header
    if header:
        value = request.headers.get(header, "").split(",")[-1].strip()
        if value:
            return value
    peer = request.remote_addr or "127.0.0.1"
    try:
        behind_proxy = ipaddress.ip_address(peer).is_private
    except ValueError:
        behind_proxy = False
    # The last entry is the one the nearest proxy added. A client with a public address is not our proxy.
    forwarded = request.headers.get("X-Forwarded-For", "").split(",")[-1].strip()
    return forwarded if behind_proxy and forwarded else peer


def recent_failures(failures: dict[str, list[float]], key: str, now: float) -> int:
    return sum(now - t < LOGIN_WINDOW_SEC for t in failures.get(key, ()))


def add_failure(failures: dict[str, list[float]], key: str, now: float) -> None:
    """Count a failed login, in bounded memory."""
    recent = [t for t in failures.get(key, ()) if now - t < LOGIN_WINDOW_SEC]
    failures[key] = [*recent, now][-LOGIN_USERNAME_BUSY:]
    if len(failures) <= LOGIN_MAX_TRACKED:
        return
    for old in [k for k, times in failures.items() if now - times[-1] >= LOGIN_WINDOW_SEC]:
        del failures[old]
    while len(failures) > LOGIN_MAX_TRACKED:  # drop the fewest failures first, so flooding resets no limit
        del failures[min((k for k in failures if k != key), key=lambda k: (len(failures[k]), failures[k][-1]))]


def is_https() -> bool:
    proto = (request.headers.get("X-Forwarded-Proto") or "").lower()
    return proto == "https" or get_service().settings.public_base_url.startswith("https://")


def get_session_token() -> str:
    return (request.cookies.get(SESSION_COOKIE) or "").strip()


def current_user() -> dict | None:
    tok = get_session_token()
    return get_service().db.get_session_user(tok)


def can_access_athlete(user: dict, athlete_id: str) -> bool:
    return bool(user["is_admin"] or user["athlete_id"] == athlete_id)


def check_csrf_origin() -> bool:
    """Verify Origin/Referer on state-changing POST requests against Host / public_base_url."""
    origin = (request.headers.get("Origin") or "").strip()
    referer = (request.headers.get("Referer") or "").strip()
    if not origin and not referer:
        return True  # Non-browser / direct API client
    allowed_hosts: set[str] = set()
    host_hdr = (request.headers.get("Host") or "").strip().lower()
    if host_hdr:
        allowed_hosts.add(host_hdr)
        allowed_hosts.add(host_hdr.split(":")[0])
    pub = urlparse(get_service().settings.public_base_url)
    if pub.netloc:
        allowed_hosts.add(pub.netloc.lower())
    if pub.hostname:
        allowed_hosts.add(pub.hostname.lower())
    for hdr_val in (origin, referer):
        if not hdr_val:
            continue
        parsed = urlparse(hdr_val)
        h_netloc = (parsed.netloc or "").lower()
        h_host = (parsed.hostname or "").lower()
        if h_netloc in allowed_hosts or h_host in allowed_hosts:
            return True
    return False


def see_other(location: str) -> Response:
    return make_response(redirect(location, code=303))


def resolve_form_athlete(user: dict) -> tuple[str, str, Response | None]:
    """Extract (athlete_id, return_tab, optional 403 response) for POST form actions."""
    aid = (request.form.get("athlete_id") or user["athlete_id"]).strip()
    tab = (request.form.get("return_tab") or "plan").strip()
    if not can_access_athlete(user, aid):
        return aid, tab, Response("Forbidden", status=403, mimetype="text/plain")
    return aid, tab, None
