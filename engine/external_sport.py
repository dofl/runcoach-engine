"""Evidence-based Dual-Load & Recovery Model for Untracked External Sports (e.g. Amateur Football).

Physiological basis (peer-reviewed amateur/recreational 11v11 soccer studies):
- Internal CV Load: 90 min lower-level amateur match on a full-size pitch averages ~76–80% HRmax
  (~8 km total distance, intermittent sprints/jogging) -> ~78 CV load units (TSS-equivalent).
- External Mechanical / Eccentric Load: 400+ accelerations/decelerations, sharp cutting, kicking,
  and high-speed braking impose ~1.35–1.45x the eccentric muscle/tendon stress per km of steady
  linear easy running -> ~92 Mech load units for 90 min low-amateur (Mech > CV asymmetry!).
- Nonlinear Duration Scaling: The final 25–30 min of a 90-min match drive disproportionate glycogen
  depletion & eccentric hamstring microtrauma. Playing 45 min (one half) therefore yields ~52% of
  90-min CV load (~41) and ~47% of 90-min mechanical/eccentric load (~44).
- Recovery Kinetics (24h / 48h / 72h):
  * MD-1 (24h before): Protect glycogen & hamstrings — no hard intervals or long runs.
  * MD+1 (24h after): Peak neuromuscular fatigue & rising CK/DOMS — rest strongly preferred;
    at most a short gentle Recovery Run flush (<=28 min) after 90 min.
  * MD+2 (48h after): Peak DOMS & residual eccentric hamstring deficit — aerobic easy/economy
    allowed, avoid maximal sprints/VO2max/threshold intervals after a 90-min match.
  * MD+3..MD+5 (72–120h after): Golden window for quality (Sub-Threshold / Strides) and Long Run.
"""

from __future__ import annotations

from datetime import date, timedelta

from models import WEEKDAY_CODES, ExternalSportConfig, Preferences


# (90-minute CV load, 90-minute Mechanical/Eccentric Impact load) calibrated to RunCoach scale
# Notice Mech > CV across every tier due to eccentric decelerations, cutting & sprinting on grass/turf
LEVEL_LOAD_90M: dict[str, tuple[float, float]] = {
    "low_amateur": (58.0, 68.0),
    "mid_amateur": (74.0, 86.0),
    "competitive": (92.0, 108.0),
}

LEVEL_LABELS_NL: dict[str, str] = {
    "low_amateur": "Voetbal (Amateur)",
    "mid_amateur": "Voetbal (Amateur)",
    "competitive": "Voetbal (Amateur)",
}

EXTERNAL_SPORT_LABEL = "Voetbal (Amateur)"

EXTERNAL_TRACKED_SPORTS = {"soccer", "football", "futsal", "hockey", "rugby"}


def get_active_break_name(prefs: Preferences, d: date) -> str | None:
    """Return the name of the active break period (e.g. 'Winterstop') if date d falls inside one."""
    ext = prefs.external_sport
    if not ext.enabled:
        return None
    for b in ext.breaks:
        if b.start_date <= d <= b.end_date:
            return b.name or "Seizoenspauze"
    return None


def get_match_minutes_for_date(prefs: Preferences, d: date) -> int:
    """Return scheduled/played external match minutes on date d (0 if no match / break / cancelled)."""
    ext = prefs.external_sport
    if not ext.enabled:
        return 0
    d_iso = d.isoformat()
    if d_iso in ext.date_overrides:
        return max(0, int(ext.date_overrides[d_iso]))
    if get_active_break_name(prefs, d) is not None:
        return 0
    if WEEKDAY_CODES[d.weekday()] == ext.match_weekday:
        return max(0, int(ext.default_minutes))
    return 0


def estimate_match_loads(
    minutes: int,
    intensity_level: str = "low_amateur",
) -> tuple[float, float]:
    """Return (cv_load, mech_load) for an external football match of `minutes` duration."""
    if minutes <= 0:
        return (0.0, 0.0)
    cv_90, mech_90 = LEVEL_LOAD_90M.get(intensity_level, LEVEL_LOAD_90M["low_amateur"])
    ratio = max(0.15, min(1.5, minutes / 90.0))
    # Nonlinear scaling: second half increases eccentric/muscular damage faster than linear time
    cv_load = cv_90 * (ratio ** 0.94)
    mech_load = mech_90 * (ratio ** 1.08)
    return (round(cv_load, 1), round(mech_load, 1))


def build_match_schedule_map(
    prefs: Preferences,
    start_date: date,
    end_date: date,
) -> dict[date, int]:
    """Return {date: minutes} for all days with a match (> 0 min) in [start_date, end_date]."""
    ext = prefs.external_sport
    if not ext.enabled:
        return {}
    out: dict[date, int] = {}
    cur = start_date
    while cur <= end_date:
        mins = get_match_minutes_for_date(prefs, cur)
        if mins > 0:
            out[cur] = mins
        cur += timedelta(days=1)
    return out


def estimate_weekly_match_ctl_contribution(ext: ExternalSportConfig) -> float:
    """Steady-state CTL (42d) contributed by one recurring match per week."""
    if not ext.enabled or ext.default_minutes <= 0:
        return 0.0
    cv, _ = estimate_match_loads(ext.default_minutes, ext.intensity_level)
    return cv / 7.0
