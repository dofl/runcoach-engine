"""Dutch natural-language intent parser for RunCoach coaching adjustments.

Allows athletes to chat naturally, e.g.:
- "Verplaats vandaag naar morgen"
- "Ik kan donderdag niet lopen"
- "Deze week wil ik maandag, woensdag en zaterdag lopen"
- "Ik heb vandaag maar 30 minuten"
- "Zware benen / lichte spierpijn"
- "Ik ben ziek"
- "Doel 10k op 2027-05-10"
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta

from models import WEEKDAY_CODES, Goal

NL_DAY_MAP = {
    "maandag": "mon",
    "ma": "mon",
    "dinsdag": "tue",
    "di": "tue",
    "woensdag": "wed",
    "wo": "wed",
    "donderdag": "thu",
    "do": "thu",
    "vrijdag": "fri",
    "vr": "fri",
    "zaterdag": "sat",
    "za": "sat",
    "zondag": "sun",
    "zo": "sun",
}


@dataclass
class ParsedIntent:
    action: str
    params: dict


def _resolve_day_token(token: str, today: date) -> date | None:
    t = token.lower().strip()
    if t in ("vandaag", "nu"):
        return today
    if t == "morgen":
        return today + timedelta(days=1)
    if t == "overmorgen":
        return today + timedelta(days=2)
    if re.match(r"^\d{4}-\d{2}-\d{2}$", t):
        try:
            return date.fromisoformat(t)
        except ValueError:
            return None
    if t in NL_DAY_MAP:
        target_wd = WEEKDAY_CODES.index(NL_DAY_MAP[t])
        delta = (target_wd - today.weekday()) % 7
        return today + timedelta(days=delta)
    return None


FULL_DAY_NAMES = (
    "maandag",
    "dinsdag",
    "woensdag",
    "donderdag",
    "vrijdag",
    "zaterdag",
    "zondag",
)
SHORT_SAFE_DAYS = ("ma", "di", "wo", "do", "vr", "za")
_DAY_TOKEN_RE = (
    r"vandaag|morgen|overmorgen|"
    r"maandag|dinsdag|woensdag|donderdag|vrijdag|zaterdag|zondag|"
    r"ma|di|wo|do|vr|za|zo"
)
_NON_ZO_DAYS = set(NL_DAY_MAP.keys()) - {"zo"}
_ZO_PREPOSITION_RE = re.compile(r"\b(?:op|komende|aanstaande|volgende|naar)\s+zo\b")


def _extract_weekdays(text: str) -> list[str]:
    low = text.lower()
    found: list[str] = []
    tokens = re.findall(r"\b[a-z]+\b", low)
    for idx, tok in enumerate(tokens):
        if tok in _NON_ZO_DAYS:
            code = NL_DAY_MAP[tok]
            if code not in found:
                found.append(code)
        elif tok == "zo":
            prev_tok = tokens[idx - 1] if idx > 0 else ""
            prev2_tok = tokens[idx - 2] if idx > 1 else ""
            next_tok = tokens[idx + 1] if idx + 1 < len(tokens) else ""
            next2_tok = tokens[idx + 2] if idx + 2 < len(tokens) else ""
            in_prep = prev_tok in ("op", "komende", "aanstaande", "volgende", "naar")
            in_list_after = prev_tok in _NON_ZO_DAYS or (
                prev_tok in ("en", "of") and prev2_tok in _NON_ZO_DAYS
            )
            in_list_before = next_tok in _NON_ZO_DAYS or (
                next_tok in ("en", "of") and next2_tok in _NON_ZO_DAYS
            )
            if (in_prep or in_list_after or in_list_before) and "sun" not in found:
                found.append("sun")
    return found


def _extract_target_date(low: str, today: date) -> date:
    m_iso = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", low)
    if m_iso:
        resolved = _resolve_day_token(m_iso.group(1), today)
        if resolved:
            return resolved
    for tok in ("overmorgen", "morgen", "vandaag", *FULL_DAY_NAMES, *SHORT_SAFE_DAYS):
        if re.search(rf"\b{tok}\b", low):
            resolved = _resolve_day_token(tok, today)
            if resolved:
                return resolved
    if _ZO_PREPOSITION_RE.search(low):
        resolved = _resolve_day_token("zo", today)
        if resolved:
            return resolved
    return today


def _stated_scores(low: str) -> dict[str, int]:
    """Energy and sleep only as far as the athlete says something about them; nothing when it is a denial."""
    if re.search(r"\b(?:niet|geen)\b", low):
        return {}
    said: dict[str, int] = {}
    if re.search(r"\bmoe\b|uitgeput", low):
        said["energy"] = 2
    elif re.search(r"\bfris\b|topfit|uitgerust", low):
        said["energy"] = 5
    if re.search(r"slecht geslapen|weinig (?:slaap|geslapen)", low):
        said["sleep_quality"] = 2
    elif "goed geslapen" in low:
        said["sleep_quality"] = 5
    return said


def parse_dutch_message(text: str, today: date | None = None) -> ParsedIntent:
    today = today or date.today()
    low = text.lower().strip()

    if any(k in low for k in ("ziek", "koorts", "griep")):
        return ParsedIntent(
            "readiness",
            {"energy": 1, "soreness": 1, "sleep_quality": 2, "sick": True, "note": text[:100], "stated": _stated_scores(low)},
        )
    if (
        re.search(r"\b(?:blessure|pijn)\b", low)
        or any(k in low for k in ("steek", "scherpe pijn", "pijn aan", "knie doet pijn", "achilles", "scheenbeen"))
    ):
        return ParsedIntent(
            "readiness",
            {"energy": 3, "soreness": 3, "sleep_quality": 4, "sick": False, "note": text[:100], "stated": _stated_scores(low)},
        )
    if any(k in low for k in ("spierpijn", "stijf", "zware benen", "pijntje")):
        return ParsedIntent(
            "readiness",
            {"energy": 3, "soreness": 2, "sleep_quality": 3, "sick": False, "note": text[:100], "stated": _stated_scores(low)},
        )
    if re.search(r"\bmoe\b", low) or any(k in low for k in ("uitgeput", "slecht geslapen", "weinig slaap")):
        return ParsedIntent(
            "readiness",
            {"energy": 2, "soreness": 1, "sleep_quality": 2, "sick": False, "note": text[:100], "stated": _stated_scores(low)},
        )
    if re.search(r"\bfris\b", low) or any(k in low for k in ("topfit", "uitgerust", "goed geslapen", "voel me goed")):
        return ParsedIntent(
            "readiness",
            {"energy": 5, "soreness": 0, "sleep_quality": 5, "sick": False, "note": text[:100], "stated": _stated_scores(low)},
        )

    if any(k in low for k in ("vandaag", "wat loop ik", "welke training")) and not any(
        k in low for k in ("verplaats", "schuif", "kan niet", "sla", "min", "maar", "max", "lichter", "makkelijker", "niet")
    ):
        return ParsedIntent("show_today", {})
    if any(k in low for k in ("weekschema", "deze week", "overzicht", "planning")) and not _extract_weekdays(low):
        return ParsedIntent("show_week", {})
    if any(k in low for k in ("status", "fitness", "acwr", "blessurerisico", "vorm", "vdot")) and "pijn" not in low:
        return ParsedIntent("show_status", {})

    if "doel" in low or "wedstrijd" in low:
        goal_type = "general_fitness"
        if "halve" in low or "21" in low or "hm" in low:
            goal_type = "half_marathon"
        elif "marathon" in low or "42" in low:
            goal_type = "marathon"
        elif "10k" in low or "10 km" in low:
            goal_type = "10k"
        elif "5k" in low or "5 km" in low:
            goal_type = "5k"
        m_date = re.search(r"(\d{4}-\d{2}-\d{2})", low)
        race_d = None
        if m_date:
            try:
                race_d = date.fromisoformat(m_date.group(1))
            except ValueError:
                race_d = None
        params = {"goal_type": goal_type, "race_date": race_d}
        m_km = re.search(r"(?<![\d.,-])(\d{1,3}(?:[.,]\d)?)\s*(?:km|kilometer|k)\b", low)
        # A named (half) marathon is the goal; a km figure beside it says something else, such as what is run now
        named = re.search(r"halve|marathon|\bhm\b", low)
        if m_km and not named and 3 <= (km := float(m_km.group(1).replace(",", "."))) <= 100:
            own = Goal()
            own.set_distance(km)
            params["goal_type"] = own.goal_type
            if own.distance_km:
                params["distance_km"] = own.distance_km
        if race_d and re.search(r"\b(ook|extra|tweede|nog een)\b", low):
            params["extra"] = True  # next to the race that is already there
        return ParsedIntent("goal", params)

    m_move = re.search(
        rf"(?:verplaats|schuif|zet)\s+(?:({_DAY_TOKEN_RE})\b\s+)?(?:op\s+)?naar\s+({_DAY_TOKEN_RE}|\d{{4}}-\d{{2}}-\d{{2}})\b",
        low,
    )
    if m_move:
        src_tok = m_move.group(1) or "vandaag"
        dst_tok = m_move.group(2)
        src_d = _resolve_day_token(src_tok, today)
        dst_d = _resolve_day_token(dst_tok, today)
        if src_d and dst_d:
            if dst_d <= src_d and dst_tok in NL_DAY_MAP:
                dst_d += timedelta(days=7)
            return ParsedIntent("move", {"from_date": src_d, "to_date": dst_d})

    days_found = _extract_weekdays(low)
    if len(days_found) >= 2 and any(k in low for k in ("wil", "lopen", "dagen", "schema", "voortaan", "deze week")):
        permanent = any(k in low for k in ("voortaan", "altijd", "standaard", "elke week"))
        return ParsedIntent("set_days", {"weekdays": days_found, "permanent": permanent})

    m_min = re.search(r"\b(\d{1,3})\s*(?:minuten|minuut|min\.?)\b", low)
    if not m_min:
        m_min = re.search(r"\b(?:max(?:imaal)?|maar|hooguit|ongeveer|rond|ca\.?)\s+(\d{1,3})\s*m\b", low)
    if m_min:
        mins = int(m_min.group(1))
        if 10 <= mins <= 240:
            target_d = _extract_target_date(low, today)
            return ParsedIntent("max_minutes", {"target_date": target_d, "minutes": mins})

    if any(k in low for k in ("samenlopen", "samen lopen", "samen hardlopen", "samen rennen", "samenloop", "apart lopen")):
        target_d = _extract_target_date(low, today)
        disable = (
            "apart lopen" in low
            or any(k in low for k in ("niet samen", "geen samen", "uitzetten", "uit ", "annuleer", "stop samen", "toch niet"))
            or low.endswith(" uit")
        )
        return ParsedIntent("joint_run", {"target_date": target_d, "enabled": not disable})

    if any(k in low for k in ("kan niet", "niet lopen", "geen tijd", "sla ", "overslaan", "druk", "lukt niet", "rustdag")):
        target_d = _extract_target_date(low, today)
        return ParsedIntent("block", {"target_date": target_d, "reason": text[:80]})

    if any(k in low for k in ("lichter", "makkelijker", "rustiger", "te zwaar")):
        target_d = _extract_target_date(low, today)
        return ParsedIntent("easier", {"target_date": target_d})

    return ParsedIntent("unknown", {"text": text})
