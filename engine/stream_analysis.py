"""Pure second-by-second run stream analysis (peak 6-min, Pa:Hr decoupling, steady-state blocks)."""

from __future__ import annotations

def _find_best_steady_block(
    times: list[float],
    velocities: list[float],
    heartrates: list[float],
    win_sec: float,
    max_v_cv: float = 0.11,
    max_hr_cv: float = 0.055,
    skip_start_sec: float = 240.0,
    skip_end_sec: float = 90.0,
) -> tuple[float, float, float, float] | None:
    """Find the cleanest steady-state running block of length `win_sec` via O(N) sliding window.

    Excludes warm-up HR lag (`skip_start_sec`), cooldown (`skip_end_sec`), walk/stop pauses,
    and high-variability interval transitions (`cv_v > max_v_cv` or `cv_hr > max_hr_cv`).
    Returns (mean_mps, mean_hr, cv_v, actual_span_sec) for the highest-EF steady block, or None.
    """
    m = min(len(times), len(velocities), len(heartrates))
    if m < 60:
        return None
    t0 = times[0] + skip_start_sec
    t_end = times[m - 1] - skip_end_sec
    if (t_end - t0) < win_sec * 0.92:
        return None

    # Slice to active core region [t0, t_end]
    core_t: list[float] = []
    core_v: list[float] = []
    core_hr: list[float] = []
    for i in range(m):
        t = float(times[i])
        if t < t0 or t > t_end:
            continue
        core_t.append(t)
        core_v.append(float(velocities[i] or 0.0))
        core_hr.append(float(heartrates[i] or 0.0))

    k = len(core_t)
    if k < 60:
        return None

    left = 0
    sum_v = 0.0
    sum_v2 = 0.0
    sum_hr = 0.0
    sum_hr2 = 0.0
    valid_cnt = 0
    best: tuple[float, float, float, float, float] | None = None  # (stability_score, mean_v, mean_hr, cv_v, span)

    for right in range(k):
        v = core_v[right]
        hr = core_hr[right]
        if 1.5 <= v <= 7.0 and 95.0 <= hr <= 220.0:
            sum_v += v
            sum_v2 += v * v
            sum_hr += hr
            sum_hr2 += hr * hr
            valid_cnt += 1

        while left < right and (core_t[right] - core_t[left]) > win_sec + 10.0:
            vl = core_v[left]
            hrl = core_hr[left]
            if 1.5 <= vl <= 7.0 and 95.0 <= hrl <= 220.0:
                sum_v -= vl
                sum_v2 -= vl * vl
                sum_hr -= hrl
                sum_hr2 -= hrl * hrl
                valid_cnt -= 1
            left += 1

        span = core_t[right] - core_t[left]
        total_pts = right - left + 1
        if (win_sec - 15.0) <= span <= (win_sec + 15.0) and total_pts >= 60 and valid_cnt >= int(total_pts * 0.88):
            mean_v = sum_v / valid_cnt
            mean_hr = sum_hr / valid_cnt
            if mean_v < 1.65 or mean_hr < 105.0:
                continue
            var_v = max(0.0, (sum_v2 / valid_cnt) - (mean_v * mean_v))
            var_hr = max(0.0, (sum_hr2 / valid_cnt) - (mean_hr * mean_hr))
            cv_v = (var_v ** 0.5) / mean_v
            cv_hr = (var_hr ** 0.5) / mean_hr
            if cv_v <= max_v_cv and cv_hr <= max_hr_cv:
                # Minimize pace & HR instability instead of maximizing EF (eliminates HR-lag selection bias
                # on progressive/short runs where speed rises faster than cardiac kinetics).
                rel_pos = (core_t[left] - t0) / max(1.0, t_end - t0)
                stability_score = -(cv_v + 1.6 * cv_hr) + 0.004 * rel_pos
                if best is None or stability_score > best[0]:
                    best = (stability_score, mean_v, mean_hr, cv_v, span)

    if best is None:
        return None
    return (best[1], best[2], best[3], best[4])


def analyze_run_streams(
    times: list[float],
    velocities: list[float],
    heartrates: list[float],
    cadences: list[float] | None = None,
    athlete: Athlete | None = None,
    planned_workout: PlannedWorkout | None = None,
    distances: list[float] | None = None,
    watch_intervals: list[dict[str, Any]] | None = None,
    altitudes: list[float] | None = None,
    stance_times: list[float] | None = None,
    vertical_oscillations: list[float] | None = None,
    step_lengths: list[float] | None = None,
) -> dict[str, Any]:
    """Compute true intra-run Aerobic Decoupling (Pa:Hr %), peak 6-min speed (m/s),
    cadence-lock detection/filtering, clean steady-state speed/HR blocks, Minetti GAP,
    and speed-controlled biomechanical fatigue drift (GCT / Vertical Ratio).
    """
    out: dict[str, Any] = {}
    n = min(len(times), len(velocities))
    if n < 60:
        return out

    # Use zero-lag 9s centered velocity derived from raw 1 Hz watch distance when available
    # (eliminates Intervals.icu velocity_smooth 10-15s lag while suppressing 1s GPS jitter)
    from engine.stream_metrics import (
        _centered_velocity_stream,
        _derive_raw_velocities,
        compute_biomech_and_grade,
        compute_stream_physiology,
        compute_submax_hrr60,
        evaluate_workout_step_execution,
    )
    raw_v, has_dist = _derive_raw_velocities(times[:n], velocities[:n], distances)
    eff_v: list[float] = (
        _centered_velocity_stream(times[:n], raw_v, distances, half_window_sec=4.5)
        if has_dist
        else velocities[:n]
    )

    # 0. Optical wrist HR Cadence-Lock Detection & Filtering (30s co-tracking + step-jump signature)
    # Distinguishes true sensor lock (HR pinned to CAD with low std(HR-CAD) or sudden unphysiologic jump)
    # from genuine high-intensity threshold/race runs where HR merely crosses through cadence transiently.
    m = min(n, len(heartrates))
    filtered_hrs: list[float] = list(heartrates[:m])
    if cadences and m >= 60:
        mc = min(m, len(cadences))
        raw_cads = [float(cadences[i] or 0.0) for i in range(mc) if float(cadences[i] or 0.0) > 40.0]
        if raw_cads:
            med_cad = sorted(raw_cads)[len(raw_cads) // 2]
            cad_mult = 2.0 if med_cad < 120.0 else 1.0
            locked_mask = [False] * m
            active_flags = [False] * m

            for i in range(mc):
                v = float(velocities[i] or 0.0)
                hr = float(heartrates[i] or 0.0)
                cad = float(cadences[i] or 0.0) * cad_mult
                if v >= 1.4 and 95.0 <= hr <= 220.0 and 140.0 <= cad <= 210.0:
                    active_flags[i] = True

            # Windowed co-tracking detector (30-sample windows, stride 10)
            win = 30
            step = 10
            for start in range(0, max(1, mc - win + 1), step):
                end = min(mc, start + win)
                diffs: list[float] = []
                abs_diffs: list[float] = []
                hrs_w: list[float] = []
                for idx in range(start, end):
                    if active_flags[idx]:
                        hr_i = float(heartrates[idx] or 0.0)
                        cad_i = float(cadences[idx] or 0.0) * cad_mult
                        d_i = hr_i - cad_i
                        diffs.append(d_i)
                        abs_diffs.append(abs(d_i))
                        hrs_w.append(hr_i)
                if len(diffs) >= 18:
                    mean_hr_w = sum(hrs_w) / len(hrs_w)
                    mean_abs_d = sum(abs_diffs) / len(abs_diffs)
                    mean_d = sum(diffs) / len(diffs)
                    var_d = sum((x - mean_d) ** 2 for x in diffs) / len(diffs)
                    std_d = var_d ** 0.5
                    # True optical cadence lock: HR >= 150, tightly pinned to CAD (mean |HR-CAD| <= 4.5, std <= 3.5)
                    if mean_hr_w >= 150.0 and mean_abs_d <= 4.5 and std_d <= 3.5:
                        for idx in range(start, end):
                            if active_flags[idx]:
                                locked_mask[idx] = True

            # Unphysiologic step-jump detector: HR jumps >= +14 bpm within 15s while pace stays flat & lands on CAD
            for i in range(15, mc):
                if active_flags[i] and active_flags[i - 15]:
                    hr_jump = float(heartrates[i] or 0.0) - float(heartrates[i - 15] or 0.0)
                    v_jump = float(velocities[i] or 0.0) - float(velocities[i - 15] or 0.0)
                    cad_now = float(cadences[i] or 0.0) * cad_mult
                    if hr_jump >= 14.0 and v_jump < 0.20 and abs(float(heartrates[i] or 0.0) - cad_now) <= 5.0:
                        for j in range(i, min(mc, i + 30)):
                            if active_flags[j] and abs(float(heartrates[j] or 0.0) - float(cadences[j] or 0.0) * cad_mult) <= 5.5:
                                locked_mask[j] = True

            active_cnt = sum(1 for f in active_flags if f)
            locked_cnt = sum(1 for f in locked_mask if f)
            clean_hr_vals = [
                float(heartrates[i] or 0.0)
                for i in range(mc)
                if active_flags[i] and not locked_mask[i]
            ]
            if active_cnt >= 60:
                lock_pct = round(100.0 * locked_cnt / active_cnt, 1)
                out["cadence_lock_pct"] = lock_pct
                if lock_pct >= 20.0:
                    # Mask cadence-locked seconds out of HR stream so decoupling & steady-state stay clean
                    for i in range(mc):
                        if locked_mask[i]:
                            filtered_hrs[i] = 0.0
                if lock_pct >= 35.0:
                    out["cadence_locked"] = 1.0
                if len(clean_hr_vals) >= max(60, int(active_cnt * 0.35)):
                    out["clean_avg_hr"] = round(sum(clean_hr_vals) / len(clean_hr_vals), 1)

    # 1. Sliding-window peak 6-minute (360s) average velocity (m/s)
    best_6m = 0.0
    left = 0
    vel_sum = 0.0
    count = 0
    for right in range(n):
        v = float(eff_v[right] or 0.0)
        if 0.5 <= v <= 7.5:
            vel_sum += v
            count += 1
        while left < right and (times[right] - times[left]) > 360.0:
            vl = float(eff_v[left] or 0.0)
            if 0.5 <= vl <= 7.5:
                vel_sum -= vl
                count -= 1
            left += 1
        span = times[right] - times[left]
        if 345.0 <= span <= 375.0 and count >= 120:
            avg_v = vel_sum / count
            if avg_v > best_6m:
                best_6m = avg_v
    if 1.8 <= best_6m <= 6.5:
        out["peak_6min_mps"] = round(best_6m, 3)

    # 2. Intra-run Pa:Hr Aerobic Decoupling (runs >= 25 min with clean HR stream)
    total_dur = (times[m - 1] - times[0]) if m >= 2 else 0.0
    if m >= 300 and total_dur >= 1500.0:
        t_start = times[0] + 600.0  # exclude 10m warmup
        t_mid = t_start + (times[m - 1] - t_start) / 2.0
        v1, hr1, v2, hr2 = [], [], [], []
        for i in range(m):
            t = times[i]
            if t < t_start:
                continue
            v = float(eff_v[i] or 0.0)
            hr = float(filtered_hrs[i] or 0.0)
            if 1.2 <= v <= 7.0 and 90.0 <= hr <= 220.0:
                if t <= t_mid:
                    v1.append(v)
                    hr1.append(hr)
                else:
                    v2.append(v)
                    hr2.append(hr)
        if len(v1) >= 60 and len(v2) >= 60:
            ef1 = (sum(v1) / len(v1)) / (sum(hr1) / len(hr1))
            ef2 = (sum(v2) / len(v2)) / (sum(hr2) / len(hr2))
            if ef1 > 0:
                decoupling = ((ef1 - ef2) / ef1) * 100.0
                if -15.0 <= decoupling <= 30.0:
                    out["decoupling_pct"] = round(decoupling, 2)

    # 3. Clean intra-run steady-state block for submaximal VDOT calibration (WU/CD/rest/cadence-lock-free!)
    if m >= 180 and total_dur >= 900.0:
        steady = None
        if total_dur >= 1440.0:
            steady = _find_best_steady_block(
                times, eff_v, filtered_hrs, win_sec=720.0, max_v_cv=0.11, max_hr_cv=0.055,
                skip_start_sec=240.0, skip_end_sec=90.0,
            )
        if steady is None:
            steady = _find_best_steady_block(
                times, eff_v, filtered_hrs, win_sec=480.0, max_v_cv=0.10, max_hr_cv=0.050,
                skip_start_sec=180.0 if total_dur < 1440.0 else 240.0, skip_end_sec=60.0,
            )
        if steady is not None:
            out["steady_mps"] = round(steady[0], 3)
            out["steady_hr"] = round(steady[1], 1)
            out["steady_cv_v"] = round(steady[2], 3)
            out["steady_dur_sec"] = round(steady[3], 0)
        else:
            # Interval/threshold workout fallback: extract cleanest 5-min constant work block
            steady5 = _find_best_steady_block(
                times, eff_v, filtered_hrs, win_sec=300.0, max_v_cv=0.09, max_hr_cv=0.045,
                skip_start_sec=240.0, skip_end_sec=60.0,
            )
            if steady5 is not None:
                out["steady5_mps"] = round(steady5[0], 3)
                out["steady5_hr"] = round(steady5[1], 1)
                out["steady5_cv_v"] = round(steady5[2], 3)
                out["steady5_dur_sec"] = round(steady5[3], 0)

    # 4. Second-by-second TRIMP, 30s Normalized GAP Speed & 5-zone HR Time-in-Zone
    if athlete is not None:
        out.update(
            compute_stream_physiology(
                times, velocities, filtered_hrs, athlete, distances=distances, altitudes=altitudes
            )
        )

    # 4b. Minetti grade/eccentric downhill metrics & speed-controlled GCT/VR fatigue drift
    out.update(
        compute_biomech_and_grade(
            times,
            velocities,
            distances=distances,
            altitudes=altitudes,
            stance_times=stance_times,
            vertical_oscillations=vertical_oscillations,
            step_lengths=step_lengths,
        )
    )

    # 4c. Passive Lamberts HRR60 logging after structured intervals (>=60s work + >=60s recovery)
    out.update(compute_submax_hrr60(times, filtered_hrs, watch_intervals=watch_intervals))

    # 5. Step-by-step PlannedWorkout execution alignment (sub-paces, time-in-target & per-block HR)
    if planned_workout is not None and planned_workout.steps:
        out.update(
            evaluate_workout_step_execution(
                planned_workout,
                times,
                velocities,
                filtered_hrs,
                distances=distances,
                watch_intervals=watch_intervals,
            )
        )

    return out
