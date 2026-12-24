"""Guard hook input handling: UTF-8 payloads on Windows and the `dispatch.inject_context` switch."""

from __future__ import annotations

import copy
import io
import json
from pathlib import Path

from harness import config, db, hooks
from harness.hooks.guard_agent import respond
from tests.conftest import agent_payload, card
from tests.test_m8 import dispatch_prompt, routed, spec  # noqa: F401 — `spec` is a fixture

VI = "Thêm nút drain và thẻ backend động vào dashboard"


class _BytesStdin:
    """A stdin like Windows gives a hook: text mode decodes cp1252; the UTF-8 bytes sit in `.buffer`."""

    def __init__(self, text: str) -> None:
        self.buffer = io.BytesIO(text.encode("utf-8"))
        self._text = io.TextIOWrapper(io.BytesIO(text.encode("utf-8")), encoding="cp1252", errors="replace")

    def read(self) -> str:
        return self._text.read()


def test_read_payload_decodes_utf8_bytes_not_the_console_code_page() -> None:
    raw = json.dumps({"tool_input": {"prompt": VI}}, ensure_ascii=False)
    assert hooks._read_payload(_BytesStdin(raw)) == raw
    assert hooks._read_payload(io.StringIO(raw)) == raw  # text streams (tests, pipes) still work


def test_guard_keeps_vietnamese_prompt_intact(spec: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]  # noqa: F811
    routed(conn, spec, cfg, card("T-001", context=["docs/SPEC.md §1"]))
    prompt = dispatch_prompt().replace("Do the work.", VI)
    p = agent_payload(prompt, cwd=str(spec))
    out = io.StringIO()
    hooks.run("guard-agent", _BytesStdin(json.dumps(p, ensure_ascii=False)), out)
    new = json.loads(out.getvalue())["hookSpecificOutput"]["updatedInput"]["prompt"]
    assert VI in new
    assert "Ã" not in new


def test_inject_context_false_leaves_the_prompt_alone(spec: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]  # noqa: F811
    cfg = copy.deepcopy(cfg)
    cfg["dispatch"]["inject_context"] = False
    routed(conn, spec, cfg, card("T-001", context=["docs/SPEC.md §1"]))
    assert respond(conn, spec, cfg, agent_payload(dispatch_prompt())) is None  # allowed, no updatedInput
    run = db.one(conn, "SELECT outcome FROM runs WHERE task_id='T-001' AND role='work'")
    assert run and run["outcome"] == "dispatched"


def test_inject_context_defaults_to_false_and_must_be_bool() -> None:
    cfg = config.defaults()
    assert cfg["dispatch"]["inject_context"] is False  # auto mode refuses an Agent call a hook rewrote
    cfg["dispatch"]["inject_context"] = "no"
    assert "dispatch.inject_context must be true or false" in config.validate(cfg)


# ================================================================ report delivered through the hand-back tool


def _handback_transcript(path: Path, *records: dict) -> Path:  # type: ignore[type-arg]
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [{"type": "user", "message": {"role": "user", "content": "TASK_ID: T-001\nROLE: work\nATTEMPT: 1\n"}}]
    lines += [{"type": "assistant", "message": {"id": f"m{i}", "content": c}} for i, c in enumerate(records)]
    path.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in lines) + "\n", encoding="utf-8")
    return path


def _handback(msg: str) -> dict:  # type: ignore[type-arg]
    return {"type": "tool_use", "id": "toolu_h", "name": "SubagentHandback", "input": {"message": msg}}


def test_final_handback_is_the_report(tmp_path: Path) -> None:
    from harness import platform as plat

    t = _handback_transcript(tmp_path / "a.jsonl", [{"type": "text", "text": "Now running the tests."}],
                             [_handback("## Result: done\nĐã thêm nút drain.")])
    assert plat.final_handback(t) == "## Result: done\nĐã thêm nút drain."
    assert plat.last_assistant_text(t) == "## Result: done\nĐã thêm nút drain."


def test_text_after_handback_wins(tmp_path: Path) -> None:
    from harness import platform as plat

    t = _handback_transcript(tmp_path / "a.jsonl", [_handback("old report")],
                             [{"type": "text", "text": "## Result: done\nnew"}])
    assert plat.final_handback(t) is None
    assert plat.last_assistant_text(t) == "## Result: done\nnew"


def test_subagent_stop_saves_handback_report_and_checks_pass(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    from harness import service
    from tests.conftest import make_plan, submit_and_approve
    from tests.test_flow import REPORT, dispatch, stop

    submit_and_approve(conn, project, cfg, make_plan(card("T-001", checks=[])))
    d = service.route_task(conn, project, cfg, "T-001", "work")
    tr = dispatch(project, "T-001", "work", "agent-w1", d)
    with tr.open("a", encoding="utf-8") as fh:  # the subagent hands its report back instead of replying
        fh.write(json.dumps({"type": "assistant", "message": {"id": "m9", "content": [_handback(REPORT)]}}) + "\n")
    assert stop(project, "agent-w1", "implementer", tr, "") is None  # no block: report_valid passed
    report = (project / ".harness" / "runs" / "T-001" / "a1" / "report.md").read_text(encoding="utf-8")
    assert "Implemented T-001" in report


def test_handback_recorded_before_the_transcript_is_written(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    """SubagentStop can fire before Claude Code writes the hand-back call to the transcript (T-009, 2026-12-09):
    the report then comes from the hand-back call the record hook saw."""
    from harness import service
    from tests.conftest import load_payload, make_plan, submit_and_approve
    from tests.test_flow import REPORT, dispatch, run_hook, stop

    submit_and_approve(conn, project, cfg, make_plan(card("T-001", checks=[])))
    d = service.route_task(conn, project, cfg, "T-001", "work")
    tr = dispatch(project, "T-001", "work", "agent-w1", d)  # transcript without the hand-back
    post = load_payload("post_agent")
    post.update(cwd=str(project), agent_id="agent-w1", agent_type="implementer", hook_event_name="PostToolUse",
                tool_name="SubagentHandback", tool_input={"message": REPORT + ("x" * 5000)},
                tool_response={"success": True}, tool_use_id="toolu_h")
    run_hook("record", post)
    assert stop(project, "agent-w1", "implementer", tr, "") is None  # report_valid passed
    report = (project / ".harness" / "runs" / "T-001" / "a1" / "report.md").read_text(encoding="utf-8")
    assert "Implemented T-001" in report and report.rstrip().endswith("x")  # whole, not cut at max_payload_chars


def test_stop_without_transcript_and_dispatch_is_not_an_alert(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    from tests.test_flow import stop

    stop(project, "helper-1", "orchestrator", project / "nope" / "agent-helper-1.jsonl")
    assert db.one(conn, "SELECT id FROM alerts WHERE kind='uncorrelated_subagent'") is None
    real = project / "t" / "agent-x.jsonl"
    real.parent.mkdir(parents=True)
    real.write_text("{}\n", encoding="utf-8")
    stop(project, "x", "Explore", real)
    assert db.one(conn, "SELECT id FROM alerts WHERE kind='uncorrelated_subagent'") is not None
