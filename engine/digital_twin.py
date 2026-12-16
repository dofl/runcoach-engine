"""Physiological Digital Twin: Personal Parameter Fitting from Athlete History.

Fits athlete-specific physiological parameters directly from historical runs rather
than relying on generic population constants:
1. Critical Speed (CS, m/s) & Anaerobic Distance Capacity (D', meters) via
   upper-envelope hyperbolic speed-duration fitting (Jones / Skiba model).
2. Runner Archetype classification (Aerobic Diesel / Balanced / Speedster).
3. Personal Fatigue Decay Time Constant (tau_atl, 5.0-10.0 days) estimated from
   post-hard-run Aerobic Efficiency recovery lag in the athlete's own history.
4. Aerobic Durability Index (long-run vs short-run efficiency retention + Pa:Hr drift).
5. Adaptive Bayesian tolerance factor updated from post-run RPE feedback.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, timedelta
from statistics import mean, median
from typing import Any

from engine.calibration import fit_hr_pace_profile, pace_zones_from_vdot
from models import Activity, Athlete, format_pace


RUN_SPORTS = {"run", "trailrun", "virtualrun", "treadmill"}


@dataclass
class DigitalTwinProfile:
    critical_speed_mps: float  # Highest sustainable aerobic speed (m/s)
    d_prime_m: float  # Finite anaerobic work capacity above CS (meters)
    archetype: str  # "aerobic_diesel", "balanced", "speedster"
    archetype_label_nl: str
    personal_atl_tau: float  # Fitted fatigue decay constant (days, default 7.0)
    personal_hard_gap_days: int  # Minimum recovery days after hard/long run (2 or 3)
    durability_index: float  # 0.0 - 1.0 (long-run HR efficiency retention)
    efficiency_trend_per_month_pct: float  # 90d efficiency slope
    hr_pace_slope: float
    hr_pace_intercept: float
    hr_pace_r2: float
    hr_pace_samples: int
    tolerance_factor: float = 1.0  # Bayesian RPE feedback multiplier (0.80 - 1.20)
    avg_decoupling_pct: float | None = None
    fitted_from_runs: int = 0
    summary_notes: list[str] = field(default_factory=list)

    @property
    def cs_pace_sec_per_km(self) -> int:
        return int(round(1000.0 / max(1.5, self.critical_speed_mps)))

    def to_dict(self) -> dict[str, Any]:
        return {
            "critical_speed_mps": round(self.critical_speed_mps, 3),
            "cs_pace_sec_per_km": self.cs_pace_sec_per_km,
            "d_prime_m": round(self.d_prime_m, 1),
            "archetype": self.archetype,
            "archetype_label_nl": self.archetype_label_nl,
            "personal_atl_tau": round(self.personal_atl_tau, 2),
            "personal_hard_gap_days": self.personal_hard_gap_days,
            "durability_index": round(self.durability_index, 2),
            "efficiency_trend_per_month_pct": round(self.efficiency_trend_per_month_pct, 2),
            "hr_pace_slope": self.hr_pace_slope,
            "hr_pace_intercept": self.hr_pace_intercept,
            "hr_pace_r2": self.hr_pace_r2,
            "hr_pace_samples": self.hr_pace_samples,
            "tolerance_factor": round(self.tolerance_factor, 3),
            "avg_decoupling_pct": (
                round(self.avg_decoupling_pct, 2) if self.avg_decoupling_pct is not None else None
            ),
            "fitted_from_runs": self.fitted_from_runs,
            "summary_notes": list(self.summary_notes),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> DigitalTwinProfile | None:
        if not data or "critical_speed_mps" not in data:
            return None
        return cls(
            critical_speed_mps=float(data["critical_speed_mps"]),
            d_prime_m=float(data.get("d_prime_m", 160.0)),
            archetype=str(data.get("archetype", "balanced")),
            archetype_label_nl=str(data.get("archetype_label_nl", "Gebalanceerd")),
            personal_atl_tau=float(data.get("personal_atl_tau", 7.0)),
            personal_hard_gap_days=int(data.get("personal_hard_gap_days", 2)),
            durability_index=float(data.get("durability_index", 0.78)),
            efficiency_trend_per_month_pct=float(data.get("efficiency_trend_per_month_pct", 0.0)),
            hr_pace_slope=float(data.get("hr_pace_slope", 0.0)),
            hr_pace_intercept=float(data.get("hr_pace_intercept", 0.0)),
            hr_pace_r2=float(data.get("hr_pace_r2", 0.0)),
            hr_pace_samples=int(data.get("hr_pace_samples", 0)),
            tolerance_factor=float(data.get("tolerance_factor", 1.0)),
            avg_decoupling_pct=data.get("avg_decoupling_pct"),
            fitted_from_runs=int(data.get("fitted_from_runs", 0)),
            summary_notes=list(data.get("summary_notes") or []),
        )


def _fit_critical_speed_and_d_prime(
    athlete: Athlete, runs: list[Activity], as_of: date
) -> tuple[float, float, str, str]:
    """Fit hyperbolic Critical Speed (CS) and D' from best efforts across duration buckets.

    Uses the 2-parameter distance-time linear form: D(t) = CS * t + D'.
    Falls back smoothly to Daniels VDOT threshold speed when maximal data is sparse.
    """
    paces = pace_zones_from_vdot(athlete.vdot)
    vdot_cs_mps = 1000.0 / paces.threshold_slow_sec  # physiological prior CS

    cutoff = as_of - timedelta(days=540)  # 18 months for maximal envelope
    # Duration buckets (seconds): short (3-8m), medium (10-25m), long (30-75m)
    buckets = [
        (180, 540),
        (600, 1500),
        (1800, 4500),
    ]
    envelope_pts: list[tuple[float, float]] = []  # (duration_sec, distance_m)

    for lo, hi in buckets:
        best_speed = 0.0
        best_pair: tuple[float, float] | None = None
        for a in runs:
            if a.run_date < cutoff or a.run_date > as_of:
                continue
            # Also incorporate stream-derived peak 6-min speed if present in raw_json
            if lo <= 360 <= hi and a.raw_json.get("peak_6min_mps"):
                spd = float(a.raw_json["peak_6min_mps"])
                if spd > best_speed and 2.0 <= spd <= 6.5:
                    best_speed = spd
                    best_pair = (360.0, spd * 360.0)

            if lo <= a.moving_time_sec <= hi and a.distance_m >= 800:
                # Only admit genuinely brisk/hard efforts into the maximal CS/D' envelope
                # (prevents easy Zone-2 60-min long runs from flattening CS and inflating D')
                gap_d = a.distance_m + 8.0 * max(0.0, a.elevation_gain_m)
                spd = gap_d / a.moving_time_sec
                hrr = max(50.0, athlete.hr_max - athlete.hr_rest)
                pct_hrr = ((a.avg_hr - athlete.hr_rest) / hrr) if a.avg_hr else 0.0
                is_brisk = (pct_hrr >= 0.76) or (spd >= vdot_cs_mps * 0.90)
                if is_brisk and spd > best_speed and 1.8 <= spd <= 6.5:
                    best_speed = spd
                    best_pair = (float(a.moving_time_sec), gap_d)
        if best_pair:
            envelope_pts.append(best_pair)

    cs_mps = vdot_cs_mps
    d_prime = 165.0

    if len(envelope_pts) >= 2:
        # Linear regression of D(t) = CS * t + D' on Pareto upper envelope
        ts = [p[0] for p in envelope_pts]
        ds = [p[1] for p in envelope_pts]
        mt = mean(ts)
        md = mean(ds)
        stt = sum((t - mt) ** 2 for t in ts)
        if stt > 1000.0:
            raw_cs = sum((t - mt) * (d - md) for t, d in envelope_pts) / stt
            raw_dp = md - raw_cs * mt
            # Sanity blend with physiological VDOT prior (avoids submax-only skew)
            if 1.9 <= raw_cs <= 5.8:
                cs_mps = 0.60 * raw_cs + 0.40 * vdot_cs_mps
            if 40.0 <= raw_dp <= 380.0:
                d_prime = 0.65 * raw_dp + 0.35 * 165.0
            elif raw_dp > 380.0:
                d_prime = 310.0
            elif raw_dp < 40.0:
                d_prime = 95.0

    # Classify runner archetype from D' relative to CS
    if d_prime >= 210.0:
        archetype = "speedster"
        label = "Snelheidstype (hoge D' — extra winst met Sub-Threshold)"
    elif d_prime <= 125.0:
        archetype = "aerobic_diesel"
        label = "Aerobe Diesel (sterke duur — extra winst met strides & tempo)"
    else:
        archetype = "balanced"
        label = "Gebalanceerde Duurloper"

    return (cs_mps, d_prime, archetype, label)


def _fit_personal_recovery_tau(
    athlete: Athlete, runs: list[Activity], as_of: date
) -> tuple[float, int]:
    """Estimate individual fatigue decay constant (tau_atl) from efficiency recovery lag.

    Measures how quickly Aerobic Efficiency (speed / HR) returns to baseline 1, 2, or 3+
    days after a substantial run (>= 35 min or load >= 40).
    """
    cutoff = as_of - timedelta(days=365)
    eff_runs = sorted(
        [
            a
            for a in runs
            if a.run_date >= cutoff
            and a.run_date <= as_of
            and a.efficiency_factor is not None
            and a.moving_time_sec >= 1200
        ],
        key=lambda a: a.run_date,
    )
    if len(eff_runs) < 10:
        return (7.0, 2)

    base_eff = median(a.efficiency_factor for a in eff_runs if a.efficiency_factor)
    lag_deltas: dict[int, list[float]] = {1: [], 2: [], 3: []}

    for i in range(len(eff_runs) - 1):
        prev = eff_runs[i]
        if prev.moving_time_sec < 2100 and prev.training_load < 40:
            continue
        nxt = eff_runs[i + 1]
        gap = (nxt.run_date - prev.run_date).days
        if gap in lag_deltas and nxt.efficiency_factor and base_eff > 0:
            pct_diff = ((nxt.efficiency_factor - base_eff) / base_eff) * 100.0
            lag_deltas[gap].append(pct_diff)

    # If efficiency is still depressed (> 2.5% below baseline) 2 days after a big run -> slower recovery
    tau = 7.0
    hard_gap = 2
    if lag_deltas[2] and mean(lag_deltas[2]) < -2.5:
        tau = 8.5
        hard_gap = 3
    elif lag_deltas[1] and len(lag_deltas[1]) >= 3 and mean(lag_deltas[1]) > -1.0:
        tau = 6.0
        hard_gap = 2
    elif lag_deltas[1] and mean(lag_deltas[1]) < -3.5:
        tau = 8.0
        hard_gap = 2

    return (tau, hard_gap)


def _fit_durability_and_efficiency_trend(
    runs: list[Activity], as_of: date
) -> tuple[float, float, float | None]:
    """Estimate Aerobic Durability (long vs short run efficiency) & 90d efficiency slope."""
    cutoff_365 = as_of - timedelta(days=365)
    valid = [
        a
        for a in runs
        if a.run_date >= cutoff_365
        and a.run_date <= as_of
        and a.efficiency_factor is not None
        and a.moving_time_sec >= 600
    ]

    # 1. Durability: ratio of long-run EF (>= 45 min) to short/medium-run EF (15-35 min)
    short_efs = [a.efficiency_factor for a in valid if 900 <= a.moving_time_sec <= 2100 and a.efficiency_factor]
    long_efs = [a.efficiency_factor for a in valid if a.moving_time_sec >= 2700 and a.efficiency_factor]
    durability = 0.78
    if len(short_efs) >= 3 and len(long_efs) >= 2:
        ratio = mean(long_efs) / max(0.01, mean(short_efs))
        # ratio ~1.00 => excellent durability (~0.92); ratio ~0.88 => moderate (~0.65)
        durability = max(0.45, min(0.98, 0.90 - max(0.0, 1.0 - ratio) * 2.2))

    # Incorporate actual intra-run Pa:Hr decoupling from Intervals.icu streams if available
    decouplings = [
        float(a.raw_json["decoupling_pct"])
        for a in valid
        if isinstance(a.raw_json, dict) and a.raw_json.get("decoupling_pct") is not None
    ]
    avg_decoupling = round(mean(decouplings), 2) if decouplings else None
    if avg_decoupling is not None:
        # <3% decoupling = strong durability; >7% = needs aerobic base
        stream_dur = max(0.45, min(0.98, 1.0 - max(0.0, avg_decoupling - 2.0) * 0.055))
        durability = 0.55 * stream_dur + 0.45 * durability

    # Blend speed-controlled intra-run GCT fatigue drift (neuromuscular durability, Maunder & Jones 2021-2023)
    gct_drifts = [
        float(a.raw_json["gct_drift_pct"])
        for a in valid
        if isinstance(a.raw_json, dict) and a.raw_json.get("gct_drift_pct") is not None
    ]
    if gct_drifts:
        avg_gct_drift = mean(gct_drifts)
        bio_dur = max(0.50, min(0.98, 1.0 - max(0.0, avg_gct_drift - 2.0) * 0.045))
        durability = 0.80 * durability + 0.20 * bio_dur

    # 2. 90-day efficiency slope (% change per month)
    cutoff_90 = as_of - timedelta(days=90)
    r90 = [a for a in valid if a.run_date >= cutoff_90 and a.efficiency_factor]
    slope_pct_month = 0.0
    if len(r90) >= 6:
        xs = [(a.run_date - cutoff_90).days for a in r90]
        ys = [a.efficiency_factor for a in r90 if a.efficiency_factor]
        mx = mean(xs)
        my = mean(ys)
        sxx = sum((x - mx) ** 2 for x in xs)
        if sxx > 50 and my > 0:
            slope_per_day = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx
            slope_pct_month = max(-8.0, min(8.0, (slope_per_day * 30.0 / my) * 100.0))

    return (round(durability, 2), round(slope_pct_month, 2), avg_decoupling)


def fit_digital_twin(
    athlete: Athlete,
    activities: list[Activity],
    as_of: date,
    prior_tolerance: float = 1.0,
) -> DigitalTwinProfile:
    """Build a complete personalized Physiological Digital Twin from an athlete's runs."""
    runs = [
        a for a in activities
        if a.run_date <= as_of and a.sport_type.lower() in RUN_SPORTS and a.moving_time_sec >= 300
    ]

    cs_mps, d_prime, archetype, arch_label = _fit_critical_speed_and_d_prime(athlete, runs, as_of)
    tau_atl, hard_gap = _fit_personal_recovery_tau(athlete, runs, as_of)
    durability, eff_slope, avg_dec = _fit_durability_and_efficiency_trend(runs, as_of)
    slope, intercept, r2, n_hr = fit_hr_pace_profile(athlete, runs, as_of)

    # Stateless EWMA RPE tolerance calibration anchored to neutral prior 1.0
    # (prevents unbounded compounding across repeated 5-min background syncs).
    tol = 1.0
    rpe_runs = [
        a for a in runs
        if (as_of - a.run_date).days <= 28 and a.perceived_effort is not None
    ]
    if rpe_runs:
        # Compare user RPE (1-10) against expected RPE from training_load / duration
        # with exponential recency weighting (half-life ~14 days) and shrinkage for small N.
        w_sum = 0.0
        diff_w_sum = 0.0
        for a in rpe_runs:
            exp_rpe = min(9.5, max(2.5, (a.training_load / max(10.0, a.moving_time_sec / 60.0)) * 5.0))
            age_d = max(0, (as_of - a.run_date).days)
            w_rpe = math.exp(-age_d / 14.0)
            w_sum += w_rpe
            diff_w_sum += (float(a.perceived_effort) - exp_rpe) * w_rpe
        mean_diff = diff_w_sum / max(1e-6, w_sum)
        # Shrinkage toward 1.0 when few RPE samples exist (full confidence at >=4 runs)
        conf = min(1.0, len(rpe_runs) / 4.0)
        # If runs feel consistently harder than model predicts -> lower tolerance slightly
        tol = max(0.84, min(1.16, 1.0 - mean_diff * 0.035 * conf))

    notes: list[str] = [
        f"Critical Speed gefit op {format_pace(1000.0 / cs_mps)} (D'={d_prime:.0f}m) → {arch_label}.",
        f"Persoonlijke hersteltijd τ₂={tau_atl:.1f} dagen (min. {hard_gap} dagen tussen zware prikkels).",
        f"Aerobe duurzaamheid: {int(durability * 100)}% (90d trend {eff_slope:+.1f}%/mnd).",
    ]
    if avg_dec is not None:
        notes.append(f"Gemiddelde intra-run Pa:Hr cardiac drift uit streams: {avg_dec:.1f}%.")

    return DigitalTwinProfile(
        critical_speed_mps=round(cs_mps, 3),
        d_prime_m=round(d_prime, 1),
        archetype=archetype,
        archetype_label_nl=arch_label,
        personal_atl_tau=round(tau_atl, 2),
        personal_hard_gap_days=hard_gap,
        durability_index=durability,
        efficiency_trend_per_month_pct=eff_slope,
        hr_pace_slope=slope,
        hr_pace_intercept=intercept,
        hr_pace_r2=r2,
        hr_pace_samples=n_hr,
        tolerance_factor=round(tol, 3),
        avg_decoupling_pct=avg_dec,
        fitted_from_runs=len(runs),
        summary_notes=notes,
    )
