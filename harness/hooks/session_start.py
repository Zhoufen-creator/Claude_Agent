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

from .. import db, registry, resume, status, worktree
from .record import record


def _tidy(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any]) -> None:
    """Keep the work of interrupted writers on their task branches and remove their worktrees (§5.2 step 5). A problem
    here never costs the orchestrator its digest."""
    try:
        worktree.tidy(conn, root, cfg, cfg["worktree"]["tidy_timeout_s"])
    except (worktree.GitError, OSError) as e:
        db.add_alert(conn, "warn", "worktree_kept", f"old task worktrees were not removed: {e}")


def handle(conn: sqlite3.Connection, cfg: dict[str, Any], payload: dict[str, Any], root: Path | None = None) -> str | None:
    record(conn, cfg, payload)
    if root is not None and not payload.get("agent_id"):
        registry.try_register(root, cfg)  # the all-projects dashboard lists every project that runs a session
    if payload.get("source") == "compact" and not payload.get("agent_id"):
        return status.digest(conn, cfg)
    if resume.is_orchestrator_start(payload):
        moved = resume.reset_interrupted(conn)
        if root is not None:
            _tidy(conn, root, cfg)
        return resume.startup_text(conn, cfg, moved)
    return None
