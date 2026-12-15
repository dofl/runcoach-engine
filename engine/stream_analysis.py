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
    best: tuple[float, float, float, float, float] | None = None  # (ef, mean_v, mean_hr, cv_v, span)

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
                ef = mean_v / mean_hr
                if best is None or ef > best[0]:
                    best = (ef, mean_v, mean_hr, cv_v, span)

    if best is None:
        return None
    return (best[1], best[2], best[3], best[4])


def analyze_run_streams(
    times: list[float],
    velocities: list[float],
    heartrates: list[float],
) -> dict[str, float]:
    """Compute true intra-run Aerobic Decoupling (Pa:Hr %), peak 6-min speed (m/s),
    and clean steady-state speed/HR blocks (excluding warm-up, cooldown & interval rests).

    - Pa:Hr decoupling compares Efficiency Factor (speed/HR) of 1st half vs 2nd half
      after a 10-minute warmup (for runs >= 25 min).
    - Peak 6-min speed uses a sliding 360s window for Critical Speed (CS/D') envelope fitting.
    - Steady-state block extracts the cleanest constant-pace/HR segment (12m -> 8m -> 5m)
      for high-accuracy submaximal VDOT calibration without WU/CD/rest distortion.
    """
    out: dict[str, float] = {}
    n = min(len(times), len(velocities))
    if n < 60:
        return out

    # 1. Sliding-window peak 6-minute (360s) average velocity (m/s)
    best_6m = 0.0
    left = 0
    vel_sum = 0.0
    count = 0
    for right in range(n):
        v = float(velocities[right] or 0.0)
        if 0.5 <= v <= 7.5:
            vel_sum += v
            count += 1
        while left < right and (times[right] - times[left]) > 360.0:
            vl = float(velocities[left] or 0.0)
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

    # 2. Intra-run Pa:Hr Aerobic Decoupling (runs >= 25 min with HR stream)
    m = min(n, len(heartrates))
    total_dur = (times[m - 1] - times[0]) if m >= 2 else 0.0
    if m >= 300 and total_dur >= 1500.0:
        t_start = times[0] + 600.0  # exclude 10m warmup
        t_mid = t_start + (times[m - 1] - t_start) / 2.0
        v1, hr1, v2, hr2 = [], [], [], []
        for i in range(m):
            t = times[i]
            if t < t_start:
                continue
            v = float(velocities[i] or 0.0)
            hr = float(heartrates[i] or 0.0)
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

    # 3. Clean intra-run steady-state block for submaximal VDOT calibration (WU/CD/rest-free!)
    if m >= 180 and total_dur >= 900.0:
        steady = None
        if total_dur >= 1440.0:
            steady = _find_best_steady_block(
                times, velocities, heartrates, win_sec=720.0, max_v_cv=0.11, max_hr_cv=0.055,
                skip_start_sec=240.0, skip_end_sec=90.0,
            )
        if steady is None:
            steady = _find_best_steady_block(
                times, velocities, heartrates, win_sec=480.0, max_v_cv=0.10, max_hr_cv=0.050,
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
                times, velocities, heartrates, win_sec=300.0, max_v_cv=0.09, max_hr_cv=0.045,
                skip_start_sec=240.0, skip_end_sec=60.0,
            )
            if steady5 is not None:
                out["steady5_mps"] = round(steady5[0], 3)
                out["steady5_hr"] = round(steady5[1], 1)
                out["steady5_cv_v"] = round(steady5[2], 3)
                out["steady5_dur_sec"] = round(steady5[3], 0)

    return out
