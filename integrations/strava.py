"""Strava OAuth2 & activity ingestion client."""

from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

import requests

from config import Settings
from db import Database
from integrations import status
from engine.metrics import compute_activity_loads
from models import Activity, Athlete


STRAVA_AUTH_URL = "https://www.strava.com/oauth/authorize"
STRAVA_TOKEN_URL = "https://www.strava.com/oauth/token"
STRAVA_API_BASE = "https://www.strava.com/api/v3"


class StravaClient:
    def __init__(self, db: Database, settings: Settings):
        self.db = db
        self.settings = settings
        self._token_lock = threading.Lock()

    @property
    def configured(self) -> bool:
        return bool(self.settings.strava_client_id and self.settings.strava_client_secret)

    def build_authorize_url(
        self, athlete_id: str, redirect_uri: str, state: str | None = None
    ) -> str:
        params = {
            "client_id": self.settings.strava_client_id,
            "response_type": "code",
            "redirect_uri": redirect_uri,
            "approval_prompt": "auto",
            "scope": "read,activity:read_all",
            "state": state if state is not None else athlete_id,
        }
        return f"{STRAVA_AUTH_URL}?{urlencode(params)}"

    def exchange_code(self, athlete_id: str, code: str) -> dict:
        resp = requests.post(
            STRAVA_TOKEN_URL,
            data={
                "client_id": self.settings.strava_client_id,
                "client_secret": self.settings.strava_client_secret,
                "code": code,
                "grant_type": "authorization_code",
            },
            timeout=15,
        )
        resp.raise_for_status()
        payload = resp.json()
        ext_id = str((payload.get("athlete") or {}).get("id", ""))
        self.db.save_oauth_token(
            athlete_id=athlete_id,
            provider="strava",
            access_token=payload["access_token"],
            refresh_token=payload.get("refresh_token", ""),
            expires_at=int(payload.get("expires_at", 0)),
            external_athlete_id=ext_id,
            scope="read,activity:read_all",
        )
        self.db.log_sync("strava", "ok", f"Strava OAuth gekoppeld (ext id {ext_id})", athlete_id)
        return payload

    def ensure_valid_token(self, athlete_id: str) -> str | None:
        tok = self.db.get_oauth_token(athlete_id, "strava")
        if not tok:
            return None
        if int(tok["expires_at"]) > int(time.time()) + 300:
            return tok["access_token"]
        if not self.configured or not tok.get("refresh_token"):
            return None

        with self._token_lock:
            # Re-check after acquiring lock in case another thread already refreshed the token
            tok = self.db.get_oauth_token(athlete_id, "strava")
            if not tok:
                return None
            if int(tok["expires_at"]) > int(time.time()) + 300:
                return tok["access_token"]
            if not tok.get("refresh_token"):
                return None

            resp = requests.post(
                STRAVA_TOKEN_URL,
                data={
                    "client_id": self.settings.strava_client_id,
                    "client_secret": self.settings.strava_client_secret,
                    "grant_type": "refresh_token",
                    "refresh_token": tok["refresh_token"],
                },
                timeout=15,
            )
            resp.raise_for_status()
            payload = resp.json()
            self.db.save_oauth_token(
                athlete_id=athlete_id,
                provider="strava",
                access_token=payload["access_token"],
                refresh_token=payload.get("refresh_token", tok["refresh_token"]),
                expires_at=int(payload.get("expires_at", 0)),
                external_athlete_id=tok.get("external_athlete_id", ""),
                scope=tok.get("scope", ""),
            )
            return payload["access_token"]

    @status.timed()
    def sync_activities(self, athlete: Athlete, days_back: int = 180) -> list[Activity]:
        """Pull recent activities from Strava. Returns newly inserted activities."""
        if not self.db.get_oauth_token(athlete.athlete_id, "strava"):
            return []
        with status.track("strava", athlete.athlete_id, db=self.db):
            return self._sync_activities(athlete, days_back)

    def _sync_activities(self, athlete: Athlete, days_back: int) -> list[Activity]:
        """Pull recent activities from Strava. Returns newly inserted activities."""
        token = self.ensure_valid_token(athlete.athlete_id)
        if not token:
            return []

        after_ts = int((datetime.now(timezone.utc) - timedelta(days=days_back)).timestamp())
        newly_added: list[Activity] = []
        page = 1

        while page <= 5:
            resp = requests.get(
                f"{STRAVA_API_BASE}/athlete/activities",
                headers={"Authorization": f"Bearer {token}"},
                params={"after": after_ts, "per_page": 100, "page": page},
                timeout=20,
            )
            resp.raise_for_status()
            items = resp.json()
            if not items:
                break

            for raw in items:
                ext_id = str(raw.get("id") or "")
                start_local = raw.get("start_date_local") or raw.get("start_date")
                if not ext_id or not start_local:
                    continue
                try:
                    start_dt = datetime.fromisoformat(str(start_local).replace("Z", "+00:00")).replace(
                        tzinfo=None
                    )
                except ValueError:
                    continue
                sport = raw.get("sport_type") or raw.get("type") or "Run"
                act = Activity(
                    activity_id=f"strava-{athlete.athlete_id}-{ext_id}",
                    athlete_id=athlete.athlete_id,
                    source="strava",
                    external_id=ext_id,
                    start_time=start_dt,
                    sport_type=sport,
                    distance_m=float(raw.get("distance", 0.0)),
                    moving_time_sec=int(raw.get("moving_time", 0)),
                    elapsed_time_sec=int(raw.get("elapsed_time", 0)),
                    avg_hr=float(raw["average_heartrate"]) if raw.get("average_heartrate") else None,
                    max_hr=float(raw["max_heartrate"]) if raw.get("max_heartrate") else None,
                    elevation_gain_m=float(raw.get("total_elevation_gain", 0.0)),
                    avg_cadence=(
                        float(raw["average_cadence"]) * 2.0
                        if raw.get("average_cadence") and "run" in sport.lower()
                        else None
                    ),
                    perceived_effort=raw.get("perceived_exertion"),
                    name=raw.get("name", sport),
                    raw_json=raw,
                )
                compute_activity_loads(act, athlete)
                if self.db.upsert_activity(act):
                    newly_added.append(act)

            if len(items) < 100:
                break
            page += 1

        self.db.log_sync(
            "strava",
            "ok",
            f"Strava sync afgerond: {len(newly_added)} nieuwe activiteiten.",
            athlete.athlete_id,
        )
        return newly_added
