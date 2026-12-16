"""Second-by-second physiological stream metrics & step-by-step workout execution analysis.

Evidence-based methods:
1. Second-by-second Banister TRIMP (iTRIMP / Morton-Banister sex-specific exponential integral)
   over non-cadence-locked active seconds — corrects Jensen's inequality on intervals/progressions.
2. 30-second rolling 4th-power Normalized Speed (Coggan / Skiba NGP principle) — captures true
   metabolic cost of pace fluctuations without sensitivity to 1-second GPS jitter.
3. True 5-Zone HR Time-in-Zone distribution (Seiler 2010 / Lucía) from clean HR stream.
4. Step-by-step PlannedWorkout execution alignment using raw 1 Hz watch distance streams
   (zero-lag Δdistance/Δtime) + watch FIT lap boundaries when matched, avoiding the 10–15s
   smoothing lag of Intervals.icu's velocity_smooth on short strides/intervals.
"""

from __future__ import annotations

import math
from typing import Any

from engine.calibration import compute_hr_zones
from models import Athlete, PlannedWorkout, WorkoutStep


def _derive_raw_velocities(
    times: list[float],
    velocities: list[float],
    distances: list[float] | None = None,
) -> tuple[list[float], bool]:
    """Derive unsmoothed 1 Hz velocities from raw watch distance stream (Δd/Δt) when available."""
    n = len(times)
    if n == 0:
        return [], False
    has_dist = bool(distances is not None and len(distances) >= n and n >= 2)
    if has_dist:
        d_first = float(distances[0] or 0.0)
        d_last = float(distances[n - 1] or 0.0)
        if d_last - d_first < 50.0:
            has_dist = False

    if not has_dist:
        m = min(n, len(velocities))
        return [float(velocities[i] or 0.0) if i < m else 0.0 for i in range(n)], False

    raw_v = [0.0] * n
    for i in range(1, n):
        dt = float(times[i] - times[i - 1])
        dd = float(distances[i] or 0.0) - float(distances[i - 1] or 0.0)
        if 0.0 < dt <= 15.0 and -1.0 <= dd <= dt * 8.5:
            raw_v[i] = max(0.0, dd / dt)
        elif i < len(velocities):
            raw_v[i] = float(velocities[i] or 0.0)
    raw_v[0] = raw_v[1] if n > 1 else (float(velocities[0] or 0.0) if velocities else 0.0)
    return raw_v, True


def _centered_velocity_stream(
    times: list[float],
    raw_v: list[float],
    distances: list[float] | None,
    half_window_sec: float,
) -> list[float]:
    """Compute zero-lag symmetric rolling velocity over [t - h, t + h]."""
    n = len(times)
    out = [0.0] * n
    if n == 0:
        return out
    lo = 0
    hi = 0
    use_dist = bool(distances is not None and len(distances) >= n)
    if use_dist:
        for i in range(n):
            ti = float(times[i])
            while lo < i and (ti - float(times[lo])) > half_window_sec:
                lo += 1
            while hi + 1 < n and (float(times[hi + 1]) - ti) <= half_window_sec:
                hi += 1
            dt = float(times[hi]) - float(times[lo])
            dd = float(distances[hi] or 0.0) - float(distances[lo] or 0.0)
            if dt >= 2.0 and 0.0 <= dd <= dt * 8.5:
                out[i] = dd / dt
            else:
                out[i] = raw_v[i]
        return out

    for i in range(n):
        ti = float(times[i])
        while lo < i and (ti - float(times[lo])) > half_window_sec:
            lo += 1
        while hi + 1 < n and (float(times[hi + 1]) - ti) <= half_window_sec:
            hi += 1
        vals = [raw_v[j] for j in range(lo, hi + 1) if 0.8 <= raw_v[j] <= 7.5]
        out[i] = (sum(vals) / len(vals)) if vals else raw_v[i]
    return out


def _align_segments_to_watch_laps(
    segments: list[dict[str, Any]],
    times: list[float],
    watch_intervals: list[dict[str, Any]] | None,
) -> list[tuple[float, float]] | None:
    """Match planned WorkoutSteps sequentially to watch FIT laps when the structured workout aligns."""
    if not segments or not times or not watch_intervals:
        return None
    n_t = len(times)
    laps: list[tuple[float, float, float]] = []
    for iv in watch_intervals:
        if not isinstance(iv, dict):
            continue
        st_i = iv.get("start_index")
        en_i = iv.get("end_index")
        if st_i is None or en_i is None:
            continue
        st_idx = max(0, min(n_t - 1, int(st_i)))
        en_idx = max(st_idx, min(n_t - 1, int(en_i) - 1))
        t_s = float(times[st_idx])
        t_e = float(times[en_idx])
        dur = float(iv.get("elapsed_time") or max(0.0, t_e - t_s + 1.0))
        if dur <= 0.0:
            continue
        laps.append((t_s, t_e, dur))

    if len(laps) < 2:
        return None

    matched: list[tuple[float, float]] = []
    lap_cursor = 0
    for seg in segments:
        target = float(seg["planned_sec"])
        tol = max(4.0, min(16.0, target * 0.14))
        acc_dur = 0.0
        best_end: int | None = None
        best_err = float("inf")
        j = lap_cursor
        while j < len(laps):
            acc_dur += laps[j][2]
            err = abs(acc_dur - target)
            if err <= tol and err <= best_err:
                best_err = err
                best_end = j
            if acc_dur > target + tol:
                break
            j += 1
        if best_end is None:
            break
        matched.append((laps[lap_cursor][0], laps[best_end][1]))
        lap_cursor = best_end + 1

    min_req = max(2, int(math.ceil(len(segments) * 0.75)))
    if len(matched) < min_req:
        return None

    if len(matched) < len(segments):
        cursor_t = matched[-1][1]
        for seg in segments[len(matched):]:
            dur = float(seg["planned_sec"])
            matched.append((cursor_t, cursor_t + dur))
            cursor_t += dur
    return matched


def minetti_cost_ratio(grade: float) -> float:
    """Minetti et al. (2002) running energy-cost ratio C(i) / C(0) vs flat ground."""
    i = max(-0.35, min(0.35, float(grade)))
    c = 155.4 * (i ** 5) - 30.4 * (i ** 4) - 43.3 * (i ** 3) + 46.3 * (i ** 2) + 19.5 * i + 3.6
    return max(0.75, min(1.85, c / 3.6))


def compute_biomech_and_grade(
    times: list[float],
    velocities: list[float],
    distances: list[float] | None = None,
    altitudes: list[float] | None = None,
    stance_times: list[float] | None = None,
    vertical_oscillations: list[float] | None = None,
    step_lengths: list[float] | None = None,
) -> dict[str, Any]:
    """Compute Minetti (2002) grade/eccentric downhill metrics and speed-controlled GCT/VR drift.

    Device-specific safeguards (validated on Apple Watch Series 9 ~0.18 Hz sparse dynamics &
    Garmin Forerunner 165 1 Hz dynamics):
    - Grade uses a 30m distance window + +-2.0% deadband so flat-road barometer noise = 1.000x.
    - Eccentric downhill multiplier activates only with >=200m of steep downhill (grade <= -3.5%).
    - GCT/Vertical-Ratio drift requires runs >=30m (excluding 5m warmup), strict +-7% speed
      matching around median speed, and >=40 valid samples per half (Apple Watch sparse-safe).
    """
    out: dict[str, Any] = {}
    raw_v, has_dist = _derive_raw_velocities(times, velocities, distances)
    n = min(len(times), len(raw_v))
    if n < 60:
        return out
    cent_v = _centered_velocity_stream(times[:n], raw_v[:n], distances if has_dist else None, half_window_sec=4.5)

    # 1. Minetti GAP & Eccentric Downhill impact (30m rolling distance window, +-2% deadband)
    if has_dist and distances is not None and altitudes is not None and len(altitudes) >= n:
        total_d = max(1.0, float(distances[n - 1] or 0.0) - float(distances[0] or 0.0))
        steep_down_m = 0.0
        gap_ratios: list[float] = []
        lo = 0
        for i in range(1, n):
            di = float(distances[i] or 0.0)
            while lo < i and (di - float(distances[lo] or 0.0)) > 30.0:
                lo += 1
            dd = di - float(distances[lo] or 0.0)
            step_d = max(0.0, di - float(distances[i - 1] or 0.0))
            if dd >= 25.0 and altitudes[i] is not None and altitudes[lo] is not None:
                gr = (float(altitudes[i]) - float(altitudes[lo])) / dd
                if -0.35 <= gr <= 0.35:
                    if abs(gr) >= 0.02:
                        gap_ratios.append(minetti_cost_ratio(gr))
                        if gr <= -0.035:
                            steep_down_m += step_d
                    else:
                        gap_ratios.append(1.0)
        if len(gap_ratios) >= 60:
            out["minetti_gap_mult"] = round(sum(gap_ratios) / len(gap_ratios), 4)
        if steep_down_m >= 200.0:
            out["eccentric_downhill_mult"] = round(1.0 + min(0.25, (steep_down_m / total_d) * 0.85), 3)
        else:
            out["eccentric_downhill_mult"] = 1.0

    # 2. Speed-controlled intra-run GCT & Vertical-Ratio drift (Paquette 2020; Maunder & Jones 2021-2023)
    total_t = float(times[n - 1]) - float(times[0])
    if total_t >= 1800.0 and stance_times is not None and len(stance_times) >= n:
        t_cut = float(times[0]) + 300.0
        t_mid = t_cut + (float(times[n - 1]) - t_cut) / 2.0
        active_vs = [cent_v[i] for i in range(n) if float(times[i]) >= t_cut and 1.5 <= cent_v[i] <= 6.0]
        if len(active_vs) >= 120:
            med_v = sorted(active_vs)[len(active_vs) // 2]
            g1: list[float] = []
            g2: list[float] = []
            vo1: list[float] = []
            vo2: list[float] = []
            sl1: list[float] = []
            sl2: list[float] = []
            for i in range(n):
                ti = float(times[i])
                if ti < t_cut:
                    continue
                if abs(cent_v[i] - med_v) / med_v > 0.07:
                    continue
                is_h1 = ti <= t_mid
                st_val = stance_times[i]
                if st_val is not None and 150.0 <= float(st_val) <= 420.0:
                    (g1 if is_h1 else g2).append(float(st_val))
                if vertical_oscillations is not None and i < len(vertical_oscillations):
                    vo_val = vertical_oscillations[i]
                    if vo_val is not None and float(vo_val) > 0.0:
                        v_mm = float(vo_val) * 10.0 if float(vo_val) < 25.0 else float(vo_val)
                        if 30.0 <= v_mm <= 180.0:
                            (vo1 if is_h1 else vo2).append(v_mm)
                if step_lengths is not None and i < len(step_lengths):
                    sl_val = step_lengths[i]
                    if sl_val is not None and float(sl_val) > 0.0:
                        s_mm = float(sl_val) * 1000.0 if float(sl_val) < 5.0 else float(sl_val)
                        if 400.0 <= s_mm <= 2200.0:
                            (sl1 if is_h1 else sl2).append(s_mm)
            if len(g1) >= 40 and len(g2) >= 40:
                mg1 = sum(g1) / len(g1)
                mg2 = sum(g2) / len(g2)
                out["gct_drift_pct"] = round(((mg2 - mg1) / mg1) * 100.0, 2)
            if len(vo1) >= 40 and len(vo2) >= 40 and len(sl1) >= 40 and len(sl2) >= 40:
                vr1 = (sum(vo1) / len(vo1)) / (sum(sl1) / len(sl1)) * 100.0
                vr2 = (sum(vo2) / len(vo2)) / (sum(sl2) / len(sl2)) * 100.0
                out["vr_drift_pct"] = round(((vr2 - vr1) / vr1) * 100.0, 2)
    return out


def compute_submax_hrr60(
    times: list[float],
    filtered_hrs: list[float],
    watch_intervals: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Passively log Lamberts & Daanen standardized HRR60 after structured work intervals (>=145 bpm)."""
    if not watch_intervals or len(times) < 120 or len(filtered_hrs) < 120:
        return {}
    n = min(len(times), len(filtered_hrs))
    drops: list[float] = []
    for idx in range(len(watch_intervals) - 1):
        work = watch_intervals[idx]
        rec = watch_intervals[idx + 1]
        if not isinstance(work, dict) or not isinstance(rec, dict):
            continue
        w_dur = float(work.get("elapsed_time") or 0.0)
        r_dur = float(rec.get("elapsed_time") or 0.0)
        if w_dur < 60.0 or r_dur < 60.0:
            continue
        en_i = work.get("end_index")
        if en_i is None:
            continue
        t_end = float(times[max(0, min(n - 1, int(en_i) - 1))])
        end_hrs = [
            float(filtered_hrs[i])
            for i in range(n)
            if (t_end - 15.0) <= float(times[i]) <= t_end and 90.0 <= float(filtered_hrs[i] or 0.0) <= 220.0
        ]
        rec_hrs = [
            float(filtered_hrs[i])
            for i in range(n)
            if (t_end + 45.0) <= float(times[i]) <= (t_end + 60.0) and 90.0 <= float(filtered_hrs[i] or 0.0) <= 220.0
        ]
        if len(end_hrs) >= 8 and len(rec_hrs) >= 8:
            hr_end = sum(end_hrs) / len(end_hrs)
            hr_60 = sum(rec_hrs) / len(rec_hrs)
            if hr_end >= 145.0 and 0.0 <= (hr_end - hr_60) <= 85.0:
                drops.append(hr_end - hr_60)
    if not drops:
        return {}
    return {"hrr60_bpm": round(sum(drops) / len(drops), 1)}


def compute_stream_physiology(
    times: list[float],
    velocities: list[float],
    filtered_hrs: list[float],
    athlete: Athlete,
    distances: list[float] | None = None,
    altitudes: list[float] | None = None,
) -> dict[str, Any]:
    """Compute second-by-second TRIMP, 30s Normalized GAP Speed, and 5-zone HR time-in-zone."""
    out: dict[str, Any] = {}
    raw_v, has_dist = _derive_raw_velocities(times, velocities, distances)
    n = min(len(times), len(raw_v))
    if n < 60:
        return out

    # Apply per-second Minetti (2002) GAP when 30m-windowed altitude stream is available (+-2% deadband)
    eff_v = list(raw_v[:n])
    gap_applied = False
    if has_dist and distances is not None and altitudes is not None and len(altitudes) >= n:
        lo = 0
        valid_grades = 0
        for i in range(1, n):
            di = float(distances[i] or 0.0)
            while lo < i and (di - float(distances[lo] or 0.0)) > 30.0:
                lo += 1
            dd = di - float(distances[lo] or 0.0)
            if dd >= 25.0 and altitudes[i] is not None and altitudes[lo] is not None:
                gr = (float(altitudes[i]) - float(altitudes[lo])) / dd
                if -0.35 <= gr <= 0.35:
                    valid_grades += 1
                    if abs(gr) >= 0.02:
                        eff_v[i] = raw_v[i] * minetti_cost_ratio(gr)
        gap_applied = valid_grades >= 60

    # --- 1. 30-second rolling 4th-power Normalized Speed (Coggan / Skiba NGP) ---
    # Smooths 1-second GPS jitter while weighting surges super-linearly (v^4)
    active_v: list[float] = []
    rolling_4th: list[float] = []
    left = 0
    v_sum = 0.0
    v_cnt = 0
    for right in range(n):
        vr = float(eff_v[right] or 0.0)
        if 1.0 <= vr <= 7.5:
            active_v.append(vr)
            v_sum += vr
            v_cnt += 1
        while left < right and (times[right] - times[left]) > 30.0:
            vl = float(eff_v[left] or 0.0)
            if 1.0 <= vl <= 7.5:
                v_sum -= vl
                v_cnt -= 1
            left += 1
        span = times[right] - times[left]
        if span >= 25.0 and v_cnt >= 15:
            avg30 = v_sum / v_cnt
            if 1.2 <= avg30 <= 7.0:
                rolling_4th.append(avg30 ** 4)

    if len(rolling_4th) >= 30 and len(active_v) >= 60:
        mean_active = sum(active_v) / len(active_v)
        norm_spd = (sum(rolling_4th) / len(rolling_4th)) ** 0.25
        # Guard against extreme GPS tunnel spikes (> +18% above mean active speed)
        norm_spd = min(norm_spd, mean_active * 1.18)
        if 1.4 <= norm_spd <= 7.0:
            out["norm_speed_mps"] = round(norm_spd, 3)
            if gap_applied:
                out["gap_applied"] = True

    # --- 2. Second-by-second Banister TRIMP & 5-Zone HR Time-in-Zone ---
    m = min(n, len(filtered_hrs))
    if m < 60:
        return out

    zones = compute_hr_zones(athlete)
    hrr = max(50.0, float(athlete.hr_max - athlete.hr_rest))
    is_female = athlete.sex.lower() == "female"
    trimp_a = 0.86 if is_female else 0.64
    trimp_b = 1.67 if is_female else 1.92

    active_sec = 0.0
    clean_hr_sec = 0.0
    trimp_integral = 0.0
    zone_secs = [0.0, 0.0, 0.0, 0.0, 0.0]

    for i in range(1, m):
        dt = float(times[i] - times[i - 1])
        if dt <= 0.0 or dt > 15.0:
            continue
        v = float(raw_v[i] or 0.0)
        if v < 0.8:
            continue
        active_sec += dt
        hr = float(filtered_hrs[i] or 0.0)
        if hr <= athlete.hr_rest + 15.0 or hr > 220.0:
            continue
        clean_hr_sec += dt

        delta_hr = max(0.05, min(1.0, (hr - athlete.hr_rest) / hrr))
        trimp_integral += (dt / 60.0) * delta_hr * trimp_a * math.exp(trimp_b * delta_hr)

        if hr <= zones.z1_max:
            zone_secs[0] += dt
        elif hr <= zones.z2_max:
            zone_secs[1] += dt
        elif hr <= zones.z3_max:
            zone_secs[2] += dt
        elif hr <= zones.z4_max:
            zone_secs[3] += dt
        else:
            zone_secs[4] += dt

    if active_sec >= 120.0 and clean_hr_sec >= 60.0:
        clean_frac = clean_hr_sec / active_sec
        # Only trust stream TRIMP when >=40% of active running time had clean (non-cadence-locked) HR
        if clean_frac >= 0.40:
            scaled_trimp = trimp_integral / min(1.0, clean_frac)
            out["stream_trimp"] = round(scaled_trimp, 1)
            out["hr_zone_pct"] = {
                f"z{idx + 1}": round((zone_secs[idx] / clean_hr_sec) * 100.0, 1)
                for idx in range(5)
            }

    return out


def _flatten_planned_steps(steps: list[WorkoutStep]) -> list[dict[str, Any]]:
    """Expand nested/repeated WorkoutSteps into sequential timeline segments."""
    flat: list[dict[str, Any]] = []
    cursor = 0
    for step in steps:
        if step.substeps:
            for rep_idx in range(max(1, int(step.repeat))):
                for sub in step.substeps:
                    dur = max(0, int(sub.duration_sec))
                    if dur <= 0:
                        continue
                    flat.append(
                        {
                            "group_key": f"{step.label}|{sub.label}|{sub.step_type}",
                            "display_label": f"{step.repeat}× {sub.label}" if step.repeat > 1 else sub.label,
                            "step_type": sub.step_type,
                            "start_sec": cursor,
                            "end_sec": cursor + dur,
                            "planned_sec": dur,
                            "pace_fast_sec": sub.pace_fast_sec,
                            "pace_slow_sec": sub.pace_slow_sec,
                            "hr_low": sub.hr_low,
                            "hr_high": sub.hr_high,
                            "rep_count": int(step.repeat),
                            "rep_idx": rep_idx,
                        }
                    )
                    cursor += dur
        else:
            dur = max(0, int(step.duration_sec)) * max(1, int(step.repeat))
            if dur <= 0:
                continue
            flat.append(
                {
                    "group_key": f"{step.label}|{step.step_type}|{cursor}",
                    "display_label": step.label,
                    "step_type": step.step_type,
                    "start_sec": cursor,
                    "end_sec": cursor + dur,
                    "planned_sec": dur,
                    "pace_fast_sec": step.pace_fast_sec,
                    "pace_slow_sec": step.pace_slow_sec,
                    "hr_low": step.hr_low,
                    "hr_high": step.hr_high,
                    "rep_count": 1,
                    "rep_idx": 0,
                }
            )
            cursor += dur
    return flat


def evaluate_workout_step_execution(
    planned: PlannedWorkout,
    times: list[float],
    velocities: list[float],
    filtered_hrs: list[float],
    distances: list[float] | None = None,
    watch_intervals: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Align planned WorkoutSteps against actual second-by-second distance/velocity & clean HR streams.

    Physiological & accuracy safeguards:
    - Uses raw 1 Hz watch distance stream (Δdistance/Δtime) when available — zero smoothing lag
      compared to Intervals.icu's velocity_smooth (which lags 10–15s on short 20s strides).
    - Aligns step boundaries to watch FIT laps (/intervals) when the structured workout matches.
    - Uses zero-lag centered smoothing (±2.5s on <60s blocks, ±4.5s on >=60s blocks) for
      time-in-target evaluation, and exact Δdistance/Δtime for mean block pace.
    - Adds a practical ±6 sec/km GPS tolerance around target pace bands.
    - For HR on active work blocks >= 180s, skips first 60s cardiac onset lag (Jones & Burnley 2009),
      while keeping full warmup HR so warmup readings match the watch.
    """
    raw_v, has_dist = _derive_raw_velocities(times, velocities, distances)
    n = min(len(times), len(raw_v))
    m = min(n, len(filtered_hrs))
    if n < 60 or not planned.steps:
        return {}

    segments = _flatten_planned_steps(planned.steps)
    if not segments:
        return {}

    dist_arg = distances if has_dist else None
    short_v = _centered_velocity_stream(times[:n], raw_v[:n], dist_arg, half_window_sec=2.5)
    long_v = _centered_velocity_stream(times[:n], raw_v[:n], dist_arg, half_window_sec=7.5)
    lap_bounds = _align_segments_to_watch_laps(segments, times[:n], watch_intervals)

    t0 = float(times[0])
    # Collect per-group aggregates (preserves visual order of first appearance)
    group_order: list[str] = []
    groups: dict[str, dict[str, Any]] = {}

    for seg_idx, seg in enumerate(segments):
        gk = seg["group_key"]
        if gk not in groups:
            group_order.append(gk)
            groups[gk] = {
                "label": seg["display_label"],
                "step_type": seg["step_type"],
                "planned_sec": 0,
                "actual_sec": 0.0,
                "target_pace_fast": seg["pace_fast_sec"],
                "target_pace_slow": seg["pace_slow_sec"],
                "hr_low": seg["hr_low"],
                "hr_high": seg["hr_high"],
                "dist_m": 0.0,
                "dist_dt": 0.0,
                "vel_samples": [],
                "in_target_sec": 0.0,
                "too_fast_sec": 0.0,
                "too_slow_sec": 0.0,
                "pace_eval_sec": 0.0,
                "hr_samples": [],
                "max_hr": 0.0,
            }
        g = groups[gk]
        g["planned_sec"] += seg["planned_sec"]

        if lap_bounds is not None:
            s_start, s_end = lap_bounds[seg_idx]
        else:
            s_start = t0 + seg["start_sec"]
            s_end = t0 + seg["end_sec"]
        seg_dur = seg["planned_sec"]
        eval_v = short_v if seg_dur < 60 else long_v
        # Tiny transition allowance only for time-in-range (centered Δd/Δt has 0s phase lag)
        pace_lag = 2.0 if seg_dur < 60 else 4.0
        # Skip initial 60s cardiac kinetics onset lag only on steady/work blocks >= 180s (not warmup)
        hr_lag = 60.0 if (seg_dur >= 180 and seg["step_type"] == "active") else 0.0

        p_fast = seg["pace_fast_sec"]
        p_slow = seg["pace_slow_sec"]
        has_pace_target = bool(p_fast and p_slow and p_fast > 0 and p_slow >= p_fast)
        # ±6 sec/km practical GPS tolerance on centered pace
        tol_fast = (p_fast - 6) if has_pace_target else 0
        tol_slow = (p_slow + 6) if has_pace_target else 0

        for i in range(1, n):
            ti = float(times[i])
            if ti < s_start or ti > s_end:
                continue
            dt = float(times[i] - times[i - 1])
            if dt <= 0.0 or dt > 15.0:
                continue
            v = raw_v[i]
            vs = eval_v[i]
            if v >= 0.5 or vs >= 0.8:
                g["actual_sec"] += dt
                if has_dist and distances is not None:
                    dd = float(distances[i] or 0.0) - float(distances[i - 1] or 0.0)
                    if 0.0 <= dd <= dt * 8.5:
                        g["dist_m"] += dd
                        g["dist_dt"] += dt
                elif v >= 0.8:
                    g["vel_samples"].append((v, dt))
            if vs >= 1.0 and ti >= (s_start + pace_lag):
                if not has_dist and not (v >= 0.8):
                    g["vel_samples"].append((vs, dt))
                if has_pace_target:
                    pace_i = 1000.0 / vs
                    g["pace_eval_sec"] += dt
                    if pace_i < tol_fast:
                        g["too_fast_sec"] += dt
                    elif pace_i > tol_slow:
                        g["too_slow_sec"] += dt
                    else:
                        g["in_target_sec"] += dt
            if i < m and ti >= (s_start + hr_lag):
                hr = float(filtered_hrs[i] or 0.0)
                if 90.0 <= hr <= 220.0:
                    g["hr_samples"].append((hr, dt))
                    if hr > g["max_hr"]:
                        g["max_hr"] = hr

    rows: list[dict[str, Any]] = []
    main_w_sum = 0.0
    main_score_sum = 0.0
    aux_w_sum = 0.0
    aux_score_sum = 0.0

    for gk in group_order:
        g = groups[gk]
        if g["dist_dt"] >= 10.0 and g["dist_m"] > 0.0:
            mean_v = g["dist_m"] / g["dist_dt"]
        else:
            v_tot_dt = sum(dt for _, dt in g["vel_samples"])
            mean_v = (sum(v * dt for v, dt in g["vel_samples"]) / v_tot_dt) if v_tot_dt > 0 else 0.0
        actual_pace_sec = int(round(1000.0 / mean_v)) if mean_v >= 1.0 else None

        hr_tot_dt = sum(dt for _, dt in g["hr_samples"])
        avg_hr = round(sum(h * dt for h, dt in g["hr_samples"]) / hr_tot_dt, 1) if hr_tot_dt >= 15.0 else None
        max_hr = int(round(g["max_hr"])) if g["max_hr"] >= 90.0 else None

        p_eval = g["pace_eval_sec"]
        in_pct = round((g["in_target_sec"] / p_eval) * 100.0, 1) if p_eval >= 15.0 else None
        fast_pct = round((g["too_fast_sec"] / p_eval) * 100.0, 1) if p_eval >= 15.0 else None
        slow_pct = round((g["too_slow_sec"] / p_eval) * 100.0, 1) if p_eval >= 15.0 else None

        # Signed pace delta vs nearest band boundary (sec/km; negative = faster than band, positive = slower, 0 = inside)
        pace_delta_sec: int | None = None
        if actual_pace_sec and g["target_pace_fast"] and g["target_pace_slow"]:
            pf_i = int(g["target_pace_fast"])
            ps_i = int(g["target_pace_slow"])
            if actual_pace_sec < pf_i:
                pace_delta_sec = actual_pace_sec - pf_i  # negative = faster than target
            elif actual_pace_sec > ps_i:
                pace_delta_sec = actual_pace_sec - ps_i  # positive = slower than target
            else:
                pace_delta_sec = 0

        # Determine concise block execution status (prioritize true mean block pace inside target ±4s!)
        if g["actual_sec"] < g["planned_sec"] * 0.45:
            status = "short"
        elif in_pct is None or pace_delta_sec is None:
            status = "open"
        elif (pace_delta_sec == 0 and in_pct >= 40.0) or (abs(pace_delta_sec) <= 4 and in_pct >= 50.0):
            status = "on_target"
        elif in_pct >= 70.0:
            status = "on_target"
        elif pace_delta_sec < 0 or (fast_pct or 0.0) > (slow_pct or 0.0):
            status = "too_fast"
        else:
            status = "too_slow"

        # Compute step accuracy score (0..100) combining in-target % and mean-pace proximity
        step_score: float | None = None
        if in_pct is not None and actual_pace_sec and g["target_pace_fast"] and g["target_pace_slow"]:
            p_f = float(g["target_pace_fast"])
            p_s = float(g["target_pace_slow"])
            if p_f - 5 <= actual_pace_sec <= p_s + 5:
                mean_prox = 100.0
            else:
                dist_s = min(abs(actual_pace_sec - p_f), abs(actual_pace_sec - p_s))
                mean_prox = max(30.0, 100.0 - dist_s * 2.2)
            # Blend 15s time-in-range (55%) and mean-pace proximity (45%), scaled by completion ratio
            comp_ratio = min(1.0, g["actual_sec"] / max(30.0, float(g["planned_sec"])))
            step_score = round((0.55 * in_pct + 0.45 * mean_prox) * (0.4 + 0.6 * comp_ratio), 1)

            w_dur = float(g["planned_sec"])
            if g["step_type"] in ("active", "stride"):
                main_w_sum += w_dur
                main_score_sum += step_score * w_dur
            else:
                aux_w_sum += w_dur
                aux_score_sum += step_score * w_dur

        rows.append(
            {
                "label": g["label"],
                "step_type": g["step_type"],
                "planned_sec": int(g["planned_sec"]),
                "actual_sec": int(round(g["actual_sec"])),
                "target_pace_fast": g["target_pace_fast"],
                "target_pace_slow": g["target_pace_slow"],
                "actual_pace_sec": actual_pace_sec,
                "pace_delta_sec": pace_delta_sec,
                "in_target_pct": in_pct,
                "too_fast_pct": fast_pct,
                "too_slow_pct": slow_pct,
                "avg_hr": avg_hr,
                "max_hr": max_hr,
                "hr_low": g["hr_low"],
                "hr_high": g["hr_high"],
                "status": status,
                "step_score": step_score,
            }
        )

    # Composite step-execution accuracy: main work blocks weigh 70%, WU/CD/recovery weigh 30%
    step_adherence_pct: float | None = None
    if main_w_sum > 0 and aux_w_sum > 0:
        main_avg = main_score_sum / main_w_sum
        aux_avg = aux_score_sum / aux_w_sum
        step_adherence_pct = round(0.70 * main_avg + 0.30 * aux_avg, 1)
    elif main_w_sum > 0:
        step_adherence_pct = round(main_score_sum / main_w_sum, 1)
    elif aux_w_sum > 0:
        step_adherence_pct = round(aux_score_sum / aux_w_sum, 1)

    return {
        "step_execution": rows,
        "step_adherence_pct": step_adherence_pct,
    }
