"""Connection to the Claude API: request, plain Dutch error texts and the privacy filter."""

from __future__ import annotations

import json
import logging
import re
from typing import Any

import requests

log = logging.getLogger("runcoach.coach.connection")

API_URL = "https://api.anthropic.com/v1/messages"
API_VERSION = "2023-06-01"

_DEGREES = r"-?\d{1,3}[.,]\d{3,}"
_LON = r"(?:lon|lng|longitude|lengtegraad)\b\s*[:=]?\s*"

# Never sent to the AI service, also not when someone types it in the chat (or from an old /agenda reply)
_PRIVATE = (
    (re.compile(r"\b(?:https?|webcals?)://\S+", re.I), "[link]"),
    (re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"), "[e-mailadres]"),
    (re.compile(rf"-?\b\d{{1,3}}[.,]\d{{3,}}\s*°?\s*[NSEWO]?\s*[,;/ ]\s*(?i:{_LON})?{_DEGREES}\b"), "[locatie]"),
    # One coordinate with its name before it
    (re.compile(rf"\b(?:(?:lat|latitude|breedtegraad)\b\s*[:=]?\s*|{_LON}){_DEGREES}\b", re.I), "[locatie]"),
    (re.compile(r"\b(?=[\w-]*\d)(?=[\w-]*[A-Za-z])[\w-]{20,}"), "[code]"),
)


class CoachError(RuntimeError):
    """The AI service gave no usable answer. The text is plain Dutch and never holds the key or the raw response."""


class UnusableAnswer(CoachError):
    """The service did answer, but with nothing to act on. The message must not be run as a fixed command either."""


def without_private_data(text: str) -> str:
    for pattern, label in _PRIVATE:
        text = pattern.sub(label, text)
    return text


def _explain(status: int, error: dict[str, Any]) -> str:
    """Plain Dutch reason for a failed call."""
    kind = str(error.get("type") or "")
    log.warning("Claude API failed: HTTP %s %s", status, re.sub(r"\W", "", kind)[:40])
    text = str(error.get("message") or "").lower()
    if (
        status == 402
        or kind == "billing_error"
        or any(s in text for s in ("credit balance", "spend limit", "usage limit", "key limit"))
    ):
        return "Je tegoed bij Anthropic is op, of je limiet is bereikt. Vul het aan op de site van Anthropic."
    if status == 401 or kind.startswith("authentication"):
        return "Anthropic weigert de sleutel. Controleer ANTHROPIC_API_KEY."
    if status in (429, 503, 529) or kind.startswith(("rate_limit", "overloaded")):
        return "Anthropic heeft het te druk, of je zit aan een limiet. Wacht een paar minuten en probeer het opnieuw."
    if status == 404 or kind.startswith("not_found"):
        return "Dit model bestaat niet bij Anthropic. Controleer RUNCOACH_CLAUDE_MODEL."
    if status == 403 or kind.startswith("permission"):
        return "Anthropic geeft deze sleutel geen toegang. Controleer de rechten van de sleutel."
    return f"Anthropic gaf geen bruikbaar antwoord (code {status}). Probeer het later opnieuw."


def _post(url: str, headers: dict[str, str], body: dict[str, Any], timeout: int) -> dict[str, Any]:
    """Send the request and return the JSON object, or raise CoachError for anything that isn't an answer."""
    try:
        r = requests.post(
            url,
            headers={**headers, "content-type": "application/json"},
            data=json.dumps(body),
            timeout=timeout,
            allow_redirects=False,
        )
    except requests.RequestException as exc:
        log.warning("Claude API not reachable: %s", type(exc).__name__)
        raise CoachError("Geen verbinding met Anthropic. Probeer het later opnieuw.") from None
    try:
        data = r.json()
    except ValueError:
        data = None
    data = data if isinstance(data, dict) else {}
    error = data.get("error")
    if r.status_code >= 300 or error or "content" not in data:
        kind = CoachError if r.status_code >= 300 or error else UnusableAnswer
        raise kind(_explain(r.status_code, error if isinstance(error, dict) else {}))
    return data


def send(settings, system: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None) -> dict[str, Any]:
    """One request to the Claude API."""
    body = {"model": settings.claude_model, "max_tokens": settings.claude_max_tokens, "system": system, "messages": messages}
    if tools:
        body["tools"] = tools
    headers = {"x-api-key": settings.anthropic_api_key, "anthropic-version": API_VERSION}
    return _post(API_URL, headers, body, settings.claude_timeout_sec)
