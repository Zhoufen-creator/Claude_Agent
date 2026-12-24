"""`subagent-stop`: SubagentStop hook. Usage extraction, checks and fix rounds (ARCHITECTURE §7.4).

Returning {"decision": "block", "reason": ...} keeps the subagent working in the same context (verified in
spike S5); the reason is what the subagent reads.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from .. import checks, db, gitops, landing, worktree
from .. import platform as plat
from .correlate import find_run
from .record import record


def _store_usage(conn: sqlite3.Connection, run_id: int, payload: dict[str, Any]) -> None:
    t = plat.subagent_transcript(payload)
    usage = plat.transcript_usage(t) if t and t.exists() else None
    if usage:
        conn.execute("UPDATE runs SET input_tokens=?, output_tokens=?, cache_read_tokens=?, cache_write_tokens=? WHERE id=?",
                     (usage["input_tokens"], usage["output_tokens"], usage["cache_read_tokens"],
                      usage["cache_write_tokens"], run_id))


def _finish(conn: sqlite3.Connection, run_id: int, outcome: str) -> None:
    conn.execute("UPDATE runs SET ended_at=?, outcome=? WHERE id=?", (db.now(), outcome, run_id))


def _set_task(conn: sqlite3.Connection, run: dict[str, Any], st: str) -> None:
    conn.execute("UPDATE tasks SET status=?, updated_at=? WHERE plan_id=? AND task_id=?",
                 (st, db.now(), run["plan_id"], run["task_id"]))


def _end_writer(conn: sqlite3.Connection, run: dict[str, Any], outcome: str, st: str) -> None:
    _finish(conn, run["id"], outcome)
    _set_task(conn, run, st)
    if run["role"] == "merge":  # counted here: an interrupted merge fix is not used up
        conn.execute("UPDATE task_branches SET merge_fixes=merge_fixes+1 WHERE plan_id=? AND task_id=?",
                     (run["plan_id"], run["task_id"]))


def handle(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any] | None:
    record(conn, cfg, payload)
    with db.tx(conn):
        run = find_run(conn, payload)
        if run is None:
            t = plat.subagent_transcript(payload)
            # Claude Code's own helper agents (e.g. auto mode's permission checks) stop with the session's agent
            # type and leave no transcript: they are not subagents anyone dispatched, so they are not reported
            if payload.get("agent_id") and t is not None and t.exists():
                db.add_alert(conn, "warn", "uncorrelated_subagent",
                             f"subagent {payload.get('agent_id')} ({payload.get('agent_type')}) stopped with no matching "
                             "dispatch; its usage is not attributed to a task")
            return None
        if run.get("ended_at"):
            # a resumed subagent stops again after its run was closed: re-running checks here could move a task
            # that was already decided (done, retried) back to awaiting_decision
            db.add_alert(conn, "warn", "run_already_ended",
                         f"subagent {payload.get('agent_id')} stopped again after its run for {run['task_id']} ended; "
                         "this stop was not checked", run["task_id"])
            return None
        _store_usage(conn, run["id"], payload)
        if run["role"] == "free":
            _finish(conn, run["id"], "completed")
            return None
        if run["role"] == "review":
            reviewed = run["outcome"] == "reviewed"
            fresh = db.one(conn, "SELECT fix_rounds FROM runs WHERE id=?", (run["id"],))
            sent_back = fresh["fix_rounds"] if fresh else 0
            if not reviewed and sent_back < cfg["checks"]["review_reminders"]:
                # e.g. submit_review returned an error (criteria numbered from 1) and the reviewer stopped anyway
                conn.execute("UPDATE runs SET fix_rounds=? WHERE id=?", (sent_back + 1, run["id"]))
                return {"decision": "block", "reason": (
                    f"[harness] No verdict is recorded for {run['task_id']} attempt {run['attempt']}: submit_review "
                    "was not called or returned an error. Call submit_review(task_id, attempt, verdict, criteria=["
                    "{index, met, evidence}]) with one entry per acceptance criterion, index counted from 0, "
                    "then finish.")}
            _finish(conn, run["id"], "reviewed" if reviewed else "error")
            _set_task(conn, run, "awaiting_decision")
            if not reviewed:
                db.add_alert(conn, "warn", "review_missing",
                             f"reviewer for {run['task_id']} stopped without calling submit_review", run["task_id"])
            return None

    # writer: run checks outside the transaction (they can take minutes)
    card_row = db.one(conn, "SELECT card_json FROM tasks WHERE plan_id=? AND task_id=?", (run["plan_id"], run["task_id"]))
    card = json.loads(card_row["card_json"]) if card_row else {}
    c = cfg["checks"]
    save_report(root, run, payload, conn)
    results: list[checks.CheckResult] = []
    docs = checks.docs_unchanged(root, run.get("protected_snapshot"), cfg)
    results.append(docs)
    work = Path(run["worktree"]) if run["worktree"] else root
    if run["isolation"] == worktree.ISOLATION and not run["worktree"]:
        results.append(_no_worktree(conn, run))
    else:
        results.append(checks.report_valid(root, cfg, run["task_id"], run["attempt"], run["role"]))
        if work != root:
            results += _conflicts_left(conn, run, work)
        if docs.passed and all(r.name != RESOLVED for r in results):
            results.extend(checks.run_task_checks(root, cfg, landing.commands(conn, root, cfg, run, card), conn, work=work))
    failed = [r for r in results if not r.passed]
    hopeless = not docs.passed or any(r.name == worktree.READY_CHECK and r.status == "error" for r in failed)
    if work != root and (not failed or hopeless or run["fix_rounds"] >= c["max_fix_rounds"]):
        _save_work(conn, root, cfg, run)

    failed_status = landing.MERGE_FAILED if run["role"] == "merge" else "checks_failed"
    with db.tx(conn):
        for r in results:
            conn.execute("INSERT INTO evals(run_id, kind, name, passed, details_json, ts) VALUES (?,?,?,?,?,?)",
                         (run["id"], "check", r.name, int(r.passed), r.to_json(), db.now()))
        fresh = db.one(conn, "SELECT fix_rounds FROM runs WHERE id=?", (run["id"],))
        fix_round = fresh["fix_rounds"] if fresh else 0
        if not failed:
            _end_writer(conn, run, "checks_passed", "awaiting_decision")
            worktree.set_failure(conn, run["plan_id"], run["task_id"], None)
            return None
        if not docs.passed:
            # protected-path violation: never retried by fix rounds
            _end_writer(conn, run, "checks_failed", failed_status)
            db.add_alert(conn, "error", "protected_path_violation", f"{run['task_id']}: {docs.output}", run["task_id"])
            return None
        if fix_round < c["max_fix_rounds"] and not hopeless:
            conn.execute("UPDATE runs SET fix_rounds=? WHERE id=?", (fix_round + 1, run["id"]))
            return {"decision": "block", "reason": _feedback(failed, fix_round + 1, c)}
        _end_writer(conn, run, "checks_failed", failed_status)
        if run["role"] == "merge" and not worktree.unresolved(conn, run["plan_id"], run["task_id"], work):
            worktree.set_failure(conn, run["plan_id"], run["task_id"], worktree.CHECKS, landing.failures(failed, cfg))
        if not hopeless:  # else the reason has its own alert
            db.add_alert(conn, "warn", failed_status,
                         f"{run['task_id']} attempt {run['attempt']}: "
                         f"{'merge fix: ' if run['role'] == 'merge' else ''}checks still failing after {c['max_fix_rounds']} fix "
                         f"rounds ({', '.join(r.name for r in failed)})", run["task_id"])
        return None


RESOLVED = "merge_resolved"


def _no_worktree(conn: sqlite3.Connection, run: dict[str, Any]) -> checks.CheckResult:
    """A writer whose worktree was never tied to its task: preparing it failed (the harness says why; no fix round helps),
    or it never asked for its task."""
    ev = db.one(conn, "SELECT details_json FROM evals WHERE run_id=? AND name=? ORDER BY id DESC LIMIT 1",
                (run["id"], worktree.READY_CHECK))
    if ev:
        return checks.CheckResult(worktree.READY_CHECK, False, "error", json.loads(ev["details_json"])["output"])
    return checks.CheckResult(worktree.READY_CHECK, False, "failed",
                              f"You did not call mcp__harness__get_task_context(\"{run['task_id']}\"), so your folder is not "
                              "on the task's branch and nothing can be checked. Call it now, compare your work with the "
                              "task it returns, and finish again.")


def _conflicts_left(conn: sqlite3.Connection, run: dict[str, Any], work: Path) -> list[checks.CheckResult]:
    """A failed result while files that were in conflict still hold conflict markers; nothing when all are resolved."""
    left = worktree.unresolved(conn, run["plan_id"], run["task_id"], work)
    if not left:
        return []
    return [checks.CheckResult(RESOLVED, False, "failed", "conflict markers are left in: " + ", ".join(left)
                               + ". Resolve them, keeping what both sides want.")]


def _save_work(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], run: dict[str, Any]) -> None:
    """Commit the writer's work to its task branch. A problem does not undo the run: accepting the task tries again."""
    try:
        worktree.save(conn, root, cfg, run["plan_id"], run["task_id"])
    except (gitops.GitError, OSError) as e:
        db.add_alert(conn, "error", "work_not_committed", f"{run['task_id']}: its changes could not be committed to its "
                                                          f"branch: {e}", run["task_id"])


def recorded_handback(conn: sqlite3.Connection | None, agent_id: str | None) -> str | None:
    """The hand-back message when a SubagentHandback call is this agent's newest recorded tool event.

    The record hook sees the call before Claude Code writes it to the transcript, so this works when the transcript
    is not flushed yet at SubagentStop (seen with T-009 on 2026-12-09).
    """
    if conn is None or not agent_id:
        return None
    ev = db.one(conn, "SELECT tool_name, payload_json FROM events WHERE agent_id=? AND hook_event IN"
                      " ('PreToolUse', 'PostToolUse') ORDER BY id DESC LIMIT 1", (agent_id,))
    if not ev or ev["tool_name"] != plat.HANDBACK_TOOL:
        return None
    try:
        ti = json.loads(ev["payload_json"]).get("tool_input") or {}
    except (ValueError, AttributeError):
        return None
    msg = ti.get("message") if isinstance(ti, dict) else None
    return msg if isinstance(msg, str) and msg.strip() else None


def save_report(root: Path, run: dict[str, Any], payload: dict[str, Any],
                conn: sqlite3.Connection | None = None) -> None:
    """Save the writer's final reply (`last_assistant_message`) as its report (D-011, FR-CTX-1).

    Claude Code rejects subagents writing report files, so the final reply is the report and the hook stores it.
    Each stop overwrites the file, so the reply after the last fix round wins. Only writer runs are saved: a
    reviewer shares the task/attempt path and would overwrite the report it judged.
    """
    path = checks.report_path(root, run["task_id"], run["attempt"], run["role"])
    msg = payload.get("last_assistant_message")
    t = plat.subagent_transcript(payload)
    handback = plat.final_handback(t) if t and t.exists() else None
    if not handback and (not isinstance(msg, str) or not msg.strip()):
        handback = recorded_handback(conn, payload.get("agent_id"))
    if handback:
        # the report went to the caller through the hand-back tool, and that was the last thing the subagent did:
        # it wins over any short reply text the stop payload carries
        msg = handback
    elif not isinstance(msg, str) or not msg.strip():
        # the stop payload has no reply (the final turn was a tool call): use the newest assistant text in the
        # transcript; if there is none, drop the earlier report so an old one cannot pass this stop's check
        msg = plat.last_assistant_text(t) if t and t.exists() else None
    if not isinstance(msg, str) or not msg.strip():
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    header = f"<!-- {run['task_id']} attempt {run['attempt']} · {run['agent_type']} · {run['model']}/{run['effort']} -->\n"
    path.write_text(header + msg.strip() + "\n", encoding="utf-8")


def _feedback(failed: list[checks.CheckResult], round_no: int, c: dict[str, Any]) -> str:
    parts = [f"[harness checks] {len(failed)} check(s) failed (fix round {round_no} of {c['max_fix_rounds']}). "
             "Fix the problems below, update your report, then finish again."]
    for r in failed:
        parts.append(f"\n## {r.name} — {r.status}\n{checks.tail(r.output, c['feedback_lines'])}")
    return "\n".join(parts)
