"""Resume after an interrupted session (D-124, ARCHITECTURE §5.2, §7.5).

Subagents live inside the Claude Code process. When the orchestrator's session starts again, every run left open
by the previous process is marked `interrupted` and its task is moved so the plan can continue.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from . import db, status
from . import plan as planmod

INTERRUPTED = "interrupted"
OPEN_RUN = ("dispatched", "running")
RESET_SOURCES = ("startup", "resume")
ORCHESTRATOR = "orchestrator"

# Contract text from ARCHITECTURE §5.2 step 4, returned as route_task's dispatch.prompt_notes.
PROMPT_NOTE = ("The previous run of this attempt was interrupted before it finished. Files may be half-changed: "
               "start with `git status` and `git diff`, then finish or redo the work.")


def is_orchestrator_start(payload: dict[str, Any]) -> bool:
    """Only the main session started with `--agent orchestrator` resets runs; plain `claude` sessions never do."""
    return (payload.get("source") in RESET_SOURCES and payload.get("agent_type") == ORCHESTRATOR
            and not payload.get("agent_id"))


def reset_interrupted(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Mark every open run `interrupted` and move its task, in one transaction. Returns the tasks moved."""
    moved: list[dict[str, Any]] = []
    with db.tx(conn):
        runs = db.rows(conn, "SELECT id, plan_id, task_id, role, attempt FROM runs WHERE ended_at IS NULL AND outcome IN"
                             f" ({','.join('?' * len(OPEN_RUN))}) ORDER BY id", OPEN_RUN)
        ts = db.now()
        for r in runs:
            conn.execute("UPDATE runs SET outcome=?, ended_at=? WHERE id=?", (INTERRUPTED, ts, r["id"]))
            if r["role"] not in ("work", "review") or not r["task_id"] or not r["plan_id"]:
                continue  # free agents (planner, Explore): the run outcome is all that changes
            t = db.one(conn, "SELECT status, attempt FROM tasks WHERE plan_id=? AND task_id=?", (r["plan_id"], r["task_id"]))
            if t is None:
                continue
            # Only move a task that is still in the state this run put it in; same attempt (not a failed attempt).
            # A writer's task is stored as `pending`, like a retry: its dependencies are done, so it derives `ready`.
            if r["role"] == "work" and t["status"] == "running":
                stored, new = "pending", "ready"
            elif r["role"] == "review" and t["status"] == "reviewing":
                stored = new = "awaiting_decision"
            else:
                continue
            conn.execute("UPDATE tasks SET status=?, updated_at=? WHERE plan_id=? AND task_id=?",
                         (stored, ts, r["plan_id"], r["task_id"]))
            who = "writer" if r["role"] == "work" else "reviewer"
            conn.execute("INSERT INTO alerts(ts, level, kind, task_id, message) VALUES (?,?,?,?,?)",
                         (ts, "warn", "run_interrupted", r["task_id"],
                          f"{r['task_id']} attempt {t['attempt']}: the {who} run was interrupted by a closed session; "
                          f"task moved back to {new}"))
            moved.append({"task_id": r["task_id"], "role": r["role"], "attempt": t["attempt"], "status": new})
    return moved


def prompt_notes(conn: sqlite3.Connection, plan_id: str, task_id: str, attempt: int) -> str | None:
    """The note for the next work dispatch when the latest writer run of this attempt was interrupted."""
    last = db.one(conn, "SELECT outcome FROM runs WHERE plan_id=? AND task_id=? AND role='work' AND attempt=?"
                        " ORDER BY id DESC LIMIT 1", (plan_id, task_id, attempt))
    return PROMPT_NOTE if last and last["outcome"] == INTERRUPTED else None


def plan_in_progress(conn: sqlite3.Connection) -> str | None:
    """The current plan id when it has open tasks or its latest revision awaits approval."""
    pid = planmod.current_plan_id(conn)
    if not pid:
        return None
    rev = planmod.latest_revision(conn, pid)
    if planmod.plan_open(conn, pid) or (rev is not None and rev["status"] == planmod.PROPOSED):
        return pid
    return None


def startup_text(conn: sqlite3.Connection, cfg: dict[str, Any], moved: list[dict[str, Any]]) -> str | None:
    """Digest printed at an orchestrator start when a plan is in progress (§7.5), or when owner messages are not
    acknowledged yet (FR-CHAN-2); None otherwise."""
    pid = plan_in_progress(conn)
    if not pid:
        try:
            pending_owner = status.owner_lines(conn)
        except sqlite3.OperationalError:
            pending_owner = []
        if not pending_owner:
            return None
        return "\n".join(["[harness] The owner sent messages from the dashboard: act on them, then call get_status "
                          "with ack."] + pending_owner)
    first = (f"[harness] Plan {pid} is in progress: call get_status and continue it; do not dispatch the planner "
             "unless the owner gives a new goal.")
    lines = [first]
    if moved:
        lines.append("Interrupted runs reset: " + ", ".join(
            f"{m['task_id']} ({'writer' if m['role'] == 'work' else 'reviewer'}, attempt {m['attempt']}) -> {m['status']}"
            for m in moved))
    lines.append(status.digest(conn, cfg, header=False))
    return "\n".join(lines)
