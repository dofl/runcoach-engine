"""Overzicht (Dashboard) — Authentic 2026 TrainAsONE Layout (Fit Scores, Today's Run, Arc Gauge, Compact Calendar)."""

from __future__ import annotations

from datetime import date, datetime, timedelta

from engine.adherence import compute_workout_adherence
from engine.external_sport import (
    estimate_match_loads,
    get_active_break_name,
    get_match_minutes_for_date,
)
from models import (
    RUN_SPORTS,
    WEEKDAY_CODES,
    WEEKDAY_NL,
    WEEKDAY_SHORT_NL,
    Activity,
    Athlete,
    DayOverride,
    FitnessSnapshot,
    PlannedWorkout,
    format_duration,
    format_pace,
)
from web.analytics import compute_tao_fit_scores
from web.components import (
    BUCKET_META,
    MONTH_NL,
    RISK_META,
    esc,
    format_race_pace,
    format_race_time,
    render_adherence_card,
    render_profile_bar,
    render_steps_list,
    recovery_label,
    render_stream_breakdown,
    render_tao_arc_gauge,
    render_workout_actions,
    wellness_data_note,
)
from web.components.day_sheet import render_day_sheet_template
from web.components.route_card import render_route_box
from web.components.warnings import render_warnings
from web.icons import icon


def _relative_date_nl(d: date, today: date) -> str:
    wd = WEEKDAY_NL[WEEKDAY_CODES[d.weekday()]].capitalize()
    if d == today:
        return f"Vandaag · {wd} {d.day} {MONTH_NL[d.month]}"
    if d == today + timedelta(days=1):
        return f"Morgen · {wd} {d.day} {MONTH_NL[d.month]}"
    return f"{wd} {d.day} {MONTH_NL[d.month]}"


def _trend_arrow(t: str) -> str:
    if t == "up":
        return "↗"
    if t == "down":
        return "↘"
    return "→"


def _workout_glyph(bucket: str) -> str:
    if bucket == "easy":
        return "<span class='tao-glyph tao-glyph-easy' title='Economy / Easy'>•••</span>"
    if bucket == "moderate":
        return "<span class='tao-glyph tao-glyph-mod' title='Sub-Threshold / Tempo'>⚡</span>"
    if bucket == "hard":
        return "<span class='tao-glyph tao-glyph-hard' title='Interval / Snel'>∿</span>"
    return "<span class='tao-glyph tao-glyph-assess' title='Assessment'>★</span>"


def render_overview_view(
    athlete: Athlete,
    snap: FitnessSnapshot,
    today: date,
    week_start: date,
    workouts: list[PlannedWorkout],
    future_workouts: list[PlannedWorkout],
    activities: list[Activity],
    existing_overrides: dict[date, DayOverride],
    goal_title: str,
    goal_sub: str,
    latest_adherence: tuple | None = None,
    routes_by_date: dict[date, list[dict]] | None = None,
    rungo_enabled: bool = False,
    garmin_enabled: bool = False,
    joint_partner_name: str | None = None,
    joint_dates: set[date] | None = None,
    warnings: dict[date, list[str]] | None = None,
) -> tuple[str, str]:
    """Returns (section_html, hidden_sheet_templates_html)."""
    _, risk_pill, risk_label = RISK_META.get(snap.risk_band, ("var(--text-2)", "pill-neutral", snap.risk_band))
    today_runs = [
        a for a in activities
        if a.run_date == today and a.sport_type.lower() in RUN_SPORTS and a.moving_time_sec >= 120
    ]
    today_run = max(today_runs, key=lambda a: a.moving_time_sec) if today_runs else None
    today_planned = next((w for w in workouts if w.scheduled_date == today and w.status != "skipped"), None)
    next_w = next(
        (
            w for w in future_workouts
            if w.status == "planned" and (today_run is None or w.scheduled_date > today)
        ),
        None,
    )
    fit = compute_tao_fit_scores(athlete, snap)
    aid = esc(athlete.athlete_id)

    # ---- 0a. 1-Tap Post-Run RPE & Soreness Prompt (recent running activity <= 48h without RPE) ----
    rpe_prompt_html = ""
    now_dt = datetime.now()
    rpe_candidate: Activity | None = None
    for act in sorted(activities, key=lambda x: x.start_time, reverse=True):
        if act.sport_type.lower() not in RUN_SPORTS:
            continue
        if act.perceived_effort is not None:
            continue
        age_days = (today - act.run_date).days
        if age_days < 0 or age_days > 2:
            continue
        if today == date.today():
            act_dt = act.start_time.replace(tzinfo=None)
            if (now_dt - act_dt).total_seconds() > 48 * 3600:
                continue
        rpe_candidate = act
        break

    if rpe_candidate is not None:
        rpe_dist = rpe_candidate.distance_m / 1000.0
        rpe_name = rpe_candidate.name or "Hardlooptraining"
        rpe_prompt_html = f"""<div id="rpe-prompt-card" class="tao-card quick-prompt-card is-rpe" data-athlete-id="{aid}" data-activity-id="{esc(rpe_candidate.activity_id)}">
          <div class="qp-head">
            <div>
              <div class="qp-kicker">Post-run check-in</div>
              <h3 class="qp-title">Hoe voelde je run? · {esc(rpe_name)} <span class="tnum">({rpe_dist:.1f} km)</span></h3>
            </div>
            <button type="button" class="nav-icon-btn sq qp-dismiss" data-dismiss-card="rpe-prompt-card" aria-label="Sluiten" title="Verberg">{icon('x')}</button>
          </div>
          <div class="qp-tags" role="group" aria-label="Optioneel gevoel of pijntje">
            <span class="qp-tags-lbl">Gevoel:</span>
            <button type="button" class="qp-tag" data-rpe-tag="fris" aria-pressed="false">Fris</button>
            <button type="button" class="qp-tag" data-rpe-tag="zware benen" aria-pressed="false">Zware benen</button>
            <button type="button" class="qp-tag" data-rpe-tag="kuit" aria-pressed="false">Kuit</button>
            <button type="button" class="qp-tag" data-rpe-tag="knie" aria-pressed="false">Knie</button>
          </div>
          <div class="qp-actions">
            <button type="button" class="qp-btn" data-rpe-val="3">😊 Makkelijk (3)</button>
            <button type="button" class="qp-btn" data-rpe-val="5">💪 Precies goed (5)</button>
            <button type="button" class="qp-btn" data-rpe-val="7">🔥 Stevig (7)</button>
            <button type="button" class="qp-btn" data-rpe-val="9">🥵 Zwaar (9)</button>
          </div>
        </div>"""

    # ---- 0b. Voetbal Post-Match Check-in (yesterday or today was planned match without intensity override) ----
    match_checkin_html = ""
    ext_cfg = athlete.preferences.external_sport
    if ext_cfg.enabled:
        for cand_d in (today, today - timedelta(days=1)):
            cand_iso = cand_d.isoformat()
            if (
                get_match_minutes_for_date(athlete.preferences, cand_d) > 0
                and cand_iso not in ext_cfg.intensity_overrides
                and get_active_break_name(athlete.preferences, cand_d) is None
            ):
                wd_nl = WEEKDAY_NL[WEEKDAY_CODES[cand_d.weekday()]]
                day_lbl = (
                    f"vandaag ({wd_nl} {cand_d.day} {MONTH_NL[cand_d.month]})"
                    if cand_d == today
                    else f"gisteren ({wd_nl} {cand_d.day} {MONTH_NL[cand_d.month]})"
                )
                match_checkin_html = f"""<div id="match-checkin-card" class="tao-card quick-prompt-card is-match" data-athlete-id="{aid}" data-match-date="{cand_iso}">
                  <div class="qp-head">
                    <div>
                      <div class="qp-kicker">Voetbal Check-in · Herstelbewaking</div>
                      <h3 class="qp-title">⚽ Hoe was de wedstrijd op {esc(day_lbl)}?</h3>
                    </div>
                    <button type="button" class="nav-icon-btn sq qp-dismiss" data-dismiss-card="match-checkin-card" aria-label="Sluiten" title="Verberg">{icon('x')}</button>
                  </div>
                  <div class="qp-actions">
                    <button type="button" class="qp-btn" data-match-min="45" data-match-scale="0.9">45m (0.9×)</button>
                    <button type="button" class="qp-btn" data-match-min="90" data-match-scale="1.0">90m normaal (1.0×)</button>
                    <button type="button" class="qp-btn" data-match-min="90" data-match-scale="1.2">90m zwaar (1.2×)</button>
                    <button type="button" class="qp-btn is-muted" data-match-min="0" data-match-scale="1.0">Niet gespeeld (0m)</button>
                  </div>
                </div>"""
                break

    # ---- 1. Left Column: Completed Run Summary (if run finished today) OR Next Planned Run ----
    if today_run is not None:
        r_km = today_run.distance_m / 1000.0
        r_dur = format_duration(today_run.moving_time_sec)
        r_pace = format_pace(today_run.avg_pace_sec_per_km)
        r_hr = f"{int(round(today_run.avg_hr))} bpm" if today_run.avg_hr else "—"
        r_hr_sub = f"max {int(round(today_run.max_hr))} bpm" if today_run.max_hr else "gem. hartslag"
        r_load_val = f"{today_run.training_load:.0f}"
        r_load_sub = f"Imp {today_run.mech_load:.0f}" + (f" · RPE {today_run.perceived_effort}/10" if today_run.perceived_effort else "")
        generic_names = {"run", "hardlopen", "hardloopsessie", "morning run", "afternoon run", "evening run", "lunch run"}
        run_title = (
            today_planned.title
            if (today_planned and (today_run.name or "").strip().lower() in generic_names)
            else (today_run.name or (today_planned.title if today_planned else "Hardlooptraining"))
        )
        run_sub_bits = [today_run.start_time.strftime("%H:%M")]
        if today_run.elevation_gain_m >= 5:
            run_sub_bits.append(f"+{today_run.elevation_gain_m:.0f}m stijging")
        if today_run.avg_cadence:
            run_sub_bits.append(f"{int(round(today_run.avg_cadence))} spm")

        adh_html = ""
        pill_cls = "pill-green"
        pill_txt = "Voltooid ✓"
        if today_planned is not None:
            today_adh = compute_workout_adherence(today_planned, today_run, athlete=athlete)
            adh_pill_map = {
                "green": "pill-green",
                "lightgreen": "pill-green",
                "yellow": "pill-amber",
                "orange": "pill-amber",
                "red": "pill-red",
            }
            pill_cls = adh_pill_map.get(today_adh.band, "pill-green")
            star = "★ " if today_adh.has_star else ""
            pill_txt = f"{star}{today_adh.adherence_pct:.0f}% · {today_adh.label_nl}"
            adh_html = f"""
          <div class="tao-pred-strip tnum" style="margin-top:12px">
            <div class="tao-pred-mini"><span>Duur vs plan</span><strong>{today_adh.duration_pct:.0f}%</strong><em>plan {today_planned.total_duration_sec // 60}m</em></div>
            <div class="tao-pred-mini"><span>Afstand vs plan</span><strong>{today_adh.distance_pct:.0f}%</strong><em>plan {today_planned.estimated_distance_m / 1000.0:.1f} km</em></div>
            <div class="tao-pred-mini"><span>Tempo vs plan</span><strong>{today_adh.pace_pct:.0f}%</strong><em>{esc(today_adh.label_nl)}</em></div>
          </div>
          {render_stream_breakdown(today_run, today_adh)}
          <div class="coach-box" style="margin-top:14px">
            <div class="coach-box-title">Coach-samenvatting</div>
            <p>{esc(today_adh.feedback_nl)}</p>
          </div>"""
        else:
            adh_html = f"""
          {render_stream_breakdown(today_run)}
          <div class="coach-box" style="margin-top:14px">
            <div class="coach-box-title">Coach-samenvatting</div>
            <p>Lekker gelopen! Je run van {r_km:.2f} km ({r_pace}) is verwerkt in je conditie, vermoeidheid en komende trainingsschema.</p>
          </div>"""

        next_up_html = ""
        if next_w is not None:
            n_rel_next = _relative_date_nl(next_w.scheduled_date, today)
            n_km_next = next_w.estimated_distance_m / 1000.0
            n_dur_next = f"{next_w.total_duration_sec // 60}m"
            next_up_html = f"""
          <div class="tao-run-footer" style="display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap">
            <div style="font-size:13.5px;color:var(--text-2)">
              <strong>Volgende run · {esc(n_rel_next)}:</strong> {esc(next_w.title)}
              <span class="tnum" style="color:var(--text-3)">({n_dur_next} · {n_km_next:.1f} km)</span>
            </div>
            <button type="button" class="btn btn-subtle btn-sm" data-open-sheet="tpl-day-{next_w.scheduled_date.isoformat()}" data-sheet-title="{esc(next_w.title)}">Bekijk training</button>
          </div>
          {render_warnings((warnings or {}).get(next_w.scheduled_date))}"""

        left_card_html = f"""<div class="tao-card tao-run-card">
          <div class="tao-run-kicker">
            <span class="tao-run-kicker-left">{icon('check')} <span>Voltooide run · Vandaag</span></span>
            <span class="pill {pill_cls} tnum">{esc(pill_txt)}</span>
          </div>

          <div class="tao-run-head">
            <div class="tao-run-title-wrap">
              {_workout_glyph(today_planned.intensity_bucket if today_planned else 'easy')}
              <div>
                <h2 class="tao-run-title">{esc(run_title)}</h2>
                <div class="tao-run-sub">{' · '.join(run_sub_bits)}</div>
              </div>
            </div>
            <div class="tao-run-metrics tnum">
              <strong>{esc(r_dur)}</strong>
              <span class="tao-pipe">|</span>
              <span>{r_km:.2f} km</span>
            </div>
          </div>

          <div class="tao-pred-strip tnum" style="margin-top:12px">
            <div class="tao-pred-mini"><span>Gem. tempo</span><strong>{esc(r_pace)}</strong><em>gemiddeld</em></div>
            <div class="tao-pred-mini"><span>Hartslag</span><strong>{esc(r_hr)}</strong><em>{esc(r_hr_sub)}</em></div>
            <div class="tao-pred-mini"><span>Belasting</span><strong>{r_load_val} CV</strong><em>{esc(r_load_sub)}</em></div>
          </div>
          {adh_html}
          {next_up_html}
        </div>"""
    elif next_w:
        _, nb_pill, nb_lbl = BUCKET_META.get(next_w.intensity_bucket, ("#43A047", "pill-green", "Training"))
        n_rel = _relative_date_nl(next_w.scheduled_date, today)
        n_km = next_w.estimated_distance_m / 1000.0
        dur_short = f"{next_w.total_duration_sec // 60}m"

        sub_bits = []
        if next_w.weather_note:
            sub_bits.append(esc(next_w.weather_note))
        if next_w.rpe_target:
            sub_bits.append(esc(next_w.rpe_target))
        sub_bits.append(f"Belasting {next_w.estimated_load:.0f} CV / {next_w.estimated_mech_load:.0f} Imp")

        left_card_html = f"""<div class="tao-card tao-run-card">
          <div class="tao-run-kicker">
            <span class="tao-run-kicker-left">{icon('activity')} <span>Eerstvolgende run · {esc(n_rel)}</span></span>
            <span class="pill {nb_pill}">{esc(nb_lbl)} · {esc(next_w.phase.upper())}</span>
          </div>

          <div class="tao-run-head">
            <div class="tao-run-title-wrap">
              {_workout_glyph(next_w.intensity_bucket)}
              <div>
                <h2 class="tao-run-title">{esc(next_w.title)}</h2>
                <div class="tao-run-sub">{' · '.join(sub_bits)}</div>
              </div>
            </div>
            <div class="tao-run-metrics tnum">
              <strong>{dur_short}</strong>
              <span class="tao-pipe">|</span>
              <span>{n_km:.2f} km</span>
            </div>
          </div>

          {render_warnings((warnings or {}).get(next_w.scheduled_date))}
          {render_profile_bar(next_w)}
          {render_steps_list(next_w)}

          <div class="coach-box">
            <div class="coach-box-title">Coach-toelichting</div>
            <p>{esc(next_w.reasoning)}</p>
          </div>

          {render_route_box(athlete, next_w, (routes_by_date or {}).get(next_w.scheduled_date, []), rungo_enabled=rungo_enabled, garmin_enabled=garmin_enabled)}

          <div class="tao-run-footer">
            {render_workout_actions(athlete.athlete_id, next_w.scheduled_date.isoformat())}
          </div>
        </div>"""
    else:
        left_card_html = """<div class="tao-card">
          <h2 class="card-title">Geen trainingen gepland</h2>
          <p class="card-sub">Ga naar Planning om je beschikbare dagen in te stellen of klik rechtsboven op Herbereken.</p>
        </div>"""

    # ---- 2. Right Column: Iconic TAO Fit Scores (Teal / Orange / Teal) + Arc Gauge + Plan ----
    safety_pct = max(5.0, min(99.0, round((1.0 - snap.injury_risk) * 100.0)))
    cv_pct = min(100, max(4, int(round((snap.cv_acwr / 1.8) * 100))))
    mech_pct = min(100, max(4, int(round((snap.mech_acwr / 1.8) * 100))))
    cv_col = "var(--red)" if snap.cv_acwr > 1.35 else ("var(--amber)" if snap.cv_acwr > 1.22 else "var(--green)")
    mech_col = "var(--red)" if snap.mech_acwr > 1.32 else ("var(--amber)" if snap.mech_acwr > 1.20 else "var(--green)")

    ext = athlete.preferences.external_sport
    if ext.enabled:
        match_wd_nl = WEEKDAY_NL.get(ext.match_weekday, ext.match_weekday).capitalize()
        brk_cnt = len(ext.breaks)
        brk_str = f" · {brk_cnt} pauze{'s' if brk_cnt != 1 else ''}" if brk_cnt else ""
        ext_summary = f"{esc(ext.sport_name)} · {match_wd_nl} {ext.default_minutes}m{brk_str}"
    else:
        ext_summary = "Geen nevensport actief"

    # Compact Autonomic Biometrics Card (shown when Intervals.icu wellness data exists)
    ws_bio = snap.wellness_summary or {}
    bio_card_html = ""
    if ws_bio.get("has_data"):
        wb_band = ws_bio.get("status_band", "green")
        wb_pill = {"green": "pill-green", "yellow": "pill-amber", "red": "pill-red"}.get(wb_band, "pill-neutral")
        wb_lbl = recovery_label(ws_bio)
        hrv_primary = ws_bio.get("hrv_ewma") if ws_bio.get("hrv_ewma") is not None else ws_bio.get("hrv_7d_avg")
        hrv_val_txt = f"{hrv_primary:.0f} ms" if hrv_primary is not None else "—"
        hrv_sub_txt = (
            f"{ws_bio.get('hrv_type') or 'HRV'} · base {ws_bio['hrv_baseline_60d']:.0f}"
            if ws_bio.get("hrv_baseline_60d") is not None
            else (ws_bio.get("hrv_type") or "HRV")
        )
        rhr_val_txt = f"{ws_bio['rhr_latest']:.0f} bpm" if ws_bio.get("rhr_latest") is not None else "—"
        rhr_sub_txt = (
            f"base {ws_bio['rhr_baseline_60d']:.0f} bpm"
            if ws_bio.get("rhr_baseline_60d") is not None
            else "rust-HR"
        )
        slp_val_txt = f"{ws_bio['sleep_latest_h']:.1f}u" if ws_bio.get("sleep_latest_h") is not None else "—"
        slp_sub_txt = (
            f"7d gem {ws_bio['sleep_7d_avg_h']:.1f}u"
            if ws_bio.get("sleep_7d_avg_h") is not None
            else "slaap"
        )
        data_note = wellness_data_note(ws_bio)
        data_note_html = f'<p class="card-sub" style="margin:0 0 10px">{esc(data_note)}</p>' if data_note else ""
        bio_card_html = f"""
      <!-- Autonomic Wellness & Biometrics (Apple Watch / Garmin via Intervals.icu) -->
      <div class="tao-card">
        <div class="tao-card-head">
          <h3 class="tao-card-title">Herstel &amp; Biometrie</h3>
          <span class="pill {wb_pill} tnum">{wb_lbl} · {int(ws_bio.get('recovery_score', 80))}/100</span>
        </div>
        <div class="tao-pred-strip tnum" style="margin-bottom:10px">
          <div class="tao-pred-mini"><span>HRV-trend</span><strong>{hrv_val_txt}</strong><em>{esc(hrv_sub_txt)}</em></div>
          <div class="tao-pred-mini"><span>Rust-HR</span><strong>{rhr_val_txt}</strong><em>{esc(rhr_sub_txt)}</em></div>
          <div class="tao-pred-mini"><span>Slaap</span><strong>{slp_val_txt}</strong><em>{esc(slp_sub_txt)}</em></div>
        </div>
        {data_note_html}
        <p class="card-sub" style="margin:0 0 10px">{esc(ws_bio.get('coach_note', ''))}</p>
        <button type="button" class="btn btn-pill-outline btn-sm" style="width:100%" data-view-target="analytics">
          {icon('chart')} Bekijk 60d HRV &amp; RHR grafiek
        </button>
      </div>"""

    right_col_html = f"""<div class="tao-side-col">
      <!-- Authentic TrainAsONE Fit Scores (Teal Speed | Big Orange Goal | Teal Endurance) -->
      <div class="tao-card">
        <div class="tao-card-head">
          <h3 class="tao-card-title">Fit Scores</h3>
          <span class="pill pill-neutral tnum">VDOT {athlete.vdot:.1f}</span>
        </div>

        <div class="tao-fit-trio">
          <div class="tao-fit-box is-teal">
            <div class="tao-fit-num tnum">{fit['speed']:.1f}</div>
            <div class="tao-fit-arrow">{_trend_arrow(fit['speed_trend'])}</div>
            <div class="tao-fit-lbl">SNELHEID</div>
          </div>
          <div class="tao-fit-box is-goal">
            <div class="tao-fit-num tnum">{fit['goal']:.1f}</div>
            <div class="tao-fit-arrow">{_trend_arrow(fit['goal_trend'])}</div>
            <div class="tao-fit-lbl">DOEL</div>
          </div>
          <div class="tao-fit-box is-teal">
            <div class="tao-fit-num tnum">{fit['endurance']:.1f}</div>
            <div class="tao-fit-arrow">{_trend_arrow(fit['endurance_trend'])}</div>
            <div class="tao-fit-lbl">DUUR</div>
          </div>
        </div>

        <div class="tao-pred-strip tnum">
          <div class="tao-pred-mini"><span>5 km</span><strong>{format_race_time(snap.pred_5k_sec)}</strong><em>{format_race_pace(snap.pred_5k_sec, 5.0)}</em></div>
          <div class="tao-pred-mini"><span>10 km</span><strong>{format_race_time(snap.pred_10k_sec)}</strong><em>{format_race_pace(snap.pred_10k_sec, 10.0)}</em></div>
          <div class="tao-pred-mini"><span>Halve M</span><strong>{format_race_time(snap.pred_hm_sec)}</strong><em>{format_race_pace(snap.pred_hm_sec, 21.0975)}</em></div>
        </div>
      </div>

      <!-- TrainAsONE Arc Gauge + Dual-Load ACWR -->
      <div class="tao-card">
        <div class="tao-card-head">
          <h3 class="tao-card-title">Blessureveiligheid</h3>
          <span class="pill {risk_pill} tnum">{risk_label} · {int(snap.injury_risk * 100)}%</span>
        </div>

        {render_tao_arc_gauge(safety_pct, "Dual-Load Veiligheidsscore", f"Cardio CTL {snap.ctl:.1f} · Pezen CTL {snap.mech_ctl:.1f} · Vorm {snap.tsb:+.1f}")}

        <div class="tao-mini-gauges">
          <div class="gauge-row">
            <div class="gauge-head">
              <span class="gauge-lbl">Cardio ACWR (42d)</span>
              <span class="gauge-val tnum">{snap.cv_acwr:.2f}</span>
            </div>
            <div class="gauge-track"><div class="gauge-sweet"></div><div class="gauge-fill" style="width:{cv_pct}%;background:{cv_col}"></div></div>
          </div>
          <div class="gauge-row" style="margin-bottom:0">
            <div class="gauge-head">
              <span class="gauge-lbl">Pezen &amp; Impact ACWR (56d)</span>
              <span class="gauge-val tnum">{snap.mech_acwr:.2f}</span>
            </div>
            <div class="gauge-track"><div class="gauge-sweet"></div><div class="gauge-fill" style="width:{mech_pct}%;background:{mech_col}"></div></div>
          </div>
        </div>
      </div>

      {bio_card_html}

      <!-- Plan & Nevensport Summary -->
      <div class="tao-card">
        <div class="tao-card-head">
          <h3 class="tao-card-title">Plan &amp; Voorkeuren</h3>
          <span class="pill pill-neutral tnum">{athlete.preferences.runs_per_week}× / week</span>
        </div>
        <div class="meta-facts" style="margin-top:0">
          <div class="meta-fact"><span class="meta-fact-k">Doel</span><span class="meta-fact-v">{esc(goal_title)}</span></div>
          <div class="meta-fact"><span class="meta-fact-k">Status</span><span class="meta-fact-v">{esc(goal_sub)}</span></div>
          <div class="meta-fact"><span class="meta-fact-k">Nevensport</span><span class="meta-fact-v">{ext_summary}</span></div>
        </div>
        <button type="button" class="btn btn-pill-outline btn-sm" style="width:100%;margin-top:12px" data-view-target="schedule">
          {icon('calendar')} Open weekplanning &amp; agenda
        </button>
      </div>
    </div>"""

    # Optional recent completed workout adherence card (shown on Dashboard like TAO Home when recent <= 3d)
    recent_adh_dash_html = ""
    if latest_adherence is not None:
        la_act, la_plan, la_adh = latest_adherence
        if (today - la_act.run_date).days <= 3:
            recent_adh_dash_html = (
                "<div class='tao-card' style='margin-top:16px'>"
                "<div class='tao-card-head'><h3 class='tao-card-title'>Laatste Workout Score</h3>"
                "<span class='pill pill-neutral'>Gepland vs. Uitgevoerd</span></div>"
                f"{render_adherence_card(la_act, la_plan, la_adh)}"
                "</div>"
            )

    dash_grid_html = f"""<div class="tao-dash-grid">
      <div>
        {left_card_html}
        {recent_adh_dash_html}
      </div>
      {right_col_html}
    </div>"""

    # ---- 3. Compact TrainAsONE 3-Week Calendar Strip (Ma t/m Zo) + Slide-Over Templates ----
    workouts_by_date = {w.scheduled_date: w for w in workouts if w.status not in ("skipped", "missed")}
    missed_dates = {w.scheduled_date for w in workouts if w.status == "missed"}
    acts_by_date: dict[date, list[Activity]] = {}
    for a in activities:
        if a.sport_type.lower() in ("run", "trailrun", "virtualrun", "treadmill"):
            acts_by_date.setdefault(a.run_date, []).append(a)

    unavail_set = set(athlete.preferences.unavailable_weekdays)
    week_labels = ["Deze week", "Volgende week", "Over 2 weken"]
    week_blocks: list[str] = []
    sheet_templates: list[str] = []

    for w_idx in range(3):
        w_mon = week_start + timedelta(days=w_idx * 7)
        w_sun = w_mon + timedelta(days=6)
        iso_wk = w_mon.isocalendar().week
        w_dates = [w_mon + timedelta(days=i) for i in range(7)]

        week_ws = [workouts_by_date[d] for d in w_dates if d in workouts_by_date]
        week_acts = [a for d in w_dates for a in acts_by_date.get(d, [])]
        tot_runs = len({d for d in w_dates if d in workouts_by_date or d in acts_by_date})
        tot_min = (
            sum(w.total_duration_sec for w in week_ws if w.scheduled_date not in acts_by_date) // 60
            + sum(a.moving_time_sec for a in week_acts) // 60
        )
        tot_km = (
            sum(w.estimated_distance_m for w in week_ws if w.scheduled_date not in acts_by_date) / 1000.0
            + sum(a.distance_m for a in week_acts) / 1000.0
        )
        phase_lbl = week_ws[0].phase.upper() if week_ws else "RUST"

        cells: list[str] = []
        for d in w_dates:
            wd_code = WEEKDAY_CODES[d.weekday()]
            wd_short = WEEKDAY_SHORT_NL[wd_code].capitalize()
            is_today = d == today
            is_past = d < today
            done_acts = acts_by_date.get(d, [])
            w = workouts_by_date.get(d)
            match_min = get_match_minutes_for_date(athlete.preferences, d)
            brk_name = get_active_break_name(athlete.preferences, d)
            d_iso = d.isoformat()
            ov_day = existing_overrides.get(d)
            has_custom_ov = bool(ov_day or (d_iso in ext.date_overrides))
            sheet_head_title = f"{WEEKDAY_NL[wd_code].capitalize()} {d.day} {MONTH_NL[d.month]}"
            day_tpl_id = f"tpl-day-{d_iso}"

            is_joint_d = d in (joint_dates or set())
            if not is_past:
                sheet_templates.append(
                    render_day_sheet_template(
                        day_tpl_id,
                        athlete,
                        d,
                        w,
                        ov_day,
                        routes=(routes_by_date or {}).get(d, []),
                        rungo_enabled=rungo_enabled,
                        garmin_enabled=garmin_enabled,
                        joint_partner_name=joint_partner_name,
                        is_joint_day=is_joint_d,
                        warnings=(warnings or {}).get(d),
                    )
                )

            cls = ["cal-day"]
            if is_today:
                cls.append("is-today")
            if is_past and not done_acts:
                cls.append("is-past")

            date_top = (
                f"<div class='cal-top'><span class='cal-dow'>{wd_short}</span>"
                f"{'<span class=\"cal-today-tag\">Vandaag</span>' if is_today else f'<span class=\"cal-num tnum\">{d.day} {MONTH_NL[d.month]}</span>'}</div>"
            )

            if done_acts:
                a0 = done_acts[0]
                cells.append(
                    f"<div class='{' '.join(cls)} is-done'>"
                    f"{date_top}"
                    f"<div class='cal-done-box tnum'>{icon('check')} {a0.distance_m/1000:.1f} km · {a0.moving_time_sec//60}m</div>"
                    f"</div>"
                )
            elif w:
                b_col, _, b_lbl = BUCKET_META.get(w.intensity_bucket, ("#43A047", "pill-green", ""))
                cls.append("is-run")
                km = w.estimated_distance_m / 1000.0
                ov_dot = " · Aangepast" if has_custom_ov else ""
                j_pill = "<span class='tcal-joint-tag' title='Samenloopdag'>2×</span>" if is_joint_d else ""
                cells.append(
                    f"<div class='{' '.join(cls)}' role='button' tabindex='0' "
                    f"data-open-sheet='{day_tpl_id}' data-sheet-title='{esc(sheet_head_title)}'>"
                    f"{date_top}"
                    f"<div class='cal-mid'>"
                    f"<div class='cal-w-title'><i class='dot' style='background:{b_col}'></i> {esc(w.title)}{j_pill}</div>"
                    f"<div class='cal-w-sub tnum'>{w.total_duration_sec//60}m · {km:.1f} km{ov_dot}</div>"
                    f"</div>"
                    f"<div class='cal-day-foot'>{render_profile_bar(w, small=True)}</div>"
                    f"</div>"
                )
            elif match_min > 0:
                m_cv, m_mech = estimate_match_loads(match_min, "low_amateur")
                cls.append("is-match")
                if not is_past:
                    cls.append("is-clickable")
                click_attr = (
                    f" role='button' tabindex='0' data-open-sheet='{day_tpl_id}' data-sheet-title='{esc(sheet_head_title)}'"
                    if not is_past else ""
                )
                cells.append(
                    f"<div class='{' '.join(cls)}'{click_attr}>"
                    f"{date_top}"
                    f"<div class='cal-mid'>"
                    f"<div class='cal-match-badge'>Voetbal (Amateur)</div>"
                    f"<div class='cal-w-sub tnum'>{match_min}m · {m_cv:.0f}/{m_mech:.0f}</div>"
                    f"</div>"
                    f"</div>"
                )
            else:
                cls.append("is-rest")
                if not is_past:
                    cls.append("is-clickable")
                click_attr = (
                    f" role='button' tabindex='0' data-open-sheet='{day_tpl_id}' data-sheet-title='{esc(sheet_head_title)}'"
                    if not is_past else ""
                )
                if ov_day and ov_day.blocked:
                    rest_txt = "Vrij gezet"
                elif is_past and d in missed_dates:
                    rest_txt = "Niet gelopen"
                elif d_iso in ext.date_overrides and ext.date_overrides[d_iso] == 0:
                    rest_txt = "Geen wedstrijd"
                elif brk_name and wd_code == ext.match_weekday:
                    rest_txt = esc(brk_name)
                elif wd_code in unavail_set:
                    rest_txt = "Vrij"
                else:
                    rest_txt = "Rustdag"
                cells.append(
                    f"<div class='{' '.join(cls)}'{click_attr}>"
                    f"{date_top}"
                    f"<div class='cal-rest-lbl'>{rest_txt}</div>"
                    f"</div>"
                )

        week_match_mins = sum(get_match_minutes_for_date(athlete.preferences, d) for d in w_dates)
        match_week_pill = (
            f"<span class='pill pill-teal tnum'>{esc(ext.sport_name)} {week_match_mins}m</span>"
            if week_match_mins > 0
            else (
                f"<span class='pill pill-neutral'>{esc(get_active_break_name(athlete.preferences, w_sun))}</span>"
                if (ext.enabled and get_active_break_name(athlete.preferences, w_sun))
                else ""
            )
        )
        week_blocks.append(
            f"<div class='week-block'>"
            f"<div class='week-head'>"
            f"<div class='week-head-left'>"
            f"<span class='week-title'>{week_labels[w_idx]}</span>"
            f"<span class='week-range tnum'>Week {iso_wk} · {w_mon.day} {MONTH_NL[w_mon.month]} – {w_sun.day} {MONTH_NL[w_sun.month]}</span>"
            f"<span class='pill pill-neutral'>{phase_lbl}</span>"
            f"{match_week_pill}"
            f"</div>"
            f"<div class='week-sums tnum'>"
            f"<span>{tot_runs} runs</span><span>~{tot_min} min</span><span>~{tot_km:.1f} km</span>"
            f"</div>"
            f"</div>"
            f"<div class='cal-grid'>{''.join(cells)}</div>"
            f"</div>"
        )

    section_html = f"""{rpe_prompt_html}{match_checkin_html}{dash_grid_html}
    <div class="section-head">
      <h2 class="section-title">Trainingskalender (komende 3 weken)</h2>
      <span class="section-hint">Klik op een dag voor trainingsdetails, max duur of een eenmalige aanpassing</span>
    </div>
    {''.join(week_blocks)}"""

    return section_html, "".join(sheet_templates)
