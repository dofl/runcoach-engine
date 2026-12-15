"""Trainingen & Check-in view: Readiness check-in, Strava upload & recent runs RPE table."""

from __future__ import annotations

from models import Activity, Athlete, FitnessSnapshot, format_duration, format_pace
from web.components import esc, render_adherence_card
from web.icons import icon


def render_training_log_view(
    athlete: Athlete,
    snap: FitnessSnapshot,
    recent_runs: list[Activity],
    adherence_map: dict | None = None,
) -> str:
    aid = esc(athlete.athlete_id)
    adherence_map = adherence_map or {}

    # Highlight latest completed planned workout with TrainAsOne Adherence gauges
    latest_adh_html = ""
    for a in recent_runs:
        if a.activity_id in adherence_map:
            pw, adh = adherence_map[a.activity_id]
            latest_adh_html = (
                "<div class='card'>"
                "<div class='card-head'><div>"
                "<h2 class='card-title'>Laatste Workout Score (Gepland vs. Uitgevoerd)</h2>"
                "<p class='card-sub'>Automatische TrainAsOne-stijl nalevingsscore op duur, afstand en tempo.</p>"
                "</div></div>"
                f"{render_adherence_card(a, pw, adh)}"
                "</div>"
            )
            break

    runs_rows: list[str] = []
    for a in recent_runs:
        adh_entry = adherence_map.get(a.activity_id)
        if adh_entry:
            _, adh = adh_entry
            apill = {
                "green": "pill-green",
                "lightgreen": "pill-green",
                "yellow": "pill-amber",
                "orange": "pill-brand",
                "red": "pill-red",
            }.get(adh.band, "pill-neutral")
            star = " ★" if adh.has_star else ""
            adh_cell = f"<span class='pill {apill} tnum' title='Duur {adh.duration_pct:.0f}% · Afstand {adh.distance_pct:.0f}%'>{adh.adherence_pct:.1f}%{star}</span>"
        else:
            adh_cell = "<span style='color:var(--text-muted);font-size:12px'>Vrije run</span>"

        rpe_opts = "<option value=''>—</option>" + "".join(
            f"<option value='{n}' {'selected' if a.perceived_effort == n else ''}>{n}/10</option>"
            for n in range(1, 11)
        )
        rpe_form = (
            f"<form method='post' action='/actions/activity_rpe' style='display:flex;gap:6px;align-items:center;margin:0'>"
            f"<input type='hidden' name='athlete_id' value='{aid}'>"
            f"<input type='hidden' name='activity_id' value='{esc(a.activity_id)}'>"
            f"<select name='rpe' style='width:78px;height:34px;font-size:13px;padding:0 8px'>{rpe_opts}</select>"
            f"<button class='btn btn-secondary btn-sm' type='submit' style='height:34px;padding:0 10px' title='Opslaan'>{icon('check')}</button>"
            f"</form>"
        )
        runs_rows.append(
            f"<tr>"
            f"<td class='tnum' style='color:var(--text-3);white-space:nowrap'>{a.run_date.strftime('%d-%m-%Y')}</td>"
            f"<td><strong>{esc(a.name or a.sport_type)}</strong></td>"
            f"<td class='tnum'>{a.distance_m/1000:.2f} km</td>"
            f"<td class='tnum'>{format_duration(a.moving_time_sec)}</td>"
            f"<td class='tnum'><span class='pill pill-neutral'>{format_pace(a.avg_pace_sec_per_km)}</span></td>"
            f"<td class='tnum'>{f'{a.avg_hr:.0f} bpm' if a.avg_hr else '—'}</td>"
            f"<td>{adh_cell}</td>"
            f"<td class='tnum'>{a.training_load:.0f} / {a.mech_load:.0f}</td>"
            f"<td>{rpe_form}</td>"
            f"</tr>"
        )

    runs_table_html = (
        f"<div class='tbl-wrap'><table><thead><tr>"
        f"<th>Datum</th><th>Activiteit</th><th>Afstand</th><th>Duur</th><th>Tempo</th><th>Hartslag</th><th>Adherence</th><th>CV / Impact</th><th>Gevoel (RPE)</th>"
        f"</tr></thead><tbody>{''.join(runs_rows)}</tbody></table></div>"
        if runs_rows
        else "<p class='card-sub'>Nog geen runs geïmporteerd. Upload een Strava-archief hierboven of koppel Intervals.icu bij Instellingen.</p>"
    )

    return f"""
    {latest_adh_html}
    <div class="grid-2">
      <div class="card">
        <div class="card-head">
          <div>
            <h2 class="card-title">Dagelijkse Check-in</h2>
            <p class="card-sub">Laat je coach weten hoe je je voelt — het schema past zich direct aan bij vermoeidheid of pijntjes.</p>
          </div>
        </div>
        <form method="post" action="/actions/readiness">
          <input type="hidden" name="athlete_id" value="{aid}">
          <input type="hidden" name="return_tab" value="recovery">

          <label class="fld">Energie vandaag (1 = uitgeput · 5 = fris)</label>
          <div class="pill-radios">
            {''.join(f"<label><input type='radio' name='energy' value='{n}' {'checked' if n == 4 else ''}><span>{n}</span></label>" for n in range(1, 6))}
          </div>

          <label class="fld">Slaapkwaliteit (1–5)</label>
          <div class="pill-radios">
            {''.join(f"<label><input type='radio' name='sleep_quality' value='{n}' {'checked' if n == 4 else ''}><span>{n}</span></label>" for n in range(1, 6))}
          </div>

          <label class="fld">Spierpijn of blessuregevoel</label>
          <select name="soreness">
            <option value="0">0 — Geen klachten</option>
            <option value="1">1 — Lichte vermoeidheid</option>
            <option value="2">2 — Duidelijke stijfheid / spierpijn (rustiger plannen)</option>
            <option value="3">3 — Scherpe pijn / blessure (direct rustbuffer)</option>
          </select>

          <label class="check-row"><input type="checkbox" name="sick" value="1"> Ziek of koorts (direct rustdagen inplannen)</label>

          <label class="fld">Notitie (optioneel)</label>
          <input type="text" name="note" placeholder="Bijv. lichte kuit na gisteren">

          <button class="btn btn-primary btn-block" type="submit" style="margin-top:18px">Check-in opslaan &amp; schema bijwerken</button>
        </form>
      </div>

      <div class="card" style="display:flex;flex-direction:column;gap:18px">
        <div>
          <div class="card-head">
            <div>
              <h2 class="card-title">Gratis Strava-archief importeren</h2>
              <p class="card-sub">Upload <code>activities.csv</code> (of de hele <code>.zip</code> onder 50 MB) om je volledige loopgeschiedenis direct in te lezen en te kalibreren.</p>
            </div>
          </div>
          <form method="post" action="/actions/import_strava_archive" enctype="multipart/form-data">
            <input type="hidden" name="athlete_id" value="{aid}">
            <div class="dropzone">
              <input type="file" name="archive_file" accept=".csv,.zip" required>
              <button class="btn btn-primary btn-sm" type="submit">{icon('upload')} Importeren</button>
            </div>
          </form>
        </div>

        <div class="coach-box">
          <div class="coach-box-title">Hoe exporteer ik mijn Strava-historie?</div>
          <p>Ga op <strong>strava.com</strong> naar <em>Instellingen → Mijn account → Download of verwijder je account → Aan de slag</em>. Pak het zip-bestand uit en upload hier het bestand <code>activities.csv</code>.</p>
        </div>

        <div class="twin-grid" style="margin-top:auto">
          <div class="twin-card">
            <div class="twin-k">HR Rust / Max</div>
            <div class="twin-v tnum">{athlete.hr_rest} / {athlete.hr_max} bpm</div>
          </div>
          <div class="twin-card">
            <div class="twin-k">Drempel (LTHR)</div>
            <div class="twin-v tnum">{athlete.lthr or 'Auto'} bpm</div>
          </div>
          <div class="twin-card">
            <div class="twin-k">Volume laatste 7d</div>
            <div class="twin-v tnum">{snap.weekly_minutes_7d:.0f} min ({snap.weekly_km_7d:.1f} km)</div>
          </div>
          <div class="twin-card">
            <div class="twin-k">Efficiëntie-trend</div>
            <div class="twin-v tnum">{snap.efficiency_trend_pct:+.1f}%</div>
          </div>
        </div>
      </div>
    </div>

    <div class="card">
      <div class="card-head">
        <div>
          <h2 class="card-title">Recente hardloopsessies</h2>
          <p class="card-sub">Vul na je run een RPE-score (1–10) in zodat de Digital Twin jouw persoonlijke belastingstolerantie continu aanscherpt.</p>
        </div>
        <span class="pill pill-neutral tnum">{len(recent_runs)} sessies</span>
      </div>
      {runs_table_html}
    </div>"""
