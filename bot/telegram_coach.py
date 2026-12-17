"""Interactive multi-user Telegram Running Coach bot connected to Antigravity (agy).

- Quick commands (/week, /vandaag, /status, /agenda, /sync, /koppel, /nieuw) and inline buttons
  execute instantaneously in Python.
- Free-form Dutch messages & complex coaching requests are routed to Antigravity (agy -p)
  with live athlete context and direct RunCoach CLI access so Antigravity can intelligently
  reason about schedules, injuries, preferences & goals and apply changes directly.
- Automatic fallback to local nl_parser if agy is disabled or unavailable.
- Weekly Monday-morning full-week overview briefing (no daily spam).
"""

from __future__ import annotations

import html
import json
import re
import subprocess
import threading
import time
from datetime import date, timedelta
import os
from pathlib import Path
from typing import Any

import requests

from bot.nl_parser import parse_dutch_message
from config import BASE_DIR, Settings
from engine.adherence import compute_workout_adherence
from engine.calibration import compute_hr_zones, pace_zones_from_vdot
from engine.workouts import format_workout_human
from models import (
    WEEKDAY_CODES,
    WEEKDAY_NL,
    WEEKDAY_SHORT_NL,
    Activity,
    Athlete,
    PlannedWorkout,
    format_duration,
    format_pace,
)
from service import RunCoachService


def _markdown_to_tg_html(text: str) -> str:
    """Convert common Markdown constructs to Telegram-safe HTML."""
    inline_codes: list[str] = []

    def _repl_inline(m: re.Match[str]) -> str:
        idx = len(inline_codes)
        inline_codes.append(f"<code>{html.escape(m.group(1))}</code>")
        return f"\x00CODE{idx}\x00"

    text = re.sub(r"`([^`\n]+)`", _repl_inline, text)
    text = html.escape(text)
    text = re.sub(r"(?m)^#{1,6}\s+(.+)$", r"<b>\1</b>", text)
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text)
    for idx, snippet in enumerate(inline_codes):
        text = text.replace(f"\x00CODE{idx}\x00", snippet)
    return text


class TelegramCoachBot:
    def __init__(
        self,
        service: RunCoachService,
        settings: Settings | None = None,
        token_override: str | None = None,
        bound_athlete_id: str | None = None,
    ):
        self.service = service
        self.settings = settings or service.settings
        self.bound_athlete_id = bound_athlete_id.strip().lower() if bound_athlete_id else None
        self.token = (token_override or self.settings.telegram_bot_token).strip()
        self.api_base = f"https://api.telegram.org/bot{self.token}" if self.token else ""
        self._offset = 0
        self._agy_lock = threading.Lock()

    def _api(
        self,
        method: str,
        payload: dict | None = None,
        timeout: int = 35,
        token_override: str | None = None,
    ) -> dict:
        tok = (token_override or self.token).strip()
        if not tok:
            raise RuntimeError("RUNCOACH_TELEGRAM_BOT_TOKEN is niet ingesteld.")
        resp = requests.post(
            f"https://api.telegram.org/bot{tok}/{method}",
            json=payload or {},
            timeout=timeout,
        )
        resp.raise_for_status()
        return resp.json()

    def send_typing(self, chat_id: str) -> None:
        try:
            self._api("sendChatAction", {"chat_id": chat_id, "action": "typing"}, timeout=10)
        except Exception:
            pass

    def send_message(
        self,
        chat_id: str,
        text: str,
        reply_markup: dict | None = None,
        parse_html: bool = False,
        token_override: str | None = None,
    ) -> None:
        body = _markdown_to_tg_html(text) if parse_html else text
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": body[:4000],
            "disable_web_page_preview": True,
        }
        if parse_html:
            payload["parse_mode"] = "HTML"
        if reply_markup:
            payload["reply_markup"] = reply_markup
        try:
            self._api("sendMessage", payload, timeout=15, token_override=token_override)
        except Exception:
            if parse_html:
                # Fallback to plain text if HTML formatting was rejected
                payload.pop("parse_mode", None)
                payload["text"] = text[:4000]
                self._api("sendMessage", payload, timeout=15, token_override=token_override)
            else:
                raise

    def send_to_athlete(
        self,
        athlete: Athlete,
        text: str,
        reply_markup: dict | None = None,
        parse_html: bool = False,
    ) -> bool:
        """Send a Telegram message to an athlete using their dedicated bot token (or default token)."""
        if not athlete.telegram_chat_id:
            return False
        tok = self.settings.token_for_athlete(athlete.athlete_id) or self.token
        if not tok:
            return False
        self.send_message(
            athlete.telegram_chat_id,
            text,
            reply_markup=reply_markup,
            parse_html=parse_html,
            token_override=tok,
        )
        return True

    def answer_callback(self, callback_query_id: str, text: str = "") -> None:
        self._api(
            "answerCallbackQuery",
            {"callback_query_id": callback_query_id, "text": text},
            timeout=10,
        )

    def set_bot_commands(self) -> None:
        commands = [
            {"command": "week", "description": "Weekoverzicht komende 7 dagen"},
            {"command": "vandaag", "description": "Workout van vandaag"},
            {"command": "status", "description": "Fitness, ACWR & zones"},
            {"command": "agenda", "description": "iOS Agenda abonnementslink"},
            {"command": "sync", "description": "Sync Strava & horloge nu"},
            {"command": "nieuw", "description": "Start een nieuw coach-gesprek"},
            {"command": "help", "description": "Uitleg & voorbeelden"},
        ]
        try:
            self._api("setMyCommands", {"commands": commands}, timeout=10)
        except Exception:
            pass

    def _workout_keyboard(self, workout: PlannedWorkout) -> dict:
        d = workout.scheduled_date.isoformat()
        aid = workout.athlete_id
        return {
            "inline_keyboard": [
                [
                    {"text": "✅ Gedaan", "callback_data": f"done|{aid}|{d}"},
                    {"text": "↪ Verplaats +1 dag", "callback_data": f"move|{aid}|{d}|1"},
                ],
                [
                    {"text": "😴 Maak lichter", "callback_data": f"easier|{aid}|{d}"},
                    {"text": "⏱ Max 30 min", "callback_data": f"short|{aid}|{d}|30"},
                    {"text": "❌ Sla over", "callback_data": f"skip|{aid}|{d}"},
                ],
            ]
        }

    def _weekly_briefing_keyboard(self, athlete: Athlete) -> dict:
        aid = athlete.athlete_id
        return {
            "inline_keyboard": [
                [
                    {"text": "✅ Schema klopt!", "callback_data": f"week_ok|{aid}|{date.today().isoformat()}"},
                    {"text": "📊 Status & Zones", "callback_data": f"status|{aid}|{date.today().isoformat()}"},
                ],
                [
                    {"text": "📅 iOS Agenda link", "callback_data": f"agenda|{aid}|{date.today().isoformat()}"},
                ],
            ]
        }

    def _format_workout_compact(self, workout: PlannedWorkout) -> str:
        """Compact, mobile-friendly Telegram summary of a single workout (no long essays)."""
        km = workout.estimated_distance_m / 1000.0
        lines = [f"**{workout.title}** · ~{km:.1f} km"]
        for s in workout.steps:
            if s.substeps:
                sub_parts = []
                for sub in s.substeps:
                    dur_s = f"{sub.duration_sec // 60}m" if sub.duration_sec % 60 == 0 else f"{sub.duration_sec // 60}m{sub.duration_sec % 60}s"
                    if sub.pace_fast_sec and sub.pace_slow_sec:
                        pf = format_pace(sub.pace_fast_sec).replace("/km", "")
                        ps = format_pace(sub.pace_slow_sec).replace("/km", "")
                        sub_parts.append(f"{dur_s} @ {pf}–{ps}/km")
                    else:
                        sub_parts.append(f"{dur_s} {sub.label.lower()}")
                lines.append(f"• {s.repeat}× ({' / '.join(sub_parts)})")
            else:
                dur_s = f"{s.duration_sec // 60}m" if s.duration_sec % 60 == 0 else f"{s.duration_sec // 60}m{s.duration_sec % 60}s"
                if s.pace_fast_sec and s.pace_slow_sec:
                    pf = format_pace(s.pace_fast_sec).replace("/km", "")
                    ps = format_pace(s.pace_slow_sec).replace("/km", "")
                    lines.append(f"• {dur_s} {s.label} ({pf}–{ps}/km)")
                else:
                    lines.append(f"• {dur_s} {s.label}")
        if workout.weather_note:
            lines.append(f"🌤 {workout.weather_note}")
        return "\n".join(lines)

    def _format_week_overview(self, athlete: Athlete, start: date, detailed: bool = False) -> str:
        workouts = self.service.db.list_planned_workouts(
            athlete.athlete_id, start_date=start, end_date=start + timedelta(days=6)
        )
        by_date = {w.scheduled_date: w for w in workouts}
        lines = [
            f"📅 **Weekoverzicht {athlete.name}** ({start.strftime('%d-%m')} t/m {(start + timedelta(days=6)).strftime('%d-%m')})",
            "",
        ]
        total_min = 0
        total_km = 0.0
        run_count = 0
        for i in range(7):
            d = start + timedelta(days=i)
            wd = WEEKDAY_SHORT_NL[WEEKDAY_CODES[d.weekday()]].capitalize()
            w = by_date.get(d)
            if w and w.status != "skipped":
                run_count += 1
                mins = int(round(w.total_duration_sec / 60.0))
                km = w.estimated_distance_m / 1000.0
                total_min += mins
                total_km += km
                icon = "✅" if w.status == "completed" else "🏃"
                lines.append(f"{icon} **{wd} {d.strftime('%d-%m')}:** {w.title} (~{km:.1f} km)")
        if run_count == 0:
            lines.append("🛋 Geen runs gepland deze week.")
        else:
            lines.append(f"\nTotaal: **{run_count} runs** · ~{total_min} min · ~{total_km:.1f} km")
        lines.append("Iets aanpassen? Stuur gewoon een berichtje.")
        return "\n".join(lines)

    def _format_status(self, athlete: Athlete) -> str:
        snap = self.service.get_snapshot(athlete.athlete_id)
        paces = pace_zones_from_vdot(athlete.vdot)
        band_nl = {
            "green": "🟢 veilig",
            "yellow": "🟡 matig",
            "orange": "🟠 gas terug",
            "red": "🔴 rust",
        }.get(snap.risk_band, snap.risk_band)
        ef_fast = format_pace(paces.easy_fast_sec).replace("/km", "")
        ef_slow = format_pace(paces.easy_slow_sec).replace("/km", "")
        tf_fast = format_pace(paces.threshold_fast_sec).replace("/km", "")
        tf_slow = format_pace(paces.threshold_slow_sec).replace("/km", "")
        return "\n".join(
            [
                f"📊 **Status {athlete.name}** (VDOT {athlete.vdot:.1f})",
                f"• Schema: {athlete.preferences.runs_per_week}×/wk · 7d: {snap.weekly_minutes_7d:.0f}m ({snap.weekly_km_7d:.1f} km)",
                f"• Vorm: CTL {snap.ctl:.1f} · ACWR {snap.acwr:.2f} ({band_nl})",
                f"• Easy: {ef_fast}–{ef_slow}/km | Drempel: {tf_fast}–{tf_slow}/km",
            ]
        )

    def format_post_run_feedback(self, athlete: Athlete, act: Activity) -> str:
        km = act.distance_m / 1000.0
        pace = format_pace(act.avg_pace_sec_per_km)
        hr_str = f" · {act.avg_hr:.0f} bpm" if act.avg_hr else ""
        planned = self.service.db.get_workout_for_date(athlete.athlete_id, act.run_date)

        next_ws = [
            w
            for w in self.service.db.list_planned_workouts(
                athlete.athlete_id, start_date=date.today() + timedelta(days=1)
            )
            if w.status == "planned"
        ]
        next_line = ""
        if next_ws:
            nw = next_ws[0]
            wd = WEEKDAY_SHORT_NL[WEEKDAY_CODES[nw.scheduled_date.weekday()]].capitalize()
            next_line = f"\n📅 Volgende: **{wd} {nw.scheduled_date.strftime('%d-%m')}** · {nw.title}"

        if planned is not None and planned.total_duration_sec > 0:
            adh = compute_workout_adherence(planned, act)
            badge = "⭐" if adh.has_star else ("🟡" if adh.band == "yellow" else ("🟠" if adh.band == "orange" else "🔴"))
            plan_km = planned.estimated_distance_m / 1000.0
            return (
                f"{badge} **Run verwerkt · {adh.adherence_pct:.0f}% ({adh.label_nl})**\n"
                f"• Uitgevoerd: {format_duration(act.moving_time_sec)} · {km:.2f} km · {pace}{hr_str}\n"
                f"• Gepland: {format_duration(planned.total_duration_sec)} · {plan_km:.2f} km ({planned.title})\n"
                f"💬 {adh.feedback_nl}"
                f"{next_line}"
            )

        return (
            f"🏃 **Run verwerkt, {athlete.name}**\n"
            f"• {format_duration(act.moving_time_sec)} · {km:.2f} km · {pace}{hr_str}"
            f"{next_line}"
        )

    def _has_web_push(self, athlete_id: str) -> bool:
        try:
            return len(self.service.db.list_push_subscriptions(athlete_id)) > 0
        except Exception:
            return False

    def _deliver_notification(
        self,
        athlete: Athlete,
        title: str,
        tg_text: str,
        push_body: str,
        kind: str = "info",
        url: str = "/?tab=notifications",
        reply_markup: dict | None = None,
    ) -> bool:
        """Route notifications to iOS Web Push if enabled for this athlete (suppressing Telegram),
        otherwise fall back to Telegram while still logging into the in-app inbox."""
        if self._has_web_push(athlete.athlete_id):
            from integrations.web_push import WebPushManager
            wp = WebPushManager(self.service.db, self.service.settings.db_path.parent)
            res = wp.send_to_athlete(athlete.athlete_id, title=title, body=push_body, kind=kind, url=url)
            if res.get("sent", 0) > 0:
                return True
            # All push deliveries failed -> fall back to Telegram if configured
            if athlete.telegram_chat_id and not str(athlete.telegram_chat_id).startswith("web-"):
                return self.send_to_athlete(athlete, tg_text, reply_markup=reply_markup, parse_html=True)
            return False

        # No Web Push active -> store in in-app inbox and send via Telegram
        try:
            self.service.db.add_notification(athlete.athlete_id, title=title, body=push_body, kind=kind, url=url)
        except Exception:
            pass
        if athlete.telegram_chat_id and str(athlete.telegram_chat_id).startswith("web-"):
            return False
        return self.send_to_athlete(athlete, tg_text, reply_markup=reply_markup, parse_html=True)

    @staticmethod
    def _post_run_feedback_keyboard(athlete_id: str, act: Activity) -> dict:
        d_s = act.run_date.isoformat()
        aid = athlete_id
        return {
            "inline_keyboard": [
                [
                    {"text": "😊 Makkelijk", "callback_data": f"rpe|{aid}|{d_s}|3"},
                    {"text": "💪 Precies goed", "callback_data": f"rpe|{aid}|{d_s}|5"},
                    {"text": "🥵 Zwaar / pijntje", "callback_data": f"rpe|{aid}|{d_s}|8"},
                ]
            ]
        }

    def notify_new_runs(self, athlete: Athlete, new_activities: list[Activity]) -> int:
        """Send post-run Adherence feedback via iOS Web Push (if enabled) or Telegram."""
        if athlete.shadow_mode:
            return 0
        has_push = self._has_web_push(athlete.athlete_id)
        tok = self.settings.token_for_athlete(athlete.athlete_id) or self.token
        if not has_push and (not tok or not athlete.telegram_chat_id):
            return 0
        sent = 0
        today = date.today()
        for act in new_activities:
            if act.sport_type.lower() not in ("run", "trailrun", "virtualrun", "treadmill"):
                continue
            if (today - act.run_date).days > 2:
                continue
            fb = self.format_post_run_feedback(athlete, act)
            plain = re.sub(r"\*\*(.+?)\*\*", r"\1", fb)
            lines = [ln.strip() for ln in plain.splitlines() if ln.strip()]
            title = lines[0] if lines else f"Run verwerkt · {athlete.name}"
            body = "\n".join(lines[1:]) if len(lines) > 1 else plain
            if self._deliver_notification(
                athlete,
                title=title,
                tg_text=fb,
                push_body=body,
                kind="run",
                url=f"/?athlete={athlete.athlete_id}&tab=recovery",
                reply_markup=self._post_run_feedback_keyboard(athlete.athlete_id, act),
            ):
                sent += 1
        return sent

    # --- Antigravity (agy) intelligent coaching bridge ---

    _OFF_TOPIC_SECURITY_RE = re.compile(
        r"\b(docker|kubernetes|systemctl|journalctl|"
        r"sudo|apt(?:-get)?|docker|pct\s+exec|qm\s+guest|ssh\s+|scp\s+|crontab|reboot|shutdown|"
        r"passwd|chmod|chown|iptables|nftables|bash\s+-c|python3?\s+-c|curl\s+|wget\s+|sqlite3|printenv|"
        r"cat\s+/|git\s+(?:push|reset|checkout|status|log)|rm\s+-rf|/etc/|/root/|/mnt/|\.ssh|"
        r"config/env|bot.?token|api.?key|wachtwoord(?:en)?\s+tonen|database\s+wissen)\b",
        re.IGNORECASE,
    )

    @classmethod
    def is_blocked_off_topic_request(cls, user_message: str) -> bool:
        """Reject server/host/system-admin requests before ever invoking Antigravity."""
        return bool(cls._OFF_TOPIC_SECURITY_RE.search(user_message or ""))

    def _build_agy_prompt(self, athlete: Athlete, user_message: str) -> str:
        today = date.today()
        snap = self.service.get_snapshot(athlete.athlete_id, as_of=today)
        workouts = self.service.db.list_planned_workouts(
            athlete.athlete_id, start_date=today, end_date=today + timedelta(days=13)
        )
        p = athlete.preferences
        plan_lines = []
        for w in workouts:
            wd = WEEKDAY_SHORT_NL[WEEKDAY_CODES[w.scheduled_date.weekday()]].upper()
            plan_lines.append(
                f"  - {wd} {w.scheduled_date.isoformat()}: {w.title} (~{w.estimated_distance_m/1000:.1f} km, status={w.status})"
            )
        plan_block = "\n".join(plan_lines) if plan_lines else "  (geen trainingen gepland)"
        cli = f"python3 {BASE_DIR}/cli.py"

        return (
            f"[RunCoach Coach-chat verzoek van {athlete.name} (athlete_id={athlete.athlete_id}, horloge={athlete.watch_model})]\n"
            f"Vandaag is {today.isoformat()} ({WEEKDAY_NL[WEEKDAY_CODES[today.weekday()]]}).\n"
            f"Huidige voorkeuren: {p.runs_per_week}x/week (voorkeursdagen: {','.join(p.preferred_days)}, lange duurloop: {p.long_run_day or 'geen voorkeur'}, doel: {p.goal.goal_type}).\n"
            f"Status: CTL={snap.ctl:.1f}, ATL={snap.atl:.1f}, TSB={snap.tsb:+.1f}, ACWR={snap.acwr:.2f} ({snap.risk_band}), VDOT={athlete.vdot:.1f}.\n"
            f"Huidige geplande trainingen:\n{plan_block}\n\n"
            "HARDE VEILIGHEIDS- & SCOPEREGELS (ALTIJD VOLGEN, GEEN UITZONDERINGEN):\n"
            "- Je bent UITSLUITEND een persoonlijke hardloopcoach binnen RunCoach voor deze ene atleet.\n"
            "- Beantwoord ALLEEN vragen over hardlopen, trainingsschema's, tempo's, hartslag, herstel, slaap, blessures, voeding rond lopen en horloge-sync.\n"
            "- Voer NOOIT systeembeheer, SSH-, Linux-, netwerk-, bestands- of codewijzigingen uit.\n"
            "- Lees of wijzig GEEN bestanden, broncode, tokens, configuraties of gegevens van andere atleten.\n"
            "- Je mag UITSLUITEND de onderstaande RunCoach CLI-commando's aanroepen voor precies deze athlete_id.\n"
            "- Als een vraag buiten hardlopen/RunCoach valt (of vraagt om server-/code-acties), weiger dan beleefd in 1 korte zin.\n\n"
            "Instructies voor jou als slimme hardloopcoach:\n"
            "1. Antwoord in warm, kort en concreet Nederlands (prettig leesbaar op mobiel).\n"
            "2. Als het verzoek een schema-, dag-, frequentie-, duur-, doel- of blessure/readiness-aanpassing vereist, "
            "voer dan EERST de juiste RunCoach CLI-commando('s) uit zodat de database, webapp, iOS Agenda en Garmin/Watch direct bijgewerkt worden:\n"
            f"   - Verplaatsen: {cli} move {athlete.athlete_id} YYYY-MM-DD YYYY-MM-DD --reason \"...\"\n"
            f"   - Dag blokkeren/rustdag: {cli} block {athlete.athlete_id} YYYY-MM-DD --reason \"...\"\n"
            f"   - Max minuten op dag: {cli} max-min {athlete.athlete_id} YYYY-MM-DD <min>\n"
            f"   - Dag lichter maken: {cli} easier {athlete.athlete_id} YYYY-MM-DD\n"
            f"   - Loopdagen wijzigen: {cli} set-days {athlete.athlete_id} mon,wed,sun [--this-week-only]\n"
            f"   - Standaard aantal runs/week: {cli} set-runs {athlete.athlete_id} <aantal>\n"
            f"   - Readiness/pijntje/ziek: {cli} readiness {athlete.athlete_id} --energy 1-5 --soreness 0-3 --sleep 1-5 [--sick] --note \"...\"\n"
            f"   - Doel instellen: {cli} goal {athlete.athlete_id} <5k|10k|half_marathon|marathon|general_fitness> [--race-date YYYY-MM-DD]\n"
            f"   - Actuele context/schema lezen: {cli} context {athlete.athlete_id}\n"
            "3. Bevestig kort wat je hebt aangepast en toon het bijgewerkte overzicht als het schema veranderd is.\n\n"
            f"Bericht van {athlete.name}:\n{user_message}"
        )

    def _ask_antigravity(self, athlete: Athlete, user_message: str) -> str:
        """Route a coaching message to headless Antigravity (agy -p) strictly scoped to RunCoach."""
        if self.is_blocked_off_topic_request(user_message):
            return (
                "Ik ben uitsluitend je RunCoach hardloopcoach. Ik kan je alleen helpen met je "
                "hardloopschema, trainingen, tempo's, herstel en horloge-koppeling — niet met "
                "server-, host- of systeemopdrachten."
            )
        agy_path = Path(self.settings.agy_bin)
        if not self.settings.agy_enabled or not agy_path.exists():
            raise RuntimeError("agy_unavailable")

        prompt = self._build_agy_prompt(athlete, user_message)
        cmd = [
            str(agy_path),
            "-p",
            prompt,
            "--output-format",
            "json",
            "--model",
            self.settings.agy_model,
            "--print-timeout",
            f"{self.settings.agy_timeout_sec}s",
        ]
        if athlete.telegram_conversation_id:
            cmd.extend(["--conversation", athlete.telegram_conversation_id])

        # Strip SSH agent & all RunCoach/Strava secrets from agy child process environment
        clean_env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("SSH_AUTH_SOCK", "SSH_AGENT_PID")
            and not k.startswith("RUNCOACH_")
            and not k.startswith("STRAVA_")
        }
        agy_lock = self.service._agy_lock_for(athlete.athlete_id)
        with agy_lock:
            proc = subprocess.run(
                cmd,
                cwd=str(BASE_DIR),
                env=clean_env,
                capture_output=True,
                text=True,
                timeout=self.settings.agy_timeout_sec + 30,
            )

        parsed: dict[str, Any] | None = None
        for line in reversed(proc.stdout.splitlines()):
            s = line.strip()
            if s.startswith("{") and s.endswith("}"):
                try:
                    parsed = json.loads(s)
                    break
                except json.JSONDecodeError:
                    continue

        if proc.returncode != 0 and not parsed:
            err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
            raise RuntimeError(f"Antigravity fout: {err[-300:]}")

        if not parsed:
            return proc.stdout.strip() or "(Geen antwoord van Antigravity)"

        new_conv = parsed.get("conversation_id")
        if new_conv and new_conv != athlete.telegram_conversation_id:
            athlete.telegram_conversation_id = str(new_conv)
            self.service.db.upsert_athlete(athlete)

        response = (parsed.get("response") or "").strip()
        if not response:
            raise RuntimeError(f"Leeg Antigravity antwoord (status={parsed.get('status')})")
        return response

    def _handle_with_local_parser(
        self, athlete: Athlete, clean: str, today: date
    ) -> tuple[str, dict | None]:
        """Fast deterministic Dutch fallback parser if Antigravity is disabled or offline."""
        intent = parse_dutch_message(clean, today=today)

        if intent.action == "show_today":
            return self._reply_today(athlete, today)
        if intent.action == "show_week":
            return (self._format_week_overview(athlete, today), None)
        if intent.action == "show_status":
            return (self._format_status(athlete), None)

        if intent.action == "move":
            src_d: date = intent.params["from_date"]
            dst_d: date = intent.params["to_date"]
            self.service.move_workout(athlete.athlete_id, src_d, dst_d, reason=clean[:80])
            return (
                f"🔄 Geregeld! Training verplaatst van {src_d.strftime('%d-%m')} naar {dst_d.strftime('%d-%m')}.\n\n"
                + self._format_week_overview(athlete, today),
                None,
            )

        if intent.action == "block":
            td: date = intent.params["target_date"]
            self.service.block_day(athlete.athlete_id, td, reason=intent.params["reason"])
            return (
                f"🛋 {td.strftime('%d-%m')} staat nu als rustdag. Ik heb je week aangepast:\n\n"
                + self._format_week_overview(athlete, today),
                None,
            )

        if intent.action == "max_minutes":
            td = intent.params["target_date"]
            mins = intent.params["minutes"]
            self.service.set_day_max_minutes(athlete.athlete_id, td, mins)
            w = self.service.db.get_workout_for_date(athlete.athlete_id, td)
            if w:
                return (
                    f"⏱ Aangepast naar max {mins} min op {td.strftime('%d-%m')}:\n\n"
                    + format_workout_human(w),
                    self._workout_keyboard(w),
                )
            return (f"⏱ Tijdslimiet van {mins} min opgeslagen voor {td.strftime('%d-%m')}.", None)

        if intent.action == "easier":
            td = intent.params["target_date"]
            self.service.make_day_easier(athlete.athlete_id, td)
            w = self.service.db.get_workout_for_date(athlete.athlete_id, td)
            if w:
                return (
                    f"😴 Ik heb {td.strftime('%d-%m')} rustiger gemaakt:\n\n" + format_workout_human(w),
                    self._workout_keyboard(w),
                )
            return (f"😴 {td.strftime('%d-%m')} is verlicht.", None)

        if intent.action == "set_days":
            wds = intent.params["weekdays"]
            perm = intent.params["permanent"]
            self.service.set_preferred_weekdays(athlete.athlete_id, wds, permanent=perm)
            labels = ", ".join(WEEKDAY_NL[d] for d in wds)
            scope = "voortaan standaard" if perm else "voor komende week"
            return (
                f"📅 Top! Ik plan je trainingen {scope} op: {labels}.\n\n"
                + self._format_week_overview(athlete, today),
                None,
            )

        if intent.action == "readiness":
            _, snap = self.service.log_readiness(
                athlete_id=athlete.athlete_id,
                energy=intent.params["energy"],
                soreness=intent.params["soreness"],
                sleep_quality=intent.params["sleep_quality"],
                sick=intent.params["sick"],
                note=intent.params["note"],
            )
            extra = (
                "Neem vooral rust en forceer niets — ik heb extra herstel ingepland."
                if (intent.params["sick"] or intent.params["soreness"] >= 2)
                else "Je schema is direct bijgewerkt op basis van hoe je je voelt."
            )
            return (
                f"🩺 Genoteerd (blessurerisico nu {int(snap.injury_risk * 100)}% — {snap.risk_band}). {extra}\n\n"
                + self._format_week_overview(athlete, today),
                None,
            )

        if intent.action == "goal":
            gt = intent.params["goal_type"]
            rd = intent.params["race_date"]
            self.service.set_goal(athlete.athlete_id, gt, race_date=rd)
            rd_txt = f" op {rd.isoformat()}" if rd else ""
            return (
                f"🎯 Nieuw doel ingesteld: {gt.upper()}{rd_txt}! Periodisering en taper zijn direct verwerkt.\n\n"
                + self._format_week_overview(athlete, today),
                None,
            )

        return (
            "Ik begreep dat niet helemaal 🤔 Probeer bijv.:\n"
            "• 'Verplaats vandaag naar morgen'\n"
            "• 'Ik kan donderdag niet'\n"
            "• 'Deze week wil ik ma, wo en zo lopen'\n"
            "• 'Zware benen' of /help",
            None,
        )

    def handle_text_message(
        self,
        chat_id: str,
        text: str,
        use_agy: bool = True,
        source: str = "telegram",
    ) -> tuple[str, dict | None, bool]:
        """Process a user command or natural-language Dutch message.

        Returns (reply_text, reply_markup, parse_as_html).
        """
        clean = text.strip()
        low = clean.lower()
        is_web = (source == "web") or str(chat_id).startswith("web-")

        if not is_web:
            allowed = self.settings.telegram_allowed_chat_ids
            if allowed and str(chat_id) not in allowed:
                return ("⛔ Deze chat heeft geen toegang tot RunCoach.", None, False)

        # Linking command: /koppel runner_b (Telegram only)
        if not is_web and low.startswith("/koppel"):
            parts = low.split()
            if len(parts) < 2:
                if self.bound_athlete_id:
                    aid = self.bound_athlete_id
                else:
                    names = ", ".join(a.athlete_id for a in self.service.db.list_athletes())
                    return (f"Gebruik: /koppel <naam> (beschikbaar: {names})", None, False)
            else:
                aid = parts[1]
            if self.bound_athlete_id and aid != self.bound_athlete_id:
                return (
                    f"⛔ Deze persoonlijke bot hoort bij profiel '{self.bound_athlete_id}'.",
                    None,
                    False,
                )
            athlete = self.service.db.get_athlete(aid)
            if not athlete:
                return (f"Onbekend profiel '{aid}'.", None, False)
            athlete.telegram_chat_id = str(chat_id)
            self.service.db.upsert_athlete(athlete)
            return (
                f"✅ Gekoppeld aan profiel **{athlete.name}** ({athlete.watch_model})!\n\n"
                "• Elke ochtend krijg je een bericht als er die dag een run gepland staat.\n"
                "• Elke maandagochtend krijg je het complete weekoverzicht.\n"
                "• Tussendoor kun je me gewoon een bericht sturen in het Nederlands.",
                None,
                True,
            )

        athlete = None if is_web else self.service.db.get_athlete_by_chat_id(str(chat_id))
        if self.bound_athlete_id:
            bound_a = self.service.db.get_athlete(self.bound_athlete_id)
            if bound_a:
                # Never overwrite real Telegram chat_id from WebApp chat, and only auto-bind if unset or corrupted
                if not is_web and bound_a.telegram_chat_id != str(chat_id):
                    if not bound_a.telegram_chat_id or str(bound_a.telegram_chat_id).startswith("web-"):
                        bound_a.telegram_chat_id = str(chat_id)
                        self.service.db.upsert_athlete(bound_a)
                athlete = bound_a
        if not athlete:
            names = ", ".join(a.athlete_id for a in self.service.db.list_athletes())
            return (
                f"Welkom bij RunCoach! 🏃\n"
                f"Koppel eerst je profiel met `/koppel <naam>` (beschikbaar: {names}).\n"
                f"Jouw chat_id is: `{chat_id}`",
                None,
                True,
            )

        today = date.today()

        if low.startswith("/start") or low.startswith("/help"):
            return (
                f"Hoi {athlete.name}! Ik ben jouw slimme AI-hardloopcoach (gekoppeld aan Antigravity) 🏃\n\n"
                "Elke maandagochtend stuur ik je het complete weekoverzicht.\n\n"
                "Snelle commando's:\n"
                "• /week — Overzicht komende 7 dagen\n"
                "• /vandaag — Workout van vandaag (met snelle knoppen)\n"
                "• /status — Fitness, vermoeidheid, ACWR & zones\n"
                "• /agenda — iOS Agenda abonnementslink\n"
                "• /sync — Synchroniseer Strava & horloge nu\n"
                "• /nieuw — Start een nieuw coach-gesprek\n\n"
                "Of praat gewoon vrij met me in het Nederlands:\n"
                "• 'Deze week wil ik 3 keer lopen: ma, wo en za'\n"
                "• 'Ik kan donderdag niet en heb vrijdag maar 30 min'\n"
                "• 'Mijn kuit voelt stijf na gisteren, wat is slim?'\n"
                "• 'Ik wil trainen voor een 10K op 2027-05-10'",
                None,
                False,
            )

        if low.startswith("/nieuw") or low.startswith("/reset"):
            athlete.telegram_conversation_id = None
            self.service.db.upsert_athlete(athlete)
            return ("🆕 Nieuw coach-gesprek gestart! Waarmee kan ik je helpen?", None, False)

        if low.startswith("/agenda"):
            ics_url = f"{self.settings.public_base_url}/calendar/{athlete.athlete_id}/{athlete.ics_token}.ics"
            webcal = ics_url.replace("https://", "webcal://").replace("http://", "webcal://")
            return (
                f"📅 iOS Agenda-koppeling voor {athlete.name}:\n\n"
                f"Open op je iPhone (of Agenda → Agenda's → Voeg agenda-abonnement toe):\n"
                f"{webcal}\n\n"
                f"(HTTPS-link: {ics_url})",
                None,
                False,
            )

        if low.startswith("/sync"):
            res = self.service.sync_athlete(athlete.athlete_id)
            return (
                f"☁️ Sync klaar voor {athlete.name}: {len(res['new_activities'])} nieuwe runs, "
                f"14-daags schema bijgewerkt (ACWR {res['snapshot'].acwr:.2f}).",
                None,
                False,
            )

        if low.startswith("/vandaag"):
            txt, kb = self._reply_today(athlete, today)
            return (txt, kb, True)

        if low.startswith("/week"):
            return (self._format_week_overview(athlete, today, detailed=True), None, True)

        if low.startswith("/status"):
            return (self._format_status(athlete), None, True)

        # Free-form coaching request -> Claude (tool use, scoped to this athlete) when configured
        from bot.claude_coach import ClaudeCoach, is_configured as claude_configured

        if claude_configured(self.settings):
            if self.is_blocked_off_topic_request(clean):
                return (
                    "Ik ben uitsluitend je RunCoach hardloopcoach. Ik kan je alleen helpen met je "
                    "hardloopschema, trainingen, tempo's, herstel en horloge-koppeling.",
                    None,
                    False,
                )
            try:
                return (ClaudeCoach(self.service, self.settings).ask(athlete, clean), None, True)
            except Exception as exc:
                self.service.db.log_sync("coach_claude", "fallback", str(exc)[:300], athlete.athlete_id)

        # ... or route to Antigravity (agy) for smart reasoning + CLI execution
        if use_agy and self.settings.agy_enabled and Path(self.settings.agy_bin).exists():
            try:
                answer = self._ask_antigravity(athlete, clean)
                return (answer, None, True)
            except Exception as exc:
                self.service.db.log_sync("telegram_agy", "fallback", str(exc), athlete.athlete_id)

        txt, kb = self._handle_with_local_parser(athlete, clean, today)
        return (txt, kb, True)

    def _reply_today(self, athlete: Athlete, today: date) -> tuple[str, dict | None]:
        w = self.service.db.get_workout_for_date(athlete.athlete_id, today)
        if not w or w.status == "skipped":
            upcoming = self.service.db.list_planned_workouts(
                athlete.athlete_id, start_date=today + timedelta(days=1)
            )
            nxt = ""
            if upcoming:
                nw = upcoming[0]
                wd = WEEKDAY_SHORT_NL[WEEKDAY_CODES[nw.scheduled_date.weekday()]].capitalize()
                nxt = f"\nVolgende: **{wd} {nw.scheduled_date.strftime('%d-%m')}** · {nw.title}"
            return (f"🛋 Vandaag rustdag voor {athlete.name}.{nxt}", None)
        return (self._format_workout_compact(w), self._workout_keyboard(w))

    def handle_callback(self, callback_data: str, chat_id: str | None = None) -> tuple[str, str]:
        """Handle inline keyboard callback. Returns (toast, message_text)."""
        allowed = self.settings.telegram_allowed_chat_ids
        if chat_id and allowed and str(chat_id) not in allowed:
            return ("⛔ Geen toegang", "")
        parts = (callback_data or "").split("|")
        if len(parts) < 3:
            return ("Ongeldige actie", "")
        action = parts[0]
        aid = parts[1]
        try:
            d = date.fromisoformat(parts[2])
        except ValueError:
            return ("Ongeldige datum", "")
        if self.bound_athlete_id and aid != self.bound_athlete_id:
            return ("⛔ Ander profiel", "")
        today = date.today()
        athlete = self.service.db.get_athlete(aid)
        if chat_id and athlete and athlete.telegram_chat_id and str(athlete.telegram_chat_id) != str(chat_id):
            if not str(athlete.telegram_chat_id).startswith("web-"):
                return ("⛔ Niet geautoriseerd", "")

        if action == "week_ok":
            return ("Top, succes deze week! 💪", "✅ Super, veel loopplezier deze week! Stuur maar een berichtje als er toch iets schuift.")
        if action == "status" and athlete:
            return ("Status geladen", self._format_status(athlete))
        if action == "agenda" and athlete:
            ics_url = f"{self.settings.public_base_url}/calendar/{athlete.athlete_id}/{athlete.ics_token}.ics"
            webcal = ics_url.replace("https://", "webcal://").replace("http://", "webcal://")
            return ("Agenda-link verstuurd", f"📅 iOS Agenda-abonnement:\n{webcal}")
        if action == "rpe" and athlete:
            try:
                rpe_val = max(1, min(10, int(parts[3]))) if len(parts) > 3 else 5
            except ValueError:
                rpe_val = 5
            acts = self.service.db.list_activities(aid, since=d, until=d, running_only=True)
            if acts:
                self.service.log_activity_rpe(aid, acts[-1].activity_id, rpe_val)
            if rpe_val >= 8:
                self.service.log_readiness(aid, energy=2, soreness=2, sleep_quality=3, note="Post-run zwaar/pijntje via Telegram")
                return ("Genoteerd — herstel beschermd 🩹", "🩹 Genoteerd (zwaar/pijntje). Je komende dagen zijn direct iets rustiger gemaakt.")
            lbl = "makkelijk 😊" if rpe_val <= 3 else "precies goed 💪"
            return (f"RPE {rpe_val}/10 opgeslagen", f"✅ Gevoel ({lbl}, RPE {rpe_val}/10) opgeslagen voor {d.strftime('%d-%m')}!")
        if action == "done":
            self.service.db.update_workout_status(aid, d, "completed")
            return ("Gemarkeerd als gedaan ✅", f"✅ Training op {d.strftime('%d-%m')} gemarkeerd als afgerond!")
        if action == "move":
            delta = int(parts[3]) if len(parts) > 3 else 1
            dst = d + timedelta(days=delta)
            self.service.move_workout(aid, d, dst, reason="Verplaatst via Telegram-knop")
            overview = self._format_week_overview(athlete, today) if athlete else ""
            return (f"Verplaatst naar {dst.strftime('%d-%m')}", f"↪ Training verplaatst naar {dst.strftime('%d-%m')}.\n\n{overview}")
        if action == "easier":
            self.service.make_day_easier(aid, d, reason="Lichter via Telegram-knop")
            w = self.service.db.get_workout_for_date(aid, d)
            return ("Lichter gemaakt 😴", "😴 Aangepast naar herstelloop:\n\n" + (self._format_workout_compact(w) if w else ""))
        if action == "short":
            mins = int(parts[3]) if len(parts) > 3 else 30
            self.service.set_day_max_minutes(aid, d, mins, reason="Korter via Telegram-knop")
            w = self.service.db.get_workout_for_date(aid, d)
            return (f"Max {mins} min", f"⏱ Ingekort naar max {mins} min:\n\n" + (self._format_workout_compact(w) if w else ""))
        if action == "skip":
            self.service.block_day(aid, d, reason="Overgeslagen via Telegram-knop")
            overview = self._format_week_overview(athlete, today) if athlete else ""
            return ("Overgeslagen ❌", f"❌ {d.strftime('%d-%m')} overgeslagen. Week aangepast:\n\n{overview}")
        return ("Onbekende actie", "")

    def send_weekly_briefings(self) -> int:
        """Send Monday-morning compact week overview via iOS Web Push (if enabled) or Telegram."""
        sent = 0
        today = date.today()
        for athlete in self.service.db.list_athletes(active_only=True):
            try:
                if athlete.shadow_mode:
                    continue
                if not self._has_web_push(athlete.athlete_id) and not athlete.telegram_chat_id:
                    continue
                overview = self._format_week_overview(athlete, today, detailed=False)
                msg = f"☀️ **Goedemorgen {athlete.name}!**\n\n{overview}"
                plain = re.sub(r"\*\*(.+?)\*\*", r"\1", overview)
                if self._deliver_notification(
                    athlete,
                    title=f"📅 Weekoverzicht {athlete.name}",
                    tg_text=msg,
                    push_body=plain,
                    kind="weekly",
                    url=f"/?athlete={athlete.athlete_id}&tab=schedule",
                    reply_markup=self._weekly_briefing_keyboard(athlete),
                ):
                    sent += 1
            except Exception as exc:
                self.service.db.log_sync("weekly_briefing", "error", str(exc), athlete.athlete_id)
        return sent

    def send_daily_morning_reminders(self, target_date: date | None = None) -> int:
        """Send compact morning workout reminder via iOS Web Push (if enabled) or Telegram.

        Sends nothing on rest days — only when a 'planned' workout is scheduled for today.
        Respects the Sunday-evening week-lock (does not alter today's planned workout).
        """
        sent = 0
        today = target_date or date.today()
        for athlete in self.service.db.list_athletes(active_only=True):
            try:
                if athlete.shadow_mode:
                    continue
                if not self._has_web_push(athlete.athlete_id) and not athlete.telegram_chat_id:
                    continue
                w = self.service.db.get_workout_for_date(athlete.athlete_id, today)
                if not w or w.status != "planned":
                    continue
                compact = self._format_workout_compact(w)
                msg = (
                    f"🏃 **Goedemorgen {athlete.name} — vandaag op het programma**\n\n"
                    f"{compact}"
                )
                plain = re.sub(r"\*\*(.+?)\*\*", r"\1", compact)
                if self._deliver_notification(
                    athlete,
                    title=f"🏃 Vandaag: {w.title}",
                    tg_text=msg,
                    push_body=plain,
                    kind="morning",
                    url=f"/?athlete={athlete.athlete_id}&tab=plan",
                    reply_markup=self._workout_keyboard(w),
                ):
                    sent += 1
            except Exception as exc:
                self.service.db.log_sync("daily_briefing", "error", str(exc), athlete.athlete_id)
        return sent

    def _process_message_async(self, chat_id: str, text: str) -> None:
        stop_typing = threading.Event()

        def _typing_loop() -> None:
            while not stop_typing.is_set():
                self.send_typing(chat_id)
                stop_typing.wait(4.0)

        t = threading.Thread(target=_typing_loop, daemon=True)
        t.start()
        try:
            reply, kb, as_html = self.handle_text_message(chat_id, text)
            if reply:
                self.send_message(chat_id, reply, reply_markup=kb, parse_html=as_html)
        except Exception as exc:
            self.send_message(chat_id, f"❌ Er ging iets mis: {exc}")
        finally:
            stop_typing.set()

    def _process_callback_async(self, cq: dict) -> None:
        try:
            chat_id = str(cq["message"]["chat"]["id"])
            toast, reply = self.handle_callback(cq.get("data", ""), chat_id=chat_id)
            self.answer_callback(cq["id"], toast)
            if reply:
                self.send_message(chat_id, reply, parse_html=True)
        except Exception as exc:
            print(f"[RunCoach Bot] Callback fout: {exc}")

    def _run_background_sync_once(self) -> None:
        for athlete in self.service.db.list_athletes(active_only=True):
            try:
                sync_res = self.service.sync_athlete(athlete.athlete_id)
                fresh_a = self.service.db.get_athlete(athlete.athlete_id) or athlete
                self.notify_new_runs(fresh_a, sync_res["new_activities"])
            except Exception as exc:
                self.service.db.log_sync("bg_sync", "error", str(exc), athlete.athlete_id)

    def poll_forever(self, run_background_sync: bool = True) -> None:
        if not self.token:
            raise RuntimeError("Stel RUNCOACH_TELEGRAM_BOT_TOKEN in om de bot te starten.")
        self.set_bot_commands()
        label = f"bot:{self.bound_athlete_id}" if self.bound_athlete_id else "default"
        print(f"RunCoach Telegram bot ({label}) gestart (gekoppeld aan Antigravity)...")
        last_sync_ts = 0.0
        sync_period_sec = max(300, self.settings.sync_interval_minutes * 60)
        sync_thread: threading.Thread | None = None

        while True:
            try:
                res = self._api(
                    "getUpdates",
                    {"offset": self._offset, "timeout": 25},
                    timeout=35,
                )
                for upd in res.get("result", []):
                    self._offset = max(self._offset, upd["update_id"] + 1)
                    if "message" in upd and upd["message"].get("text"):
                        chat_id = str(upd["message"]["chat"]["id"])
                        txt = upd["message"]["text"]
                        threading.Thread(
                            target=self._process_message_async,
                            args=(chat_id, txt),
                            daemon=True,
                        ).start()
                    elif "callback_query" in upd:
                        threading.Thread(
                            target=self._process_callback_async,
                            args=(upd["callback_query"],),
                            daemon=True,
                        ).start()

                if run_background_sync:
                    now = time.time()
                    if now - last_sync_ts >= sync_period_sec and (sync_thread is None or not sync_thread.is_alive()):
                        last_sync_ts = now
                        sync_thread = threading.Thread(
                            target=self._run_background_sync_once,
                            daemon=True,
                        )
                        sync_thread.start()

            except KeyboardInterrupt:
                break
            except Exception as exc:
                print(f"[RunCoach Bot {label}] Fout in loop: {exc}")
                time.sleep(5)


def run_all_bots_forever(service: RunCoachService) -> None:
    """Poll all configured Telegram bots (default + per-athlete bots) in one service process."""
    settings = service.settings
    bots: list[TelegramCoachBot] = []
    seen_tokens: set[str] = set()

    if settings.telegram_bot_token:
        bots.append(TelegramCoachBot(service, settings, token_override=settings.telegram_bot_token))
        seen_tokens.add(settings.telegram_bot_token)

    for aid, tok in sorted(settings.telegram_bot_tokens.items()):
        if tok and tok not in seen_tokens:
            bots.append(
                TelegramCoachBot(
                    service, settings, token_override=tok, bound_athlete_id=aid
                )
            )
            seen_tokens.add(tok)

    if not bots:
        raise RuntimeError("Geen Telegram bot tokens geconfigureerd in config/env.")

    # Start extra athlete-specific bots in daemon threads; run primary bot + background sync on main thread
    for extra_bot in bots[1:]:
        threading.Thread(
            target=extra_bot.poll_forever,
            kwargs={"run_background_sync": False},
            daemon=True,
        ).start()
    bots[0].poll_forever(run_background_sync=True)


if __name__ == "__main__":
    svc = RunCoachService()
    run_all_bots_forever(svc)
