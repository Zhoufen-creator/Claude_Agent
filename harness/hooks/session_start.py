"""`session-start`: SessionStart hook (ARCHITECTURE §7.5).

source=compact (main session only): print the status digest; Claude Code adds stdout to context (spike S5
verified stdout injection for source=startup; the owner verifies compact, see reports/OWNER-TODO.md).
Other sources: record the session row only.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from .. import status
from .record import record


def handle(conn: sqlite3.Connection, cfg: dict[str, Any], payload: dict[str, Any]) -> str | None:
    record(conn, cfg, payload)
    if payload.get("source") == "compact" and not payload.get("agent_id"):
        return status.digest(conn, cfg)
    return None
