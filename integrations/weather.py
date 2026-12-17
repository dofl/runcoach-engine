"""Open-Meteo weather integration with running heat-stress pace adjustment."""

from __future__ import annotations

import logging
import threading
import time
from datetime import date

import requests

from models import WeatherDay


logger = logging.getLogger(__name__)

_WEATHER_CACHE_TTL_SEC = 3600.0
_WEATHER_CACHE_LOCK = threading.Lock()
_WEATHER_CACHE: dict[tuple[float, float, int], tuple[float, dict[date, WeatherDay]]] = {}


def compute_heat_pace_factor(temp_c: float, humidity_pct: float) -> tuple[float, str]:
    """Compute pace slowdown factor (>1.0) and Dutch advisory for temperature + humidity.

    Based on endurance running heat-stress curves (Ely et al. / dew-point load).
    Ideal cool running temp is <= 14C. Above ~16C with humidity, cardiovascular drift increases.
    """
    # Approximate dew point (Magnus-like linear approximation, accurate enough for 5-40C)
    dew_point = temp_c - ((100.0 - humidity_pct) / 5.0)
    combined_index = temp_c + max(0.0, dew_point - 10.0) * 0.55

    advisory = ""
    if temp_c <= 0.5:
        advisory = "Kans op gladheid/vorst — pas op in bochten"
        return (1.0, advisory)
    if combined_index <= 16.0:
        return (1.0, "")
    if combined_index <= 21.0:
        factor = 1.0 + (combined_index - 16.0) * 0.004  # up to +2.0%
        return (round(factor, 4), "")
    if combined_index <= 27.0:
        factor = 1.02 + (combined_index - 21.0) * 0.0065  # up to ~+5.9%
        advisory = "Warm loopweer — drink extra, streeftempo is rustiger gezet"
        return (round(factor, 4), advisory)
    factor = min(1.10, 1.059 + (combined_index - 27.0) * 0.008)
    advisory = "Hittewaarschuwing — loop vroeg/laat en houd het streeftempo rustig"
    return (round(factor, 4), advisory)


def fetch_weather_forecast(
    lat: float, lon: float, days: int = 14, timeout: int = 8
) -> dict[date, WeatherDay]:
    """Fetch 14-day daily forecast from Open-Meteo (free, no API key required)."""
    forecast_days = min(16, max(1, days))
    cache_key = (round(lat, 2), round(lon, 2), forecast_days)
    now_ts = time.monotonic()
    with _WEATHER_CACHE_LOCK:
        cached = _WEATHER_CACHE.get(cache_key)
        if cached and (now_ts - cached[0]) < _WEATHER_CACHE_TTL_SEC:
            return dict(cached[1])

    url = "https://api.open-meteo.com/v1/forecast"
    params = {
        "latitude": lat,
        "longitude": lon,
        "daily": (
            "weather_code,temperature_2m_max,temperature_2m_mean,"
            "relative_humidity_2m_mean,precipitation_sum,wind_speed_10m_max"
        ),
        "forecast_days": forecast_days,
        "timezone": "Europe/Amsterdam",
    }
    try:
        resp = requests.get(url, params=params, timeout=timeout)
        resp.raise_for_status()
        data = resp.json().get("daily", {})
    except Exception as exc:
        logger.warning("Open-Meteo weather fetch failed (lat=%.2f, lon=%.2f): %s", lat, lon, exc)
        return {}

    dates = data.get("time") or []
    t_max = data.get("temperature_2m_max") or []
    t_mean = data.get("temperature_2m_mean") or []
    hum = data.get("relative_humidity_2m_mean") or []
    precip = data.get("precipitation_sum") or []
    wind = data.get("wind_speed_10m_max") or []
    codes = data.get("weather_code") or []

    result: dict[date, WeatherDay] = {}
    for i, d_str in enumerate(dates):
        try:
            d = date.fromisoformat(d_str)
            tm = float(t_max[i]) if i < len(t_max) and t_max[i] is not None else 15.0
            tavg = float(t_mean[i]) if i < len(t_mean) and t_mean[i] is not None else tm - 2.0
            rh = float(hum[i]) if i < len(hum) and hum[i] is not None else 65.0
            pr = float(precip[i]) if i < len(precip) and precip[i] is not None else 0.0
            wd = float(wind[i]) if i < len(wind) and wind[i] is not None else 10.0
            wc = int(codes[i]) if i < len(codes) and codes[i] is not None else 0
        except Exception as exc:
            logger.warning("Failed to parse Open-Meteo day entry %s: %s", d_str, exc)
            continue

        # Weighted blend of daily mean & max temp avoids over-penalizing morning/evening runs
        effective_temp = 0.65 * tavg + 0.35 * tm
        factor, advisory = compute_heat_pace_factor(effective_temp, rh)
        if wd >= 45 and not advisory:
            advisory = "Hard waaiend — focus op inspanning/hartslag i.p.v. tempo"
        elif pr >= 10 and not advisory:
            advisory = "Veel regen verwacht"

        result[d] = WeatherDay(
            forecast_date=d,
            temp_max_c=tm,
            temp_mean_c=tavg,
            humidity_pct=rh,
            wind_kmh=wd,
            precip_mm=pr,
            weather_code=wc,
            heat_pace_factor=factor,
            advisory=advisory,
        )

    if result:
        with _WEATHER_CACHE_LOCK:
            _WEATHER_CACHE[cache_key] = (time.monotonic(), dict(result))
    return result
