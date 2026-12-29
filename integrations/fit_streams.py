"""Decode a Garmin activity FIT file into the 1 Hz streams + laps the stream engine expects.

Garmin's Personal API returns the *original* activity file as a ZIP containing one .fit file.
Output keys mirror the Intervals.icu stream names used by ``analyze_run_streams``:
time, distance, fixed_altitude, velocity_smooth, heartrate, cadence, stance_time,
vertical_oscillation, step_length (+ ``laps`` as watch_intervals with start/end indices).

Needs the optional ``fitdecode`` package (requirements-garmin.txt).
"""

from __future__ import annotations

import io
import zipfile
from datetime import datetime
from typing import Any


def _fit_bytes(payload: bytes) -> bytes:
    if payload[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(payload)) as zf:
            name = next((n for n in zf.namelist() if n.lower().endswith(".fit")), None)
            if not name:
                raise ValueError("ZIP bevat geen .fit-bestand")
            return zf.read(name)
    return payload


def _num(v: Any) -> float | None:
    try:
        return None if v is None else float(v)
    except (TypeError, ValueError):
        return None


def parse_fit_track(payload: bytes) -> list[tuple[float, float]]:
    """GPS track of an activity as (lat, lon) in degrees; empty when it was recorded without GPS."""
    import fitdecode  # optional dependency

    scale = 180.0 / 2**31  # FIT stores positions in semicircles
    pts: list[tuple[float, float]] = []
    with fitdecode.FitReader(io.BytesIO(_fit_bytes(payload)), check_crc=fitdecode.CrcCheck.WARN) as fit:
        for frame in fit:
            if frame.frame_type != fitdecode.FIT_FRAME_DATA or frame.name != "record":
                continue
            lat = frame.get_value("position_lat", fallback=None)
            lon = frame.get_value("position_long", fallback=None)
            if lat is not None and lon is not None:
                pts.append((lat * scale, lon * scale))
    return pts


def parse_fit_streams(payload: bytes) -> dict[str, Any]:
    """Return {stream_name: [values...], 'laps': [...]} for the activity (empty dict if unreadable)."""
    import fitdecode  # optional dependency

    data = _fit_bytes(payload)
    records: list[dict[str, Any]] = []
    laps_raw: list[dict[str, Any]] = []
    with fitdecode.FitReader(io.BytesIO(data), check_crc=fitdecode.CrcCheck.WARN) as fit:
        for frame in fit:
            if frame.frame_type != fitdecode.FIT_FRAME_DATA:
                continue
            if frame.name == "record":
                rec = {}
                for f in frame.fields:
                    rec[f.name] = f.value
                if isinstance(rec.get("timestamp"), datetime):
                    records.append(rec)
            elif frame.name == "lap":
                laps_raw.append({f.name: f.value for f in frame.fields})
    if len(records) < 60:
        return {}

    t0 = records[0]["timestamp"]
    out: dict[str, list] = {k: [] for k in (
        "time", "distance", "fixed_altitude", "velocity_smooth", "heartrate", "cadence",
        "stance_time", "vertical_oscillation", "step_length",
    )}
    for r in records:
        out["time"].append((r["timestamp"] - t0).total_seconds())
        out["distance"].append(_num(r.get("distance")))
        out["fixed_altitude"].append(_num(r.get("enhanced_altitude", r.get("altitude"))))
        out["velocity_smooth"].append(_num(r.get("enhanced_speed", r.get("speed"))) or 0.0)
        out["heartrate"].append(_num(r.get("heart_rate")) or 0.0)
        cad = _num(r.get("cadence"))
        frac = _num(r.get("fractional_cadence")) or 0.0
        out["cadence"].append(None if cad is None else cad + frac)  # strides/min (one foot), as Intervals
        out["stance_time"].append(_num(r.get("stance_time")))
        out["vertical_oscillation"].append(_num(r.get("vertical_oscillation")))
        sl = _num(r.get("step_length"))
        out["step_length"].append(None if sl is None else sl / 1000.0)  # FIT: mm -> m

    # Drop optional streams the watch didn't record
    result: dict[str, Any] = {}
    for k, vals in out.items():
        if k in ("time", "velocity_smooth", "heartrate") or any(v is not None for v in vals):
            result[k] = vals
    if not any(result["heartrate"]):
        result["heartrate"] = []

    # Laps -> watch_intervals (record index ranges), same shape as Intervals.icu icu_intervals
    laps: list[dict[str, Any]] = []
    times = result["time"]
    for lap in laps_raw:
        st = lap.get("start_time")
        el = _num(lap.get("total_elapsed_time"))
        if not isinstance(st, datetime) or not el:
            continue
        s_off = (st - t0).total_seconds()
        e_off = s_off + el
        s_idx = next((i for i, t in enumerate(times) if t >= s_off), None)
        e_idx = next((i for i, t in enumerate(times) if t >= e_off), len(times))
        if s_idx is None or e_idx <= s_idx:
            continue
        laps.append({"start_index": s_idx, "end_index": e_idx, "elapsed_time": el})
    result["laps"] = laps
    return result
