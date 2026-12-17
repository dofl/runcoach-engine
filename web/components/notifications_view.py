"""Meldingen & Coach Chat view for RunCoach Test Environment."""

from __future__ import annotations

import re

from models import Athlete
from web.components import esc
from web.icons import icon


def _format_chat_html(text: str) -> str:
    """Render simple Markdown (**bold**, newlines) safely into HTML for chat bubbles."""
    safe = esc(text)
    safe = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", safe)
    return safe.replace("\n", "<br>")


def render_notifications_view(
    athlete: Athlete,
    messages: list[dict],
    notifications: list[dict],
    sub_count: int,
    vapid_public_key: str,
) -> str:
    aid = esc(athlete.athlete_id)

    # 1. Coach Chat bubbles
    if not messages:
        bubbles_html = (
            "<div class='chat-empty'>"
            "<div class='chat-empty-ic'>🏃‍♂️</div>"
            f"<div class='chat-empty-title'>Praat direct met je RunCoach, {esc(athlete.name)}</div>"
            "<div class='chat-empty-sub'>Vraag om je schema aan te passen, een dag te verplaatsen, "
            "of bespreek vermoeidheid, slaap of pijntjes — rechtstreeks via Antigravity.</div>"
            "</div>"
        )
    else:
        parts = []
        for m in messages:
            is_user = m.get("role") == "user"
            cls = "chat-msg user" if is_user else "chat-msg coach"
            ts = str(m.get("created_at") or "")[11:16]
            parts.append(
                f"<div class='{cls}'>"
                f"<div class='chat-bubble'>{_format_chat_html(str(m.get('content') or ''))}</div>"
                f"<div class='chat-meta'>{'Jij' if is_user else 'RunCoach'} · {esc(ts)}</div>"
                f"</div>"
            )
        bubbles_html = "".join(parts)

    # 2. Notifications inbox items
    if not notifications:
        notif_items_html = (
            "<div class='notif-empty'>Nog geen meldingen ontvangen. "
            "Klik op <strong>Test-melding sturen</strong> om direct een pushmelding te testen!</div>"
        )
    else:
        n_parts = []
        kind_icons = {"morning": "🏃", "weekly": "📅", "run": "⭐", "test": "🔔", "info": "💬"}
        for n in notifications:
            ic = kind_icons.get(str(n.get("kind") or "info"), "🔔")
            ts = str(n.get("created_at") or "")[:16].replace("T", " ")
            unread_cls = " unread" if not n.get("is_read") else ""
            n_parts.append(
                f"<div class='notif-item{unread_cls}'>"
                f"<div class='notif-ic'>{ic}</div>"
                f"<div class='notif-content'>"
                f"<div class='notif-head'><strong>{esc(str(n.get('title') or ''))}</strong>"
                f"<span class='notif-ts'>{esc(ts)}</span></div>"
                f"<div class='notif-body'>{_format_chat_html(str(n.get('body') or ''))}</div>"
                f"</div></div>"
            )
        notif_items_html = "".join(n_parts)

    sub_pill = (
        f"<span class='pill pill-green' id='push-status-pill'>Actief ({sub_count} apparaat)</span>"
        if sub_count > 0
        else "<span class='pill pill-amber' id='push-status-pill'>Nog niet actief op dit apparaat</span>"
    )

    return f"""
<div class="notif-layout" data-athlete-id="{aid}" data-vapid-key="{esc(vapid_public_key)}">
  <!-- 1. Direct Coach Chat Card -->
  <section class="card chat-card">
    <div class="card-head chat-card-head">
      <div>
        <h2 class="card-title" style="margin:0;display:flex;align-items:center;gap:8px">
          {icon('coach_ai')} AI Hardloopcoach
        </h2>
        <p class="muted" style="margin:4px 0 0;font-size:13px">
          Stel vragen over je hardloopschema, trainingen, tempo's of herstel — direct binnen RunCoach.
        </p>
      </div>
      <button type="button" class="btn btn-subtle btn-sm" id="btn-chat-clear" title="Gesprek wissen">Nieuw gesprek</button>
    </div>

    <div id="chat-messages" class="chat-messages" aria-live="polite">
      {bubbles_html}
    </div>

    <div class="chat-chips">
      <button type="button" class="chat-chip" data-chat-prompt="/vandaag">🏃 Vandaag</button>
      <button type="button" class="chat-chip" data-chat-prompt="/week">📅 Deze week</button>
      <button type="button" class="chat-chip" data-chat-prompt="/status">📊 Status</button>
      <button type="button" class="chat-chip" data-chat-prompt="Kun je mijn volgende training iets lichter maken?">😴 Maak lichter</button>
    </div>

    <form id="chat-form" class="chat-input-row" autocomplete="off">
      <input id="chat-input" type="text" class="chat-input" placeholder="Typ een bericht aan je coach..." required>
      <button id="chat-send-btn" type="submit" class="btn btn-primary chat-send-btn">{icon('send')} Verstuur</button>
    </form>
  </section>

  <!-- 2. Push Notifications Card (Android, desktop, iOS home-screen app) -->
  <div class="notif-side-col">
    <section class="card push-card">
      <div class="card-head" style="margin-bottom:10px">
        <h3 class="card-title" style="margin:0">Pushmeldingen</h3>
        {sub_pill}
      </div>
      <p class="muted" style="font-size:13px;margin:0 0 12px;line-height:1.45">
        Ontvang ochtend-reminders, weekoverzichten en post-run scores direct op je telefoon of computer.
        Zodra pushmeldingen aan staan, stoppen je Telegram-notificaties automatisch.
      </p>
      <p class="muted" data-push-platform="android" style="font-size:12.5px;margin:0 0 12px;line-height:1.45">
        <em>Android: open deze pagina in Chrome (of Firefox / Samsung Internet), tik hieronder en kies <strong>Toestaan</strong>.
        Tip: ⋮ → <strong>App installeren</strong> / <strong>Toevoegen aan startscherm</strong> voor een eigen app-icoon.
        Komen meldingen laat binnen? Zet batterij-optimalisatie voor Chrome uit.</em>
      </p>
      <p class="muted" data-push-platform="ios" style="font-size:12.5px;margin:0 0 12px;line-height:1.45">
        <em>iPhone (iOS 16.4+): open deze link in Safari → Deel → <strong>Zet op beginscherm</strong>, open de app vanaf je beginscherm en tik hieronder.</em>
      </p>
      <p class="muted" data-push-platform="desktop" style="font-size:12.5px;margin:0 0 12px;line-height:1.45">
        <em>Computer: tik hieronder en sta meldingen toe in je browser.</em>
      </p>
      <div style="display:flex;flex-wrap:wrap;gap:8px">
        <button type="button" class="btn btn-primary btn-sm" id="btn-enable-push">{icon('bell')} Pushmeldingen aanzetten</button>
        <button type="button" class="btn btn-pill-outline btn-sm" id="btn-test-push">Test-melding sturen</button>
      </div>
      <div id="push-feedback" class="muted" style="font-size:12.5px;margin-top:8px"></div>
    </section>

    <!-- 3. Recent Notifications Inbox -->
    <section class="card">
      <div class="card-head" style="margin-bottom:10px">
        <h3 class="card-title" style="margin:0">Recente meldingen</h3>
        <span class="muted" style="font-size:12px">{len(notifications)} berichten</span>
      </div>
      <div id="notif-list" class="notif-list">
        {notif_items_html}
      </div>
    </section>
  </div>
</div>
"""
