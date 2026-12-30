"""Last block of the dashboard: soreness and illness with one tap, next to what the watch measured last night.

Watch data counts in the plan by itself. Only athletes without a watch connection fill in energy and sleep.
"""

from __future__ import annotations

from datetime import date

from models import WEEKDAY_CODES, WEEKDAY_NL, ReadinessCheckin
from web.components import MONTH_NL, esc, night_missing_note, recovery_label

SORENESS_NL = ("Geen", "Lichte spierpijn", "Duidelijke spierpijn", "Scherpe pijn")


def _day_nl(d: date) -> str:
    return f"{WEEKDAY_NL[WEEKDAY_CODES[d.weekday()]]} {d.day} {MONTH_NL[d.month]}"


def _measured(ws: dict) -> list[str]:
    """What the watch measured for today, from the summary behind the recovery card; never an older value."""
    today = ws.get("as_of")
    out: list[str] = []
    if ws.get("sleep_latest_h") is not None:  # last night only
        minutes = round(ws["sleep_latest_h"] * 60)
        out.append(f"slaap {minutes // 60} u {minutes % 60:02d}")
    if ws.get("hrv_latest") is not None and ws.get("hrv_date") == today:
        low = ws.get("hrv_swc_low")
        out.append(f"HRV {ws['hrv_latest']:.0f} ms" if low is None else f"HRV {'lager dan ' if ws['hrv_latest'] < low else ''}normaal")
    if ws.get("rhr_latest") is not None and ws.get("rhr_date") == today:
        base = ws.get("rhr_baseline_60d")
        more = round(ws["rhr_latest"] - base) if base is not None else 0
        out.append(f"rusthartslag {ws['rhr_latest']:.0f}" + (f", {more} hoger dan normaal" if more >= 4 else ""))
    resp_base = ws.get("resp_baseline_60d")
    if out and resp_base is not None and ws.get("resp_date") == today and ws["resp_latest"] - resp_base >= 1.5:
        out.append("ademhaling hoger dan normaal")
    return out


def _watch_body(aid: str, today: date, active: ReadinessCheckin | None, summary: dict) -> str:
    measured = _measured(summary)
    if measured:
        watch = (
            f"{_day_nl(today).capitalize()}: {' · '.join(measured)}. Herstel: {recovery_label(summary)}. "
            f"Dit telt vanzelf mee in je schema. {night_missing_note(summary)}"
        ).rstrip()
    else:
        watch = "Nog geen meting van vannacht."

    soreness, sick = (active.soreness, active.sick) if active else (0, False)

    def button(name: str, value: int, label: str, on: bool) -> str:
        return (
            f"<button type='submit' class='qp-tag{' is-selected' if on else ''}' name='{name}' "
            f"style='height:38px;padding:0 14px;font-size:13px' value='{0 if on else value}' aria-pressed='{'true' if on else 'false'}'>{label}</button>"
        )

    buttons = "".join(button("soreness", n, SORENESS_NL[n], soreness == n) for n in (1, 2, 3)) + button("sick", 1, "Ziek", sick)
    if soreness or sick:
        since = "" if active.checkin_date == today else f" op {_day_nl(active.checkin_date)}"
        hint = f"Gemeld{since}. Je schema houdt er rekening mee. Tik nog een keer om het uit te zetten."
    elif measured and summary.get("status_band") == "red":
        hint = "Je lichaam lijkt minder hersteld. Voel je je ziek?"
    else:
        hint = "Alleen aantikken als je ergens last van hebt."
    return f"""<p class="card-sub tnum" style="margin:0 0 10px">{watch}</p>
      <form method="post" action="/actions/readiness" style="margin:0">
        <input type="hidden" name="athlete_id" value="{aid}">
        <div class="qp-tags" role="group" aria-label="Spierpijn of ziek">{buttons}</div>
      </form>
      <p class="card-sub" style="margin:0">{hint}</p>"""


def _scale(name: str, label: str, value: int | None) -> str:
    opts = "".join(
        f"<label><input type='radio' name='{name}' value='{n}'{' checked' if n == (value or 4) else ''}><span>{n}</span></label>"
        for n in range(1, 6)
    )
    return f"<div class='fld'>{label}</div><div class='pill-radios' role='radiogroup' aria-label='{label}'>{opts}</div>"


def _manual_body(aid: str, today: date, saved: ReadinessCheckin | None) -> str:
    c = saved or ReadinessCheckin(today, aid)
    soreness = "".join(
        f"<option value='{n}'{' selected' if n == c.soreness else ''}>{txt}</option>" for n, txt in enumerate(SORENESS_NL)
    )
    intro = "Vandaag ingevuld. Je kunt het nog aanpassen." if saved else "Vertel hoe je je voelt. Je schema past zich aan."
    return f"""<p class="card-sub" style="margin:0 0 10px">{intro}</p>
      <form method="post" action="/actions/readiness" style="margin:0">
        <input type="hidden" name="athlete_id" value="{aid}">
        <div class="grid-2">
          <div>
            {_scale("energy", "Energie (1 = uitgeput, 5 = fris)", c.energy)}
            {_scale("sleep_quality", "Slaap (1 = slecht, 5 = goed)", c.sleep_quality)}
          </div>
          <div>
            <label class="fld" for="checkin-soreness">Spierpijn</label>
            <select id="checkin-soreness" name="soreness">{soreness}</select>
            <label class="check-row"><input type="checkbox" name="sick" value="1"{" checked" if c.sick else ""}> Ik ben ziek of heb koorts</label>
          </div>
        </div>
        <label class="fld" for="checkin-note">Notitie (mag leeg blijven)</label>
        <input type="text" id="checkin-note" name="note" value="{esc(c.note)}">
        <button class="btn btn-primary btn-block" type="submit" style="margin-top:14px">Opslaan</button>
      </form>"""


def render_checkin_card(
    athlete_id: str,
    today: date,
    latest: ReadinessCheckin | None,
    wellness_summary: dict,
    has_watch: bool,
) -> str:
    """`latest` is the check-in the engine counts now (up to 3 days old)."""
    if latest is not None and latest.is_automatic:
        latest = None
    aid = esc(athlete_id)
    if has_watch:
        title, body = "Spierpijn of ziek?", _watch_body(aid, today, latest, wellness_summary)
    else:
        saved = latest if latest is not None and latest.checkin_date == today else None
        title, body = "Dagelijkse check-in", _manual_body(aid, today, saved)
    return f"""
    <div class="tao-card" id="checkin-card" style="margin-top:16px">
      <div class="tao-card-head"><h2 class="tao-card-title">{title}</h2></div>
      {body}
    </div>"""
