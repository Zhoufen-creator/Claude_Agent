"""Agent calls the guard allowed but Claude Code then refused (auto mode, a deny rule, the owner saying no):
the run must not stay `dispatched` and the task must not stay running/reviewing (Chines-learning-app, T-013).
Also: Context without rewriting the Agent call, and reviewer verdicts that failed on the first try."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from harness import db, resume, service
from harness.hooks.subagent_stop import handle as stop_handle
from tests.conftest import agent_payload, card, load_payload, make_plan, submit_and_approve
from tests.test_flow import run_hook

SESSION = load_payload("pre_agent")["session_id"]


def prompt(task_id: str, role: str = "work") -> str:
    return f"TASK_ID: {task_id}\nROLE: {role}\nATTEMPT: 1\n\n## Task card\n..."


def guard(project: Path, task_id: str, d: dict[str, Any], role: str = "work", tool_use_id: str = "toolu_a") -> Any:
    p = agent_payload(prompt(task_id, role), subagent_type=d["dispatch"]["subagent_type"], model=d["model"],
                      effort=d["effort"], cwd=str(project), tool_use_id=tool_use_id)
    return run_hook("guard-agent", p)


def turn_ends(project: Path) -> None:
    p = load_payload("stop")
    p.update(cwd=str(project), session_id=SESSION)
    run_hook("record", p)


def subagent_starts(project: Path, agent_id: str, agent_type: str = "implementer") -> None:
    p = load_payload("subagent_start")
    p.update(cwd=str(project), agent_id=agent_id, agent_type=agent_type, session_id=SESSION)
    run_hook("subagent-start", p)


def task_status(conn, task_id: str) -> str:  # type: ignore[no-untyped-def]
    return str(db.one(conn, "SELECT status FROM tasks WHERE task_id=?", (task_id,))["status"])


def last_run(conn, task_id: str) -> dict[str, Any]:  # type: ignore[no-untyped-def]
    r = db.one(conn, "SELECT * FROM runs WHERE task_id=? ORDER BY id DESC LIMIT 1", (task_id,))
    assert r
    return r


def test_refused_dispatch_is_released_when_the_turn_ends(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    submit_and_approve(conn, project, cfg, make_plan(card("T-001")))
    d = service.route_task(conn, project, cfg, "T-001", "work")
    assert guard(project, "T-001", d) is None  # allowed, and the Agent call is not rewritten (inject_context off)
    assert task_status(conn, "T-001") == "running"
    # Claude Code refuses the call: no SubagentStart, no PostToolUse. The orchestrator's turn then ends.
    turn_ends(project)
    run = last_run(conn, "T-001")
    assert (run["outcome"], run["ended_at"] is not None) == ("not_started", True)
    assert task_status(conn, "T-001") == "routed"
    assert db.one(conn, "SELECT consumed_at FROM routing_decisions WHERE id=?", (d["decision_id"],))["consumed_at"] is None
    alert = db.one(conn, "SELECT message FROM alerts WHERE kind='dispatch_not_started'")
    assert alert and "T-001" in alert["message"]
    # the same routing decision dispatches again, and this time the subagent starts
    assert guard(project, "T-001", d, tool_use_id="toolu_b") is None
    subagent_starts(project, "agent-1")
    turn_ends(project)
    run = last_run(conn, "T-001")
    assert (run["outcome"], run["agent_id"], task_status(conn, "T-001")) == ("running", "agent-1", "running")


def test_started_dispatch_is_kept(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    submit_and_approve(conn, project, cfg, make_plan(card("T-001")))
    d = service.route_task(conn, project, cfg, "T-001", "work")
    guard(project, "T-001", d)
    subagent_starts(project, "agent-1")
    turn_ends(project)
    assert resume.release_unstarted(conn) == [] and task_status(conn, "T-001") == "running"


def test_rerouting_releases_before_the_turn_ends(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    submit_and_approve(conn, project, cfg, make_plan(card("T-001")))
    d = service.route_task(conn, project, cfg, "T-001", "work")
    guard(project, "T-001", d)
    # the orchestrator tries again in the same turn: the guard explains what to do
    again = guard(project, "T-001", d, tool_use_id="toolu_b")
    reason = again["hookSpecificOutput"]["permissionDecisionReason"]
    assert "has not started a subagent" in reason and "route_task('T-001', 'work')" in reason
    d2 = service.route_task(conn, project, cfg, "T-001", "work")
    assert "error" not in d2 and "never started" in d2["released"]
    assert guard(project, "T-001", d2, tool_use_id="toolu_c") is None


def test_refused_review_goes_back_to_awaiting_decision(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    pid = submit_and_approve(conn, project, cfg, make_plan(card("T-001", review="required")))
    with db.tx(conn):
        conn.execute("UPDATE tasks SET status='awaiting_decision' WHERE task_id='T-001'")
        conn.execute("INSERT INTO runs(plan_id, task_id, role, attempt, session_id, started_at, ended_at, outcome, model,"
                     " effort) VALUES (?, 'T-001', 'work', 1, 's', ?, ?, 'checks_passed', 'sonnet', 'medium')",
                     (pid, db.now(), db.now()))
    d = service.route_task(conn, project, cfg, "T-001", "review")
    assert guard(project, "T-001", d, role="review") is None and task_status(conn, "T-001") == "reviewing"
    turn_ends(project)
    assert task_status(conn, "T-001") == "awaiting_decision"
    assert guard(project, "T-001", d, role="review", tool_use_id="toolu_b") is None  # dispatched again


def _open_run(conn, pid: str, task_id: str, tool_use_id: str, ts: str) -> None:  # type: ignore[no-untyped-def]
    conn.execute("INSERT INTO runs(plan_id, task_id, role, attempt, session_id, tool_use_id, agent_type, started_at,"
                 " outcome) VALUES (?,?, 'work', 1, ?, ?, 'implementer', ?, 'dispatched')",
                 (pid, task_id, SESSION, tool_use_id, ts))
    conn.execute("UPDATE tasks SET status='running' WHERE task_id=?", (task_id,))


def test_two_dispatches_one_start_releases_only_the_one_named(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    """Two implementers in one turn, one started: which one is unknown from the hooks (SubagentStart carries no
    tool_use_id), so the turn's end releases neither; routing one of them again names the refused one."""
    pid = submit_and_approve(conn, project, cfg, make_plan(card("T-001"), card("T-002")))
    with db.tx(conn):
        _open_run(conn, pid, "T-001", "toolu_1", "2026-12-20T10:00:00.000+00:00")
        _open_run(conn, pid, "T-002", "toolu_2", "2026-12-20T10:00:01.000+00:00")
        conn.execute("INSERT INTO events(ts, session_id, agent_id, agent_type, hook_event) VALUES"
                     " ('2026-12-20T10:00:30.000+00:00', ?, 'agent-x', 'implementer', 'SubagentStart')", (SESSION,))
        conn.execute("INSERT INTO events(ts, session_id, hook_event) VALUES ('2026-12-20T10:01:00.000+00:00', ?, 'Stop')",
                     (SESSION,))
    assert resume.release_unstarted(conn) == []
    assert resume.has_unstarted(conn, "T-002", "work")
    out = resume.release_unstarted(conn, "T-002", "work")
    assert out == [{"task_id": "T-002", "role": "work", "status": "routed"}]
    assert task_status(conn, "T-001") == "running"


def test_a_turn_ending_in_the_same_millisecond_releases_the_dispatch(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    pid = submit_and_approve(conn, project, cfg, make_plan(card("T-001")))
    at = "2026-12-20T10:00:00.000+00:00"
    with db.tx(conn):
        _open_run(conn, pid, "T-001", "toolu_1", at)
        conn.execute("INSERT INTO events(ts, session_id, hook_event) VALUES (?, ?, 'Stop')", (at, SESSION))
    assert resume.release_unstarted(conn) == [{"task_id": "T-001", "role": "work", "status": "routed"}]


def test_launched_dispatch_counts_as_started(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    pid = submit_and_approve(conn, project, cfg, make_plan(card("T-001")))
    with db.tx(conn):
        _open_run(conn, pid, "T-001", "toolu_1", "2026-12-20T10:00:00.000+00:00")
        conn.execute("INSERT INTO events(ts, session_id, hook_event, tool_name, tool_use_id) VALUES"
                     " ('2026-12-20T10:00:05.000+00:00', ?, 'PostToolUse', 'Agent', 'toolu_1')", (SESSION,))
        conn.execute("INSERT INTO events(ts, session_id, hook_event) VALUES ('2026-12-20T10:01:00.000+00:00', ?, 'Stop')",
                     (SESSION,))
    assert resume.release_unstarted(conn) == [] and task_status(conn, "T-001") == "running"


# ---------------------------------------------------------------- Context without rewriting the Agent call


def test_get_task_context(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    (project / "docs" / "SPEC.md").write_text("# Spec\n\n## 1. Counting\n\nCount words and lines.\n", encoding="utf-8")
    submit_and_approve(conn, project, cfg, make_plan(card("T-001", context=["docs/SPEC.md §1"])))
    out = service.get_task_context(conn, project, cfg, "T-001")
    assert "## Context" in out["context"] and "Count words and lines." in out["context"]
    assert service.get_task_context(conn, project, cfg, "T-404")["error"]["code"] == "unknown_task"


# ---------------------------------------------------------------- reviewer verdicts


def _review_run(conn, project: Path, cfg) -> str:  # type: ignore[no-untyped-def]
    pid = submit_and_approve(conn, project, cfg, make_plan(card("T-001")))
    with db.tx(conn):
        conn.execute("UPDATE tasks SET status='reviewing' WHERE task_id='T-001'")
        conn.execute("INSERT INTO runs(plan_id, task_id, role, attempt, session_id, agent_id, agent_type, started_at,"
                     " outcome, correlation) VALUES (?, 'T-001', 'review', 1, ?, 'rev-1', 'reviewer', ?, 'running', 'exact')",
                     (pid, SESSION, db.now()))
    return pid


def test_criteria_numbered_from_one_are_accepted(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    _review_run(conn, project, cfg)
    crit = [{"index": 1, "met": True, "evidence": "a.py:1"}, {"index": 2, "met": True, "evidence": "a.py:2"}]
    assert service.submit_review(conn, cfg, "T-001", 1, "pass", crit) == {"ok": True}
    names = [r["name"] for r in db.rows(conn, "SELECT name FROM evals WHERE kind='review' ORDER BY id")]
    assert names == ["criterion 0", "criterion 1", "verdict"]
    # a list that is neither 0..n-1 nor 1..n is still refused
    bad = [{"index": 0, "met": True, "evidence": "x"}, {"index": 2, "met": True, "evidence": "y"}]
    assert service.submit_review(conn, cfg, "T-001", 1, "pass", bad)["error"]["code"] == "invalid_review"


def test_reviewer_without_verdict_is_sent_back_once(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    _review_run(conn, project, cfg)
    p = load_payload("subagent_stop")
    p.update(cwd=str(project), agent_id="rev-1", agent_type="reviewer", session_id=SESSION)
    first = stop_handle(conn, project, cfg, p)
    assert first and first["decision"] == "block" and "index counted from 0" in first["reason"]
    assert last_run(conn, "T-001")["ended_at"] is None
    assert stop_handle(conn, project, cfg, p) is None  # still no verdict: closed as before, with the alert
    assert last_run(conn, "T-001")["outcome"] == "error" and task_status(conn, "T-001") == "awaiting_decision"
    assert db.one(conn, "SELECT 1 AS x FROM alerts WHERE kind='review_missing'")


def test_reviewer_that_submits_after_the_reminder_passes(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    _review_run(conn, project, cfg)
    p = load_payload("subagent_stop")
    p.update(cwd=str(project), agent_id="rev-1", agent_type="reviewer", session_id=SESSION)
    assert stop_handle(conn, project, cfg, p)["decision"] == "block"  # type: ignore[index]
    crit = [{"index": 0, "met": True, "evidence": "a.py:1"}, {"index": 1, "met": True, "evidence": "a.py:2"}]
    assert service.submit_review(conn, cfg, "T-001", 1, "pass", crit) == {"ok": True}
    assert stop_handle(conn, project, cfg, p) is None
    assert last_run(conn, "T-001")["outcome"] == "reviewed"
    assert not db.one(conn, "SELECT 1 AS x FROM alerts WHERE kind='review_missing'")
    assert json.loads(db.one(conn, "SELECT details_json FROM evals WHERE name='verdict'")["details_json"])
