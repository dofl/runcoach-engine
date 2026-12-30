"""Analyse & Conditie view: Dual-Load, Interactive Chart, Zones, Optimizer & Digital Twin."""

from __future__ import annotations

from datetime import date
import json
import math

from engine.calibration import compute_hr_zones, pace_zones_from_vdot
from models import Athlete, FitnessSnapshot, WellnessDay, format_pace
from web.components import (
    MONTH_NL,
    RISK_META,
    esc,
    format_race_pace,
    format_race_time,
    wellness_data_note,
)


def _fmt_short_date_nl(iso_str: str) -> str:
    try:
        d = date.fromisoformat(iso_str)
        return f"{d.day} {MONTH_NL[d.month]}"
    except Exception:
        return iso_str[5:]


_WK_SHORT_NL = ("ma", "di", "wo", "do", "vr", "za", "zo")


def _tsb_class(tsb: float) -> str:
    if tsb >= 5.0:
        return "cr-tsb-pos"
    if tsb < -20.0:
        return "cr-tsb-neg"
    if tsb < -10.0:
        return "cr-tsb-warn"
    return ""


def _fmt_readout_date_nl(iso_str: str, is_today: bool = False) -> str:
    try:
        d = date.fromisoformat(iso_str)
        if is_today:
            return f"Vandaag · {d.day} {MONTH_NL[d.month]}"
        return f"{_WK_SHORT_NL[d.weekday()]} {d.day} {MONTH_NL[d.month]}"
    except Exception:
        return iso_str


def _render_fitness_chart_svg(series: list[dict]) -> str:
    if not series:
        return "<p class='card-sub'>Nog onvoldoende data voor een conditiegrafiek.</p>"

    raw_max = max(max(p["ctl"], p["atl"]) for p in series)
    max_val = float(max(24, math.ceil((raw_max * 1.18) / 6.0) * 6))
    n = max(1, len(series) - 1)

    def _xy_svg(idx: int, val: float) -> tuple[float, float]:
        x = (idx / n) * 1000.0
        y = max(0.0, min(1000.0, (1.0 - max(0.0, val) / max_val) * 1000.0))
        return x, y

    today_idx = next((i for i, p in enumerate(series) if p["future"]), len(series)) - 1
    today_idx = max(0, min(len(series) - 1, today_idx))
    tx, _ = _xy_svg(today_idx, 0.0)
    today_pct = (today_idx / n) * 100.0

    def _poly(pts: list[tuple[float, float]]) -> str:
        return " ".join(f"{x:.2f},{y:.2f}" for x, y in pts)

    ctl_hist = [_xy_svg(i, p["ctl"]) for i, p in enumerate(series) if i <= today_idx]
    ctl_fut = [_xy_svg(i, p["ctl"]) for i, p in enumerate(series) if i >= today_idx]
    atl_hist = [_xy_svg(i, p["atl"]) for i, p in enumerate(series) if i <= today_idx]
    atl_fut = [_xy_svg(i, p["atl"]) for i, p in enumerate(series) if i >= today_idx]

    area_pts = ""
    if len(ctl_hist) >= 2:
        area_pts = (
            f"{ctl_hist[0][0]:.2f},1000.00 "
            + _poly(ctl_hist)
            + f" {ctl_hist[-1][0]:.2f},1000.00"
        )

    y_grid = []
    y_ticks = []
    for frac in (0.0, 1.0 / 3.0, 2.0 / 3.0, 1.0):
        gy_svg = (1.0 - frac) * 1000.0
        top_pct = (1.0 - frac) * 100.0
        gval = int(round(max_val * frac))
        y_grid.append(
            f'<line x1="0" y1="{gy_svg:.2f}" x2="1000" y2="{gy_svg:.2f}" '
            f'stroke="var(--border)" stroke-dasharray="4 4" vector-effect="non-scaling-stroke"/>'
        )
        y_ticks.append(
            f'<span class="chart-y-tick" style="top:{top_pct:.3f}%">{gval}</span>'
        )

    chart_pts: list[dict] = []
    match_dots: list[str] = []
    for i, p in enumerate(series):
        x_pct = round((i / n) * 100.0, 3)
        ctl_y_pct = round(max(0.0, min(100.0, (1.0 - max(0.0, p["ctl"]) / max_val) * 100.0)), 3)
        atl_y_pct = round(max(0.0, min(100.0, (1.0 - max(0.0, p["atl"]) / max_val) * 100.0)), 3)
        mm = int(p.get("match_min", 0) or 0)
        if mm > 0:
            match_dots.append(f'<span class="chart-match-dot" style="left:{x_pct:.3f}%"></span>')
        chart_pts.append(
            {
                "d": p["date"],
                "lbl": _fmt_readout_date_nl(p["date"], is_today=(i == today_idx)),
                "ctl": round(float(p["ctl"]), 1),
                "atl": round(float(p["atl"]), 1),
                "tsb": round(float(p["tsb"]), 1),
                "load": round(float(p["load"]), 1),
                "fut": bool(p["future"]),
                "mm": mm,
                "x": x_pct,
                "cy": ctl_y_pct,
                "ay": atl_y_pct,
            }
        )

    today_pt = chart_pts[today_idx]
    init_tags = []
    if today_pt["fut"]:
        init_tags.append('<span class="cr-pill cr-pill-brand">Prognose</span>')
    if today_pt["mm"] > 0:
        init_tags.append(f'<span class="cr-pill cr-pill-teal">Voetbal {today_pt["mm"]}m</span>')
    if today_pt["load"] > 0:
        load_lbl = "Gepland" if today_pt["fut"] else "Belasting"
        init_tags.append(f'<span class="cr-pill tnum">{load_lbl} {today_pt["load"]:.0f}</span>')

    first_lbl = _fmt_short_date_nl(series[0]["date"])
    end_lbl = _fmt_short_date_nl(series[-1]["date"])
    series_json = esc(json.dumps(chart_pts, separators=(",", ":")))
    fut_w = max(0.0, 1000.0 - tx)
    prog_badge = '<span class="chart-prog-badge">Prognose</span>' if today_idx < len(series) - 1 else ""

    return f"""<div id="fitness-chart-wrap" class="chart-wrap fitness-chart" data-today-idx="{today_idx}" data-series="{series_json}">
      <div id="chart-readout" class="chart-readout" aria-live="polite">
        <div class="chart-readout-top">
          <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;min-width:0">
            <span class="cr-date" id="cr-date">{esc(today_pt["lbl"])}</span>
            <span class="cr-tags" id="cr-tags">{''.join(init_tags)}</span>
          </div>
          <button type="button" class="cr-reset" id="cr-reset" hidden>&#8617; Vandaag</button>
        </div>
        <div class="chart-readout-metrics">
          <div class="cr-metric">
            <span class="cr-lbl"><i class="dot" style="background:var(--brand)"></i><span class="cr-long">Conditie </span>CTL</span>
            <strong class="cr-val tnum" id="cr-ctl">{today_pt["ctl"]:.1f}</strong>
          </div>
          <div class="cr-metric">
            <span class="cr-lbl"><i class="dot" style="background:var(--sky)"></i><span class="cr-long">Vermoeidheid </span>ATL</span>
            <strong class="cr-val tnum" id="cr-atl">{today_pt["atl"]:.1f}</strong>
          </div>
          <div class="cr-metric">
            <span class="cr-lbl">Vorm (TSB)</span>
            <strong class="cr-val tnum {_tsb_class(today_pt["tsb"])}" id="cr-tsb">{today_pt["tsb"]:+.1f}</strong>
          </div>
        </div>
      </div>

      <div class="chart-stage">
        <div class="chart-y-axis tnum" aria-hidden="true">
          {''.join(y_ticks)}
        </div>
        <div id="chart-plot" class="chart-plot" tabindex="0" role="slider" aria-label="Inspecteer conditiegrafiek per dag" aria-valuemin="0" aria-valuemax="{len(series) - 1}" aria-valuenow="{today_idx}" aria-valuetext="{esc(today_pt["lbl"])}">
          <svg class="chart-plot-svg" viewBox="0 0 1000 1000" preserveAspectRatio="none" aria-hidden="true">
            <defs>
              <linearGradient id="ctlAreaV3" x1="0" y1="0" x2="0" y2="1">
                <stop offset="0%" stop-color="var(--brand)" stop-opacity="0.20"/>
                <stop offset="100%" stop-color="var(--brand)" stop-opacity="0.0"/>
              </linearGradient>
            </defs>
            {''.join(y_grid)}
            {f'<rect x="{tx:.2f}" y="0" width="{fut_w:.2f}" height="1000" fill="var(--brand-soft)" opacity="0.65"/>' if fut_w > 0 else ''}
            <line x1="{tx:.2f}" y1="0" x2="{tx:.2f}" y2="1000" stroke="var(--brand)" stroke-width="1.5" stroke-dasharray="4 4" vector-effect="non-scaling-stroke"/>
            {f'<polygon points="{area_pts}" fill="url(#ctlAreaV3)"/>' if area_pts else ''}
            {f'<polyline points="{_poly(atl_hist)}" fill="none" stroke="var(--sky)" stroke-width="2.1" stroke-linejoin="round" vector-effect="non-scaling-stroke"/>' if len(atl_hist) >= 2 else ''}
            {f'<polyline points="{_poly(atl_fut)}" fill="none" stroke="var(--sky)" stroke-width="2" stroke-dasharray="5 4" opacity="0.8" vector-effect="non-scaling-stroke"/>' if len(atl_fut) >= 2 else ''}
            {f'<polyline points="{_poly(ctl_hist)}" fill="none" stroke="var(--brand)" stroke-width="2.7" stroke-linejoin="round" vector-effect="non-scaling-stroke"/>' if len(ctl_hist) >= 2 else ''}
            {f'<polyline points="{_poly(ctl_fut)}" fill="none" stroke="var(--brand)" stroke-width="2.4" stroke-dasharray="6 4" opacity="0.85" vector-effect="non-scaling-stroke"/>' if len(ctl_fut) >= 2 else ''}
          </svg>
          {prog_badge}
          {''.join(match_dots)}
          <div id="chart-crosshair" class="chart-crosshair" style="left:{today_pt["x"]:.3f}%"></div>
          <div id="chart-dot-atl" class="chart-dot chart-dot-atl" style="left:{today_pt["x"]:.3f}%;top:{today_pt["ay"]:.3f}%"></div>
          <div id="chart-dot-ctl" class="chart-dot chart-dot-ctl" style="left:{today_pt["x"]:.3f}%;top:{today_pt["cy"]:.3f}%"></div>
        </div>
      </div>

      <div class="chart-x-axis tnum" aria-hidden="true">
        <span class="chart-x-start">{esc(first_lbl)}</span>
        <span class="chart-x-today" style="left:{today_pct:.2f}%">Vandaag</span>
        <span class="chart-x-end">{esc(end_lbl)}</span>
      </div>
    </div>"""


def _render_weekly_duration_svg(weekly_bars: list[dict]) -> str:
    """Render authentic TrainAsONE Weekly Duration bar chart (orange completed + grey planned + green dots)."""
    if not weekly_bars:
        return ""
    w, h = 980, 210
    pad_l, pad_r, pad_t, pad_b = 42, 16, 20, 32
    plot_w = w - pad_l - pad_r
    plot_h = h - pad_t - pad_b

    max_min = max(60, max((b["total_min"] for b in weekly_bars), default=60))
    y_max = int(((max_min + 29) // 30) * 30)
    y_max = max(60, y_max)

    n = len(weekly_bars)
    slot_w = plot_w / max(1, n)
    bar_w = min(38.0, slot_w * 0.54)

    grid = []
    for frac in (0.0, 0.5, 1.0):
        gy = pad_t + plot_h * (1.0 - frac)
        gval = int(round(y_max * frac))
        grid.append(
            f"<line x1='{pad_l}' y1='{gy:.1f}' x2='{w - pad_r}' y2='{gy:.1f}' stroke='var(--border)' stroke-dasharray='3 3'/>"
            f"<text x='{pad_l - 8}' y='{gy + 4:.1f}' text-anchor='end' fill='var(--text-3)' font-size='11.5' font-weight='600'>{gval}m</text>"
        )

    elems = []
    for i, b in enumerate(weekly_bars):
        cx = pad_l + (i + 0.5) * slot_w
        bx = cx - bar_w / 2.0
        base_y = pad_t + plot_h
        done_h = (b["done_min"] / y_max) * plot_h
        tot_h = (b["total_min"] / y_max) * plot_h

        # Planned / remaining portion in TAO light grey outlined bar
        if b["plan_min"] > 0 and tot_h > 0:
            elems.append(
                f"<rect x='{bx:.1f}' y='{base_y - tot_h:.1f}' width='{bar_w:.1f}' height='{tot_h:.1f}' "
                f"rx='4' fill='var(--surface-subtle)' stroke='var(--border-strong)' stroke-width='1.2'/>"
            )
        # Completed running duration in iconic TAO Orange (#E55317)
        if b["done_min"] > 0 and done_h > 0:
            elems.append(
                f"<rect x='{bx:.1f}' y='{base_y - done_h:.1f}' width='{bar_w:.1f}' height='{done_h:.1f}' "
                f"rx='4' fill='var(--brand)'/>"
            )
            # Signature green adherence dot above completed active weeks (like appstore_7.jpg)
            if not b["is_current"] and b["done_min"] >= 20:
                elems.append(
                    f"<circle cx='{cx:.1f}' cy='{base_y - done_h - 8:.1f}' r='4.2' fill='#43A047'/>"
                )

        # X-axis week label on first, current, and last bars (or every 3rd)
        if i == 0 or b["is_current"] or i == n - 1 or (i % 3 == 0):
            lbl_col = "var(--green)" if b["is_current"] else "var(--text-3)"
            lbl_w = "700" if b["is_current"] else "600"
            elems.append(
                f"<text x='{cx:.1f}' y='{h - 9}' text-anchor='middle' fill='{lbl_col}' font-size='11' font-weight='{lbl_w}'>"
                f"{_fmt_short_date_nl(b['week_start'])}</text>"
            )

    cur_bar = next((b for b in weekly_bars if b["is_current"]), None)
    cur_txt = ""
    if cur_bar:
        d_m, t_m = cur_bar["done_min"], cur_bar["total_min"]
        cur_txt = (
            f"<div class='tao-wk-stat tnum'>"
            f"<span class='tao-wk-k'>DEZE WEEK</span>"
            f"<div><strong style='color:var(--brand)'>{d_m}m</strong> <span style='color:var(--text-muted)'>| {t_m}m gepland</span></div>"
            f"</div>"
        )

    return f"""<div class="card">
      <div class="card-head">
        <div>
          <h2 class="card-title">Weekduur (Weekly Duration)</h2>
          <p class="card-sub">Gelopen minuten per week (oranje) naast je komende geplande trainingsweken (grijs).</p>
        </div>
        {cur_txt}
      </div>
      <div class="chart-wrap">
        <svg viewBox="0 0 {w} {h}" class="chart-svg" role="img" aria-label="Weekduur overzicht">
          {''.join(grid)}
          {''.join(elems)}
        </svg>
      </div>
    </div>"""


def _render_wellness_biometrics_card(
    snap: FitnessSnapshot,
    wellness_days: list[WellnessDay],
) -> str:
    """Render 60-day HRV (with SWC baseline band) + Resting HR + Sleep biometrics card."""
    ws = snap.wellness_summary or {}
    if not ws.get("has_data") or not wellness_days:
        return ""

    recent = wellness_days[-60:]
    wb_band = ws.get("status_band", "green")
    wb_pill = {"green": "pill-green", "yellow": "pill-amber", "red": "pill-red"}.get(wb_band, "pill-neutral")
    wb_lbl = {"green": "Sterk herstel", "yellow": "Let op herstel", "red": "Herstel eerst"}.get(wb_band, "Actief")

    # Build 60-day SVG with Top Panel = HRV (7d rolling + daily dots + SWC band) & Bottom Panel = RHR
    w, h = 980, 290
    pad_l, pad_r = 46, 18
    plot_w = w - pad_l - pad_r
    n = max(1, len(recent) - 1)

    # Top panel (HRV): y in [16..148]
    hrv_top, hrv_h = 18, 126
    hrv_vals = [d.hrv_ms for d in recent if d.hrv_ms is not None]
    swc_lo = ws.get("hrv_swc_low")
    swc_hi = ws.get("hrv_swc_high")
    hrv_min = min(hrv_vals) * 0.85 if hrv_vals else 20.0
    hrv_max = max(hrv_vals) * 1.12 if hrv_vals else 70.0
    if swc_lo is not None:
        hrv_min = min(hrv_min, swc_lo * 0.85)
    if swc_hi is not None:
        hrv_max = max(hrv_max, swc_hi * 1.15)
    hrv_span = max(10.0, hrv_max - hrv_min)

    def _hrv_xy(idx: int, val: float) -> tuple[float, float]:
        x = pad_l + (idx / n) * plot_w
        y = hrv_top + hrv_h - ((val - hrv_min) / hrv_span) * hrv_h
        return x, max(hrv_top, min(hrv_top + hrv_h, y))

    hrv_dots = []
    hrv_roll_pts = []
    buf: list[float] = []
    for i, d in enumerate(recent):
        if d.hrv_ms is not None:
            buf.append(d.hrv_ms)
            if len(buf) > 7:
                buf.pop(0)
            cx, cy = _hrv_xy(i, d.hrv_ms)
            hrv_dots.append(f"<circle cx='{cx:.1f}' cy='{cy:.1f}' r='2.6' fill='var(--teal)' opacity='0.42'/>")
            rx, ry = _hrv_xy(i, sum(buf) / len(buf))
            hrv_roll_pts.append(f"{rx:.1f},{ry:.1f}")

    swc_rect = ""
    if swc_lo is not None and swc_hi is not None:
        _, y_hi = _hrv_xy(0, swc_hi)
        _, y_lo = _hrv_xy(0, swc_lo)
        swc_rect = (
            f"<rect x='{pad_l}' y='{y_hi:.1f}' width='{plot_w}' height='{max(4.0, y_lo - y_hi):.1f}' "
            f"fill='var(--green)' opacity='0.14'/>"
            f"<line x1='{pad_l}' y1='{y_lo:.1f}' x2='{w - pad_r}' y2='{y_lo:.1f}' stroke='var(--green)' stroke-dasharray='4 4' opacity='0.65'/>"
        )

    # Bottom panel (RHR): y in [178..258]
    rhr_top, rhr_h = 178, 80
    rhr_vals = [d.resting_hr for d in recent if d.resting_hr is not None]
    rhr_base = ws.get("rhr_baseline_60d")
    rhr_min = (min(rhr_vals) - 3.0) if rhr_vals else 45.0
    rhr_max = (max(rhr_vals) + 3.0) if rhr_vals else 75.0
    rhr_span = max(8.0, rhr_max - rhr_min)

    def _rhr_xy(idx: int, val: float) -> tuple[float, float]:
        x = pad_l + (idx / n) * plot_w
        y = rhr_top + rhr_h - ((val - rhr_min) / rhr_span) * rhr_h
        return x, max(rhr_top, min(rhr_top + rhr_h, y))

    rhr_pts = []
    for i, d in enumerate(recent):
        if d.resting_hr is not None:
            rx, ry = _rhr_xy(i, d.resting_hr)
            rhr_pts.append(f"{rx:.1f},{ry:.1f}")

    rhr_base_line = ""
    if rhr_base is not None:
        _, yb = _rhr_xy(0, rhr_base)
        rhr_base_line = (
            f"<line x1='{pad_l}' y1='{yb:.1f}' x2='{w - pad_r}' y2='{yb:.1f}' "
            f"stroke='var(--text-muted)' stroke-dasharray='4 4' opacity='0.65'/>"
        )

    first_lbl = _fmt_short_date_nl(recent[0].wellness_date.isoformat())
    mid_lbl = _fmt_short_date_nl(recent[len(recent) // 2].wellness_date.isoformat())
    end_lbl = _fmt_short_date_nl(recent[-1].wellness_date.isoformat())

    hrv_type_lbl = ws.get("hrv_type") or "HRV"
    hrv_7d_s = f"{ws['hrv_7d_avg']:.0f} ms" if ws.get("hrv_7d_avg") is not None else "—"
    hrv_swc_s = (
        f"SWC {ws['hrv_swc_low']:.0f}–{ws['hrv_swc_high']:.0f} ms ({hrv_type_lbl})"
        if (ws.get("hrv_swc_low") is not None and ws.get("hrv_swc_high") is not None)
        else hrv_type_lbl
    )
    rhr_lat_s = f"{ws['rhr_latest']:.0f} bpm" if ws.get("rhr_latest") is not None else "—"
    rhr_sub_s = (
        f"60d base {ws['rhr_baseline_60d']:.0f} · HR_rest {ws['calibrated_hr_rest']} bpm"
        if (ws.get("rhr_baseline_60d") is not None and ws.get("calibrated_hr_rest"))
        else "Rusthartslag"
    )
    slp_lat_s = f"{ws['sleep_latest_h']:.1f} u" if ws.get("sleep_latest_h") is not None else "—"
    slp_sub_s = (
        f"3d {ws['sleep_3d_avg_h']:.1f}u · 60d gem {ws['sleep_baseline_60d_h']:.1f}u"
        if (ws.get("sleep_3d_avg_h") is not None and ws.get("sleep_baseline_60d_h") is not None)
        else "Slaapduur"
    )
    resp_s = f"{ws['resp_latest']:.1f}/min" if ws.get("resp_latest") is not None else "—"
    steps_s = f"{ws['steps_7d_avg']:,} st/d".replace(",", ".") if ws.get("steps_7d_avg") else "—"
    spo2_s = f" · SpO2 {ws['spo2_latest']:.1f}%" if ws.get("spo2_latest") is not None else ""

    data_note = wellness_data_note(ws)
    data_note_html = f"<p>{esc(data_note)}</p>" if data_note else ""

    return f"""<div class="card">
      <div class="card-head">
        <div>
          <h2 class="card-title">Herstel &amp; Biometrie (60 dagen HRV · Rusthartslag · Slaap)</h2>
          <p class="card-sub">Plews/Kiviniemi HRV-gestuurde herstelbewaking (7-daags gemiddelde t.o.v. je persoonlijke 60d SWC-band) + automatische rusthartslag-kalibratie.</p>
        </div>
        <span class="pill {wb_pill} tnum">{wb_lbl} · {int(ws.get('recovery_score', 80))}/100</span>
      </div>

      <div class="bio-kpi-grid tnum">
        <div class="stat-tile">
          <div class="stat-tile-lbl">HRV 7d gem.</div>
          <div class="stat-tile-val">{hrv_7d_s}</div>
          <div class="stat-tile-sub">{esc(hrv_swc_s)}</div>
        </div>
        <div class="stat-tile">
          <div class="stat-tile-lbl">Rusthartslag</div>
          <div class="stat-tile-val">{rhr_lat_s}</div>
          <div class="stat-tile-sub">{esc(rhr_sub_s)}</div>
        </div>
        <div class="stat-tile">
          <div class="stat-tile-lbl">Laatste nacht</div>
          <div class="stat-tile-val">{slp_lat_s}</div>
          <div class="stat-tile-sub">{esc(slp_sub_s)}</div>
        </div>
        <div class="stat-tile">
          <div class="stat-tile-lbl">Ademhaling &amp; Stappen</div>
          <div class="stat-tile-val">{resp_s}</div>
          <div class="stat-tile-sub">{steps_s}{spo2_s}</div>
        </div>
      </div>

      <div class="legend" style="margin-bottom:8px">
        <span class="legend-item"><i class="dot" style="background:var(--teal)"></i>HRV 7d trend ({esc(hrv_type_lbl)})</span>
        <span class="legend-item"><i class="dot" style="background:var(--green)"></i>Normale SWC-band (60d)</span>
        <span class="legend-item"><i class="dot" style="background:var(--brand)"></i>Rusthartslag (bpm)</span>
      </div>

      <div class="chart-wrap">
        <svg viewBox="0 0 {w} {h}" class="chart-svg" role="img" aria-label="60 dagen HRV en Rusthartslag">
          <!-- HRV panel -->
          <line x1="{pad_l}" y1="{hrv_top}" x2="{w - pad_r}" y2="{hrv_top}" stroke="var(--border)" stroke-dasharray="3 3"/>
          <line x1="{pad_l}" y1="{hrv_top + hrv_h}" x2="{w - pad_r}" y2="{hrv_top + hrv_h}" stroke="var(--border)"/>
          <text x="{pad_l - 8}" y="{hrv_top + 6}" text-anchor="end" fill="var(--text-3)" font-size="11" font-weight="600">{hrv_max:.0f}</text>
          <text x="{pad_l - 8}" y="{hrv_top + hrv_h}" text-anchor="end" fill="var(--text-3)" font-size="11" font-weight="600">{hrv_min:.0f}</text>
          <text x="{pad_l + 4}" y="{hrv_top + 12}" fill="var(--teal)" font-size="11" font-weight="700">HRV ({esc(hrv_type_lbl)}, ms)</text>
          {swc_rect}
          {''.join(hrv_dots)}
          {f"<polyline points='{' '.join(hrv_roll_pts)}' fill='none' stroke='var(--teal)' stroke-width='2.8' stroke-linejoin='round'/>" if len(hrv_roll_pts) >= 2 else ''}

          <!-- RHR panel -->
          <line x1="{pad_l}" y1="{rhr_top}" x2="{w - pad_r}" y2="{rhr_top}" stroke="var(--border)" stroke-dasharray="3 3"/>
          <line x1="{pad_l}" y1="{rhr_top + rhr_h}" x2="{w - pad_r}" y2="{rhr_top + rhr_h}" stroke="var(--border)"/>
          <text x="{pad_l - 8}" y="{rhr_top + 6}" text-anchor="end" fill="var(--text-3)" font-size="11" font-weight="600">{rhr_max:.0f}</text>
          <text x="{pad_l - 8}" y="{rhr_top + rhr_h}" text-anchor="end" fill="var(--text-3)" font-size="11" font-weight="600">{rhr_min:.0f}</text>
          <text x="{pad_l + 4}" y="{rhr_top + 12}" fill="var(--brand)" font-size="11" font-weight="700">Rusthartslag (bpm)</text>
          {rhr_base_line}
          {f"<polyline points='{' '.join(rhr_pts)}' fill='none' stroke='var(--brand)' stroke-width='2.2' stroke-linejoin='round'/>" if len(rhr_pts) >= 2 else ''}

          <!-- X-axis dates -->
          <text x="{pad_l}" y="{h - 8}" fill="var(--text-3)" font-size="11.5" font-weight="600">{first_lbl}</text>
          <text x="{pad_l + plot_w / 2:.1f}" y="{h - 8}" text-anchor="middle" fill="var(--text-3)" font-size="11.5" font-weight="600">{mid_lbl}</text>
          <text x="{w - pad_r}" y="{h - 8}" text-anchor="end" fill="var(--text-3)" font-size="11.5" font-weight="600">{end_lbl}</text>
        </svg>
      </div>

      <div class="coach-box">
        <div class="coach-box-title">Invloed op jouw trainingsschema vandaag</div>
        {data_note_html}
        <p>{esc(ws.get('coach_note', ''))}</p>
      </div>
    </div>"""


def render_analytics_view(
    athlete: Athlete,
    snap: FitnessSnapshot,
    series: list[dict],
    weekly_bars: list[dict] | None = None,
    wellness_days: list[WellnessDay] | None = None,
) -> str:
    _, risk_pill, risk_label = RISK_META.get(snap.risk_band, ("var(--text-2)", "pill-neutral", snap.risk_band))
    hr_zones = compute_hr_zones(athlete)
    paces = pace_zones_from_vdot(athlete.vdot)

    cv_pct = min(100, max(4, int(round((snap.cv_acwr / 1.8) * 100))))
    mech_pct = min(100, max(4, int(round((snap.mech_acwr / 1.8) * 100))))
    cv_col = "var(--red)" if snap.cv_acwr > 1.35 else ("var(--amber)" if snap.cv_acwr > 1.22 else "var(--green)")
    mech_col = "var(--red)" if snap.mech_acwr > 1.32 else ("var(--amber)" if snap.mech_acwr > 1.20 else "var(--green)")

    z_specs = [
        ("Herstel", "#0284c7", f"> {format_pace(paces.easy_slow_sec)}", hr_zones.bounds(1)),
        ("Easy", "#059669", f"{format_pace(paces.easy_fast_sec)} – {format_pace(paces.easy_slow_sec)}", hr_zones.bounds(2)),
        ("Steady", "#d97706", f"{format_pace(paces.steady_fast_sec)} – {format_pace(paces.steady_slow_sec)}", hr_zones.bounds(3)),
        ("Drempel", "#ea580c", f"{format_pace(paces.threshold_fast_sec)} – {format_pace(paces.threshold_slow_sec)}", hr_zones.bounds(4)),
        ("VO2max", "#dc2626", f"{format_pace(paces.interval_fast_sec)} – {format_pace(paces.interval_slow_sec)}", hr_zones.bounds(5)),
    ]
    zones_rows = "".join(
        f"<div class='zone-row'>"
        f"<span class='zone-name'><i class='dot' style='background:{col}'></i>{lbl}</span>"
        f"<span class='zone-pace tnum'>{p_txt}</span>"
        f"<span class='zone-hr tnum'>{lo}–{hi} bpm</span>"
        f"</div>"
        for lbl, col, p_txt, (lo, hi) in z_specs
    )

    opt = athlete.last_optimization or {}
    twin = athlete.twin_profile or {}
    bs = opt.get("best_score") or {}
    score_bars = [
        ("Fitnesswinst (28%)", bs.get("fitness_gain", 0), "var(--brand)"),
        ("Veiligheid (26%)", bs.get("injury_safety", 0), "var(--green)"),
        ("80/20 Balans (16%)", bs.get("intensity_discipline", 0), "var(--violet)"),
        ("Specificiteit (12%)", bs.get("goal_specificity", 0), "var(--amber)"),
        ("Variatie (8%)", bs.get("variety_stimulus", 0), "var(--sky)"),
        ("Wensen & rust (10%)", bs.get("preference_fit", 0), "var(--text-3)"),
    ]
    opt_bars_html = "".join(
        f"<div class='score-row'>"
        f"<span>{lbl}</span>"
        f"<div class='score-track'><div class='score-fill' style='width:{min(100, max(0, float(val))):.0f}%;background:{col}'></div></div>"
        f"<strong class='tnum' style='text-align:right'>{float(val):.0f}</strong>"
        f"</div>"
        for lbl, val, col in score_bars
    )

    cs_txt = format_pace(twin.get("cs_pace_sec_per_km")) if twin.get("cs_pace_sec_per_km") else "—"
    dec_val = twin.get("avg_decoupling_pct")
    dec_txt = f"{dec_val:.1f}%" if dec_val is not None else "n.v.t."

    weekly_card_html = _render_weekly_duration_svg(weekly_bars or [])
    wellness_card_html = _render_wellness_biometrics_card(snap, wellness_days or [])

    durability_idx = float(twin.get("durability_index", 0.80))
    cur_goal = athlete.preferences.goal
    default_calc_dist = cur_goal.goal_type if cur_goal.goal_type in ("5k", "10k", "half_marathon") else "10k"
    aid = esc(athlete.athlete_id)
    keep_assess_inp = (
        '<input type="hidden" name="enable_assessments" value="1">'
        if athlete.preferences.enable_assessments
        else ""
    )
    keep_econ_inp = (
        '<input type="hidden" name="allow_economy_micro_runs" value="1">'
        if athlete.preferences.allow_economy_micro_runs
        else ""
    )

    race_calc_html = f"""
    <div class="card race-calc-card" id="race-pace-calculator"
         data-vdot="{athlete.vdot:.2f}"
         data-durability="{durability_idx:.2f}"
         data-athlete-id="{aid}"
         data-pred-5k="{int(snap.pred_5k_sec or 0)}"
         data-pred-10k="{int(snap.pred_10k_sec or 0)}"
         data-pred-hm="{int(snap.pred_hm_sec or 0)}">
      <div class="card-head">
        <div>
          <h2 class="card-title">🎯 Race-Pace &amp; Split-Calculator</h2>
          <p class="card-sub">Bereken live je ideale wedstrijdtijd en tussentijden op basis van VDOT {athlete.vdot:.1f}, duurzaamheid ({int(round(durability_idx * 100))}%) en temperatuur.</p>
        </div>
        <span class="pill pill-brand tnum">VDOT {athlete.vdot:.1f}</span>
      </div>

      <div class="rc-calc-controls">
        <div class="rc-calc-group">
          <span class="fld" style="margin-top:0">Afstand</span>
          <div class="pill-radios" role="radiogroup" aria-label="Afstand">
            <label><input type="radio" name="rc_calc_dist" value="5k" {'checked' if default_calc_dist == '5k' else ''}><span>5K</span></label>
            <label><input type="radio" name="rc_calc_dist" value="10k" {'checked' if default_calc_dist == '10k' else ''}><span>10K</span></label>
            <label><input type="radio" name="rc_calc_dist" value="half_marathon" {'checked' if default_calc_dist == 'half_marathon' else ''}><span>Halve Marathon</span></label>
          </div>
        </div>
        <div class="rc-calc-group">
          <span class="fld" style="margin-top:0">Strategie</span>
          <div class="pill-radios" role="radiogroup" aria-label="Strategie">
            <label><input type="radio" name="rc_calc_strat" value="even" checked><span>Even split</span></label>
            <label><input type="radio" name="rc_calc_strat" value="negative"><span>Negative split (-2%)</span></label>
          </div>
        </div>
        <div class="rc-calc-group">
          <span class="fld" style="margin-top:0">Temperatuur</span>
          <div class="pill-radios" role="radiogroup" aria-label="Temperatuur">
            <label><input type="radio" name="rc_calc_temp" value="12" checked><span>12°C koel</span></label>
            <label><input type="radio" name="rc_calc_temp" value="20"><span>20°C warm</span></label>
            <label><input type="radio" name="rc_calc_temp" value="26"><span>26°C heet</span></label>
          </div>
        </div>
      </div>

      <div class="rc-calc-summary tnum">
        <div class="rc-calc-kpi">
          <span>Verwachte eindtijd</span>
          <strong id="rc-calc-finish">—</strong>
        </div>
        <div class="rc-calc-kpi">
          <span>Gemiddeld tempo</span>
          <strong id="rc-calc-pace">—</strong>
        </div>
        <div class="rc-calc-kpi">
          <span>Omstandigheden</span>
          <strong id="rc-calc-note">Optimaal (12°C)</strong>
        </div>
      </div>

      <div class="tbl-wrap rc-splits-wrap">
        <table class="rc-splits-tbl tnum" aria-label="Wedstrijd splits">
          <thead>
            <tr>
              <th>Punt</th>
              <th>Segment</th>
              <th>Tempo /km</th>
              <th>Cumulatief</th>
            </tr>
          </thead>
          <tbody id="rc-calc-splits"></tbody>
        </table>
      </div>

      <form method="post" action="/actions/preferences" id="rc-calc-goal-form" class="rc-calc-footer">
        <input type="hidden" name="athlete_id" value="{aid}">
        <input type="hidden" name="return_tab" value="analytics">
        <input type="hidden" name="goal_type" id="rc-calc-goal-type" value="{default_calc_dist}">
        <input type="hidden" name="race_name" value="{esc(cur_goal.race_name)}">
        <input type="hidden" name="race_date" value="{cur_goal.race_date.isoformat() if cur_goal.race_date else ''}">
        {keep_assess_inp}
        {keep_econ_inp}
        <button type="submit" class="btn btn-navy">Stel in als wedstrijddoel</button>
      </form>
    </div>"""

    return f"""
    {wellness_card_html}
    {weekly_card_html}
    <div class="card">
      <div class="card-head">
        <div>
          <h2 class="card-title">Conditie &amp; Vermoeidheid (28d historie + 21d prognose)</h2>
          <p class="card-sub">Sleep of tik op de grafiek om per dag CTL, ATL en vorm (TSB) te bekijken.</p>
        </div>
        <div class="legend">
          <span class="legend-item"><i class="dot" style="background:var(--brand)"></i>Conditie (CTL 42d)</span>
          <span class="legend-item"><i class="dot" style="background:var(--sky)"></i>Vermoeidheid (ATL 7d)</span>
          {f'<span class="legend-item"><i class="dot" style="background:var(--teal)"></i>Voetbal (Amateur)</span>' if any(p.get("match_min", 0) > 0 for p in series) else ''}
        </div>
      </div>
      {_render_fitness_chart_svg(series)}
    </div>

    <div class="grid-2">
      <div class="card">
        <div class="card-head">
          <div>
            <h2 class="card-title">Dual-Load Belastingmonitor</h2>
            <p class="card-sub">Aparte bewaking van hart-longconditie (42d) en pees-/botbelasting (56d).</p>
          </div>
          <span class="pill {risk_pill}">{risk_label} · {int(snap.injury_risk * 100)}% risico</span>
        </div>

        <div class="gauge-row">
          <div class="gauge-head">
            <span class="gauge-lbl">Cardiovasculair ACWR</span>
            <span class="gauge-val tnum">{snap.cv_acwr:.2f}</span>
          </div>
          <div class="gauge-track">
            <div class="gauge-sweet"></div>
            <div class="gauge-fill" style="width:{cv_pct}%;background:{cv_col}"></div>
          </div>
        </div>

        <div class="gauge-row">
          <div class="gauge-head">
            <span class="gauge-lbl">Pezen &amp; Impact ACWR</span>
            <span class="gauge-val tnum">{snap.mech_acwr:.2f}</span>
          </div>
          <div class="gauge-track">
            <div class="gauge-sweet"></div>
            <div class="gauge-fill" style="width:{mech_pct}%;background:{mech_col}"></div>
          </div>
          <div class="gauge-scale tnum"><span>0.0</span><span>Sweet spot 0.80 – 1.25</span><span>1.80</span></div>
        </div>

        <div class="spot-stats" style="margin:18px 0 16px">
          <div class="stat-tile"><div class="stat-tile-lbl">Cardio CTL</div><div class="stat-tile-val tnum">{snap.ctl:.1f}</div></div>
          <div class="stat-tile"><div class="stat-tile-lbl">Pezen CTL</div><div class="stat-tile-val tnum">{snap.mech_ctl:.1f}</div></div>
          <div class="stat-tile"><div class="stat-tile-lbl">Vorm (TSB)</div><div class="stat-tile-val tnum">{snap.tsb:+.1f}</div></div>
        </div>

        <div class="coach-box">
          <div class="coach-box-title">Wat betekent dit voor jouw schema?</div>
          <p>{
            'Je actuele belasting is laag ten opzichte van je basis — het algoritme bouwt rustig op richting de optimale trainingszone (0.80–1.25) zonder piekbelasting op je pezen.'
            if max(snap.cv_acwr, snap.mech_acwr) < 0.80 else (
              'Je zit precies in de optimale sweet spot (0.80–1.25): maximale conditiewinst met minimaal blessurerisico.'
              if max(snap.cv_acwr, snap.mech_acwr) <= 1.25 else
              'Je belasting loopt snel op boven 1.25 — het algoritme remt de intensiteit en omvang automatisch af om pezen en gewrichten te beschermen.'
            )
          }</p>
        </div>
      </div>

      <div class="card">
        <div class="card-head">
          <div>
            <h2 class="card-title">Wedstrijdprognose &amp; Tempozones</h2>
            <p class="card-sub">Gekalibreerd op VDOT {athlete.vdot:.1f} en jouw duurbelasting.</p>
          </div>
          <span class="pill pill-brand tnum">VDOT {athlete.vdot:.1f}</span>
        </div>

        <div class="race-grid">
          <div class="race-card">
            <div class="race-dist">5 km</div>
            <div class="race-time tnum">{format_race_time(snap.pred_5k_sec)}</div>
            <div class="race-pace tnum">{format_race_pace(snap.pred_5k_sec, 5.0)}</div>
          </div>
          <div class="race-card">
            <div class="race-dist">10 km</div>
            <div class="race-time tnum">{format_race_time(snap.pred_10k_sec)}</div>
            <div class="race-pace tnum">{format_race_pace(snap.pred_10k_sec, 10.0)}</div>
          </div>
          <div class="race-card">
            <div class="race-dist">Halve M</div>
            <div class="race-time tnum">{format_race_time(snap.pred_hm_sec)}</div>
            <div class="race-pace tnum">{format_race_pace(snap.pred_hm_sec, 21.0975)}</div>
          </div>
        </div>

        <div class="zone-list">{zones_rows}</div>
      </div>
    </div>

    {race_calc_html}

    <div class="grid-2">
      <div class="card">
        <div class="card-head">
          <div>
            <h2 class="card-title">Multi-Objective Optimizer (Engine v3)</h2>
            <p class="card-sub">{int(opt.get('candidates_evaluated', 0)):,} doorgerekende 21-daagse schema's in {int(opt.get('runtime_ms', 0))} ms.</p>
          </div>
          <span class="pill pill-green tnum">{float(bs.get('total', 0)):.1f} / 100</span>
        </div>
        {opt_bars_html}
        <div class="coach-box" style="margin-top:16px">
          <div class="coach-box-title">Waarom dit schema won</div>
          <p>{esc(opt.get('winner_explanation', ''))}</p>
          <p style="margin-top:6px;color:var(--text-3);font-size:13px">{esc(opt.get('runner_up_diff_note', ''))}</p>
        </div>
      </div>

      <div class="card">
        <div class="card-head">
          <div>
            <h2 class="card-title">Fysiologische Digital Twin</h2>
            <p class="card-sub">Profiel: <strong>{esc(twin.get('archetype_label_nl', 'Gebalanceerde Duurloper'))}</strong></p>
          </div>
          <span class="pill pill-neutral tnum">{int(twin.get('fitted_from_runs', 0))} runs geanalyseerd</span>
        </div>

        <div class="twin-grid">
          <div class="twin-card">
            <div class="twin-k">Critical Speed (CS)</div>
            <div class="twin-v tnum">{cs_txt}</div>
            <div class="twin-h">Hoogst volhoudbaar aerobe tempo</div>
          </div>
          <div class="twin-card">
            <div class="twin-k">Anaerobe Reserve (D')</div>
            <div class="twin-v tnum">{float(twin.get('d_prime_m', 0)):.0f} m</div>
            <div class="twin-h">Buffer boven drempeltempo</div>
          </div>
          <div class="twin-card">
            <div class="twin-k">Hersteltijd (τ₂)</div>
            <div class="twin-v tnum">{float(twin.get('personal_atl_tau', 7.0)):.1f} dagen</div>
            <div class="twin-h">Persoonlijke vermoeidheidsafbouw</div>
          </div>
          <div class="twin-card">
            <div class="twin-k">Aerobe Duurzaamheid</div>
            <div class="twin-v tnum">{int(round(float(twin.get('durability_index', 0.78)) * 100))}%</div>
            <div class="twin-h">Tempo-behoud op lange afstanden</div>
          </div>
          <div class="twin-card">
            <div class="twin-k">HR–Tempo Koppeling</div>
            <div class="twin-v tnum">R² {float(twin.get('hr_pace_r2', 0)):.2f}</div>
            <div class="twin-h">Gebaseerd op {int(twin.get('hr_pace_samples', 0))} metingen</div>
          </div>
          <div class="twin-card">
            <div class="twin-k">RPE Tolerantie / Drift</div>
            <div class="twin-v tnum">{float(twin.get('tolerance_factor', 1.0)):.2f}× · {dec_txt}</div>
            <div class="twin-h">Belastingstolerantie &amp; Pa:Hr drift</div>
          </div>
        </div>
      </div>
    </div>"""
