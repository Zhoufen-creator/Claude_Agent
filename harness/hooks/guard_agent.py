"""`guard-agent`: PreToolUse hook on the Agent tool. Synchronous, fail closed (ARCHITECTURE §7.1).

Rules run in order; the first failure denies the dispatch with a reason that states the exact fix.
No network calls; one SQLite transaction.
"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any

from .. import db, status
from .. import plan as planmod
from .. import platform as plat

HEADER_TASK = re.compile(r"^TASK_ID:\s*(T-\d{3})\s*$")
HEADER_ROLE = re.compile(r"^ROLE:\s*(work|review)\s*$")
HEADER_FORMAT = "TASK_ID: T-xxx\nROLE: work|review\nATTEMPT: n"


def parse_header(prompt: str) -> tuple[str | None, str | None]:
    """TASK_ID and ROLE must be the first two non-empty lines of the prompt."""
    lines = [ln.strip() for ln in (prompt or "").splitlines() if ln.strip()]
    task = role = None
    if lines:
        m = HEADER_TASK.match(lines[0])
        task = m.group(1) if m else None
    if len(lines) > 1:
        m = HEADER_ROLE.match(lines[1])
        role = m.group(1) if m else None
    return task, role


def deny(reason: str) -> dict[str, Any]:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": f"[harness guard] {reason}"}}


def _budget_reason(conn: sqlite3.Connection, cfg: dict[str, Any], plan_id: str | None) -> str | None:
    b = status.budget(conn, cfg, plan_id)
    if b["stale"] and cfg["budget"]["mode"] == "subscription":
        # allowed, but visible (FR-BUD-3)
        recent = db.one(conn, "SELECT ts FROM alerts WHERE kind='usage_stale' ORDER BY id DESC LIMIT 1")
        if not recent or (db.age_s(recent["ts"]) or 0) > cfg["budget"]["stale_after_s"]:
            db.add_alert(conn, "warn", "usage_stale", "usage data missing or older than budget.stale_after_s; "
                                                      "token cap budget.plan_tokens_fallback applies")
    if b["stop"]:
        return (f"usage limit reached: {b['stop']}. Do not dispatch more subagents: finish running tasks, write the "
                "summary and ask the owner how to continue.")
    return None


def _snapshot(root: Path, cfg: dict[str, Any]) -> str:
    return json.dumps(plat.snapshot_protected(root, cfg["protect"]["paths"], cfg["protect"].get("snapshot_exclude", [])))


def evaluate(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any] | None:
    """Return a deny response, or None to allow (normal permission flow continues)."""
    ti = payload.get("tool_input") or {}
    sub = ti.get("subagent_type") or ""
    model = (ti.get("model") or "").lower() or None
    effort = (ti.get("effort") or "").lower() or None
    prompt = ti.get("prompt") or ""
    session = payload.get("session_id") or "unknown"
    tool_use_id = payload.get("tool_use_id")
    limits = cfg["limits"]

    # 1. nested dispatch
    if payload.get("agent_id"):
        return deny("nested dispatch is not allowed: only the orchestrator (main session) dispatches subagents. "
                    "Finish your own task and report back instead.")

    pid = planmod.current_plan_id(conn)
    free = cfg["agents"]["free"]

    # 2. free agents (planner, Explore)
    if sub in free:
        want = free[sub]
        if model != want["model"] or effort != want["effort"]:
            return deny(f"{sub} is a free agent with fixed routing: dispatch it with model={want['model']!r} and "
                        f"effort={want['effort']!r} (got model={model!r}, effort={effort!r}).")
        reason = _budget_reason(conn, cfg, pid)
        if reason:
            return deny(reason)
        readers = [r for r in status.running_runs(conn, cfg) if r["role"] != "work"]
        if len(readers) >= limits["max_parallel_readers"]:
            return deny(f"{len(readers)} read-only subagents are running (max_parallel_readers="
                        f"{limits['max_parallel_readers']}); wait for one to finish.")
        with db.tx(conn):
            conn.execute("INSERT INTO runs(plan_id, role, session_id, tool_use_id, agent_type, model, effort, started_at,"
                         " outcome) VALUES (?,?,?,?,?,?,?,?,?)",
                         (pid, "free", session, tool_use_id, sub, model, effort, db.now(), "dispatched"))
        return None

    # 2a. plan approval
    if not pid:
        return deny("there is no plan yet. Dispatch the planner first (subagent_type='planner', prompt starting "
                    "'ROLE: plan'), then ask the owner to approve the plan.")
    rev = planmod.latest_revision(conn, pid)
    assert rev is not None
    if rev["status"] != planmod.APPROVED:
        if rev["status"] == planmod.REJECTED:
            return deny(f"plan {pid} revision {rev['revision']} was rejected ({rev['reject_reason']}); re-dispatch the "
                        "planner with the owner's reason and wait for approval.")
        return deny(f"plan {pid} revision {rev['revision']} awaits owner approval; ask the owner to run "
                    f"`harness plan approve {pid}` and wait until get_status shows it approved.")

    # 3. header
    task_id, role = parse_header(prompt)
    if not task_id or not role:
        return deny("the prompt must start with these header lines:\n" + HEADER_FORMAT +
                    "\nUse the dispatch.prompt_header returned by route_task.")

    # 4. task status
    t = status.task(conn, pid, task_id)
    if t is None:
        return deny(f"{task_id} is not a task of plan {pid}; check get_status.")
    st = t["effective_status"]
    ok_status = ("ready", "routed") if role == "work" else ("awaiting_decision",)
    if st not in ok_status:
        return deny(f"{task_id} is {st}; a {role} dispatch needs status {' or '.join(ok_status)}.")

    # 5. dependencies
    card = json.loads(t["card_json"])
    deps = card.get("depends_on", []) or []
    if deps:
        done = {r["task_id"] for r in db.rows(conn, "SELECT task_id FROM tasks WHERE plan_id=? AND status='done'", (pid,))}
        missing = [d for d in deps if d not in done]
        if missing:
            return deny(f"{task_id} depends on unfinished tasks: {', '.join(missing)}. Finish those first.")

    # 6. unused routing decision
    dec = db.one(conn, "SELECT * FROM routing_decisions WHERE plan_id=? AND task_id=? AND role=? AND attempt=?"
                       " AND consumed_at IS NULL AND source != 'refine' ORDER BY id DESC LIMIT 1",
                 (pid, task_id, role, t["attempt"]))
    if dec is None:
        return deny(f"no unused routing decision for {task_id} (role={role}, attempt {t['attempt']}): "
                    f"call route_task({task_id!r}, role={role!r}) first.")

    # 7. subagent type
    expected = t["agent"] if role == "work" else cfg["agents"]["reviewer"]
    if sub != expected:
        return deny(f"{task_id} ({role}) must be dispatched with subagent_type={expected!r}, not {sub!r}.")

    # 8. model and effort
    if model != dec["final_model"] or effort != dec["final_effort"]:
        return deny(f"route_task decided model={dec['final_model']!r}, effort={dec['final_effort']!r} for {task_id}; "
                    f"dispatch with exactly those values (got model={model!r}, effort={effort!r}). To go higher, call "
                    "route_task again with an override and a reason.")

    # 9. concurrency
    running = status.running_runs(conn, cfg)
    if role == "work":
        writers = [r for r in running if r["role"] == "work"]
        if len(writers) >= limits["max_parallel_writers"]:
            return deny(f"{len(writers)} writer subagent(s) running (max_parallel_writers={limits['max_parallel_writers']}):"
                        f" wait for {', '.join(str(w['task_id']) for w in writers)} to finish.")
    else:
        readers = [r for r in running if r["role"] != "work"]
        if len(readers) >= limits["max_parallel_readers"]:
            return deny(f"{len(readers)} read-only subagents running (max_parallel_readers={limits['max_parallel_readers']}):"
                        " wait for one to finish.")

    # 10. budget
    reason = _budget_reason(conn, cfg, pid)
    if reason:
        return deny(reason)

    # pass: consume the decision, open a run, move the task on
    snap = _snapshot(root, cfg) if role == "work" else None
    with db.tx(conn):
        # parallel Agent calls run parallel guard processes: only one of them may consume the decision
        cur = conn.execute("UPDATE routing_decisions SET consumed_at=? WHERE id=? AND consumed_at IS NULL",
                           (db.now(), dec["id"]))
        if cur.rowcount != 1:
            return deny(f"the routing decision for {task_id} ({role}) was just used by another dispatch; "
                        "dispatch each task once and check get_status.")
        if role == "work":
            # re-check under the write lock: a parallel guard may have opened a writer run meanwhile
            writers = [r for r in status.running_runs(conn, cfg) if r["role"] == "work"]
            if len(writers) >= limits["max_parallel_writers"]:
                conn.execute("UPDATE routing_decisions SET consumed_at=NULL WHERE id=?", (dec["id"],))
                return deny(f"{len(writers)} writer subagent(s) running (max_parallel_writers="
                            f"{limits['max_parallel_writers']}): wait for one to finish.")
        conn.execute(
            "INSERT INTO runs(plan_id, task_id, role, attempt, decision_id, session_id, tool_use_id, agent_type, model,"
            " effort, started_at, outcome, protected_snapshot) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (pid, task_id, role, t["attempt"], dec["id"], session, tool_use_id, sub, model, effort, db.now(),
             "dispatched", snap))
        conn.execute("UPDATE tasks SET status=?, updated_at=? WHERE plan_id=? AND task_id=?",
                     ("running" if role == "work" else "reviewing", db.now(), pid, task_id))
    return None
