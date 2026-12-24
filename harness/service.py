"""Logic behind the harness MCP tools (INTEGRATION §3). Pure functions over a DB connection, so tests and
the CLI call them without MCP."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import threading
from pathlib import Path
from typing import Any

from . import batch, brief, checks, db, finish, gitops, landing, owner, planbranch, resume, status, worktree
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
                new_plan: bool = False, changes: Any = None, draft: Any = None) -> dict[str, Any]:
    """A full plan, or `changes` against the latest revision of the open plan or against a refused submission
    (`draft`); never both."""
    if (plan_obj is None) == (changes is None):
        return err("invalid_request", "send either plan (a full plan) or changes (what changes in the open plan)")
    if draft is not None:
        if changes is None:
            return err("invalid_request", "draft goes with changes: send only what you fix in the refused submission")
        return planmod.submit_draft(conn, root, cfg, draft, changes)
    if changes is not None:
        if new_plan:
            return err("invalid_request", "changes revise the open plan; new_plan=true needs a full plan")
        return planmod.submit_changes(conn, root, cfg, changes)
    return planmod.submit(conn, root, cfg, plan_obj, new_plan=new_plan)


def get_status(conn: sqlite3.Connection, cfg: dict[str, Any], verbose: bool = False,
               ack: list[Any] | None = None, task_ids: list[str] | None = None) -> dict[str, Any]:
    """`ack`: ids of owner messages the orchestrator received; they become `seen` first (D-126)."""
    if ack:
        owner.ack(conn, list(ack))
    owner.check_unseen(conn, cfg)
    resume.release_unstarted(conn)
    return status.orchestrator_view(conn, cfg, verbose, task_ids)


def ask_owner(conn: sqlite3.Connection, cfg: dict[str, Any], kind: str, question: str, task_id: str | None = None,
              options: list[str] | None = None) -> dict[str, Any]:
    return owner.ask(conn, cfg, kind, question, task_id, options)


def get_task_context(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], task_id: str) -> dict[str, Any]:
    """The brief of a task for the subagent working on it: card, doc sections inlined, files to read first, notes from
    earlier attempts; for a reviewer also the check results and the writer's report (harness/brief.py)."""
    pid = planmod.current_plan_id(conn)
    if not pid:
        return err("no_plan", "no plan exists")
    t = status.task(conn, pid, task_id)
    if t is None:
        return err("unknown_task", f"{task_id} is not in plan {pid}")
    run = db.one(conn, "SELECT role FROM runs WHERE plan_id=? AND task_id=? AND ended_at IS NULL ORDER BY id DESC LIMIT 1",
                 (pid, task_id))
    role = "review" if t["effective_status"] == "reviewing" else "merge" if run and run["role"] == "merge" else "work"
    return {"task_id": task_id, "role": role, "context": brief.text(conn, root, cfg, pid, t, role)}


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
            batch.jev_alert(conn, pid, jev_err, f"Jev {jev_err.kind}: {jev_err}; fallback routing used", task_id)
    else:
        if t["effective_status"] != "awaiting_decision":
            return err("blocked", f"{task_id} is {t['effective_status']}; review is routed after the writer's checks pass")
        wrun = status.last_writer_run(conn, pid, task_id, attempt)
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
    agent = t["agent"] if role == "work" else cfg["agents"]["reviewer"]
    iso = worktree.isolation(root, cfg, card) if role == "work" else None
    note = ({"released": f"the earlier {role} dispatch of {task_id} never started a subagent; it was released"}
            if any(r["task_id"] == task_id for r in released) else {})
    return {**note,
        "decision_id": decision_id, "task_id": task_id, "role": role, "attempt": attempt,
        "model": d.model, "effort": d.effort, "source": source, "review_required": review_required,
        "signals": signals, "override_reason": d.override_reason,
        "dispatch": {
            "subagent_type": agent, "model": d.model, "effort": d.effort, **({"isolation": iso} if iso else {}),
            "prompt": brief.prompt(conn, root, cfg, pid, t, role, agent),
            "prompt_header": brief.header(task_id, role, attempt),
            "prompt_notes": resume.prompt_notes(conn, pid, task_id, attempt) if role == "work" else None,
        },
    }


# ---------------------------------------------------------------- decide_task

ACTIONS = ("accept", "retry", "recheck", "refine", "abandon")


def decide_task(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], task_id: str, action: str, reason: str,
                notes: str | None = None, owner_confirmed: bool = False) -> dict[str, Any]:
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
    if action == "recheck":
        return _recheck(conn, root, cfg, pid, t, reason, notes, owner_confirmed)
    new_status = None
    new_attempt = attempt
    landed: dict[str, Any] = {}
    if action == "accept":
        missing = []
        run = status.last_writer_run(conn, pid, task_id, attempt)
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
        # by its last run, not by the config: turning worktrees off must not strand work that is on a branch
        if run and run["isolation"] == worktree.ISOLATION:
            landed = landing.land(conn, root, cfg, pid, t)
            if "error" in landed or not landed["merge"]["landed"]:
                planmod.export(conn, root)
                return landed
        elif cfg["git"]["commit_on_accept"]:
            off = planbranch.off_branch(conn, root, cfg, pid)
            if off:
                return err("branch_changed", f"{task_id} was not accepted: {off}, then accept it again")
        new_status = "done"
    elif action == "retry":
        if st not in ("awaiting_decision", "checks_failed", landing.MERGE_FAILED):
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
        if new_attempt != attempt:  # a new attempt may use its own merge fixes
            conn.execute("UPDATE task_branches SET merge_fixes=0 WHERE plan_id=? AND task_id=?", (pid, task_id))
    planmod.export(conn, root)
    out: dict[str, Any] = {"task_id": task_id, "status": new_status, "attempt": new_attempt, **landed}
    if action == "accept" and not landed:
        title = t["title"]
        out["next"] = f'commit the work: git commit -m "{task_id}: {title}"'
    if action == "refine":
        out["next"] = "fix the card and resubmit the plan with submit_plan (new revision needs owner approval)"
    return out


def _recheck(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], pid: str, t: dict[str, Any], reason: str,
             notes: str | None, owner_confirmed: bool) -> dict[str, Any]:
    """Run the checks of a failed attempt again, with no new writer: for failures the work did not cause (another
    writer's half-finished file, a busy machine, the owner's own edit of a protected file, the report's form). The
    attempt stays the same, so the model is not escalated either."""
    task_id, attempt, failed_status = t["task_id"], t["attempt"], t["effective_status"]
    run = status.last_writer_run(conn, pid, task_id, attempt)
    if failed_status not in ("checks_failed", landing.MERGE_FAILED) or not run or run["outcome"] != "checks_failed":
        return err("blocked", f"{task_id} is {t['effective_status']}; recheck applies to an attempt whose checks failed")
    failed = (status.check_summary(conn, run["id"]) or {}).get("failed", [])
    if "docs_unchanged" in failed and not owner_confirmed:
        ev = db.one(conn, "SELECT details_json FROM evals WHERE run_id=? AND name='docs_unchanged' ORDER BY id DESC LIMIT 1",
                    (run["id"],))
        changes = json.loads(ev["details_json"] or "{}").get("changes", []) if ev else []
        return err("owner_confirmation_needed", "protected files changed during this attempt. Ask the owner whether the "
                   "changes are theirs; only after they say so, send owner_confirmed=true. Otherwise retry", changes)
    if worktree.READY_CHECK in failed:
        return err("blocked", f"no work was done on {task_id}: its worktree could not be prepared. Retry it, or ask the owner")
    try:
        work = worktree.ensure(conn, root, cfg, pid, task_id) if run["isolation"] == worktree.ISOLATION else None
    except (worktree.PrepareError, gitops.GitError, OSError) as e:
        return err("blocked", f"the worktree of {task_id} could not be made again: {e}")
    if work is not None and worktree.unresolved(conn, pid, task_id, work):
        return err("blocked", f"{task_id} still has merge conflicts; its checks cannot pass")
    results = checks.run_task_checks(root, cfg, landing.commands(conn, root, cfg, run, json.loads(t["card_json"])), conn, work=work)
    ok = all(r.passed for r in results)
    for name in ("docs_unchanged", "report_valid"):  # not run again: set aside, and the record says why
        if ok and name in failed:
            results.append(checks.CheckResult(name, True, "waived", f"set aside by recheck: {reason}",
                                              details={"owner_confirmed": owner_confirmed}))
    with db.tx(conn):
        now_status = db.one(conn, "SELECT status, attempt FROM tasks WHERE plan_id=? AND task_id=?", (pid, task_id))
        if not now_status or (now_status["status"], now_status["attempt"]) != (failed_status, attempt):
            return err("blocked", f"{task_id} changed while its checks ran; call get_status")
        for r in results:
            conn.execute("INSERT INTO evals(run_id, kind, name, passed, details_json, ts) VALUES (?,?,?,?,?,?)",
                         (run["id"], "check", r.name, int(r.passed), r.to_json(), db.now()))
        conn.execute("INSERT INTO decisions(plan_id, task_id, attempt, action, reason, ts, notes) VALUES (?,?,?,?,?,?,?)",
                     (pid, task_id, attempt, "recheck", reason, db.now(), notes))
        if ok:
            conn.execute("UPDATE runs SET outcome='checks_passed' WHERE id=?", (run["id"],))
            conn.execute("UPDATE tasks SET status='awaiting_decision', updated_at=? WHERE plan_id=? AND task_id=?",
                         (db.now(), pid, task_id))
    planmod.export(conn, root)
    if not ok:
        return {"task_id": task_id, "status": failed_status, "attempt": attempt,
                "failed": [{"check": r.name, "output": checks.tail(r.output, cfg["checks"]["feedback_lines"])}
                           for r in results if not r.passed]}
    needs_review = status.review_required(conn, pid, t) and not status.review_verdict(conn, pid, task_id, attempt)
    return {"task_id": task_id, "status": "awaiting_decision", "attempt": attempt,
            "next": f"route_task({task_id!r}, 'review')" if needs_review else "accept or retry"}


def decide_and_continue(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], task_id: str, action: str, reason: str,
                        notes: str | None = None, files: list[str] | None = None, owner_confirmed: bool = False,
                        jev: JevClient | None = None) -> dict[str, Any]:
    """`decide_task` for the orchestrator: an accepted task is committed, and the answer carries the next dispatches,
    so one call does what took five."""
    out = decide_task(conn, root, cfg, task_id, action, reason, notes, owner_confirmed)
    if "error" in out or action == "recheck":
        return out
    pid = planmod.current_plan_id(conn)
    assert pid
    if action == "accept" and "merge" not in out and cfg["git"]["commit_on_accept"]:
        t = status.task(conn, pid, task_id)
        assert t is not None
        running = {r["task_id"] for r in status.writers(status.running_runs(conn, cfg))} - {task_id}
        others = [f for o in status.tasks(conn, pid) if o["task_id"] in running
                  for f in json.loads(o["card_json"]).get("files") or []]
        out["commit"] = gitops.commit_task(root, cfg, f"{task_id}: {t['title']}",
                                           [*(json.loads(t["card_json"]).get("files") or []), *(files or [])], others)
        out.pop("next", None)
        if out["commit"].get("committed") and worktree.active(cfg):
            landing.record_alone(conn, root, cfg, pid, task_id, out["commit"]["sha"])
    out["next_batch"] = dispatch_batch(conn, root, cfg, jev)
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


def get_ready_batch(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], jev: JevClient | None = None) -> dict[str, Any]:
    """Tasks that may be routed and dispatched now (D-131). Unclear pairs go to Jev (cached per plan)."""
    resume.release_unstarted(conn)
    pid, e = _approved_plan(conn)
    if e:
        return e
    assert pid
    return batch.batch_for(conn, root, cfg, pid, jev)


_ROUTING = threading.Lock()  # MCP tools run in threads: two answers must not route the same task twice


def _unused_decision(conn: sqlite3.Connection, pid: str, t: dict[str, Any]) -> dict[str, Any] | None:
    """The decision of a routed task that was not dispatched yet. A changed card is no longer `routed`."""
    if t["effective_status"] != "routed":
        return None
    return db.one(conn, "SELECT * FROM routing_decisions WHERE plan_id=? AND task_id=? AND role='work' AND attempt=?"
                        " AND consumed_at IS NULL AND source != 'refine' ORDER BY id DESC LIMIT 1",
                  (pid, t["task_id"], t["attempt"]))


def dispatch_batch(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], jev: JevClient | None = None) -> dict[str, Any]:
    """The tasks that may start now (`get_ready_batch`), each routed, with its complete `Agent` arguments."""
    with _ROUTING:
        pid, e = _approved_plan(conn)
        if e:
            return e
        assert pid
        try:
            worktree.tidy(conn, root, cfg)
        except (gitops.GitError, OSError) as e:
            db.add_alert(conn, "warn", "worktree_kept", f"old task worktrees were not removed: {e}")
        if not planmod.tasks_open(conn, pid):
            return _finished(conn, root, cfg, pid)
        not_started = planbranch.start(conn, root, cfg, pid)
        if not_started:
            return not_started
        b = status.budget(conn, cfg, pid)
        if b["stop"]:  # the guard would deny every dispatch: do not route, say why
            return {"dispatch": [], "usage_stop": b["stop"]}
        ready = get_ready_batch(conn, root, cfg, jev)
        batch_tasks = [t for t in status.tasks(conn, pid) if t["task_id"] in ready["batch"]]
        if any(t["task_id"] in ready["merge_fixes"] or worktree.isolation(root, cfg, json.loads(t["card_json"]))
               for t in batch_tasks):
            problem = worktree.setup_problem(root, cfg, sorted({t["agent"] for t in batch_tasks}))
            if problem:
                return err("worktree_setup", problem)
        out: dict[str, Any] = {"dispatch": [], "held": ready["held"], "running": ready["running"]}
        for task_id in ready["batch"]:
            t = status.task(conn, pid, task_id)
            assert t is not None
            if task_id in ready["merge_fixes"]:
                out["dispatch"].append(_merge_fix(conn, root, cfg, pid, t))
                continue
            dec = _unused_decision(conn, pid, t)
            if dec is not None:
                needs_review = _wants_review(dec, t)
                iso = worktree.isolation(root, cfg, json.loads(t["card_json"]))
                d = {"subagent_type": t["agent"], "model": dec["final_model"], "effort": dec["final_effort"],
                     **({"isolation": iso} if iso else {}),
                     "prompt": brief.prompt(conn, root, cfg, pid, t, "work", t["agent"])}
            else:
                r = route_task(conn, root, cfg, task_id, "work", jev=jev)
                if "error" in r:
                    out.setdefault("errors", []).append({"task_id": task_id, **r["error"]})
                    continue
                if r.get("status") == "needs_refinement":
                    out.setdefault("needs_refinement", []).append(
                        {"task_id": task_id, "signals": r["signals"], "hint": r["hint"]})
                    continue
                needs_review = r["review_required"]
                d = {k: r["dispatch"][k] for k in ("subagent_type", "model", "effort", "isolation", "prompt")
                     if k in r["dispatch"]}
            out["dispatch"].append({"task_id": task_id, "review_required": needs_review, "agent": d})
        if b["warnings"]:
            out["usage_warnings"] = b["warnings"]
        return out


def _finished(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], pid: str) -> dict[str, Any]:
    """Nothing is left to dispatch: the final checks run on the plan branch (D-143). They need no usage, so a usage stop
    does not hold them back."""
    out: dict[str, Any] = {"dispatch": [], "held": [], "running": [], "plan_finished": True}
    if planbranch.open_row(conn, pid):
        out["final_checks"] = finish.run_checks(conn, root, cfg, pid)
    return out


def _merge_fix(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], pid: str, t: dict[str, Any]) -> dict[str, Any]:
    """The dispatch entry that repairs a failed merge: the same model and effort as the work it repairs (D-145)."""
    tid, attempt = t["task_id"], t["attempt"]
    dec = db.one(conn, "SELECT final_model, final_effort FROM routing_decisions WHERE plan_id=? AND task_id=? AND role='merge'"
                       " AND attempt=? AND consumed_at IS NULL ORDER BY id DESC LIMIT 1", (pid, tid, attempt))
    if dec is None:
        run = status.last_writer_run(conn, pid, tid, attempt)
        assert run is not None  # a task gets to merge_failed only through a run of this attempt
        dec = {"final_model": run["model"], "final_effort": run["effort"]}
        conn.execute("INSERT INTO routing_decisions(plan_id, task_id, role, attempt, ts, source, computed_model, computed_effort,"
                     " final_model, final_effort, review_required) VALUES (?,?,'merge',?,?,'policy',?,?,?,?,0)",
                     (pid, tid, attempt, db.now(), run["model"], run["effort"], run["model"], run["effort"]))
    return {"task_id": tid, "merge_fix": True, "review_required": False,
            "agent": {"subagent_type": t["agent"], "model": dec["final_model"], "effort": dec["final_effort"],
                      "isolation": worktree.ISOLATION, "prompt": brief.prompt(conn, root, cfg, pid, t, "merge", t["agent"])}}


def _wants_review(dec: dict[str, Any], t: dict[str, Any]) -> bool:
    return bool(dec["review_required"]) or json.loads(t["card_json"]).get("review") == "required"
