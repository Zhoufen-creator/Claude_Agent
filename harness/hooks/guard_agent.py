"""`guard-agent`: PreToolUse hook on the Agent tool. Synchronous, fail closed (ARCHITECTURE §7.1).

Rules run in order; the first failure denies the dispatch with a reason that states the exact fix.
No network calls; one SQLite transaction.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from .. import batch, brief, db, landing, planbranch, resume, status, worktree
from .. import context as ctx
from .. import plan as planmod
from .. import platform as plat
from .header import HEADER_FORMAT, parse_header

OK_STATUS = {"work": ("ready", "routed"), "review": ("awaiting_decision",), "merge": (landing.MERGE_FAILED,)}


def deny(reason: str) -> dict[str, Any]:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": f"[harness guard] {reason}"}}


def _related_running(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], pid: str, task_id: str,
                     writers: list[dict[str, Any]]) -> str | None:
    """A writer may not start while a related writer runs (D-131). Never asks Jev: an unchecked unclear pair is related."""
    others = [w["task_id"] for w in writers if w["task_id"] != task_id]
    if not others:
        return None
    _rows, cards, deps = batch.plan_cards(conn, pid)
    alone = worktree.alone(root, cfg, {tid: cards[tid] for tid in (task_id, *others) if tid in cards})
    for other in others:
        related, why = batch.relation(conn, cfg, pid, task_id, other, cards, deps, allow_ask=False, alone=alone)
        if related:
            return (f"{task_id} is related to running {other} ({why}): dispatch it after {other} is done. "
                    "Call get_ready_batch and dispatch only its batch.")
    return None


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
                "summary and ask the owner in the terminal whether to continue. The owner lifts the limit with the button "
                "on the dashboard Board (or `harness usage allow` in another terminal); dispatches are then allowed "
                "again until that window resets.")
    return None


def _snapshot(root: Path, cfg: dict[str, Any]) -> str:
    return json.dumps(plat.snapshot_protected(root, cfg["protect"]["paths"], cfg["protect"].get("snapshot_exclude", [])))


def respond(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any] | None:
    """The hook's answer: a deny; for an allowed work or review dispatch, the prompt with the `## Context` section
    added through `updatedInput` (D-129, ARCHITECTURE §7.1 "On pass"); None for an allowed free agent.

    No `permissionDecision` with `updatedInput`: the M8 build check showed Claude Code applies it without one, and
    the normal permission flow (deny rules included) then judges the updated input (reports/M8-report.md).
    """
    out = evaluate(conn, root, cfg, payload)
    if out is not None:
        return out
    ti = dict(payload.get("tool_input") or {})
    if (ti.get("subagent_type") or "") in cfg["agents"]["free"]:
        return None  # free agents get no Context section
    if not cfg["dispatch"].get("inject_context", True):
        return None  # owner turned off prompt rewriting: auto mode refuses an `updatedInput` changed after approval
    prompt = ti.get("prompt") or ""
    try:
        task_id, role = parse_header(prompt)
        pid = planmod.current_plan_id(conn)
        t = status.task(conn, pid, task_id) if pid and task_id else None
        card = json.loads(t["card_json"]) if t else {}
        if t and pid and role and brief.CARD_HEADING.lower() not in prompt.lower():
            # a header-only prompt: give it the whole brief, and drop the line that says to fetch it
            kept = "\n".join(line for line in prompt.splitlines() if brief.TOOL not in line).rstrip()
            ti["prompt"] = kept + "\n\n" + brief.text(conn, root, cfg, pid, t, role)
        else:
            ti["prompt"] = ctx.insert(prompt, ctx.section(root, cfg, card.get("context")))
    except Exception as e:  # noqa: BLE001 — the dispatch is already recorded as allowed; send it without context
        db.add_alert(conn, "warn", "context_failed", f"Context section not added: {type(e).__name__}: {e}")
        return None
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "updatedInput": ti}}


def evaluate(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any] | None:
    """Rules 1-10: return a deny response, or None when the dispatch passes (and is recorded as dispatched)."""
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

    # an earlier dispatch refused after this guard allowed it left a run that will never start: undo it first
    resume.release_unstarted(conn)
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
        readers = [r for r in status.running_runs(conn, cfg) if r["role"] not in status.WRITER_ROLES]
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
    ok_status = OK_STATUS[role]
    if st not in ok_status:
        if resume.has_unstarted(conn, task_id, role):
            again = "get_ready_batch" if role == "merge" else f"route_task({task_id!r}, {role!r})"
            return deny(f"{task_id} is {st}, but its earlier {role} dispatch has not started a subagent. If Claude Code "
                        f"refused that Agent call, call {again} again: it releases a dispatch "
                        "that never started. Then dispatch with the new decision.")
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
        first = "get_ready_batch" if role == "merge" else f"route_task({task_id!r}, role={role!r})"
        return deny(f"no unused routing decision for {task_id} (role={role}, attempt {t['attempt']}): call {first} first.")

    # 7. subagent type
    writer = role in status.WRITER_ROLES
    expected = t["agent"] if writer else cfg["agents"]["reviewer"]
    if sub != expected:
        return deny(f"{task_id} ({role}) must be dispatched with subagent_type={expected!r}, not {sub!r}.")

    # 8. model and effort
    if model != dec["final_model"] or effort != dec["final_effort"]:
        return deny(f"route_task decided model={dec['final_model']!r}, effort={dec['final_effort']!r} for {task_id}; "
                    f"dispatch with exactly those values (got model={model!r}, effort={effort!r}). To go higher, call "
                    "route_task again with an override and a reason.")
    # a merge fix is always about a branch, whatever the card or the config say by now
    want_iso = (worktree.ISOLATION if role == "merge" else worktree.isolation(root, cfg, card)) if writer else None
    got_iso = ti.get("isolation") or None
    if got_iso != want_iso:
        if want_iso:
            return deny(f"{task_id} works in its own git worktree: dispatch it with isolation={want_iso!r}, as in the "
                        "dispatch entry of get_ready_batch.")
        return deny(f"{task_id} ({role}) runs in the project folder: dispatch it without isolation (got {got_iso!r}).")
    if want_iso:
        problem = worktree.setup_problem(root, cfg, [t["agent"]])
        if problem:
            return deny(problem)
    if writer and cfg["git"]["plan_branch"]:
        if planbranch.open_row(conn, pid) is None:
            return deny(f"the branch of plan {pid} has not been made yet: call get_ready_batch first.")
        off = planbranch.off_branch(conn, root, cfg, pid)
        if off:
            return deny(off + ".")

    # 9. concurrency
    running = status.running_runs(conn, cfg)
    if writer:
        writers = status.writers(running)
        cap, why = status.writer_cap(conn, cfg)
        if len(writers) >= cap:
            return deny(f"{len(writers)} writer subagent(s) running ({why}):"
                        f" wait for {', '.join(str(w['task_id']) for w in writers)} to finish.")
        clash = _related_running(conn, root, cfg, pid, task_id, writers)
        if clash:
            return deny(clash)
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
        if writer:
            # re-check under the write lock: a parallel guard may have opened a writer run meanwhile
            writers = status.writers(status.running_runs(conn, cfg))
            if len(writers) >= cap:
                conn.execute("UPDATE routing_decisions SET consumed_at=NULL WHERE id=?", (dec["id"],))
                return deny(f"{len(writers)} writer subagent(s) running ({why}): wait for one to finish.")
            clash = _related_running(conn, root, cfg, pid, task_id, writers)
            if clash:
                conn.execute("UPDATE routing_decisions SET consumed_at=NULL WHERE id=?", (dec["id"],))
                return deny(clash)
        conn.execute(
            "INSERT INTO runs(plan_id, task_id, role, attempt, decision_id, session_id, tool_use_id, agent_type, model,"
            " effort, started_at, outcome, protected_snapshot, isolation) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (pid, task_id, role, t["attempt"], dec["id"], session, tool_use_id, sub, model, effort, db.now(),
             "dispatched", snap, want_iso))
        conn.execute("UPDATE tasks SET status=?, updated_at=? WHERE plan_id=? AND task_id=?",
                     ("running" if writer else "reviewing", db.now(), pid, task_id))
    return None
