"""iOS / Apple Calendar (.ics) bi-directional bridge.

1. Outbound: Generates an RFC 5545 iCalendar feed per athlete that can be subscribed
   directly in Apple iOS Calendar ("Agenda-abonnement toevoegen").
2. Inbound: Reads an athlete's shared iCloud/iOS .ics calendar URL and automatically
   detects busy/blocked days (vacations, all-day trips, explicit [geen run] events,
   or packed evening schedules) to create DayOverrides.
"""

from __future__ import annotations

import ipaddress
import logging
import re
import socket
from datetime import date, datetime, time, timedelta
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import requests

from engine.workouts import format_workout_human
from models import Athlete, DayOverride, PlannedWorkout
from integrations import status


logger = logging.getLogger(__name__)

DEFAULT_LOCAL_TZ = "Europe/Amsterdam"

_EUROPE_AMSTERDAM_VTIMEZONE = [
    "BEGIN:VTIMEZONE",
    "TZID:Europe/Amsterdam",
    "X-LIC-LOCATION:Europe/Amsterdam",
    "BEGIN:DAYLIGHT",
    "TZOFFSETFROM:+0100",
    "TZOFFSETTO:+0200",
    "TZNAME:CEST",
    "DTSTART:19700329T020000",
    "RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=-1SU",
    "END:DAYLIGHT",
    "BEGIN:STANDARD",
    "TZOFFSETFROM:+0200",
    "TZOFFSETTO:+0100",
    "TZNAME:CET",
    "DTSTART:19701025T030000",
    "RRULE:FREQ=YEARLY;BYMONTH=10;BYDAY=-1SU",
    "END:STANDARD",
    "END:VTIMEZONE",
]


BLOCK_KEYWORDS = (
    "geen run",
    "niet lopen",
    "rustdag",
    "vakantie",
    "weekend weg",
    "stedentrip",
    "vlucht",
    "ziek",
    "feest",
    "bruiloft",
    "concert",
)

SHORT_RUN_KEYWORDS = ("druk", "etentje", "diner", "verjaardag", "borrel")


def _ics_escape(text: str) -> str:
    return (
        text.replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\r\n", "\n")
        .replace("\n", "\\n")
    )


def _fold_ics_line(line: str) -> str:
    # RFC 5545 soft wrap at 75 octets
    if len(line.encode("utf-8")) <= 75:
        return line
    out: list[str] = []
    cur = ""
    limit = 75
    for ch in line:
        if len((cur + ch).encode("utf-8")) > limit:
            out.append(cur)
            cur = " " + ch
            limit = 75
        else:
            cur += ch
    if cur:
        out.append(cur)
    return "\r\n".join(out)


def generate_ics_feed(
    athlete: Athlete,
    workouts: list[PlannedWorkout],
    tz_name: str = "Europe/Amsterdam",
) -> str:
    """Build RFC 5545 iCalendar string for iOS Calendar subscription."""
    tz = ZoneInfo(tz_name)
    now_utc = datetime.now(ZoneInfo("UTC")).strftime("%Y%m%dT%H%M%SZ")

    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//RunCoach//NL",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        "X-WR-CALNAME:RunCoach",
        f"X-WR-TIMEZONE:{tz_name}",
        "REFRESH-INTERVAL;VALUE=DURATION:PT1H",
        "X-PUBLISHED-TTL:PT1H",
    ]
    if tz_name == "Europe/Amsterdam":
        lines.extend(_EUROPE_AMSTERDAM_VTIMEZONE)

    for w in workouts:
        if w.status == "skipped":
            continue
        is_weekend = w.scheduled_date.weekday() >= 5
        start_hour = (
            athlete.preferences.weekend_workout_hour
            if is_weekend
            else athlete.preferences.preferred_workout_hour
        )
        dt_start = datetime.combine(w.scheduled_date, time(start_hour, 0), tzinfo=tz)
        dt_end = dt_start + timedelta(seconds=max(900, w.total_duration_sec))
        uid = f"runcoach-{athlete.athlete_id}-{w.scheduled_date.isoformat()}@runcoach.local"
        desc = format_workout_human(w)
        summary = f"🏃 {w.title}"
        if w.status == "completed":
            summary = f"✅ {w.title}"

        lines.extend(
            [
                "BEGIN:VEVENT",
                f"UID:{uid}",
                f"DTSTAMP:{now_utc}",
                f"DTSTART;TZID={tz_name}:{dt_start.strftime('%Y%m%dT%H%M%S')}",
                f"DTEND;TZID={tz_name}:{dt_end.strftime('%Y%m%dT%H%M%S')}",
                f"SUMMARY:{_ics_escape(summary)}",
                f"DESCRIPTION:{_ics_escape(desc)}",
                f"CATEGORIES:Hardlopen,RunCoach,{w.phase}",
                "BEGIN:VALARM",
                "ACTION:DISPLAY",
                f"DESCRIPTION:{_ics_escape(summary)}",
                "TRIGGER:-PT60M",
                "END:VALARM",
                "END:VEVENT",
            ]
        )

    lines.append("END:VCALENDAR")
    return "\r\n".join(_fold_ics_line(line) for line in lines) + "\r\n"


def _unfold_ics(raw_ics: str) -> list[str]:
    unfolded = re.sub(r"\r?\n[ \t]", "", raw_ics)
    return unfolded.splitlines()


def _is_safe_calendar_url(url: str) -> bool:
    """Validate that an external calendar URL is http(s) and resolves only to public IPs."""
    try:
        parsed = urlparse(url)
    except Exception:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = parsed.hostname
    if not host:
        return False
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        addr_infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror:
        return False
    if not addr_infos:
        return False
    for info in addr_infos:
        ip_str = info[4][0]
        try:
            ip_obj = ipaddress.ip_address(ip_str)
        except ValueError:
            return False
        if (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_reserved
            or ip_obj.is_multicast
            or ip_obj.is_unspecified
        ):
            return False
    return True


def _extract_tzid(key_part: str) -> str | None:
    m = re.search(r";TZID=([^;:]+)", key_part, flags=re.IGNORECASE)
    if not m:
        return None
    return m.group(1).strip().strip('"')


def _parse_ics_date(
    val: str,
    tzid: str | None = None,
    local_tz_name: str = DEFAULT_LOCAL_TZ,
) -> tuple[date | None, datetime | None, bool]:
    """Parse DTSTART/DTEND value into Europe/Amsterdam local time.

    Returns (date, naive_local_datetime_or_none, is_all_day).
    """
    clean = val.strip()
    if len(clean) == 8 and clean.isdigit():
        d = date(int(clean[0:4]), int(clean[4:6]), int(clean[6:8]))
        return d, None, True
    m = re.match(r"^(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})(Z)?$", clean)
    if m:
        dt = datetime(
            int(m.group(1)),
            int(m.group(2)),
            int(m.group(3)),
            int(m.group(4)),
            int(m.group(5)),
            int(m.group(6)),
        )
        local_tz = ZoneInfo(local_tz_name)
        if m.group(7) == "Z":
            dt = dt.replace(tzinfo=ZoneInfo("UTC")).astimezone(local_tz).replace(tzinfo=None)
        elif tzid:
            try:
                src_tz = ZoneInfo(tzid)
                dt = dt.replace(tzinfo=src_tz).astimezone(local_tz).replace(tzinfo=None)
            except Exception:
                pass
        return dt.date(), dt, False
    return None, None, False


def parse_external_ics_availability(
    raw_ics: str,
    athlete: Athlete,
    start_date: date,
    end_date: date,
) -> list[DayOverride]:
    """Parse an external iOS/iCloud .ics calendar into blocked/shortened DayOverrides."""
    lines = _unfold_ics(raw_ics)
    events: list[dict[str, str]] = []
    cur: dict[str, str] | None = None

    for line in lines:
        if line == "BEGIN:VEVENT":
            cur = {}
        elif line == "END:VEVENT" and cur is not None:
            events.append(cur)
            cur = None
        elif cur is not None and ":" in line:
            key_part, value = line.split(":", 1)
            key = key_part.split(";", 1)[0].upper()
            cur[key] = value.strip()
            if key in ("DTSTART", "DTEND"):
                tzid = _extract_tzid(key_part)
                if tzid:
                    cur[f"{key}_TZID"] = tzid

    overrides: dict[date, DayOverride] = {}
    for ev in events:
        summary = ev.get("SUMMARY", "")
        summary_l = summary.lower()
        # Ignore our own RunCoach events if someone subscribes & re-shares
        if "runcoach" in summary_l or summary.startswith("🏃"):
            continue
        dt_start_raw = ev.get("DTSTART", "")
        dt_end_raw = ev.get("DTEND", "")
        sd, sdt, all_day = _parse_ics_date(dt_start_raw, tzid=ev.get("DTSTART_TZID"))
        if not sd:
            continue
        ed, edt, _ = (
            _parse_ics_date(dt_end_raw, tzid=ev.get("DTEND_TZID"))
            if dt_end_raw
            else (sd, sdt, all_day)
        )
        if not ed:
            ed = sd
        # For all-day events, DTEND in ICS is exclusive
        last_day = (ed - timedelta(days=1)) if (all_day and ed > sd) else ed

        if last_day < start_date or sd > end_date:
            continue

        day = max(sd, start_date)
        while day <= min(last_day, end_date):
            is_block_kw = any(kw in summary_l for kw in BLOCK_KEYWORDS)
            is_short_kw = any(kw in summary_l for kw in SHORT_RUN_KEYWORDS)

            # Evening event overlapping preferred weekday workout hour
            overlaps_evening = False
            if not all_day and sdt and day.weekday() < 5:
                pref_h = athlete.preferences.preferred_workout_hour
                end_h = edt.hour if edt else sdt.hour + 2
                if sdt.hour <= pref_h + 1 and end_h >= pref_h:
                    overlaps_evening = True

            if is_block_kw or (all_day and (last_day - sd).days >= 1):
                overrides[day] = DayOverride(
                    override_date=day,
                    athlete_id=athlete.athlete_id,
                    blocked=True,
                    reason=f"Agenda: {summary}",
                    source="calendar_ics",
                )
            elif (is_short_kw or overlaps_evening) and day not in overrides:
                overrides[day] = DayOverride(
                    override_date=day,
                    athlete_id=athlete.athlete_id,
                    blocked=False,
                    max_minutes=30,
                    reason=f"Agenda druk ({summary}): max 30 min",
                    source="calendar_ics",
                )
            day += timedelta(days=1)

    return list(overrides.values())


def fetch_and_parse_external_calendar(
    athlete: Athlete,
    start_date: date,
    end_date: date,
    timeout: int = 10,
) -> list[DayOverride] | None:
    """Download athlete's configured iCloud/iOS .ics URL and extract overrides.

    Returns None on network/HTTP/validation error so callers keep existing overrides.
    """
    url = athlete.external_calendar_ics_url.strip()
    if not url:
        return []
    # Apple iCloud public calendar links often start with webcal://
    if url.startswith("webcal://"):
        url = "https://" + url[len("webcal://") :]
    if not _is_safe_calendar_url(url):
        logger.warning("Blocked unsafe external calendar URL for %s: %s", athlete.athlete_id, url)
        status.fail("calendar", athlete.athlete_id, "onveilige link", code="other")
        return None
    try:
        with status.track("calendar", athlete.athlete_id):
            resp = requests.get(url, timeout=timeout)
            resp.raise_for_status()
            return parse_external_ics_availability(resp.text, athlete, start_date, end_date)
    except Exception as exc:
        logger.warning("Failed to fetch external calendar for %s: %s", athlete.athlete_id, exc)
        return None
