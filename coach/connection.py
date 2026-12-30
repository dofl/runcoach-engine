"""Connection to the AI service behind the coach: OpenRouter (linked in the app) or Anthropic (environment).

The coach works with Anthropic-style messages and tool blocks. For OpenRouter they are translated to Chat Completions,
the format that OpenRouter normalizes for every model.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any

import requests

from config import coach_link
from integrations import status

log = logging.getLogger("runcoach.coach.connection")

API_URL = "https://api.anthropic.com/v1/messages"
API_VERSION = "2023-06-01"
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
LABELS = {"openrouter": "OpenRouter", "anthropic": "Anthropic"}

# Models to choose from in the app: (id, name, strength and rough price). The ids are pinned, so the behaviour never changes by itself.
MODELS = {
    "haiku": ("anthropic/claude-haiku-5.5", "Claude Haiku", "Beste keuze. Houdt zich goed aan je vraag. Een paar cent per 60 berichten."),
    "deepseek": ("deepseek/deepseek-v4.1-flash-1214", "DeepSeek Flash", "Ook goedkoop, maar past je schema soms ongevraagd aan. Een paar cent per 60 berichten."),
    "gemini": ("google/gemini-3.8-flash", "Gemini Flash", "Schrijft het beste Nederlands, maar blokkeert vaker ongevraagd een dag. Ongeveer 25 cent per 60 berichten."),
}
DEFAULT_MODEL = "haiku"
MAX_TOKENS = 3000  # per answer, including reasoning
TIMEOUT_SEC = 90
# Only providers that don't store the data, don't train on it and support everything we ask (such as tools)
PROVIDER = {"zdr": True, "data_collection": "deny", "require_parameters": True}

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


@dataclass(frozen=True)
class Connection:
    service: str
    key: str = field(repr=False)
    model: str
    choice: str = ""  # model choice made in the app; empty when the environment configures the coach

    @property
    def log_name(self) -> str:
        """Component name in the sync log."""
        return "coach_ai" if self.service == "openrouter" else "coach_claude"


def openrouter_connection(key: str, choice: str) -> Connection:
    choice = choice if choice in MODELS else DEFAULT_MODEL
    return Connection("openrouter", key, MODELS[choice][0], choice)


def connection(settings) -> Connection | None:
    """The link made in the app, otherwise the environment configuration, otherwise None."""
    key, choice = coach_link()
    if key:
        return openrouter_connection(key, choice)
    key = getattr(settings, "anthropic_api_key", "")
    if getattr(settings, "coach_provider", "") == "claude" and key:
        return Connection("anthropic", key, settings.claude_model)
    return None


def is_configured(settings) -> bool:
    return connection(settings) is not None


def without_private_data(text: str) -> str:
    for pattern, label in _PRIVATE:
        text = pattern.sub(label, text)
    return text


def _explain(service: str, status: int, error: dict[str, Any]) -> str:
    """Plain Dutch reason for a failed call. OpenRouter can also put an error in a 200 response."""
    label = LABELS[service]
    metadata = error.get("metadata") if isinstance(error.get("metadata"), dict) else {}
    kind = str(metadata.get("error_type") or error.get("error_type") or error.get("type") or "")
    if status < 400 and isinstance(error.get("code"), int):
        status = error["code"]
    log.warning("AI service %s failed: HTTP %s %s", service, status, re.sub(r"\W", "", kind)[:40])
    text = str(error.get("message") or "").lower()
    limit = str(metadata.get("limit_source") or "")
    busy = f"{label} heeft het te druk, of je zit aan een limiet. Wacht een paar minuten en probeer het opnieuw."
    if limit == "openrouter_in_flight_budget":
        return busy
    if (
        status == 402
        or kind in ("billing_error", "payment_required")
        or limit.endswith(("_budget", "_key_limit", "_credits"))
        or any(s in text for s in ("credit balance", "spend limit", "usage limit", "key limit"))
    ):
        return f"Je tegoed bij {label} is op, of je limiet is bereikt. Vul het aan op de site van {label}."
    if status == 401 or kind.startswith("authentication"):
        return f"{label} weigert de sleutel. Plak hem opnieuw, of maak een nieuwe sleutel."
    if service == "openrouter" and (
        (status == 503 and kind != "provider_overloaded")
        or (status == 404 and re.search(r"polic|privacy|retention|guardrail|parameter|requirement|tool|provider", text))
    ):
        return (
            "Er is nu geen aanbieder voor dit model die je gegevens niet bewaart. "
            "Kies het andere model, of controleer je privacy-instellingen bij OpenRouter."
        )
    if status in (429, 503, 529) or kind.startswith(("rate_limit", "overloaded", "provider_overloaded")):
        return busy
    if status == 404 or kind.startswith("not_found") or "valid model" in text:
        return f"Dit model bestaat niet meer bij {label}. Kies het andere model."
    if status == 403 or kind.startswith("permission"):
        return f"{label} geeft deze sleutel geen toegang. Controleer de rechten van de sleutel."
    return f"{label} gaf geen bruikbaar antwoord (code {status}). Probeer het later opnieuw."


def _post(service: str, url: str, headers: dict[str, str], body: dict[str, Any], timeout: int) -> dict[str, Any]:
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
        log.warning("AI service %s not reachable: %s", service, type(exc).__name__)
        status.fail("coach", problem=exc, code="network")
        raise CoachError(f"Geen verbinding met {LABELS[service]}. Probeer het later opnieuw.") from None
    try:
        data = r.json()
    except ValueError:
        data = None
    data = data if isinstance(data, dict) else {}
    error = data.get("error")
    choices = data.get("choices")
    if not error and isinstance(choices, list) and choices and isinstance(choices[0], dict):
        error = choices[0].get("error") or (choices[0].get("finish_reason") == "error" and {"code": 502})
    if r.status_code >= 300 or error or not ("content" in data or choices):
        kind = CoachError if r.status_code >= 300 or error else UnusableAnswer
        reason = _explain(service, r.status_code, error if isinstance(error, dict) else {})
        status.fail("coach", problem=f"HTTP {r.status_code} {reason}")
        raise kind(reason)
    status.ok("coach")
    return data


def _to_chat_messages(system: str, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = [{"role": "system", "content": system}]
    for m in messages:
        content = m["content"]
        if isinstance(content, str):
            out.append({"role": m["role"], "content": content})
        elif m["role"] == "user":  # tool results
            for b in content:
                # Chat Completions has no error flag for a tool result, so the text says it
                lead = "MISLUKT. " if b.get("is_error") else ""
                out.append({"role": "tool", "tool_call_id": b["tool_use_id"], "content": lead + b["content"]})
        else:
            turn: dict[str, Any] = {
                "role": "assistant",
                "content": "".join(b["text"] for b in content if b["type"] == "text") or None,
                "tool_calls": [
                    {"id": b["id"], "type": "function", "function": {"name": b["name"], "arguments": json.dumps(b["input"] or {})}}
                    for b in content
                    if b["type"] == "tool_use"
                ],
            }
            for b in content:
                if b["type"] == "reasoning":
                    turn["reasoning_details"] = b["details"]  # must go back unchanged during a tool conversation
            out.append(turn)
    return out


def _from_chat(data: dict[str, Any]) -> dict[str, Any]:
    """Chat Completions answer as Anthropic-style blocks. Unreadable tool arguments become `input: None`."""
    choice = data["choices"][0] if isinstance(data["choices"][0], dict) else {}
    message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
    blocks: list[dict[str, Any]] = []
    if message.get("reasoning_details"):
        blocks.append({"type": "reasoning", "details": message["reasoning_details"]})
    text = message.get("content")
    if isinstance(text, str) and text.strip():
        if re.search(r"<[|｜]|</?tool_call", text):  # a tool call written as text: not an answer and not run
            raise UnusableAnswer("De AI-coach gaf een onleesbaar antwoord. Probeer het opnieuw.")
        blocks.append({"type": "text", "text": text})
    calls = message.get("tool_calls")
    calls = [c for c in calls if isinstance(c, dict)] if isinstance(calls, list) else []
    for i, call in enumerate(calls):
        function = call.get("function") if isinstance(call.get("function"), dict) else {}
        try:
            args = json.loads(function.get("arguments") or "{}")
        except (TypeError, ValueError):
            args = None
        blocks.append({
            "type": "tool_use",
            "id": str(call.get("id") or f"call_{i}"),
            "name": str(function.get("name") or ""),
            "input": args if isinstance(args, dict) else None,
        })
    cut_off = choice.get("finish_reason") in ("length", "content_filter")
    return {"content": blocks, "stop_reason": "max_tokens" if cut_off else "tool_use" if calls else "end_turn"}


def send(
    conn: Connection, settings, system: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None
) -> dict[str, Any]:
    """One request to the AI service; the answer always has Anthropic-style `content` and `stop_reason`."""
    if conn.service == "anthropic":
        body = {"model": conn.model, "max_tokens": settings.claude_max_tokens, "system": system, "messages": messages}
        if tools:
            body["tools"] = tools
        headers = {"x-api-key": conn.key, "anthropic-version": API_VERSION}
        return _post(conn.service, API_URL, headers, body, settings.claude_timeout_sec)
    return _from_chat(_openrouter(conn, _to_chat_messages(system, messages), tools, TIMEOUT_SEC))


def _openrouter(
    conn: Connection, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None, timeout: int
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "model": conn.model,
        "provider": PROVIDER,
        "max_tokens": MAX_TOKENS,
        "reasoning": {"effort": "low"},  # all models accept this; Gemini refuses "none"
        "messages": messages,
    }
    if tools:
        body["tools"] = [
            {"type": "function", "function": {"name": t["name"], "description": t["description"], "parameters": t["input_schema"]}}
            for t in tools
        ]
    return _post(conn.service, OPENROUTER_URL, {"Authorization": f"Bearer {conn.key}"}, body, timeout)


def check_connection(conn: Connection) -> None:
    """Try key, credit, model and data policy with one tiny question and the settings of a real one; raises CoachError."""
    tool = {"name": "ok", "description": "Test", "input_schema": {"type": "object", "properties": {}}}
    _openrouter(conn, [{"role": "user", "content": "Zeg alleen: ok"}], [tool], 30)
