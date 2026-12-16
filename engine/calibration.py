"""Physiological calibration: HR zones, Daniels VDOT pace zones, and auto-calibration."""

from __future__ import annotations

import math
from datetime import date, timedelta
from statistics import median

from models import Activity, Athlete, HeartRateZones, PaceZones


def compute_hr_zones(athlete: Athlete) -> HeartRateZones:
    """Compute 5-zone HR boundaries.

    Uses Friel LTHR model when LTHR is known (most accurate for running),
    falling back to Karvonen Heart Rate Reserve (HRR) otherwise.
    """
    hr_max = max(140, min(225, athlete.hr_max))
    hr_rest = max(35, min(100, athlete.hr_rest))
    if athlete.lthr and 115 <= athlete.lthr < hr_max:
        lthr = athlete.lthr
        z1_max = round(lthr * 0.81)
        z2_max = round(lthr * 0.89)
        z3_max = round(lthr * 0.94)
        z4_max = round(lthr * 1.00)
        return HeartRateZones(
            z1_max=max(hr_rest + 30, z1_max),
            z2_max=min(hr_max - 15, max(z1_max + 5, z2_max)),
            z3_max=min(hr_max - 10, max(z2_max + 4, z3_max)),
            z4_max=min(hr_max - 4, max(z3_max + 4, z4_max)),
            z5_max=hr_max,
        )

    hrr = max(60, hr_max - hr_rest)
    return HeartRateZones(
        z1_max=round(hr_rest + 0.60 * hrr),
        z2_max=round(hr_rest + 0.72 * hrr),
        z3_max=round(hr_rest + 0.82 * hrr),
        z4_max=round(hr_rest + 0.90 * hrr),
        z5_max=hr_max,
    )


def _vo2_from_velocity_m_per_min(v: float) -> float:
    """Daniels & Gilbert oxygen cost equation (ml/kg/min) for running velocity (m/min)."""
    return -4.60 + 0.182258 * v + 0.000104 * (v ** 2)


def _velocity_from_vo2(vo2: float) -> float:
    """Inverse of Daniels & Gilbert equation: returns running velocity in m/min."""
    a = 0.000104
    b = 0.182258
    c = -4.60 - vo2
    disc = max(0.0, b * b - 4.0 * a * c)
    return (-b + math.sqrt(disc)) / (2.0 * a)


def _pct_vo2max_for_duration_min(t_min: float) -> float:
    """Fraction of VO2max sustainable for duration t_min (Daniels & Gilbert)."""
    return (
        0.8
        + 0.1894393 * math.exp(-0.012778 * t_min)
        + 0.2989558 * math.exp(-0.1932605 * t_min)
    )


def vdot_from_performance(distance_m: float, duration_sec: float) -> float:
    """Estimate Daniels VDOT from a maximal / hard effort."""
    if distance_m < 800 or duration_sec < 180:
        return 35.0
    t_min = duration_sec / 60.0
    v_m_per_min = distance_m / t_min
    vo2 = _vo2_from_velocity_m_per_min(v_m_per_min)
    pct = _pct_vo2max_for_duration_min(t_min)
    vdot = vo2 / max(0.5, pct)
    return max(24.0, min(80.0, vdot))


def pace_sec_per_km_at_intensity(vdot: float, pct_vdot: float) -> int:
    """Return pace in sec/km corresponding to a fraction of VDOT."""
    target_vo2 = max(12.0, vdot * pct_vdot)
    v_m_per_min = max(60.0, _velocity_from_vo2(target_vo2))
    return int(round(1000.0 / v_m_per_min * 60.0))


def pace_zones_from_vdot(vdot: float, heat_factor: float = 1.0) -> PaceZones:
    """Derive training pace zones (sec/km) from VDOT with optional heat slowdown factor.

    Standard Daniels physiological fractions:
    - Easy: 66% - 72% VDOT (~25-30s/km wide for comfortable Apple Watch / Garmin pacing)
    - Steady / Marathon: 75% - 82% VDOT
    - Threshold (T): 85% - 89% VDOT
    - Interval / VO2max (I): 95% - 99% VDOT
    - Repetition / Strides (R): ~105% VDOT
    """
    hf = max(1.0, min(1.12, heat_factor))
    return PaceZones(
        easy_slow_sec=int(round(pace_sec_per_km_at_intensity(vdot, 0.66) * hf)),
        easy_fast_sec=int(round(pace_sec_per_km_at_intensity(vdot, 0.72) * hf)),
        steady_slow_sec=int(round(pace_sec_per_km_at_intensity(vdot, 0.75) * hf)),
        steady_fast_sec=int(round(pace_sec_per_km_at_intensity(vdot, 0.82) * hf)),
        threshold_slow_sec=int(round(pace_sec_per_km_at_intensity(vdot, 0.85) * hf)),
        threshold_fast_sec=int(round(pace_sec_per_km_at_intensity(vdot, 0.89) * hf)),
        interval_slow_sec=int(round(pace_sec_per_km_at_intensity(vdot, 0.94) * hf)),
        interval_fast_sec=int(round(pace_sec_per_km_at_intensity(vdot, 0.99) * hf)),
        repetition_sec=int(round(pace_sec_per_km_at_intensity(vdot, 1.04) * hf)),
    )


_NON_STEADY_KEYWORDS = (
    "interval",
    "threshold",
    "sub-threshold",
    "assessment",
    "fartlek",
    "progression",
    "progressie",
    "vo2",
    "hill",
    "heuvel",
    "sprint",
    "track",
    "baan",
    "strides",
    "tempo",
)


def _heat_speed_correction(raw: dict) -> float:
    """Inverse heat correction factor (>=1.0) for warm runs (>16°C) using weather temp in raw_json.

    Above 16°C ambient temperature, cardiac drift & thermal strain slow running pace by ~0.35%/°C.
    Applying the inverse factor during VDOT & efficiency calibration prevents false fitness drops in summer.
    """
    temp = raw.get("average_weather_temp")
    if temp is None:
        return 1.0
    try:
        t_c = float(temp)
    except (TypeError, ValueError):
        return 1.0
    if t_c <= 16.0 or t_c > 45.0:
        return 1.0
    return min(1.08, 1.0 + (t_c - 16.0) * 0.0035)


def is_cadence_locked_hr(act: Activity, athlete: Athlete | None = None) -> bool:
    """Detect optical wrist heart-rate cadence lock (sensor locking onto step frequency ~158-190 spm).

    Uses two layers so genuine Threshold / Assessment / Interval / Race runs with high HR are NOT falsely flagged:
    1. Stream-level detection (`cadence_locked` / `cadence_lock_pct >= 35%` from 30s co-tracking + step-jump analysis).
    2. Whole-run fallback (when no cadence stream exists): requires ALL of:
       - Not a named high-intensity workout (Threshold, Interval, Assessment, VO2, Tempo, Race, Progression)
       - Aerobic/easy whole-run pace (slower than steady_slow_sec when athlete VDOT is known)
       - `avg_hr >= 158`, `150 <= full_cadence <= 205`, and `|avg_hr - full_cadence| <= 5.5`
       - `max_hr` not peaking far above cadence (`max_hr <= full_cadence + 9.0`), because genuine hard
         efforts climb past cadence (e.g. max HR 184 at 171 spm) whereas optical lock stays pinned to cadence.
    """
    raw = act.raw_json if isinstance(act.raw_json, dict) else {}
    pace_s = act.avg_pace_sec_per_km
    is_fast_effort = False
    if athlete is not None and pace_s is not None:
        paces = pace_zones_from_vdot(athlete.vdot)
        if pace_s <= paces.steady_slow_sec:
            is_fast_effort = True

    # Layer 1: Stream-level co-tracking & step-jump evidence (highest reliability)
    if raw.get("cadence_locked") or float(raw.get("cadence_lock_pct") or 0.0) >= 35.0:
        return not is_fast_effort

    # Layer 2: Conservative whole-run fallback (no cadence stream available)
    name_l = (act.name or "").lower()
    if any(kw in name_l for kw in _NON_STEADY_KEYWORDS) or "race" in name_l or "wedstrijd" in name_l:
        return False

    if act.avg_hr and act.avg_cadence and act.avg_hr >= 158.0:
        cad_full = act.avg_cadence * 2.0 if act.avg_cadence < 120.0 else act.avg_cadence
        if 150.0 <= cad_full <= 205.0 and abs(act.avg_hr - cad_full) <= 5.5:
            if act.max_hr is not None and act.max_hr > cad_full + 9.0:
                return False
            if not is_fast_effort:
                return True
    return False


def estimate_vdot_from_submax_run(act: Activity, athlete: Athlete) -> float | None:
    """Estimate VDOT from a submaximal steady effort using Heart Rate Reserve (HRR) ratio.

    Priority 1 (stream-based, highest accuracy): uses the clean intra-run steady-state
    segment (`steady_mps`/`steady_hr`, or `steady5_mps`/`steady5_hr` for structured workouts)
    extracted from second-by-second streams — completely free of warm-up, cooldown & rest pauses.

    Priority 2 (whole-run fallback for CSV/legacy runs without streams): only uses genuine
    steady-state aerobic runs >= 20 min (1200s) with 58%-85% HRR, excluding interval,
    threshold, progression, and assessment workouts whose rest pauses distort whole-run averages.
    """
    hrr = max(50.0, athlete.hr_max - athlete.hr_rest)
    raw = act.raw_json if isinstance(act.raw_json, dict) else {}

    # 1. Stream-based intra-run steady-state block (WU/CD/rest-free!)
    s_mps = raw.get("steady_mps") or raw.get("steady5_mps")
    s_hr = raw.get("steady_hr") or raw.get("steady5_hr")
    if s_mps and s_hr and act.moving_time_sec >= 900:
        mps = float(s_mps)
        hr_val = float(s_hr)
        pct_hrr = (hr_val - athlete.hr_rest) / hrr
        if 1.65 <= mps <= 6.5 and 0.58 <= pct_hrr <= 0.94:
            # Apply gentle proportional elevation adjustment if the run was hilly
            elev_ratio = (
                (8.0 * max(0.0, act.elevation_gain_m)) / max(1000.0, act.distance_m)
                if act.distance_m >= 1500
                else 0.0
            )
            elev_factor = 1.0 + min(0.12, elev_ratio)
            heat_corr = _heat_speed_correction(raw)
            v_m_per_min = mps * 60.0 * elev_factor * heat_corr
            vo2_run = _vo2_from_velocity_m_per_min(v_m_per_min)
            vo2_rest = 3.5
            est_vdot = vo2_rest + (vo2_run - vo2_rest) / pct_hrr
            if 24.0 <= est_vdot <= 75.0:
                return est_vdot

    # 2. Whole-run fallback (when no intra-run streams are available)
    if is_cadence_locked_hr(act, athlete):
        return None
    if act.moving_time_sec < 1200 or act.distance_m < 2500 or not act.avg_hr:
        return None
    name_l = (act.name or "").lower()
    if any(kw in name_l for kw in _NON_STEADY_KEYWORDS):
        return None
    vi = raw.get("icu_variability_index")
    if vi is not None and float(vi) > 1.08:
        return None
    pct_hrr = (act.avg_hr - athlete.hr_rest) / hrr
    # Whole-run fallback capped at 85% HRR (above 85% HRR non-stream runs are typically threshold/intervals)
    if pct_hrr < 0.58 or pct_hrr > 0.85:
        return None
    # Grade-adjusted distance (10m gain ≈ +80m flat energy cost) + inverse heat correction
    adj_dist = act.distance_m + 8.0 * max(0.0, act.elevation_gain_m)
    heat_corr = _heat_speed_correction(raw)
    v_m_per_min = (adj_dist / (act.moving_time_sec / 60.0)) * heat_corr
    vo2_run = _vo2_from_velocity_m_per_min(v_m_per_min)
    # %HRR tracks %VO2R closely (Swain et al.)
    vo2_rest = 3.5
    est_vdot = vo2_rest + (vo2_run - vo2_rest) / pct_hrr
    if 24.0 <= est_vdot <= 75.0:
        return est_vdot
    return None


def fit_hr_pace_profile(
    athlete: Athlete, activities: list[Activity], as_of: date, lookback_days: int = 180
) -> tuple[float, float, float, int]:
    """Fit a recency-weighted linear regression of running speed (m/min) vs avg HR (bpm).

    Returns (slope, intercept, r_squared, sample_count).
    Uses exponential recency half-life of 60 days so recent fitness dominates.
    """
    cutoff = as_of - timedelta(days=lookback_days)
    pts: list[tuple[float, float, float]] = []  # (hr, speed_m_min, weight)
    for a in activities:
        if (
            a.run_date < cutoff
            or a.run_date > as_of
            or a.sport_type.lower() not in ("run", "trailrun", "virtualrun", "treadmill")
            or a.moving_time_sec < 600
            or a.distance_m < 1500
            or not a.avg_hr
            or is_cadence_locked_hr(a, athlete)
            or not (athlete.hr_rest + 25 <= a.avg_hr <= athlete.hr_max)
        ):
            continue
        age_days = max(0, (as_of - a.run_date).days)
        w = math.exp(-age_days / 60.0)
        adj_dist = a.distance_m + 8.0 * max(0.0, a.elevation_gain_m)
        spd = adj_dist / (a.moving_time_sec / 60.0)
        if 85.0 <= spd <= 350.0:
            pts.append((a.avg_hr, spd, w))

    n = len(pts)
    if n < 5:
        return (0.0, 0.0, 0.0, n)

    w_sum = sum(w for _, _, w in pts)
    mx = sum(x * w for x, _, w in pts) / w_sum
    my = sum(y * w for _, y, w in pts) / w_sum
    sxx = sum(w * (x - mx) ** 2 for x, _, w in pts)
    syy = sum(w * (y - my) ** 2 for _, y, w in pts)
    sxy = sum(w * (x - mx) * (y - my) for x, y, w in pts)

    if sxx < 10.0 or syy < 5.0:
        return (0.0, 0.0, 0.0, n)

    slope = sxy / sxx
    intercept = my - slope * mx
    r2 = max(0.0, min(1.0, (sxy ** 2) / (sxx * syy)))
    if slope <= 0:
        return (0.0, 0.0, 0.0, n)
    return (round(slope, 4), round(intercept, 2), round(r2, 3), n)


def predict_race_times(
    vdot: float, weekly_km_avg: float = 15.0, longest_km_recent: float = 8.0
) -> tuple[int, int, int]:
    """Predict realistic 5K, 10K, and Half Marathon times (seconds) from VDOT + durability.

    Applies a volume-aware Riegel durability exponent (1.06 for high-volume runners,
    1.08-1.11 for lower-volume recreational runners) so longer race predictions remain
    physiologically honest.
    """
    # Exact 5K velocity from Daniels equations via binary search on duration
    lo_min, hi_min = 12.0, 45.0
    for _ in range(28):
        mid = (lo_min + hi_min) / 2.0
        v = 5000.0 / mid
        est_vdot = _vo2_from_velocity_m_per_min(v) / max(0.5, _pct_vo2max_for_duration_min(mid))
        if est_vdot > vdot:
            lo_min = mid
        else:
            hi_min = mid
    t5k_sec = ((lo_min + hi_min) / 2.0) * 60.0

    # Durability-adjusted Riegel exponent based on real weekly mileage & long run
    if weekly_km_avg >= 45.0 and longest_km_recent >= 16.0:
        exp_10k, exp_hm = 1.06, 1.065
    elif weekly_km_avg >= 25.0 and longest_km_recent >= 11.0:
        exp_10k, exp_hm = 1.07, 1.085
    else:
        exp_10k, exp_hm = 1.08, 1.105

    t10k_sec = t5k_sec * (2.0 ** exp_10k)
    thm_sec = t5k_sec * ((21.0975 / 5.0) ** exp_hm)
    return (int(round(t5k_sec)), int(round(t10k_sec)), int(round(thm_sec)))


def calibrate_athlete_from_activities(
    athlete: Athlete, activities: list[Activity], as_of: date
) -> tuple[Athlete, list[str]]:
    """Update athlete VDOT, baseline efficiency, assessment dates & HR bounds from recent runs.

    Recognizes assessments both by title AND physiologically (e.g. an Apple Watch run
    titled 'Hardloopsessie' of 10-35 min peaking at >= 93% HRmax is a valid 6-min/speed
    calibration effort, and 4+ recent HR+pace runs already calibrate running economy).
    """
    notes: list[str] = []
    cutoff = as_of - timedelta(days=120)
    runs = [
        a
        for a in activities
        if a.run_date >= cutoff
        and a.run_date <= as_of
        and a.sport_type.lower() in ("run", "trailrun", "virtualrun", "treadmill")
        and a.distance_m >= 1000
        and a.moving_time_sec >= 300
    ]
    if not runs:
        return athlete, notes

    # 1. Check for plausible higher observed HR max (ignore spikes > 215 and cadence-locked runs)
    valid_max_hrs = [
        int(round(a.max_hr))
        for a in runs
        if a.max_hr and 155 <= a.max_hr <= 215 and not is_cadence_locked_hr(a, athlete)
    ]
    if valid_max_hrs:
        observed_max = max(valid_max_hrs)
        if observed_max > athlete.hr_max and observed_max <= athlete.hr_max + 12:
            athlete.hr_max = observed_max
            notes.append(f"HR max bijgesteld naar {observed_max} bpm op basis van recente run.")

    # 2. Detect assessments (by name or physiological signature) and compute VDOT samples
    hard_vdots: list[tuple[float, int]] = []  # (vdot, age_days)
    submax_samples: list[tuple[float, float, bool]] = []  # (vdot, weight, is_stream)
    eff_values: list[float] = []
    hr_runs_45d: list[Activity] = []

    for a in runs:
        name_l = a.name.lower()
        age_days = max(0, (as_of - a.run_date).days)
        raw = a.raw_json if isinstance(a.raw_json, dict) else {}
        heat_corr = _heat_speed_correction(raw)
        is_6min_name = "6 min" in name_l or "6-min" in name_l or "assessment" in name_l
        # Physiological signature of a TAO 6-min assessment (incl. WU/CD: 10-35 min with peak >= 93% HRmax)
        is_phys_speed_test = bool(
            a.max_hr
            and a.max_hr >= athlete.hr_max * 0.93
            and 600 <= a.moving_time_sec <= 2400
        )
        # Or a solid threshold/tempo/race run (>= 25 min peaking >= 90% HRmax)
        is_hard_calibration_run = bool(
            a.max_hr
            and a.max_hr >= athlete.hr_max * 0.90
            and a.moving_time_sec >= 1500
        )

        peak6_mps = float(raw.get("peak_6min_mps") or 0.0)
        if peak6_mps >= 2.2 and (is_6min_name or is_phys_speed_test):
            hard_vdots.append((vdot_from_performance(peak6_mps * 360.0 * heat_corr, 360), age_days))
            if not athlete.last_6min_assessment or a.run_date.isoformat() > athlete.last_6min_assessment:
                athlete.last_6min_assessment = a.run_date.isoformat()
        elif is_6min_name and 300 <= a.moving_time_sec <= 480:
            adj_d = (a.distance_m + 8.0 * max(0.0, a.elevation_gain_m)) * heat_corr
            v = vdot_from_performance(adj_d, a.moving_time_sec)
            hard_vdots.append((v, age_days))
            if not athlete.last_6min_assessment or a.run_date.isoformat() > athlete.last_6min_assessment:
                athlete.last_6min_assessment = a.run_date.isoformat()
        elif is_phys_speed_test or is_hard_calibration_run:
            if not athlete.last_6min_assessment or a.run_date.isoformat() > athlete.last_6min_assessment:
                athlete.last_6min_assessment = a.run_date.isoformat()

        if "economy" in name_l and a.distance_m >= 2800:
            if not athlete.last_economy_assessment or a.run_date.isoformat() > athlete.last_economy_assessment:
                athlete.last_economy_assessment = a.run_date.isoformat()

        # Near-maximal continuous effort detection (avg HR >= 90% HRmax for >= 15 min) with grade + heat adjustment
        if (
            a.avg_hr
            and a.avg_hr >= athlete.hr_max * 0.90
            and a.moving_time_sec >= 900
            and not is_cadence_locked_hr(a, athlete)
        ):
            adj_d = (a.distance_m + 8.0 * max(0.0, a.elevation_gain_m)) * heat_corr
            hard_vdots.append((vdot_from_performance(adj_d, a.moving_time_sec), age_days))

        sub_v = estimate_vdot_from_submax_run(a, athlete)
        if sub_v is not None:
            has_long_stream = bool(raw.get("steady_mps"))
            has_short_stream = bool(raw.get("steady5_mps"))
            is_stream = has_long_stream or has_short_stream
            stream_mult = 1.75 if has_long_stream else (1.20 if has_short_stream else 1.0)
            # Longer steady runs (>= 40m) carry higher physiological confidence than short 20-28m runs
            dur_conf = min(1.0, max(0.55, a.moving_time_sec / 2400.0))
            if any(kw in name_l for kw in ("progression", "progressie", "interval", "threshold")):
                dur_conf *= 0.75
            w_sample = math.exp(-age_days / 45.0) * stream_mult * dur_conf
            submax_samples.append((sub_v, w_sample, is_stream))

        if a.avg_hr and a.avg_hr > athlete.hr_rest + 25 and a.moving_time_sec >= 600:
            if (as_of - a.run_date).days <= 45:
                hr_runs_45d.append(a)

    # Steady-state (>= 20 min) Efficiency Factor baseline over last 180d (avoids 10-min HR warm-up lag inflation)
    eff_cutoff = as_of - timedelta(days=180)
    for a in activities:
        if (
            eff_cutoff <= a.run_date <= as_of
            and a.sport_type.lower() in ("run", "trailrun", "virtualrun", "treadmill")
            and a.avg_hr
            and not is_cadence_locked_hr(a, athlete)
            and a.avg_hr > athlete.hr_rest + 25
            and a.moving_time_sec >= 1200
            and a.distance_m >= 2000
        ):
            adj_dist = a.distance_m + 8.0 * max(0.0, a.elevation_gain_m)
            speed_m_min = adj_dist / (a.moving_time_sec / 60.0)
            eff_values.append(speed_m_min / a.avg_hr)

    # If the athlete has >= 4 recent runs with HR & pace data, running economy is already calibrated
    if len(hr_runs_45d) >= 4:
        latest_hr_date = max(a.run_date for a in hr_runs_45d).isoformat()
        if not athlete.last_economy_assessment or latest_hr_date > athlete.last_economy_assessment:
            athlete.last_economy_assessment = latest_hr_date

    # Idempotent (stateless) Robust Huber-Weighted VDOT Estimator
    # Computing directly from the 120-day evidence pool guarantees 100% idempotency across
    # repeated background syncs / manual recalculations (zero compounding drift!).
    target_vdot: float | None = None
    sub_target: float | None = None
    has_stream_sub = any(is_s for _, _, is_s in submax_samples)
    if len(submax_samples) >= 2 or has_stream_sub:
        weights = [w for _, w, _ in submax_samples]
        values = [v for v, _, _ in submax_samples]
        # Single-run dominance cap: when >=3 runs exist, no single run may exceed 35% of total weight
        if len(weights) >= 3:
            for _ in range(3):
                tot = sum(weights)
                if tot <= 0:
                    break
                cap_w = 0.35 * tot
                weights = [min(w, cap_w) for w in weights]
        # 1. Weighted median as robust center
        paired = sorted(zip(values, weights), key=lambda item: item[0])
        total_w = sum(w for _, w in paired)
        cum_w = 0.0
        med_v = paired[-1][0]
        for v_s, w_s in paired:
            cum_w += w_s
            if cum_w >= 0.50 * total_w:
                med_v = v_s
                break
        # 2. One-step Huber-damped weighted mean around median (delta = 1.5 VDOT points)
        # Allows a strong new run to pull VDOT upward gently without letting a single outlier hijack zones.
        delta_h = 1.5
        h_num = 0.0
        h_den = 0.0
        for v_s, w_s in paired:
            resid = abs(v_s - med_v)
            h_scale = 1.0 if resid <= delta_h else (delta_h / resid)
            hw = w_s * h_scale
            h_num += v_s * hw
            h_den += hw
        sub_target = (h_num / h_den) if h_den > 0 else med_v

    hard_target = None
    if hard_vdots:
        # Apply gentle recency decay for hard efforts older than 45d and outlier protection
        decayed_hard: list[float] = []
        for hv, age_d in hard_vdots:
            # Outlier guard: reject single uncorroborated GPS spike > 7 VDOT above submax estimate
            if sub_target is not None and len(hard_vdots) == 1 and hv > sub_target + 7.0:
                continue
            decay = max(0.94, 1.0 - max(0, age_d - 45) * 0.0008)
            decayed_hard.append(hv * decay)
        if decayed_hard:
            hard_target = max(decayed_hard)

    if hard_target is not None and (sub_target is None or hard_target >= sub_target):
        target_vdot = hard_target
    elif sub_target is not None:
        target_vdot = sub_target

    if target_vdot is not None:
        new_vdot = round(max(25.0, min(75.0, target_vdot)), 2)
        if abs(new_vdot - athlete.vdot) >= 0.15:
            notes.append(f"VDOT gekalibreerd van {athlete.vdot:.1f} naar {new_vdot:.1f}.")
            athlete.vdot = new_vdot
            athlete.vdot_updated_at = as_of.isoformat()

    if len(eff_values) >= 3:
        athlete.baseline_efficiency = round(median(eff_values), 4)

    return athlete, notes
