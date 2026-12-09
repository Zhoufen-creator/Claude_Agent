"""M8.1 (docs v0.11.1, D-130): summaries not cut and prepared in the background, `trim-check` returns `allow`,
the model name, doctor check 15's probe timeout. One section per acceptance criterion of PROJECT_SPEC M8.1.
The live checks are in reports/M8.1-report.md."""

from __future__ import annotations

import copy
import io
import json
import os
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from harness import config, doctor, hooks, pin
from harness import plan as planmod
from harness.dashboard import app as dashboard_app
from harness.dashboard import prefetch, summary
from harness.hooks import trim_check
from tests.conftest import FIXTURES, card, make_plan, submit_and_approve
from tests.test_approval import PIN, logged_in, pid_of
from tests.test_m8 import FakeOllama, client_for, closed_port_url, set_summary, summary_html, summary_items


@pytest.fixture
def ollama() -> Any:
    f = FakeOllama()
    yield f
    f.close()


def docs_text(name: str) -> str | None:
    p = Path(__file__).resolve().parent.parent / "docs" / name
    return p.read_text(encoding="utf-8").replace("\r\n", "\n") if p.is_file() else None


# ================================================================ 1. 200-character schema, prompt s2, no cutting


def test_format_schema_allows_200_characters(cfg) -> None:  # type: ignore[no-untyped-def]
    body = summary.request_body(cfg, card("T-001"), think=True)
    props = body["format"]["properties"]
    assert props["main"]["maxLength"] == 200 and props["steps"]["items"]["maxLength"] == 200
    assert props["steps"]["minItems"] == 1 and props["steps"]["maxItems"] == 5
    assert summary.valid({"main": "x" * 200, "steps": ["y" * 200]})
    assert not summary.valid({"main": "x" * 201, "steps": ["y"]})  # still a safety net


def test_prompt_is_s2() -> None:
    assert summary.PROMPT_VERSION == "s2"
    p = summary.PROMPT_S2.format(language="Vietnamese")
    assert "each one concrete action in at most about 15 words" in p and "Finish every sentence." in p
    doc = docs_text("INTEGRATION.md")
    if doc is None:
        pytest.skip("docs/ not present (it is gitignored)")
    start = doc.index("- Prompt `s2`")
    quoted = doc[doc.index("> ", start) + 2:doc.index("\n", doc.index("> ", start))]
    assert p == quoted  # verbatim from INTEGRATION §2a


def test_prompt_version_is_part_of_the_cache_key(cfg, monkeypatch: pytest.MonkeyPatch) -> None:  # type: ignore[no-untyped-def]
    c = card("T-001")
    k2 = summary.cache_key(cfg, c)
    monkeypatch.setattr(summary, "PROMPT_VERSION", "s1")
    assert summary.cache_key(cfg, c) != k2  # summaries made with the s1 prompt are not reused


def test_s1_cache_entries_are_not_reused(project: Path, ollama, monkeypatch: pytest.MonkeyPatch) -> None:  # type: ignore[no-untyped-def]
    cfg = set_summary(project, endpoint=ollama.url)
    c = card("T-001")
    monkeypatch.setattr(summary, "PROMPT_VERSION", "s1")
    summary._store(summary.cache_key(cfg, c), cfg["summary"]["model"], {"main": "old s1", "steps": ["cut mid"]})
    monkeypatch.setattr(summary, "PROMPT_VERSION", "s2")
    out = summary.get(cfg, c)
    assert out and out["main"] != "old s1" and len(ollama.requests) == 1
    assert ollama.requests[0]["messages"][0]["content"] == summary.prompt(cfg)


def test_dashboard_never_cuts_text(project: Path, cfg, conn, ollama, monkeypatch: pytest.MonkeyPatch) -> None:  # type: ignore[no-untyped-def]
    long_step = "Sửa `src/a.py` " + "để " * 60 + "xong."
    long_main = "M" * 199 + "."
    monkeypatch.setattr(summary, "ask", lambda _c, _card, _client=None: {"main": long_main, "steps": [long_step]})
    cfg2 = set_summary(project, endpoint=ollama.url)
    planmod.submit(conn, project, cfg, make_plan(card("T-001")))
    html = summary_html(client_for(cfg2), pid_of(project), "T-001")
    assert long_main in html and "để " * 60 + "xong." in html


@pytest.mark.skipif(os.environ.get("HARNESS_LIVE_OLLAMA") != "1",
                    reason="live: set HARNESS_LIVE_OLLAMA=1 with Ollama and summary.model installed")
def test_real_model_finishes_every_step() -> None:
    """Live check of the criterion on the owner's sample cards (run for reports/M8.1-report.md)."""
    cfg = config.defaults()
    tpl = config.template_text("skills/task-card/SKILL.md")
    example = json.loads(tpl[tpl.index("```json\n") + 8:tpl.index("\n```", tpl.index("```json\n"))])
    trim_card = {"title": "Add the trim-check PreToolUse hook",
                 "description": "Create harness/hooks/trim_check.py: in writer subagents rewrite an allowlisted check "
                                "command without shell operators into harness trim -n N -- <command> through "
                                "updatedInput. Register the hook in harness/templates/settings.json. Main session "
                                "and reviewer commands stay unchanged.",
                 "acceptance_criteria": ["implementer Bash call `python -m pytest -q` is rewritten",
                                         "reviewer calls are untouched", "a failing command still fails"],
                 "files": ["harness/hooks/trim_check.py", "harness/templates/settings.json", "tests/test_trim.py"],
                 "checks": ["python -m pytest -q tests/test_trim.py"]}
    for c in (example, trim_card):
        s = summary.ask(cfg, c)
        assert s is not None
        for text in (s["main"], *s["steps"]):
            assert len(text) < 200 and text.rstrip().endswith((".", "!", "?", "`", ")")), text


# ================================================================ 2. background summaries


def proposed_plan(conn, project: Path, cfg, *titles: str) -> dict[str, Any]:  # type: ignore[no-untyped-def]
    cards = [card(f"T-00{i + 1}", files=[f"src/{i}.py"], title=t) for i, t in enumerate(titles)]
    out = planmod.submit(conn, project, cfg, make_plan(*cards))
    assert out["status"] == "proposed", out
    return out


def test_proposed_revision_is_summarised_in_background(project: Path, cfg, conn, ollama) -> None:  # type: ignore[no-untyped-def]
    cfg2 = set_summary(project, endpoint=ollama.url)
    proposed_plan(conn, project, cfg, "Task one title", "Task two title")
    pf = prefetch.Prefetcher(cfg2)
    assert pf.scan_once() == 2 and pf.drain() == 2
    assert [json.loads(r["messages"][1]["content"])["title"] for r in ollama.requests] == ["Task one title",
                                                                                           "Task two title"]
    # opening the review page afterwards makes no new request for those cards
    pin.set_pin(PIN, cfg)
    client = logged_in(client_for(cfg2))
    pid = pid_of(project)
    assert "Task two title" in client.get(f"/projects/{pid}/approval").text
    for t in ("T-001", "T-002"):
        assert "Việc chính:" in summary_html(client, pid, t)
    assert len(ollama.requests) == 2


def test_each_revision_is_queued_once(project: Path, cfg, conn, ollama) -> None:  # type: ignore[no-untyped-def]
    cfg2 = set_summary(project, endpoint=ollama.url)
    proposed_plan(conn, project, cfg, "Task one title")
    pf = prefetch.Prefetcher(cfg2)
    assert pf.scan_once() == 1 and pf.scan_once() == 0  # already seen
    pf.drain()
    proposed_plan(conn, project, cfg, "Task one title", "Task two title")  # revision 2
    assert pf.scan_once() == 2
    pf.drain()
    assert len(ollama.requests) == 2  # the unchanged T-001 card came from the cache


def test_nothing_queued_without_a_proposed_revision_or_when_off(project: Path, cfg, conn, ollama) -> None:  # type: ignore[no-untyped-def]
    cfg2 = set_summary(project, endpoint=ollama.url)
    pf = prefetch.Prefetcher(cfg2)
    assert pf.scan_once() == 0  # no plan
    submit_and_approve(conn, project, cfg, make_plan(card("T-001")))
    assert pf.scan_once() == 0  # approved, not proposed
    cfg3 = set_summary(project, endpoint=ollama.url, enabled=False)
    proposed_plan(conn, project, cfg, "Task one title")
    assert prefetch.Prefetcher(cfg3).scan_once() == 0
    assert ollama.requests == []


def test_card_not_ready_yet_loads_on_view(project: Path, cfg, conn, ollama) -> None:  # type: ignore[no-untyped-def]
    cfg2 = set_summary(project, endpoint=ollama.url)
    proposed_plan(conn, project, cfg, "Task one title", "Task two title")
    pf = prefetch.Prefetcher(cfg2)
    assert pf.scan_once() == 2  # queued, not drained yet
    assert "Việc chính:" in summary_html(client_for(cfg2), pid_of(project), "T-002")
    assert len(ollama.requests) == 1
    pf.drain()
    assert len(ollama.requests) == 2  # T-002 came from the cache


def test_background_thread_one_request_at_a_time(project: Path, cfg, conn, ollama) -> None:  # type: ignore[no-untyped-def]
    ollama.delay = 0.3
    cfg2 = set_summary(project, endpoint=ollama.url)
    proposed_plan(conn, project, cfg, "Task one title", "Task two title", "Task three title")
    server_cfg = copy.deepcopy(cfg2)
    server_cfg["dashboard"]["poll_ms"] = 50
    pf = prefetch.Prefetcher(server_cfg)
    pf.start()
    try:
        client = client_for(cfg2)
        pid = pid_of(project)
        views = [threading.Thread(target=summary_html, args=(client, pid, t)) for t in ("T-003", "T-002")]
        for v in views:
            v.start()
        for v in views:
            v.join()
        deadline = time.monotonic() + 10
        while len(ollama.requests) < 3 and time.monotonic() < deadline:
            time.sleep(0.05)
        time.sleep(0.3)
    finally:
        pf.stop(5)
    assert len(ollama.requests) == 3  # three cards, each summarised once, by the thread or a view
    assert ollama.max_inflight == 1
    assert pf.thread is not None and not pf.thread.is_alive()


def test_prefetch_survives_errors(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    proposed_plan(conn, project, cfg, "Task one title", "Task two title")
    seen: list[str] = []

    def flaky(_cfg: dict[str, Any], c: dict[str, Any]) -> None:
        seen.append(c["id"])
        if c["id"] == "T-001":
            raise RuntimeError("bug")

    pf = prefetch.Prefetcher(config.load(project), get=flaky)
    pf.scan_once()
    assert pf.drain() == 2 and seen == ["T-001", "T-002"]


def test_serve_starts_and_stops_the_prefetcher(monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[str] = []

    class Spy:
        def __init__(self, cfg: dict[str, Any]) -> None:
            pass

        def start(self) -> None:
            started.append("start")

        def stop(self) -> None:
            started.append("stop")

    import uvicorn

    monkeypatch.setattr(prefetch, "Prefetcher", Spy)
    monkeypatch.setattr(uvicorn, "run", lambda *_a, **_k: started.append("run"))
    dashboard_app.serve(config.defaults(), port=1)
    assert started == ["start", "run", "stop"]


# ================================================================ 3. trim-check returns allow


def recorded() -> dict[str, Any]:
    """PreToolUse payload recorded live in M8.1 (Claude Code 2.1.340, writer subagent, default permission mode)."""
    return json.loads((FIXTURES / "hook-payloads" / "pre_bash_writer_check.json").read_text(encoding="utf-8"))


def test_trim_check_returns_allow_with_updated_input(cfg) -> None:  # type: ignore[no-untyped-def]
    p = recorded()
    assert (p["agent_type"], p["permission_mode"], p["tool_name"]) == ("implementer", "default", "Bash")
    out = trim_check.evaluate(cfg, p)
    assert out is not None
    hso = out["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow" and hso["permissionDecisionReason"]
    assert hso["updatedInput"] == {**p["tool_input"],
                                   "command": "harness trim -n 60 -- python -m pytest -q test_deny.py"}


def test_trim_hook_entrypoint_returns_allow(project: Path) -> None:
    p = {**recorded(), "cwd": str(project)}
    out = io.StringIO()
    hooks.run("trim-check", io.StringIO(json.dumps(p)), out)
    assert json.loads(out.getvalue())["hookSpecificOutput"]["permissionDecision"] == "allow"


def test_deny_rule_still_blocks_rewritten_command_live_evidence() -> None:
    """The live M8.1 run: a deny rule on the rewritten command beat the hook's `allow`.

    Claude Code's own permission engine cannot run in a unit test, so this pins what the run recorded: the
    payload above was rewritten by `harness hook trim-check` with `allow`, the project's settings denied
    `Bash(harness trim -n 60 -- python -m pytest -q test_deny.py)`, and Claude Code logged
    "Hook returned 'allow' for Bash, but deny rule overrides". Same result as M8 run E with a probe hook.
    """
    p = recorded()
    deny_rule = "Bash(harness trim -n 60 -- python -m pytest -q test_deny.py)"
    rewritten = trim_check.evaluate(config.defaults(), p)["hookSpecificOutput"]["updatedInput"]["command"]  # type: ignore[index]
    assert deny_rule == f"Bash({rewritten})"  # the rule matched exactly the command the hook produced
    report = Path(__file__).resolve().parent.parent / "reports" / "M8.1-report.md"
    if not report.is_file():
        pytest.skip("reports/ not present (it is gitignored)")
    text = report.read_text(encoding="utf-8")
    assert "Hook returned 'allow' for Bash, but deny rule overrides" in text and deny_rule in text


# ================================================================ 4. model name


def test_template_model_is_the_owners() -> None:
    assert config.defaults()["summary"]["model"] == "qwen3:4b-instruct-2507-q4_K_M"


# ================================================================ 5. doctor check 15 probe timeout


def test_doctor_probe_timeout_is_3_seconds(cfg, monkeypatch: pytest.MonkeyPatch) -> None:  # type: ignore[no-untyped-def]
    assert cfg["summary"]["probe_timeout_s"] == 3 and cfg["summary"]["timeout_s"] == 30
    seen: list[Any] = []
    real = httpx.Client

    def spy(*a: Any, **k: Any) -> httpx.Client:
        seen.append(k.get("timeout"))
        return real(*a, **k)

    monkeypatch.setattr(summary.httpx, "Client", spy)
    cfg = copy.deepcopy(cfg)
    cfg["summary"]["endpoint"] = closed_port_url()
    doctor.check_summary(doctor.Report(), cfg)
    assert seen == [3]


def test_doctor_does_not_wait_on_a_hung_ollama(cfg, ollama) -> None:  # type: ignore[no-untyped-def]
    ollama.delay = 6
    cfg = copy.deepcopy(cfg)
    cfg["summary"]["endpoint"] = ollama.url
    r = doctor.Report()
    t = time.monotonic()
    doctor.check_summary(r, cfg)
    assert time.monotonic() - t < 5
    lv, msg = summary_items(r)[0]
    assert lv == "WARN" and "does not answer" in msg


def test_probe_timeout_validated() -> None:
    cfg = config.defaults()
    cfg["summary"]["probe_timeout_s"] = 0
    assert "summary.probe_timeout_s must be a number > 0" in config.validate(cfg)

