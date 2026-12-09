"""M6: runs cut off by a closed session are reset when the orchestrator starts again (D-124, ARCHITECTURE §5.2, §7.5)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from harness import db, resume, service, status
from tests.conftest import agent_payload, assert_allowed, card, load_payload, make_plan, submit_and_approve
from tests.test_flow import REPORT, dispatch, run_hook, stop


def start(project: Path, source: str = "startup", agent_type: str | None = "orchestrator",
          agent_id: str | None = None) -> Any:
    p = load_payload("session_start")
    p.update(cwd=str(project), source=source)
    if agent_type:
        p["agent_type"] = agent_type
    if agent_id:
        p["agent_id"] = agent_id
    return run_hook("session-start", p)


def open_writer(project: Path, conn, cfg) -> tuple[str, dict[str, Any]]:  # type: ignore[no-untyped-def]
    pid = submit_and_approve(conn, project, cfg, make_plan(card("T-001"), card("T-002", ["T-001"])))
    d = service.route_task(conn, project, cfg, "T-001", "work")
    dispatch(project, "T-001", "work", "agent-w1", d)
    assert status.task(conn, pid, "T-001")["effective_status"] == "running"
    return pid, d


def test_orchestrator_startup_resets_open_writer_run(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    pid, _ = open_writer(project, conn, cfg)
    text = start(project)
    run = db.one(conn, "SELECT outcome, ended_at FROM runs WHERE task_id='T-001' AND role='work'")
    assert run["outcome"] == "interrupted" and run["ended_at"]
    t = status.task(conn, pid, "T-001")
    assert t["effective_status"] == "ready" and t["attempt"] == 1  # same attempt: not a failed attempt
    alert = db.one(conn, "SELECT level, task_id, message FROM alerts WHERE kind='run_interrupted'")
    assert alert["task_id"] == "T-001" and "writer" in alert["message"]
    # startup digest: first line fixed by §7.5, then the reset tasks
    assert isinstance(text, str)
    lines = text.splitlines()
    assert lines[0] == (f"[harness] Plan {pid} is in progress: call get_status and continue it; do not dispatch "
                        "the planner unless the owner gives a new goal.")
    assert "T-001 (writer, attempt 1) -> ready" in lines[1] and "Ready: T-001" in text
    # the next route_task carries the prompt note, same attempt
    d = service.route_task(conn, project, cfg, "T-001", "work")
    assert d["attempt"] == 1 and d["dispatch"]["prompt_notes"] == resume.PROMPT_NOTE
    assert "git status" in d["dispatch"]["prompt_notes"] and "git diff" in d["dispatch"]["prompt_notes"]
    # the guard lets the re-dispatch through and the task finishes normally
    tr = dispatch(project, "T-001", "work", "agent-w2", d, tool_use_id="toolu_2")
    assert stop(project, "agent-w2", "implementer", tr, REPORT) is None
    assert status.task(conn, pid, "T-001")["effective_status"] == "awaiting_decision"


def test_prompt_notes_null_without_interruption(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    submit_and_approve(conn, project, cfg, make_plan(card("T-001")))
    d = service.route_task(conn, project, cfg, "T-001", "work")
    assert "prompt_notes" in d["dispatch"] and d["dispatch"]["prompt_notes"] is None


def test_open_reviewer_run_goes_back_to_awaiting_decision(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    pid = submit_and_approve(conn, project, cfg, make_plan(card("T-001", review="required")))
    d = service.route_task(conn, project, cfg, "T-001", "work")
    tr = dispatch(project, "T-001", "work", "agent-w1", d)
    assert stop(project, "agent-w1", "implementer", tr, REPORT) is None
    rd = service.route_task(conn, project, cfg, "T-001", "review")
    dispatch(project, "T-001", "review", "agent-r1", rd, tool_use_id="toolu_2")
    assert status.task(conn, pid, "T-001")["effective_status"] == "reviewing"
    assert service.route_task(conn, project, cfg, "T-001", "review")["error"]["code"] == "blocked"

    start(project, source="resume")
    assert status.task(conn, pid, "T-001")["effective_status"] == "awaiting_decision"
    assert db.one(conn, "SELECT outcome FROM runs WHERE role='review'")["outcome"] == "interrupted"
    assert db.one(conn, "SELECT outcome FROM runs WHERE role='work'")["outcome"] == "checks_passed"  # closed run kept
    again = service.route_task(conn, project, cfg, "T-001", "review")
    assert "error" not in again and again["dispatch"]["subagent_type"] == "reviewer"


def test_free_agent_run_only_gets_outcome(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    pre = agent_payload("ROLE: plan\nGOAL: x", subagent_type="planner", model="opus", effort="high", cwd=str(project))
    assert_allowed(run_hook("guard-agent", pre))
    start(project)
    run = db.one(conn, "SELECT outcome FROM runs WHERE agent_type='planner'")
    assert run["outcome"] == "interrupted"
    assert db.one(conn, "SELECT id FROM alerts WHERE kind='run_interrupted'") is None


def test_plain_claude_and_compact_change_no_run(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    pid, _ = open_writer(project, conn, cfg)
    assert start(project, agent_type=None) is None  # plain `claude`: no agent_type
    assert start(project, agent_type="implementer") is None
    assert start(project, agent_id="agent-sub") is None  # a subagent's own SessionStart
    for src in ("clear", "fork"):
        assert start(project, source=src) is None
    compact = start(project, source="compact")
    assert isinstance(compact, str) and "context compaction" in compact
    assert db.one(conn, "SELECT outcome FROM runs WHERE role='work'")["outcome"] == "running"
    assert status.task(conn, pid, "T-001")["effective_status"] == "running"
    assert db.one(conn, "SELECT id FROM alerts WHERE kind='run_interrupted'") is None


def test_startup_prints_nothing_without_open_plan(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    assert start(project) is None  # no plan at all
    pid = submit_and_approve(conn, project, cfg, make_plan(card("T-001")))
    service.decide_task(conn, project, cfg, "T-001", "abandon", "not needed any more")
    assert status.task(conn, pid, "T-001")["effective_status"] == "abandoned"
    # the CLI approval queued a plan_decided message (D-127): printed until the orchestrator acknowledges it
    pending = start(project)
    assert pending and "Owner message 1" in pending
    service.get_status(conn, cfg, ack=[1])
    assert start(project) is None  # plan closed, nothing unacknowledged


def test_startup_digest_when_plan_awaits_approval(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    from harness import plan as planmod

    out = planmod.submit(conn, project, cfg, make_plan(card("T-001")))
    text = start(project)
    assert isinstance(text, str) and text.startswith(f"[harness] Plan {out['plan_id']} is in progress")
    assert "(proposed)" in text and "Interrupted runs" not in text
