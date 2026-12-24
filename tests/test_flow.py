"""End-to-end lifecycle without Claude: plan -> approve -> route -> guard -> subagent-stop checks (fix rounds)
-> review -> decide_task. Hook payloads follow the shapes recorded in spike S1-S5."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

from harness import db, hooks, service, status
from harness.hooks import correlate
from tests.conftest import (
    agent_payload,
    assert_allowed,
    card,
    load_payload,
    make_plan,
    submit_and_approve,
    write_transcript,
)

REPORT = ("## Result: done\n## Changes\nsrc/t-001.py: Implemented T-001\n"
          "## Acceptance criteria\n0: met (test_a passes)\n1: met (test_b passes)\n## Open issues\nNone\n")
USAGE = {"input_tokens": 10, "output_tokens": 200, "cache_read_input_tokens": 5000, "cache_creation_input_tokens": 700}


def run_hook(name: str, payload: dict[str, Any]) -> dict[str, Any] | str | None:
    out = io.StringIO()
    hooks.run(name, io.StringIO(json.dumps(payload)), out)
    text = out.getvalue()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


def dispatch(project: Path, task_id: str, role: str, agent_id: str, d: dict[str, Any], attempt: int = 1,
             tool_use_id: str = "toolu_1") -> Path:
    """Simulate Claude Code: PreToolUse(Agent) -> SubagentStart -> transcript written. Returns the transcript path."""
    prompt = f"TASK_ID: {task_id}\nROLE: {role}\nATTEMPT: {attempt}\n\n## Task card\n..."
    pre = agent_payload(prompt, subagent_type=d["dispatch"]["subagent_type"], model=d["model"], effort=d["effort"],
                        cwd=str(project), tool_use_id=tool_use_id)
    assert_allowed(run_hook("guard-agent", pre))
    start = load_payload("subagent_start")
    start.update(cwd=str(project), agent_id=agent_id, agent_type=d["dispatch"]["subagent_type"])
    run_hook("subagent-start", start)
    tdir = project / "_transcripts" / "sess" / "subagents"
    return write_transcript(tdir / f"agent-{agent_id}.jsonl", prompt, [("msg_1", USAGE), ("msg_1", USAGE), ("msg_2", USAGE)])


def stop(project: Path, agent_id: str, agent_type: str, transcript: Path, message: str = "") -> Any:
    p = load_payload("subagent_stop")
    p.update(cwd=str(project), agent_id=agent_id, agent_type=agent_type, agent_transcript_path=str(transcript),
             last_assistant_message=message)
    return run_hook("subagent-stop", p)


def write_report(project: Path, task_id: str, attempt: int = 1) -> None:
    r = project / ".harness" / "runs" / task_id / f"a{attempt}" / "report.md"
    r.parent.mkdir(parents=True, exist_ok=True)
    r.write_text("# Report\nAll criteria met.\n", encoding="utf-8")


def test_full_lifecycle(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    (project / "check_ok.py").write_text("import sys, pathlib; sys.exit(0 if pathlib.Path('ok.flag').exists() else 1)\n")
    # allow a python check in this test project
    toml = (project / "harness.toml").read_text(encoding="utf-8")
    (project / "harness.toml").write_text(toml.replace('allowlist = ["pytest"', 'allowlist = ["python check_ok.py", "pytest"'),
                                          encoding="utf-8")
    from harness import config
    cfg = config.load(project)
    pid = submit_and_approve(conn, project, cfg, make_plan(
        card("T-001", checks=["python check_ok.py"], review="required"), card("T-002", ["T-001"])))

    d = service.route_task(conn, project, cfg, "T-001", "work")
    assert d["source"] == "fallback" and d["review_required"] is True
    tr = dispatch(project, "T-001", "work", "agent-w1", d)
    # PostToolUse(Agent) also carries agentId: exact correlation
    post = load_payload("post_agent")
    post.update(cwd=str(project), tool_use_id="toolu_1")
    post["tool_response"]["agentId"] = "agent-w1"
    run_hook("record", post)

    # first stop: report missing + check failing -> blocked with feedback
    resp = stop(project, "agent-w1", "implementer", tr)
    assert isinstance(resp, dict) and resp["decision"] == "block"
    assert "report_valid" in resp["reason"] and "corrected final reply" in resp["reason"]
    assert "python check_ok.py" in resp["reason"]
    assert "report_exists" not in resp["reason"] and "python check_ok.py" in resp["reason"]
    # subagent fixes things and finishes with its report as the reply -> the hook saves it, checks pass
    (project / "ok.flag").write_text("1")
    assert stop(project, "agent-w1", "implementer", tr, REPORT) is None
    report = (project / ".harness" / "runs" / "T-001" / "a1" / "report.md").read_text(encoding="utf-8")
    assert "Implemented T-001" in report and "implementer" in report
    run = db.one(conn, "SELECT * FROM runs WHERE task_id='T-001' AND role='work'")
    assert run["outcome"] == "checks_passed" and run["fix_rounds"] == 1 and run["correlation"] == "exact"
    assert run["input_tokens"] == 20 and run["output_tokens"] == 400  # msg_1 counted once
    assert status.task(conn, pid, "T-001")["effective_status"] == "awaiting_decision"

    # accept without the required review is refused
    out = service.decide_task(conn, project, cfg, "T-001", "accept", "looks good")
    assert out["error"]["code"] == "not_acceptable"

    # review
    rd = service.route_task(conn, project, cfg, "T-001", "review")
    assert (rd["model"], rd["effort"], rd["dispatch"]["subagent_type"]) == ("sonnet", "medium", "reviewer")
    rtr = dispatch(project, "T-001", "review", "agent-r1", rd, tool_use_id="toolu_2")
    assert status.task(conn, pid, "T-001")["effective_status"] == "reviewing"
    bad = service.submit_review(conn, cfg, "T-001", 1, "pass", [{"index": 0, "met": True, "evidence": "x:1"}])
    assert bad["error"]["code"] == "invalid_review"
    ok = service.submit_review(conn, cfg, "T-001", 1, "pass", [
        {"index": 0, "met": True, "evidence": "src/t-001.py:3"}, {"index": 1, "met": True, "evidence": "test_x passes"}])
    assert ok == {"ok": True}
    assert stop(project, "agent-r1", "reviewer", rtr) is None
    assert status.task(conn, pid, "T-001")["effective_status"] == "awaiting_decision"

    out = service.decide_task(conn, project, cfg, "T-001", "accept", "checks and review pass")
    assert out["status"] == "done" and "git commit" in out["next"]
    assert status.task(conn, pid, "T-002")["effective_status"] == "ready"
    s = service.get_status(conn, cfg, task_ids=["T-001"])
    assert s["counts"] == {"done": 1, "ready": 1} and s["tasks"][0]["last_review"]["verdict"] == "pass"

    # a resumed writer that stops again must not reopen the accepted task
    assert stop(project, "agent-w1", "implementer", tr, REPORT) is None
    assert status.task(conn, pid, "T-001")["effective_status"] == "done"
    assert db.one(conn, "SELECT kind FROM alerts WHERE kind='run_already_ended'")


def test_checks_exhausted_then_retry_escalates(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    pid = submit_and_approve(conn, project, cfg, make_plan(card("T-001")))
    d = service.route_task(conn, project, cfg, "T-001", "work")
    tr = dispatch(project, "T-001", "work", "agent-a", d)
    for _ in range(cfg["checks"]["max_fix_rounds"]):
        assert stop(project, "agent-a", "implementer", tr)["decision"] == "block"
    assert stop(project, "agent-a", "implementer", tr) is None  # rounds exhausted
    assert status.task(conn, pid, "T-001")["effective_status"] == "checks_failed"
    assert db.one(conn, "SELECT kind FROM alerts WHERE kind='checks_failed'")
    out = service.decide_task(conn, project, cfg, "T-001", "retry", "report missing", notes="write the report")
    assert out["attempt"] == 2
    d2 = service.route_task(conn, project, cfg, "T-001", "work")
    assert (d2["attempt"], d2["model"], d2["effort"]) == (2, "sonnet", "high")  # attempt 2: effort +1


def test_protected_path_violation_not_retried(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    pid = submit_and_approve(conn, project, cfg, make_plan(card("T-001")))
    d = service.route_task(conn, project, cfg, "T-001", "work")
    tr = dispatch(project, "T-001", "work", "agent-a", d)
    write_report(project, "T-001")
    (project / "docs" / "SPEC.md").write_text("# Spec edited by a script\n", encoding="utf-8")
    assert stop(project, "agent-a", "implementer", tr) is None  # no fix round
    assert status.task(conn, pid, "T-001")["effective_status"] == "checks_failed"
    assert db.one(conn, "SELECT message FROM alerts WHERE kind='protected_path_violation'")["message"].count("docs/SPEC.md")


def test_needs_refinement_and_jev_fallback(project: Path, cfg, conn, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import httpx

    from harness.router.jev_client import JevClient

    cfg["jev"]["enabled"] = True
    monkeypatch.setenv("TYPESAFE_API_KEY", "test-key")
    submit_and_approve(conn, project, cfg, make_plan(card("T-001"), card("T-002")))

    def vague(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert set(body["questions"]) == {"complexity", "risk", "well_specified"}
        assert "TYPESAFE" not in json.dumps(body)
        return httpx.Response(200, json={"model": "jev-1.14.0", "answers": {
            "complexity": {"type": "score", "score": 1.0, "confidence": 0.9},
            "risk": {"type": "score", "score": 0.1, "confidence": 0.9},
            "well_specified": {"type": "noul", "noul": 0.1}}})

    out = service.route_task(conn, project, cfg, "T-001", "work", jev=JevClient(cfg, httpx.MockTransport(vague)))
    assert out["status"] == "needs_refinement" and out["signals"]["well_specified"] == 0.1

    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    out = service.route_task(conn, project, cfg, "T-002", "work", jev=JevClient(cfg, httpx.MockTransport(timeout)))
    assert out["source"] == "fallback" and (out["model"], out["effort"]) == ("sonnet", "medium")
    assert db.one(conn, "SELECT kind FROM alerts WHERE kind='jev_timeout'")


def test_override_via_route_task(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    submit_and_approve(conn, project, cfg, make_plan(card("T-001")))
    out = service.route_task(conn, project, cfg, "T-001", "work", {"model": "haiku", "effort": "low", "reason": "cheap enough"})
    assert out["error"]["code"] == "override_rejected"
    out = service.route_task(conn, project, cfg, "T-001", "work",
                             {"model": "opus", "effort": "high", "reason": "touches the scheduler core"})
    assert (out["model"], out["effort"], out["override_reason"]) == ("opus", "high", "touches the scheduler core")


def test_route_before_approval(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    from harness import plan as planmod

    planmod.submit(conn, project, cfg, make_plan(card("T-001")))
    assert service.route_task(conn, project, cfg, "T-001", "work")["error"]["code"] == "plan_not_approved"


def test_heuristic_correlation(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    submit_and_approve(conn, project, cfg, make_plan(card("T-001")))
    d = service.route_task(conn, project, cfg, "T-001", "work")
    pre = agent_payload("TASK_ID: T-001\nROLE: work", model=d["model"], effort=d["effort"], cwd=str(project))
    assert_allowed(run_hook("guard-agent", pre))
    with db.tx(conn):
        run = correlate.find_run(conn, {"agent_id": "zzz", "agent_type": "implementer"})
    assert run and run["correlation"] == "heuristic"


def _work_run(conn) -> dict[str, Any]:  # type: ignore[no-untyped-def]
    run = db.one(conn, "SELECT * FROM runs WHERE task_id='T-001' AND role='work'")
    assert run
    return run


def test_single_open_run_claim_is_heuristic_until_header_verified(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    """SubagentStart claims the only open run without seeing a header: heuristic. SubagentStop reads the matching
    TASK_ID/ROLE header from the subagent's transcript: upgraded to exact."""
    submit_and_approve(conn, project, cfg, make_plan(card("T-001")))
    d = service.route_task(conn, project, cfg, "T-001", "work")
    tr = dispatch(project, "T-001", "work", "agent-s1", d)  # no PostToolUse: background-style dispatch
    run = _work_run(conn)
    assert run["agent_id"] == "agent-s1" and run["correlation"] == "heuristic"
    stop(project, "agent-s1", "implementer", tr)
    assert _work_run(conn)["correlation"] == "exact"


def test_single_open_run_claim_stays_heuristic_without_matching_header(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    submit_and_approve(conn, project, cfg, make_plan(card("T-001"), card("T-002")))
    d = service.route_task(conn, project, cfg, "T-001", "work")
    tr = dispatch(project, "T-001", "work", "agent-s2", d)
    # the transcript's header names another task, so the claim cannot be verified
    write_transcript(tr, "TASK_ID: T-002\nROLE: work\nATTEMPT: 1", [("msg_1", USAGE)])
    stop(project, "agent-s2", "implementer", tr)
    assert _work_run(conn)["correlation"] == "heuristic"
    # and a transcript without any header
    write_transcript(tr, "please do the task", [("msg_1", USAGE)])
    stop(project, "agent-s2", "implementer", tr)
    assert _work_run(conn)["correlation"] == "heuristic"


def test_header_match_without_prior_claim_is_exact(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    submit_and_approve(conn, project, cfg, make_plan(card("T-001")))
    d = service.route_task(conn, project, cfg, "T-001", "work")
    pre = agent_payload("TASK_ID: T-001\nROLE: work\nATTEMPT: 1", model=d["model"], effort=d["effort"], cwd=str(project))
    assert_allowed(run_hook("guard-agent", pre))  # no SubagentStart claim
    tr = write_transcript(project / "_t" / "agent-x.jsonl", "TASK_ID: T-001\nROLE: work\nATTEMPT: 1", [("m", USAGE)])
    with db.tx(conn):
        run = correlate.find_run(conn, {"agent_id": "agent-x", "agent_type": "implementer",
                                        "agent_transcript_path": str(tr)})
    assert run and run["correlation"] == "exact"


def test_session_start_compact_digest(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    submit_and_approve(conn, project, cfg, make_plan(card("T-001")))
    p = load_payload("session_start")
    p.update(cwd=str(project), source="compact")
    text = run_hook("session-start", p)
    assert isinstance(text, str) and "[harness]" in text and "Ready: T-001" in text and "Protocol:" in text
    p["source"] = "startup"
    assert run_hook("session-start", p) is None
    assert db.one(conn, "SELECT session_id FROM sessions")


def test_record_fail_open(project: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    def boom(*a, **k):  # type: ignore[no-untyped-def]
        raise RuntimeError("disk full")

    monkeypatch.setattr("harness.hooks.record.record", boom)
    p = load_payload("pre_toolsearch")
    p["cwd"] = str(project)
    out = io.StringIO()
    assert hooks.run("record", io.StringIO(json.dumps(p)), out) == 0 and out.getvalue() == ""


def test_record_truncates_and_tags_task(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    p = load_payload("post_agent")
    p["cwd"] = str(project)
    p["tool_response"]["content"] = [{"type": "text", "text": "x" * 20000}]
    run_hook("record", p)
    ev = db.one(conn, "SELECT * FROM events ORDER BY id DESC LIMIT 1")
    assert len(ev["payload_json"]) <= cfg["recording"]["max_payload_chars"] + 100
    expected = p["tool_input"]["prompt"].split()[1]  # the recorded dispatch's TASK_ID header
    assert ev["task_id"] == expected and ev["hook_event"] == "PostToolUse"


def test_invalid_report_blocks_with_format(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    pid = submit_and_approve(conn, project, cfg, make_plan(card("T-001")))
    d = service.route_task(conn, project, cfg, "T-001", "work")
    tr = dispatch(project, "T-001", "work", "agent-a", d)
    resp = stop(project, "agent-a", "implementer", tr, "Done, everything works.")
    assert resp["decision"] == "block"
    assert "missing section(s): ## Result, ## Changes, ## Acceptance criteria, ## Open issues" in resp["reason"]
    assert "## Result: done | partial | blocked" in resp["reason"]
    assert stop(project, "agent-a", "implementer", tr, REPORT) is None
    assert status.task(conn, pid, "T-001")["effective_status"] == "awaiting_decision"


def test_report_taken_from_transcript_when_stop_has_no_reply(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    """The final turn was a tool call: the stop payload has no reply, but the report is in the transcript."""
    submit_and_approve(conn, project, cfg, make_plan(card("T-001")))
    d = service.route_task(conn, project, cfg, "T-001", "work")
    tr = dispatch(project, "T-001", "work", "agent-t", d)
    report_rec = {"type": "assistant", "message": {"id": "msg_r", "usage": USAGE,
                                                    "content": [{"type": "text", "text": REPORT}]}}
    tool_rec = {"type": "assistant", "message": {"id": "msg_t", "usage": USAGE,
                                                  "content": [{"type": "tool_use", "name": "Bash", "input": {}}]}}
    with tr.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(report_rec) + chr(10) + json.dumps(tool_rec) + chr(10))
    assert stop(project, "agent-t", "implementer", tr, "") is None
    saved = (project / ".harness" / "runs" / "T-001" / "a1" / "report.md").read_text(encoding="utf-8")
    assert "## Acceptance criteria" in saved and "## Open issues" in saved


def test_stale_report_dropped_when_later_stop_has_no_reply(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    """Fix round 1 leaves an invalid report and blocks. Fix round 2 has no reply anywhere: the old report must not
    stay on disk, and the check must block again with 'final reply was empty'."""
    submit_and_approve(conn, project, cfg, make_plan(card("T-001")))
    d = service.route_task(conn, project, cfg, "T-001", "work")
    tr = dispatch(project, "T-001", "work", "agent-s", d)
    resp = stop(project, "agent-s", "implementer", tr, "Done, everything works.")
    assert resp["decision"] == "block"
    report = project / ".harness" / "runs" / "T-001" / "a1" / "report.md"
    assert report.exists()
    empty = tr.read_text(encoding="utf-8").replace('"text": "x"', '"text": ""')
    tr.write_text(empty, encoding="utf-8")
    resp = stop(project, "agent-s", "implementer", tr, "")
    assert resp["decision"] == "block" and "your final reply was empty" in resp["reason"]
    assert not report.exists()
