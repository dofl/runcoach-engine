"""Coach Chat & inbox view, and the push card of Instellingen → Meldingen (Jinja2 template-backed)."""

from __future__ import annotations

import hashlib
import re

from models import Athlete
from web.components import esc
from web.templating import render_template_str


def _format_chat_html(text: str) -> str:
    """Render simple Markdown (**bold**, newlines) safely into HTML for chat bubbles."""
    safe = esc(text)
    safe = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", safe)
    return safe.replace("\n", "<br>")


def render_notifications_view(
    athlete: Athlete,
    messages: list[dict],
    notifications: list[dict],
) -> str:
    formatted_msgs = [
        {
            "is_user": m.get("role") == "user",
            "html": _format_chat_html(str(m.get("content") or "")),
            "ts": str(m.get("created_at") or "")[11:16],
        }
        for m in messages
    ]

    kind_icons = {"morning": "🏃", "weekly": "📅", "run": "⭐", "test": "🔔", "info": "💬", "joint": "🤝"}
    formatted_notifs = [
        {
            "icon": kind_icons.get(str(n.get("kind") or "info"), "🔔"),
            "title": str(n.get("title") or ""),
            "body_html": _format_chat_html(str(n.get("body") or "")),
            "ts": str(n.get("created_at") or "")[:16].replace("T", " "),
            "unread": not n.get("is_read"),
            "cancel_date": n.get("cancel_date"),
        }
        for n in notifications
    ]

    return render_template_str(
        "components/notifications_view.html",
        athlete=athlete,
        messages=formatted_msgs,
        notifications=formatted_notifs,
    )


def render_push_card(athlete: Athlete, subscriptions: list[dict], vapid_public_key: str, can_resume: bool, joint: bool) -> str:
    """`subscriptions` become hashes, so the page can tell whether this device is one of them."""
    return render_template_str(
        "components/push_card.html",
        athlete=athlete,
        sub_hashes=[hashlib.sha256(s["endpoint"].encode()).hexdigest() for s in subscriptions],
        vapid_public_key=vapid_public_key,
        can_resume=can_resume,
        joint=joint,
    )
