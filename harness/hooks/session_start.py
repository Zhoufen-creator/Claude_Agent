"""`session-start`: SessionStart hook (ARCHITECTURE §7.5).

- source=compact (main session only): print the status digest; Claude Code adds stdout to context.
- source=startup/resume of the orchestrator (`agent_type` = orchestrator, no `agent_id`): reset interrupted runs
  (D-124, §5.2), then print the startup digest when a plan is in progress (spike S5 verified stdout injection).
- Every main session also registers the project for the all-projects dashboard (best effort).
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from .. import registry, resume, status
from .record import record


def handle(conn: sqlite3.Connection, cfg: dict[str, Any], payload: dict[str, Any], root: Path | None = None) -> str | None:
    record(conn, cfg, payload)
    if root is not None and not payload.get("agent_id"):
        registry.try_register(root, cfg)  # the all-projects dashboard lists every project that runs a session
    if payload.get("source") == "compact" and not payload.get("agent_id"):
        return status.digest(conn, cfg)
    if resume.is_orchestrator_start(payload):
        moved = resume.reset_interrupted(conn)
        return resume.startup_text(conn, cfg, moved)
    return None
