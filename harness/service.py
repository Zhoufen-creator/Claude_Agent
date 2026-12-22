"""Logic behind the harness MCP tools (INTEGRATION §3). Pure functions over a DB connection, so tests and
the CLI call them without MCP."""

from __future__ import annotations

import json
import sqlite3
import subprocess
from pathlib import Path
from typing import Any

from . import db, owner, resume, status
from . import plan as planmod
from .router import fallback, policy
from .router.jev_client import JevClient, JevError, build_state


def err(code: str, message: str, details: list[Any] | None = None) -> dict[str, Any]:
    return {"error": {"code": code, "message": message, "details": details or []}}


def _approved_plan(conn: sqlite3.Connection) -> tuple[str | None, dict[str, Any] | None]:
    pid = planmod.current_plan_id(conn)
    if not pid:
        return None, err("no_plan", "no plan exists; dispatch the planner first")
    rev = planmod.latest_revision(conn, pid)
    assert rev is not None
    if rev["status"] != planmod.APPROVED:
        hint = (f"revision {rev['revision']} was rejected: {rev['reject_reason']}; re-dispatch the planner with this reason"
                if rev["status"] == planmod.REJECTED else
                f"the owner reviews it on the dashboard (or harness plan approve {pid}); end your turn and wait")
        return None, err("plan_not_approved", f"plan {pid} revision {rev['revision']} is {rev['status']}; {hint}")
    return pid, None


# ---------------------------------------------------------------- submit_plan / get_status


def submit_plan(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], plan_obj: Any = None,
                new_plan: bool = False, changes: Any = None) -> dict[str, Any]:
    """A full plan, or `changes` against the latest revision of the open plan (never both)."""
    if (plan_obj is None) == (changes is None):
        return err("invalid_request", "send either plan (a full plan) or changes (what changes in the open plan)")
    if changes is not None:
        if new_plan:
            return err("invalid_request", "changes revise the open plan; new_plan=true needs a full plan")
        return planmod.submit_changes(conn, root, cfg, changes)
    return planmod.submit(conn, root, cfg, plan_obj, new_plan=new_plan)


def get_status(conn: sqlite3.Connection, cfg: dict[str, Any], verbose: bool = False,
               ack: list[Any] | None = None) -> dict[str, Any]:
    """`ack`: ids of owner messages the orchestrator received; they become `seen` first (D-126)."""
    if ack:
        owner.ack(conn, list(ack))
    owner.check_unseen(conn, cfg)
    resume.release_unstarted(conn)
    return status.get_status(conn, cfg, verbose)


def ask_owner(conn: sqlite3.Connection, cfg: dict[str, Any], kind: str, question: str, task_id: str | None = None,
              options: list[str] | None = None) -> dict[str, Any]:
    return owner.ask(conn, cfg, kind, question, task_id, options)


def get_task_context(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], task_id: str) -> dict[str, Any]:
    """The `## Context` section of a task card (doc sections inlined, files to read first), for workers and
    reviewers whose prompt has none: the guard no longer adds it when `dispatch.inject_context` is false,
    because auto mode refuses an Agent call whose prompt a hook changed (ARCHITECTURE §8.3)."""
    from . import context as ctx

    pid = planmod.current_plan_id(conn)
    if not pid:
        return err("no_plan", "no plan exists")
    t = status.task(conn, pid, task_id)
    if t is None:
        return err("unknown_task", f"{task_id} is not in plan {pid}")
    card = json.loads(t["card_json"])
    return {"task_id": task_id, "context": ctx.section(root, cfg, card.get("context"))}


# ---------------------------------------------------------------- route_task


def _signals_dict(sig: policy.Signals | None) -> dict[str, Any] | None:
    if sig is None:
        return None
    return {"complexity": sig.complexity, "complexity_confidence": sig.complexity_confidence, "risk": sig.risk,
            "risk_confidence": sig.risk_confidence, "well_specified": sig.well_specified}


def _refine_hint(sig: policy.Signals | None) -> str:
    return ("Make the card concrete: name the files or components to change, write testable acceptance criteria, "
            "and settle any open design choice (or ask the owner) before routing again.")


def compute_work_decision(cfg: dict[str, Any], card: dict[str, Any], attempt: int, previous_failure: str | None,
                          override: policy.Override | None, jev: JevClient | None = None
                          ) -> tuple[policy.Decision, str, dict[str, Any] | None, int | None, Any, JevError | None]:
    """Ask Jev (if enabled) and apply the policy. Returns (decision, source, raw answers, latency, usage, jev error)."""
    jev_err: JevError | None = None
    sig = None
    answers = latency = usage = None
    if cfg["jev"]["enabled"]:
        client = jev or JevClient(cfg)
        try:
            res = client.ask(build_state(card, attempt, previous_failure, cfg["jev"]["max_state_chars"],
                                         cfg["jev"]["min_text_chars"]))
            sig, latency, usage = res.signals, res.latency_ms, res.usage
            answers = {"question_set": cfg["jev"]["question_set"], "model": res.model, "answers": res.answers,
                       "signals": _signals_dict(sig)}
        except JevError as e:
            jev_err = e
            answers = {"error": e.kind, "message": str(e), "raw": e.raw}
    source = "jev" if sig is not None else "fallback"
    base = None if sig is not None else fallback.base(card.get("agent", "implementer"), cfg)
    decision = policy.decide_work(sig, card, attempt, cfg, override, base)
    return decision, source, answers, latency, usage, jev_err


def _refresh_repomap(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any]) -> None:
    """Keep .harness/repomap.md current (D-129). Best effort: a failure never blocks routing."""
    from . import repomap

    try:
        repomap.ensure(root, cfg)
    except (OSError, subprocess.SubprocessError) as e:
        db.add_alert(conn, "warn", "repomap_failed", f"{repomap.REL_PATH} not updated: {type(e).__name__}: {e}")


def route_task(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], task_id: str, role: str,
               override: dict[str, Any] | None = None, jev: JevClient | None = None) -> dict[str, Any]:
    if role not in ("work", "review"):
        return err("invalid_role", "role must be 'work' or 'review'")
    # routing the same task and role again means the earlier Agent call came back: if it never started a
    # subagent (refused after the guard allowed it), release that run so the task can be dispatched again
    released = resume.release_unstarted(conn, task_id, role)
    pid, e = _approved_plan(conn)
    if e:
        return e
    assert pid
    t = status.task(conn, pid, task_id)
    if t is None:
        return err("unknown_task", f"{task_id} is not in plan {pid}")
    card = json.loads(t["card_json"])
    attempt = t["attempt"]
    _refresh_repomap(conn, root, cfg)
    ov = None
    if override:
        ov = policy.Override(str(override.get("model", "")), str(override.get("effort", "")), str(override.get("reason", "")))

    if role == "work":
        if t["effective_status"] not in ("ready", "routed"):
            return err("blocked", f"{task_id} is {t['effective_status']}; only ready tasks can be routed for work")
        prev = db.one(conn, "SELECT notes, reason FROM decisions WHERE plan_id=? AND task_id=? AND action='retry'"
                            " ORDER BY id DESC LIMIT 1", (pid, task_id)) if attempt > 1 else None
        previous_failure = (prev["notes"] or prev["reason"]) if prev else None
        d, source, answers, latency, usage, jev_err = compute_work_decision(cfg, card, attempt, previous_failure, ov, jev)
        if jev_err is not None:
            db.add_alert(conn, "warn", f"jev_{jev_err.kind}", f"Jev {jev_err.kind}: {jev_err}; fallback routing used", task_id)
    else:
        if t["effective_status"] != "awaiting_decision":
            return err("blocked", f"{task_id} is {t['effective_status']}; review is routed after the writer's checks pass")
        wrun = status.last_run(conn, pid, task_id, "work", attempt)
        if not wrun or wrun["outcome"] != "checks_passed":
            return err("blocked", f"{task_id} attempt {attempt} has no run with passing checks to review")
        d = policy.decide_review(wrun["model"], card, cfg, ov)
        source, answers, latency, usage = "policy", None, None, None

    if d.status == "blocked":
        return err("blocked", d.message)
    if d.status == "override_rejected":
        return err("override_rejected", d.message,
                   [{"computed": {"model": d.computed_model, "effort": d.computed_effort}}])
    signals = (answers or {}).get("signals")
    with db.tx(conn):
        if d.status == "needs_refinement":
            conn.execute(
                "INSERT INTO routing_decisions(plan_id, task_id, role, attempt, ts, source, jev_answers_json, computed_model,"
                " computed_effort, final_model, final_effort, review_required, jev_latency_ms, jev_usage_json, consumed_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (pid, task_id, role, attempt, db.now(), "refine", json.dumps(answers), "none", "none", "none", "none", 0,
                 latency, json.dumps(usage) if usage else None, db.now()))
            conn.execute("UPDATE tasks SET status='needs_refinement', updated_at=? WHERE plan_id=? AND task_id=?",
                         (db.now(), pid, task_id))
            return {"status": "needs_refinement", "task_id": task_id, "signals": signals, "hint": _refine_hint(None)}
        cur = conn.execute(
            "INSERT INTO routing_decisions(plan_id, task_id, role, attempt, ts, source, jev_answers_json, computed_model,"
            " computed_effort, final_model, final_effort, override_reason, review_required, jev_latency_ms, jev_usage_json)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (pid, task_id, role, attempt, db.now(), source, json.dumps(answers) if answers else None, d.computed_model,
             d.computed_effort, d.model, d.effort, d.override_reason, int(d.review_required), latency,
             json.dumps(usage) if usage else None))
        decision_id = cur.lastrowid
        if role == "work":
            conn.execute("UPDATE tasks SET status='routed', updated_at=? WHERE plan_id=? AND task_id=?",
                         (db.now(), pid, task_id))
    review_required = d.review_required if role == "work" else False
    if role == "work" and card.get("review") == "required":
        review_required = True
    note = ({"released": f"the earlier {role} dispatch of {task_id} never started a subagent; it was released"}
            if any(r["task_id"] == task_id for r in released) else {})
    return {**note,
        "decision_id": decision_id, "task_id": task_id, "role": role, "attempt": attempt,
        "model": d.model, "effort": d.effort, "source": source, "review_required": review_required,
        "signals": signals, "override_reason": d.override_reason,
        "dispatch": {
            "subagent_type": t["agent"] if role == "work" else cfg["agents"]["reviewer"],
            "model": d.model, "effort": d.effort,
            "prompt_header": f"TASK_ID: {task_id}\nROLE: {role}\nATTEMPT: {attempt}",
            "prompt_notes": resume.prompt_notes(conn, pid, task_id, attempt) if role == "work" else None,
        },
    }


# ---------------------------------------------------------------- decide_task

ACTIONS = ("accept", "retry", "refine", "abandon")


def decide_task(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], task_id: str, action: str, reason: str,
                notes: str | None = None) -> dict[str, Any]:
    if action not in ACTIONS:
        return err("invalid_action", f"action must be one of {ACTIONS}")
    if not reason or not reason.strip():
        return err("invalid_reason", "give a reason for the decision")
    pid, e = _approved_plan(conn)
    if e:
        return e
    assert pid
    t = status.task(conn, pid, task_id)
    if t is None:
        return err("unknown_task", f"{task_id} is not in plan {pid}")
    st, attempt = t["effective_status"], t["attempt"]
    if st in ("done", "abandoned"):
        return err("blocked", f"{task_id} is already {st}")
    if st in ("running", "reviewing"):
        return err("blocked", f"{task_id} is {st}; wait for the subagent to finish")
    new_status = None
    new_attempt = attempt
    if action == "accept":
        missing = []
        run = status.last_run(conn, pid, task_id, "work", attempt)
        if not run or run["outcome"] != "checks_passed":
            missing.append(f"checks have not passed for attempt {attempt}")
        if status.review_required(conn, pid, t):
            v = status.review_verdict(conn, pid, task_id, attempt)
            if not v:
                missing.append("a required review has not been submitted (route_task role=review, dispatch reviewer)")
            elif v["verdict"] != "pass":
                missing.append("the review verdict is fail")
        if missing:
            return err("not_acceptable", f"{task_id} cannot be accepted", missing)
        new_status = "done"
    elif action == "retry":
        if st not in ("awaiting_decision", "checks_failed"):
            return err("blocked", f"{task_id} is {st}; retry applies after a finished attempt")
        if attempt + 1 > cfg["routing"]["max_attempts"]:
            return err("blocked", f"{task_id} reached max_attempts ({cfg['routing']['max_attempts']}); refine it with the "
                                  "planner (structural replan), abandon it, or ask the owner")
        new_status, new_attempt = "pending", attempt + 1
    elif action == "refine":
        new_status = "needs_refinement"
    else:
        new_status = "abandoned"
    with db.tx(conn):
        conn.execute("INSERT INTO decisions(plan_id, task_id, attempt, action, reason, ts, notes) VALUES (?,?,?,?,?,?,?)",
                     (pid, task_id, attempt, action, reason, db.now(), notes))
        conn.execute("UPDATE tasks SET status=?, attempt=?, updated_at=? WHERE plan_id=? AND task_id=?",
                     (new_status, new_attempt, db.now(), pid, task_id))
    planmod.export(conn, root)
    out: dict[str, Any] = {"task_id": task_id, "status": new_status, "attempt": new_attempt}
    if action == "accept":
        title = t["title"]
        out["next"] = f'commit the work: git commit -m "{task_id}: {title}"'
    if action == "refine":
        out["next"] = "fix the card and resubmit the plan with submit_plan (new revision needs owner approval)"
    return out


# ---------------------------------------------------------------- submit_review


def submit_review(conn: sqlite3.Connection, cfg: dict[str, Any], task_id: str, attempt: int, verdict: str,
                  criteria: list[dict[str, Any]], notes: str | None = None) -> dict[str, Any]:
    if verdict not in ("pass", "fail"):
        return err("invalid_review", "verdict must be 'pass' or 'fail'")
    pid = planmod.current_plan_id(conn)
    if not pid:
        return err("no_plan", "no plan exists")
    t = status.task(conn, pid, task_id)
    if t is None:
        return err("unknown_task", f"{task_id} is not in plan {pid}")
    card = json.loads(t["card_json"])
    n = len(card.get("acceptance_criteria", []))
    problems = []
    if not isinstance(criteria, list) or not all(
            isinstance(c, dict) and isinstance(c.get("index"), int) and not isinstance(c.get("index"), bool)
            for c in criteria):
        return err("invalid_review", "review rejected",
                   ["criteria must be a list of {index, met, evidence} objects with an integer index"])
    idx = sorted(c["index"] for c in criteria)
    if n and idx == list(range(1, n + 1)):
        # numbered from 1 (a common slip): exactly 1..n cannot also be a 0-based list, so read it as 0..n-1
        criteria = [{**c, "index": c["index"] - 1} for c in criteria]
        idx = [i - 1 for i in idx]
    if idx != list(range(n)):
        problems.append(f"give exactly one entry per acceptance criterion, indexes 0..{n - 1}")
    for c in criteria:
        if not isinstance(c, dict) or not isinstance(c.get("met"), bool) or not str(c.get("evidence", "")).strip():
            problems.append("each criterion needs index, met (true/false) and evidence (file:line, test name, output)")
            break
    all_met = all(c.get("met") for c in criteria if isinstance(c, dict))
    if verdict == "pass" and not all_met:
        problems.append("verdict must be 'fail' when any criterion is not met")
    if verdict == "fail" and all_met and not problems:
        problems.append("verdict 'fail' needs at least one criterion with met=false")
    if problems:
        return err("invalid_review", "review rejected", problems)
    run = db.one(conn, "SELECT * FROM runs WHERE plan_id=? AND task_id=? AND role='review' AND attempt=?"
                       " ORDER BY (ended_at IS NULL) DESC, id DESC LIMIT 1", (pid, task_id, attempt))
    if run is None:
        return err("no_review_run", f"no reviewer run is recorded for {task_id} attempt {attempt}")
    with db.tx(conn):
        for c in sorted(criteria, key=lambda c: int(c["index"])):
            conn.execute("INSERT INTO evals(run_id, kind, name, passed, details_json, ts) VALUES (?,?,?,?,?,?)",
                         (run["id"], "review", f"criterion {c['index']}", int(bool(c["met"])),
                          json.dumps({"criterion": card["acceptance_criteria"][int(c["index"])], "evidence": c["evidence"]}),
                          db.now()))
        conn.execute("INSERT INTO evals(run_id, kind, name, passed, details_json, ts) VALUES (?,?,?,?,?,?)",
                     (run["id"], "review", "verdict", int(verdict == "pass"),
                      json.dumps({"criteria": criteria, "notes": notes}), db.now()))
        conn.execute("UPDATE runs SET outcome='reviewed' WHERE id=?", (run["id"],))
    return {"ok": True}


def get_ready_batch(conn: sqlite3.Connection, cfg: dict[str, Any], jev: JevClient | None = None) -> dict[str, Any]:
    """Tasks that may be routed and dispatched now (D-128). Unclear pairs go to Jev (cached per plan)."""
    from . import batch

    resume.release_unstarted(conn)
    pid, e = _approved_plan(conn)
    if e:
        return e
    assert pid
    return batch.batch_for(conn, cfg, pid, jev)
