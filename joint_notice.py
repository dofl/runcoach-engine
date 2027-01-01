"""Tell the other runner when a joint run is planned, changed or cancelled, and keep their own day choice.

Only explicit actions are wrapped in ``joint_notice``; recalculation and syncs never send anything.
"""

from __future__ import annotations

import logging
import re
import threading
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import date
from typing import Iterator
from urllib.parse import parse_qs, urlparse

from engine.external_sport import get_match_minutes_for_date
from models import WEEKDAY_CODES, WEEKDAY_NL, DayOverride, PlannedWorkout

log = logging.getLogger(__name__)

def day_nl(day: date) -> str:
    return f"{WEEKDAY_NL[WEEKDAY_CODES[day.weekday()]]} {day.strftime('%d-%m')}"


def _run(workout: PlannedWorkout | None) -> tuple[str, int] | None:
    """(name, minutes) of the run on a day, without the joint run wording around it."""
    if not workout or workout.status not in ("planned", "completed"):
        return None
    name = workout.title
    if name.startswith("Samenloop met "):
        name = name.split(":", 1)[1] if ":" in name else "Samen hardlopen"
    name = re.sub(r"(\s*\([^()]*(min|solo)\))+$", "", name.strip())
    return name, workout.total_duration_sec // 60


def _run_text(run: tuple[str, int] | None) -> str:
    return f"{run[0]}, {run[1]} min" if run else "geen training"


def _own(ov: DayOverride | None) -> DayOverride | None:
    """The override when it is the runner's own (or from their agenda), not made by a joint run."""
    return ov if ov and ov.source != "joint" else None


def _choice_text(ov: DayOverride) -> str:
    parts = ["Niet lopen"] if ov.blocked else (["Wel lopen"] if ov.preferred else [])
    if not ov.blocked:
        if ov.min_minutes:
            parts.append(f"minimaal {ov.min_minutes} min")
        if ov.max_minutes:
            parts.append(f"maximaal {ov.max_minutes} min")
        if ov.requested_workout_type:
            parts.append("een eigen type training")
    text = ", ".join(parts)
    return text[:1].upper() + text[1:]


@dataclass
class _Day:
    pair: tuple[str, str] | None
    overrides: dict[str, DayOverride | None]
    match_setting: dict[str, int | None]  # the date's own football setting, None = weekly default
    match_minutes: dict[str, int]
    runs: dict[str, tuple[str, int] | None]

    def choice(self, athlete_id: str) -> tuple:
        """What the runner asked for on this day; a saved form that changes none of this is not news."""
        ov = self.overrides.get(athlete_id)
        fields = (ov.blocked, ov.preferred, ov.max_minutes, ov.min_minutes, ov.requested_workout_type) if ov else None
        return fields, self.match_minutes.get(athlete_id)


class JointNoticeMixin:
    """Part of RunCoachService."""

    def set_actor(self, athlete_id: str) -> None:
        """Who is making changes on this thread (the web login); empty = the runner the change is for."""
        self._thread_local.actor = athlete_id

    def _joint_day(self, day: date) -> _Day:
        athletes = self.db.list_athletes()
        iso = day.isoformat()
        subject = getattr(self._thread_local, "joint_subject", "")
        partner = self.db.get_joint_partner_for_date(subject, day) if subject else None
        pair = tuple(sorted((subject, partner))) if (subject and partner) else None
        return _Day(
            pair=pair,
            overrides={a.athlete_id: self.db.list_day_overrides(a.athlete_id, day, day).get(day) for a in athletes},
            match_setting={a.athlete_id: a.preferences.external_sport.date_overrides.get(iso) for a in athletes},
            match_minutes={a.athlete_id: get_match_minutes_for_date(a.preferences, day) for a in athletes},
            runs={a.athlete_id: _run(self.db.get_workout_for_date(a.athlete_id, day)) for a in athletes},
        )

    @contextmanager
    def joint_notice(self, day: date, by: str) -> Iterator[None]:
        """Compare the day before and after an action of one runner and tell the other. Nested use counts once."""
        held = getattr(self._thread_local, "joint_days", None)
        if held is None:
            held = self._thread_local.joint_days = set()
        if day in held or day < date.today():
            yield
            return
        with self._lock_for("_joint"), self._process_lock("_joint"):
            prev_subject = getattr(self._thread_local, "joint_subject", "")
            self._thread_local.joint_subject = by
            by = getattr(self._thread_local, "actor", "") or by
            try:
                before = self._joint_day(day)
            except Exception:
                log.exception("Joint run notice skipped")
                before = None
            held.add(day)
            done = False
            try:
                yield
                done = True
            finally:
                held.discard(day)
                typed = self._form_choices()
                if before is not None:
                    try:
                        after = self._joint_day(day)
                        self._remember_own_choices(day, before, after)
                        # A failed recalculation is only news when the joint run itself was added or removed
                        if done or before.pair != after.pair:
                            self._tell_partner(day, by, before, after, done)
                    except Exception:
                        log.exception("Joint run notice failed")
                self._thread_local.joint_subject = prev_subject
                typed.difference_update({c for c in typed if c[0] == day})

    def _form_choices(self) -> set[tuple[date, str, str]]:
        """What a day form said outright, which the before/after comparison must not overwrite."""
        if not hasattr(self._thread_local, "form_choices"):
            self._thread_local.form_choices = set()
        return self._thread_local.form_choices

    def change_own_choice(self, day: date, athlete_id: str, choice: DayOverride | None) -> None:
        """The runner changed their choice during a joint run: cancelling must give this one back."""
        prior = self.db.get_joint_prior(day, athlete_id)
        if choice:
            prior["override"] = {**asdict(choice), "override_date": day.isoformat()}
        else:
            prior.pop("override", None)
        self.db.save_joint_prior(day, athlete_id, prior)
        self._form_choices().add((day, athlete_id, "override"))

    def keep_match_off(self, day: date, athlete_id: str) -> None:
        """The runner switched the match off themselves: cancelling must not switch it on again."""
        self._form_choices().add((day, athlete_id, "match"))

    def _remember_own_choices(self, day: date, before: _Day, after: _Day) -> None:
        """Keep what a joint run replaced, so cancelling can put it back."""
        for athlete_id in after.pair or ():
            prior = self.db.get_joint_prior(day, athlete_id)
            own, now = _own(before.overrides.get(athlete_id)), after.overrides.get(athlete_id)
            changed = False
            typed = (day, athlete_id, "override") in self._form_choices()
            if before.pair:  # erased during the joint run: don't bring the old one back
                if before.overrides.get(athlete_id) is None and not typed and prior.pop("override", None):
                    changed = True
                if before.match_setting.get(athlete_id) is None and "match" in prior:
                    del prior["match"]
                    changed = True
            if own and now and now.source == "joint" and not typed:
                prior["override"] = {**asdict(own), "override_date": day.isoformat()}
                changed = True
            if (
                before.match_minutes.get(athlete_id)
                and after.match_setting.get(athlete_id) == 0
                and (day, athlete_id, "match") not in self._form_choices()
            ):
                prior["match"] = before.match_setting.get(athlete_id)
                changed = True
            if changed:
                self.db.save_joint_prior(day, athlete_id, prior)

    def _end_joint(self, day: date, athlete_ids: tuple[str, ...]) -> None:
        """Remove the joint run of these runners and give each of them back the choice it replaced."""
        for aid in athlete_ids:
            self.db.delete_joint_run_day(day, aid)
        iso = day.isoformat()
        for aid in athlete_ids:
            prior = self.db.get_joint_prior(day, aid)
            ov = self.db.list_day_overrides(aid, day, day).get(day)
            # Only while the joint run's override is still there: a later own choice or an erased day wins
            if ov and ov.source == "joint":
                if old := prior.get("override"):
                    self.db.upsert_day_override(DayOverride(**{**old, "override_date": day}))
                else:
                    self.db.delete_day_override(aid, day)
            athlete = self.db.get_athlete(aid)
            if "match" in prior and athlete:
                settings = athlete.preferences.external_sport.date_overrides
                if settings.get(iso) == 0:
                    if prior["match"] is None:
                        settings.pop(iso)
                    else:
                        settings[iso] = prior["match"]
                    self.db.upsert_athlete(athlete)
        self.db.delete_joint_priors(day, athlete_ids)

    # --- The message ---

    def _tell_partner(self, day: date, by: str, before: _Day, after: _Day, done: bool) -> None:
        members = set(before.pair or ()) | set(after.pair or ())
        choice_changed = any(before.choice(a) != after.choice(a) for a in members)
        for athlete_id in sorted(members - {by}):
            if before.pair != after.pair:
                event = "planned" if athlete_id in (after.pair or ()) else "cancelled"
            elif choice_changed and before.runs.get(athlete_id) != after.runs.get(athlete_id):
                event = "changed"
            else:
                continue
            athlete = self.db.get_athlete(athlete_id)
            if athlete and athlete.active:
                self._send_joint_notice(athlete, day, by, event, before, after, done)

    def _send_joint_notice(self, athlete, day: date, by: str, event: str, before: _Day, after: _Day, done: bool) -> None:
        aid = athlete.athlete_id
        actor = self.db.get_athlete(by)
        who = actor.name if actor else "Iemand"
        title = {
            "planned": f"{who} plant samen hardlopen op {day_nl(day)}",
            "changed": f"{who} past samen hardlopen op {day_nl(day)} aan",
            "cancelled": f"{who} zegt samen hardlopen op {day_nl(day)} af",
        }[event]
        was, now = before.runs.get(aid), after.runs.get(aid) if done else None
        lines = [f"Was: {_run_text(was)}.", f"Wordt: {_run_text(now)}."] if done else ["Je schema is nog niet bijgewerkt."]
        if event == "planned":
            own = _own(before.overrides.get(aid))
            if own and (own.blocked or own.preferred or own.min_minutes or own.max_minutes):
                lines.append(f"Jij had gekozen: {_choice_text(own)}. Zeg je af, dan geldt dat weer.")
                if now and own.min_minutes and now[1] < own.min_minutes:
                    lines.append(f"Let op: dit is korter dan je minimum van {own.min_minutes} min.")
            if before.match_minutes.get(aid) and after.match_setting.get(aid) == 0:
                lines.append("Je wedstrijd van die dag is uitgezet. Zeg je af, dan staat die weer aan.")
        elif event == "cancelled":
            own = _own(after.overrides.get(aid))
            if own and (own.blocked or own.preferred or own.min_minutes or own.max_minutes):
                lines.append(f"Je eigen keuze geldt weer: {_choice_text(own)}.")
        text = "\n".join(lines)
        url = f"/?athlete={aid}&tab=notifications"
        if event != "cancelled":
            url += f"&joint={day.isoformat()}"
        try:
            self.db.add_notification(aid, title=title, body=text, kind="joint", url=url)
        except Exception:
            log.exception("Joint run notice not stored")
        # Not one of the scheduled messages that pausing the watch stops: someone else changed this plan.
        # In a thread of its own, so a slow or failing service never holds up the planning.
        threading.Thread(target=self._deliver_joint_notice, args=(athlete, day, event, title, text, url)).start()

    def _deliver_joint_notice(self, athlete, day: date, event: str, title: str, text: str, url: str) -> None:
        try:
            from bot.telegram_coach import TelegramCoachBot  # here: the bot itself imports the service

            keyboard = None
            if event != "cancelled":
                data = f"joint_off|{athlete.athlete_id}|{day.isoformat()}"
                keyboard = {"inline_keyboard": [[{"text": "Afzeggen", "callback_data": data}]]}
            TelegramCoachBot(self)._deliver_notification(
                athlete, title=title, tg_text=f"🤝 **{title}**\n\n{text}", push_body=text,
                kind="joint", url=url, reply_markup=keyboard, store=False,
            )
        except Exception as exc:
            log.warning("Joint run notice not delivered to %s: %s", athlete.athlete_id, type(exc).__name__)

    # --- Cancelling ---

    def mark_cancellable(self, athlete_id: str, notifications: list[dict]) -> list[dict]:
        """Put ``cancel_date`` on the newest message about each joint run that can still be cancelled."""
        seen: set[str] = set()
        for n in notifications:  # newest first
            iso = (parse_qs(urlparse(n.get("url") or "").query).get("joint") or [""])[0]
            if n.get("kind") != "joint" or not iso or iso in seen:
                continue
            seen.add(iso)
            day = date.fromisoformat(iso)
            if day >= date.today() and self.db.get_joint_partner_for_date(athlete_id, day):
                n["cancel_date"] = iso
        return notifications

    def cancel_joint_run(self, athlete_id: str, day: date) -> str:
        """Cancel the joint run of this runner on ``day`` for both; returns what to tell them."""
        if day < date.today():
            return "Die dag is al voorbij. Afzeggen kan niet meer."
        # Two taps or two processes at once: the second one finds nothing left to cancel
        with self._lock_for("_joint"), self._process_lock("_joint"):
            partner_id = self.db.get_joint_partner_for_date(athlete_id, day)
            if not partner_id:
                return f"Op {day_nl(day)} staat geen samen hardlopen (meer). Er is niets veranderd."
            self.set_joint_run_day(athlete_id, partner_id, day, enabled=False, push_to_watch=True)
        return f"Samen hardlopen op {day_nl(day)} is afgezegd. Jullie schema's zijn opnieuw berekend." + self.unplanned_note(athlete_id)
