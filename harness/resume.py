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
WHO = {"work": "writer", "merge": "merge fix", "review": "reviewer"}

# Contract text from ARCHITECTURE §5.2 step 4, returned as route_task's dispatch.prompt_notes.
PROMPT_NOTE = ("The previous run of this attempt was interrupted before it finished. Files may be half-changed: "
               "start with `git status` and `git diff`, then finish or redo the work.")
PROMPT_NOTE_BRANCH = ("The previous run of this attempt was interrupted before it finished. What it changed is committed on "
                      "the task's branch (see Work folder) and may be half-done: look at it, then finish or redo the work.")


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
            if r["role"] == "free" or not r["task_id"] or not r["plan_id"]:
                continue  # free agents (planner, Explore): the run outcome is all that changes
            t = db.one(conn, "SELECT status, attempt FROM tasks WHERE plan_id=? AND task_id=?", (r["plan_id"], r["task_id"]))
            if t is None:
                continue
            # Only move a task that is still in the state this run put it in; same attempt (not a failed attempt).
            # A writer's task is stored as `pending`, like a retry: its dependencies are done, so it derives `ready`.
            if r["role"] == "work" and t["status"] == "running":
                stored, new = "pending", "ready"
            elif r["role"] == "merge" and t["status"] == "running":
                stored = new = "merge_failed"
            elif r["role"] == "review" and t["status"] == "reviewing":
                stored = new = "awaiting_decision"
            else:
                continue
            conn.execute("UPDATE tasks SET status=?, updated_at=? WHERE plan_id=? AND task_id=?",
                         (stored, ts, r["plan_id"], r["task_id"]))
            who = WHO[r["role"]]
            conn.execute("INSERT INTO alerts(ts, level, kind, task_id, message) VALUES (?,?,?,?,?)",
                         (ts, "warn", "run_interrupted", r["task_id"],
                          f"{r['task_id']} attempt {t['attempt']}: the {who} run was interrupted by a closed session; "
                          f"task moved back to {new}"))
            moved.append({"task_id": r["task_id"], "role": r["role"], "attempt": t["attempt"], "status": new})
    return moved


def prompt_notes(conn: sqlite3.Connection, plan_id: str, task_id: str, attempt: int) -> str | None:
    """The note for a work dispatch when the writer run before it, in this attempt, was interrupted. The open run (the
    subagent asking for its brief) and dispatches that never started are not the run before it."""
    last = db.one(conn, "SELECT outcome, worktree FROM runs WHERE plan_id=? AND task_id=? AND role='work' AND attempt=?"
                        " AND ended_at IS NOT NULL AND outcome != ? ORDER BY id DESC LIMIT 1",
                  (plan_id, task_id, attempt, NOT_STARTED))
    if not last or last["outcome"] != INTERRUPTED:
        return None
    return PROMPT_NOTE_BRANCH if last["worktree"] else PROMPT_NOTE


def plan_in_progress(conn: sqlite3.Connection) -> str | None:
    """The current plan id when it has open tasks or its latest revision awaits approval."""
    pid = planmod.current_plan_id(conn)
    if not pid:
        return None
    rev = planmod.latest_revision(conn, pid)
    if planmod.plan_open(conn, pid) or (rev is not None and rev["status"] == planmod.PROPOSED):
        return pid
    if db.one(conn, "SELECT 1 AS x FROM plan_branches WHERE plan_id=? AND closed_at IS NULL AND final_passed IS NULL", (pid,)):
        return pid  # the session closed between the last task and the final checks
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
            f"{m['task_id']} ({WHO[m['role']]}, attempt {m['attempt']}) -> {m['status']}"
            for m in moved))
    lines.append(status.digest(conn, cfg, header=False))
    return "\n".join(lines)


# ---------------------------------------------------------------- dispatches that never started

NOT_STARTED = "not_started"


def _unstarted(conn: sqlite3.Connection) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Open runs the guard opened whose subagent may never have started: (certain, maybe).

    A refused Agent call (auto mode, a deny rule, the owner saying no) leaves a `dispatched` run with no agent,
    because Claude Code sends no hook event after the PreToolUse that refused it. A started one has a
    SubagentStart of its agent type in its session, and its PostToolUse(Agent) pairs it by tool_use_id. Per
    session and agent type, the starts no run has claimed are counted against the open runs: none at all means
    every open run of that group never started (`certain`); fewer starts than runs means some did not, but not
    which (`maybe`): only the orchestrator knows which call came back refused."""
    runs = db.rows(conn, "SELECT * FROM runs WHERE ended_at IS NULL AND outcome='dispatched' AND agent_id IS NULL"
                         " ORDER BY started_at, id")
    if not runs:
        return [], []
    since = runs[0]["started_at"]
    launched = {e["tool_use_id"] for e in db.rows(conn, "SELECT tool_use_id FROM events WHERE hook_event='PostToolUse'"
                                                        " AND tool_name='Agent' AND ts >= ?", (since,))}
    runs = [r for r in runs if not (r["tool_use_id"] and r["tool_use_id"] in launched)]
    claimed = {r["agent_id"] for r in db.rows(conn, "SELECT agent_id FROM runs WHERE agent_id IS NOT NULL")}
    starts = [s for s in db.rows(conn, "SELECT ts, session_id, agent_id, agent_type FROM events WHERE"
                                       " hook_event='SubagentStart' AND ts >= ?", (since,))
              if s["agent_id"] and s["agent_id"] not in claimed]
    certain: list[dict[str, Any]] = []
    maybe: list[dict[str, Any]] = []
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for r in runs:
        groups.setdefault((r["session_id"], r["agent_type"]), []).append(r)
    for (session, atype), group in groups.items():
        first = group[0]["started_at"]
        n = len({s["agent_id"] for s in starts if s["session_id"] == session and s["agent_type"] == atype
                 and s["ts"] >= first})
        if n == 0:
            certain += group
        elif n < len(group):
            maybe += group
    return certain, maybe


def _turn_ended(conn: sqlite3.Connection, run: dict[str, Any]) -> bool:
    """The orchestrator's turn that made the Agent call has ended (Stop): every tool call of it is resolved, so
    a subagent that has not started by now never will. `>=`: timestamps have milliseconds, so a turn that ends at
    once carries the run's own timestamp (D-142); the Stop of the turn before is always older than that."""
    return db.one(conn, "SELECT 1 AS x FROM events WHERE hook_event='Stop' AND agent_id IS NULL AND session_id=?"
                        " AND ts >= ? LIMIT 1", (run["session_id"], run["started_at"])) is not None


def release_unstarted(conn: sqlite3.Connection, task_id: str | None = None, role: str | None = None) -> list[dict[str, Any]]:
    """Close the guard's runs whose Agent call never started a subagent and undo what the guard did: the run
    becomes `not_started`, its routing decision can be used again, and the task goes back to `routed` (work) or
    `awaiting_decision` (review).

    A run is released when its orchestrator turn has ended and it certainly never started, or (with `task_id`
    and `role`) when the orchestrator routes that same task and role again: it does that only after the Agent
    call's result came back, so it also settles which run of an ambiguous group was the refused one.
    Returns what was released."""
    out: list[dict[str, Any]] = []
    with db.tx(conn):
        certain, maybe = _unstarted(conn)
        for r in certain + maybe:
            asked = task_id is not None and r["task_id"] == task_id and r["role"] == role
            if not (asked or (r in certain and _turn_ended(conn, r))):
                continue
            ts = db.now()
            conn.execute("UPDATE runs SET outcome=?, ended_at=? WHERE id=?", (NOT_STARTED, ts, r["id"]))
            if r["decision_id"]:
                conn.execute("UPDATE routing_decisions SET consumed_at=NULL WHERE id=?", (r["decision_id"],))
            if r["role"] == "free" or not r["task_id"] or not r["plan_id"]:
                out.append({"task_id": None, "role": r["role"], "agent_type": r["agent_type"]})
                continue
            t = db.one(conn, "SELECT status FROM tasks WHERE plan_id=? AND task_id=?", (r["plan_id"], r["task_id"]))
            moved = None
            if r["role"] == "work" and t and t["status"] == "running":
                moved = "routed"
            elif r["role"] == "merge" and t and t["status"] == "running":
                moved = "merge_failed"
            elif r["role"] == "review" and t and t["status"] == "reviewing":
                moved = "awaiting_decision"
            if moved:
                conn.execute("UPDATE tasks SET status=?, updated_at=? WHERE plan_id=? AND task_id=?",
                             (moved, ts, r["plan_id"], r["task_id"]))
            who = WHO[r["role"]]
            now_status = moved or (t["status"] if t else "unchanged")
            conn.execute("INSERT INTO alerts(ts, level, kind, task_id, message) VALUES (?,?,?,?,?)",
                         (ts, "warn", "dispatch_not_started", r["task_id"],
                          f"{r['task_id']}: the {who} dispatch never started a subagent (the Agent call was refused "
                          f"after the harness guard allowed it, e.g. by auto mode); task is {now_status} again, "
                          "dispatch it again"))
            out.append({"task_id": r["task_id"], "role": r["role"], "status": moved})
    return out


def has_unstarted(conn: sqlite3.Connection, task_id: str, role: str) -> bool:
    certain, maybe = _unstarted(conn)
    return any(r["task_id"] == task_id and r["role"] == role for r in certain + maybe)
