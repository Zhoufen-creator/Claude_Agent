"""Per-agent fallback table used when Jev is disabled or unavailable (ARCHITECTURE §6.3)."""

from __future__ import annotations

from typing import Any


def base(agent: str, cfg: dict[str, Any]) -> tuple[str, str]:
    table = cfg["routing"]["fallback"]
    entry = table.get(agent)
    if entry is None:
        # an agent without its own entry uses the implementer's (the general-purpose writer)
        entry = table.get("implementer") or next(iter(table.values()))
    return entry["model"], entry["effort"]
