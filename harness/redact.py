"""Secret redaction shared by everything that sends or stores free text (NFR-2).

Used for task-card text sent to Jev and for hook payloads stored in the events table, so an API key typed
into a Bash command or printed by a tool never lands in the request or in `.harness/harness.db`.
"""

from __future__ import annotations

import re
from typing import Any

MARK = "[REDACTED]"

_SECRET_PATTERNS = [
    re.compile(r"sk-[A-Za-z0-9_\-]{16,}"),
    re.compile(r"apikey_[A-Za-z0-9_\-]{16,}"),  # TypeSafe keys
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._\-]{16,}"),
    re.compile(r"gsk_[A-Za-z0-9]{16,}"),  # Groq keys
    re.compile(r"AIza[A-Za-z0-9_\-]{30,}"),  # Google API keys, older form
    re.compile(r"\bAQ\.[A-Za-z0-9_\-]{20,}"),  # Google API keys, newer form
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"xox[abpr]-[A-Za-z0-9\-]{10,}"),
    re.compile(r"(?m)\b([A-Z][A-Z0-9_]{2,}(?:KEY|TOKEN|SECRET|PASSWORD|PASS))\s*=\s*\S+"),
    re.compile(r"(?i)\bsetx\s+\S+\s+\S+"),  # Windows: setx NAME "value"
]


def redact(text: str) -> str:
    for pat in _SECRET_PATTERNS:
        text = pat.sub(MARK, text)
    return text


def redact_obj(obj: Any) -> Any:
    """Redact every string inside a JSON-like value; keys and structure stay intact, so the result still
    serialises to valid JSON."""
    if isinstance(obj, str):
        return redact(obj)
    if isinstance(obj, dict):
        return {k: redact_obj(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [redact_obj(v) for v in obj]
    return obj
