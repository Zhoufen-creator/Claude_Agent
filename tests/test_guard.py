"""Guard deny cases (FR-ENF-1, ARCHITECTURE §7.1) using the recorded PreToolUse(Agent) payload shape."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from harness import db, owner, service, status
from harness import plan as planmod
from harness.hooks.guard_agent import evaluate
from harness.hooks.header import parse_header
from tests.conftest import agent_payload, card, load_payload, make_plan, submit_and_approve


def reason(out: dict[str, Any] | None) -> str:
    assert out is not None, "expected a deny"
    hso = out["hookSpecificOutput"]
    assert hso["hookEventName"] == "PreToolUse" and hso["permissionDecision"] == "deny"
    return str(hso["permissionDecisionReason"])


def header(tid: str = "T-001", role: str = "work", attempt: int = 1) -> str:
    return f"TASK_ID: {tid}\nROLE: {role}\nATTEMPT: {attempt}\n\n## Task card\n..."


@pytest.fixture
def approved(project: Path, cfg, conn) -> str:  # type: ignore[no-untyped-def]
    return submit_and_approve(conn, project, cfg, make_plan(card("T-001"), card("T-002", ["T-001"]),
                                                            card("T-003", agent="tester")))


def test_recorded_payload_shape() -> None:
    p = load_payload("pre_agent")
    assert p["tool_name"] == "Agent"
    assert {"subagent_type", "prompt", "model", "effort", "description"} <= set(p["tool_input"])
    assert parse_header(p["tool_input"]["prompt"]) == ("T-001", None)


def test_nested_dispatch_denied(project, cfg, conn, approved) -> None:  # type: ignore[no-untyped-def]
    p = agent_payload(header(), agent_id="a123")
    assert "nested dispatch" in reason(evaluate(conn, project, cfg, p))


def test_no_plan_denied(project, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    assert "no plan yet" in reason(evaluate(conn, project, cfg, agent_payload(header())))


def test_free_agent_allowed_before_approval(project, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    planmod.submit(conn, project, cfg, make_plan(card("T-001")))  # proposed only
    p = agent_payload("ROLE: plan\nGOAL: M1", subagent_type="planner", model="opus", effort="high")
    assert evaluate(conn, project, cfg, p) is None
    run = db.one(conn, "SELECT * FROM runs ORDER BY id DESC LIMIT 1")
    assert run["role"] == "free" and run["agent_type"] == "planner"


def test_free_agent_fixed_routing(project, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    p = agent_payload("ROLE: plan", subagent_type="planner", model="sonnet", effort="high")
    assert "fixed routing" in reason(evaluate(conn, project, cfg, p))


def test_plan_not_approved(project, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    pid = planmod.submit(conn, project, cfg, make_plan(card("T-001")))["plan_id"]
    assert f"harness plan approve {pid}" in reason(evaluate(conn, project, cfg, agent_payload(header())))


def test_rejected_plan(project, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    pid = planmod.submit(conn, project, cfg, make_plan(card("T-001")))["plan_id"]
    planmod.reject(conn, project, pid, "too big")
    assert "rejected" in reason(evaluate(conn, project, cfg, agent_payload(header())))


@pytest.mark.parametrize("prompt", ["do the thing", "TASK_ID: T-001\ndo it", "ROLE: work\nTASK_ID: T-001",
                                    "TASK_ID: T-1\nROLE: work"])
def test_missing_header(project, cfg, conn, approved, prompt) -> None:  # type: ignore[no-untyped-def]
    assert "header lines" in reason(evaluate(conn, project, cfg, agent_payload(prompt)))


def test_unknown_task(project, cfg, conn, approved) -> None:  # type: ignore[no-untyped-def]
    assert "not a task" in reason(evaluate(conn, project, cfg, agent_payload(header("T-099"))))


def test_unmet_dependencies(project, cfg, conn, approved) -> None:  # type: ignore[no-untyped-def]
    # T-002 is pending (deps unmet): status rule fires first; force it ready-looking to reach the dependency rule
    conn.execute("UPDATE tasks SET status='routed' WHERE task_id='T-002'")
    assert "depends on unfinished tasks: T-001" in reason(evaluate(conn, project, cfg, agent_payload(header("T-002"))))


def test_wrong_status(project, cfg, conn, approved) -> None:  # type: ignore[no-untyped-def]
    assert "is pending" in reason(evaluate(conn, project, cfg, agent_payload(header("T-002"))))
    assert "awaiting_decision" in reason(evaluate(conn, project, cfg, agent_payload(header("T-001", "review"),
                                                                                       subagent_type="reviewer")))


def test_route_first(project, cfg, conn, approved) -> None:  # type: ignore[no-untyped-def]
    assert "call route_task('T-001', role='work') first" in reason(evaluate(conn, project, cfg, agent_payload(header())))


def test_wrong_subagent_type(project, cfg, conn, approved) -> None:  # type: ignore[no-untyped-def]
    service.route_task(conn, project, cfg, "T-001", "work")
    assert "subagent_type='implementer'" in reason(evaluate(conn, project, cfg, agent_payload(header(), subagent_type="tester")))


@pytest.mark.parametrize("model,effort", [("opus", "medium"), ("sonnet", "high"), (None, "medium"), ("sonnet", None),
                                          ("haiku", "medium")])
def test_wrong_model_or_effort(project, cfg, conn, approved, model, effort) -> None:  # type: ignore[no-untyped-def]
    d = service.route_task(conn, project, cfg, "T-001", "work")
    assert (d["model"], d["effort"]) == ("sonnet", "medium")  # fallback routing (Jev disabled)
    r = reason(evaluate(conn, project, cfg, agent_payload(header(), model=model, effort=effort)))
    assert "model='sonnet', effort='medium'" in r


def test_allow_consumes_decision(project, cfg, conn, approved) -> None:  # type: ignore[no-untyped-def]
    service.route_task(conn, project, cfg, "T-001", "work")
    assert evaluate(conn, project, cfg, agent_payload(header())) is None
    run = db.one(conn, "SELECT * FROM runs WHERE task_id='T-001'")
    assert run["outcome"] == "dispatched" and run["model"] == "sonnet" and run["protected_snapshot"]
    assert db.one(conn, "SELECT status FROM tasks WHERE task_id='T-001'")["status"] == "running"
    # decision consumed: a second dispatch needs a new route
    conn.execute("UPDATE tasks SET status='routed' WHERE task_id='T-001'")
    assert "route_task" in reason(evaluate(conn, project, cfg, agent_payload(header())))


def test_concurrency_writers(project, cfg, conn, approved) -> None:  # type: ignore[no-untyped-def]
    cfg["limits"]["max_parallel_writers"] = 1  # the cap itself (D-128: default is 3)
    service.route_task(conn, project, cfg, "T-001", "work")
    assert evaluate(conn, project, cfg, agent_payload(header())) is None
    service.route_task(conn, project, cfg, "T-003", "work")
    r = reason(evaluate(conn, project, cfg, agent_payload(header("T-003"), subagent_type="tester", effort="low")))
    assert "max_parallel_writers=1" in r


def test_concurrency_readers(project, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    p = agent_payload("ROLE: plan", subagent_type="Explore", model="haiku", effort="low")
    assert evaluate(conn, project, cfg, p) is None
    assert evaluate(conn, project, cfg, p) is None
    assert "max_parallel_readers" in reason(evaluate(conn, project, cfg, p))


def _snapshot(conn, five: float, week: float, resets: int = 2_000_000_000) -> None:  # type: ignore[no-untyped-def]
    conn.execute("INSERT INTO usage_snapshots(ts, five_hour_pct, five_hour_resets_at, seven_day_pct, seven_day_resets_at)"
                 " VALUES (?,?,?,?,?)", (db.now(), five, resets, week, resets))


@pytest.mark.parametrize("five,week,expect", [(86, 10, "5-hour usage 86%"), (10, 86, "weekly usage 86%"), (84, 84, None)])
def test_budget(project, cfg, conn, approved, five, week, expect) -> None:  # type: ignore[no-untyped-def]
    _snapshot(conn, five, week)
    service.route_task(conn, project, cfg, "T-001", "work")
    out = evaluate(conn, project, cfg, agent_payload(header()))
    if expect is None:
        assert out is None
    else:
        r = reason(out)
        assert expect in r and "resets" in r and "ask the owner" in r


def test_budget_plan_share_does_not_stop(project, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    _snapshot(conn, 10, 20)  # before the plan
    submit_and_approve(conn, project, cfg, make_plan(card("T-001")))
    _snapshot(conn, 10, 25)
    _snapshot(conn, 20, 76)  # +51 points since plan start: only the account-wide limits stop dispatches
    service.route_task(conn, project, cfg, "T-001", "work")
    assert evaluate(conn, project, cfg, agent_payload(header())) is None


def _ask_usage(conn, cfg) -> int:  # type: ignore[no-untyped-def]
    out = owner.ask(conn, cfg, "usage_limit", "5-hour at 86%, continue?", options=["Stop the plan"])
    q = db.one(conn, "SELECT options_json FROM owner_messages WHERE id=?", (out["message_id"],))
    assert q is not None
    assert json.loads(q["options_json"]) == [owner.OPT_CONTINUE, owner.OPT_WAIT, "Stop the plan"]
    return int(out["message_id"])


def test_budget_owner_continue_lifts_the_stop_until_reset(project, cfg, conn, approved) -> None:  # type: ignore[no-untyped-def]
    _snapshot(conn, 86, 10, resets=2_000_000_000)
    service.route_task(conn, project, cfg, "T-001", "work")
    assert "5-hour usage 86%" in reason(evaluate(conn, project, cfg, agent_payload(header())))
    qid = _ask_usage(conn, cfg)
    ok, msg = owner.answer(conn, qid, owner.OPT_CONTINUE, cfg)
    assert ok and "5-hour" in msg
    assert evaluate(conn, project, cfg, agent_payload(header())) is None
    b = status.budget(conn, cfg, None)
    assert b["stop"] is None and b["owner_allowed"] == ["five_hour"]
    # the weekly window crossing its stop later in the same 5-hour window still stops: it was not allowed
    _snapshot(conn, 90, 86, resets=2_000_000_000)
    assert "weekly usage 86%" in (status.budget(conn, cfg, None)["stop"] or "")
    # a new 5-hour window (reset time moved on by hours) needs a new answer
    _snapshot(conn, 86, 10, resets=2_000_000_000 + 5 * 3600)
    assert "5-hour usage 86%" in (status.budget(conn, cfg, None)["stop"] or "")


def test_budget_owner_wait_keeps_the_stop(project, cfg, conn, approved) -> None:  # type: ignore[no-untyped-def]
    _snapshot(conn, 86, 10)
    qid = _ask_usage(conn, cfg)
    assert owner.answer(conn, qid, owner.OPT_WAIT, cfg)[0]
    assert status.usage_override(conn) == {}
    assert "5-hour usage 86%" in (status.budget(conn, cfg, None)["stop"] or "")


def test_budget_applies_to_free_agents(project, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    _snapshot(conn, 90, 10)
    p = agent_payload("ROLE: plan", subagent_type="planner", model="opus", effort="high")
    assert "usage limit reached" in reason(evaluate(conn, project, cfg, p))


def test_stale_usage_allows_with_alert(project, cfg, conn, approved) -> None:  # type: ignore[no-untyped-def]
    conn.execute("INSERT INTO usage_snapshots(ts, five_hour_pct, seven_day_pct) VALUES ('2020-01-01T00:00:00+00:00', 99, 99)")
    service.route_task(conn, project, cfg, "T-001", "work")
    assert evaluate(conn, project, cfg, agent_payload(header())) is None
    assert db.one(conn, "SELECT kind FROM alerts WHERE kind='usage_stale'")


def test_stale_usage_token_cap(project, cfg, conn, approved) -> None:  # type: ignore[no-untyped-def]
    pid = approved
    conn.execute("INSERT INTO runs(plan_id, role, session_id, input_tokens, output_tokens, ended_at, outcome)"
                 " VALUES (?, 'work', 's', 2000000, 1000000, ?, 'checks_passed')", (pid, db.now()))
    service.route_task(conn, project, cfg, "T-001", "work")
    assert "tokens >= cap" in reason(evaluate(conn, project, cfg, agent_payload(header())))


def test_guard_fails_closed(project, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import io
    import json

    from harness import hooks

    def boom(*a, **k):  # type: ignore[no-untyped-def]
        raise RuntimeError("db exploded")

    monkeypatch.setattr("harness.hooks.guard_agent.evaluate", boom)
    p = agent_payload(header(), cwd=str(project))
    out = io.StringIO()
    hooks.run("guard-agent", io.StringIO(json.dumps(p)), out)
    assert "dispatch denied" in reason(json.loads(out.getvalue()))


def test_denies_become_alerts(project, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    import io
    import json

    from harness import hooks

    out = io.StringIO()
    hooks.run("guard-agent", io.StringIO(json.dumps(agent_payload(header(), cwd=str(project)))), out)
    assert "no plan yet" in reason(json.loads(out.getvalue()))
    a = db.one(conn, "SELECT * FROM alerts WHERE kind='dispatch_denied'")
    assert a and a["task_id"] == "T-001" and "implementer" in a["message"]


def test_parallel_dispatch_cannot_reuse_decision(project, cfg, conn, approved, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Two parallel guard processes both pass the read-only checks; only one may consume the decision."""
    from harness.hooks import guard_agent

    service.route_task(conn, project, cfg, "T-001", "work")
    real_snapshot = guard_agent._snapshot

    def racing_snapshot(root, c):  # type: ignore[no-untyped-def]
        # the other guard process consumes the decision between this guard's checks and its write
        conn.execute("UPDATE routing_decisions SET consumed_at='x' WHERE task_id='T-001'")
        return real_snapshot(root, c)

    monkeypatch.setattr(guard_agent, "_snapshot", racing_snapshot)
    assert "just used by another dispatch" in reason(evaluate(conn, project, cfg, agent_payload(header())))
    assert db.one(conn, "SELECT COUNT(*) AS n FROM runs WHERE task_id='T-001'")["n"] == 0
