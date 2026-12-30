"""Choosing with whom to run together: who can be asked on a day, and the controls for it."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

from models import Athlete
from service import RunCoachService
from web.components import esc


@dataclass
class JointChoices:
    partners: list[Athlete] = field(default_factory=list)  # who can be asked: every other user that is on
    by_day: dict[date, str] = field(default_factory=dict)  # this runner's joint runs: day -> partner id
    busy: dict[date, set[str]] = field(default_factory=dict)  # partners who run with somebody else that day
    names: dict[str, str] = field(default_factory=dict)

    def name(self, day: date) -> str:
        """With whom this runner runs on `day`; empty when alone."""
        return self.names.get(self.by_day.get(day, ""), "")


def joint_choices(service: RunCoachService, athlete_id: str, start: date, end: date) -> JointChoices:
    partners = service.joint_partners(athlete_id)
    busy: dict[date, set[str]] = {}
    for p in partners:
        for day, other in service.db.list_joint_run_days(start, end, p.athlete_id).items():
            if other != athlete_id:
                busy.setdefault(day, set()).add(p.athlete_id)
    return JointChoices(
        partners,
        service.db.list_joint_run_days(start, end, athlete_id),
        busy,
        {a.athlete_id: a.name for a in service.db.list_athletes()},
    )


def joint_controls(joint: JointChoices, day: date) -> str:
    """The 'run together' tick of a day form, with a choice of partner when there is more than one."""
    if not joint.partners:
        return ""
    current, busy = joint.by_day.get(day, ""), joint.busy.get(day, set())
    free = [p for p in joint.partners if p.athlete_id not in busy]
    if not free:
        who = f"{esc(joint.partners[0].name)} loopt die dag" if len(joint.partners) == 1 else "Alle anderen lopen die dag"
        return f"<p class='muted' style='font-size:12.5px;margin:12px 0 0'>Samen hardlopen kan niet: {who} al met iemand anders.</p>"
    choose = ""
    if len(joint.partners) == 1:
        title = f"Samen hardlopen met {esc(free[0].name)}"
        choose = f"<input type='hidden' name='joint_with' value='{esc(free[0].athlete_id)}'>"
    else:
        title = "Samen hardlopen"
        options = "" if current else "<option value=''>Kies met wie</option>"
        for p in joint.partners:
            taken = p.athlete_id in busy
            options += (
                f"<option value='{esc(p.athlete_id)}'{' selected' if p.athlete_id == current else ''}{' disabled' if taken else ''}>"
                f"{esc(p.name)}{' (loopt al met iemand anders)' if taken else ''}</option>"
            )
        choose = f"<label class='fld'>Met wie<select name='joint_with'>{options}</select></label>"
    return (
        '<input type="hidden" name="has_joint_toggle" value="1">'
        f"<label class='tao-joint-toggle {'is-active' if current else ''}'>"
        f'<input type="checkbox" name="joint_run" value="1" {"checked" if current else ""}>'
        "<span class='tao-joint-body'>"
        f"<strong>{title}</strong>"
        "<span>Zelfde schema &amp; tempo tot de splitsing; de langere loper pakt direct een solo-vervolg op.</span>"
        f"</span></label>{choose}"
    )
