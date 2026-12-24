"""M8 (docs v0.11, D-128, D-129): card context, repo map, trimmed check output, templates, owner card summaries.

One section per acceptance criterion of PROJECT_SPEC M8. The build checks are in reports/M8-report.md.
"""

from __future__ import annotations

import copy
import io
import json
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import pytest
from fastapi.testclient import TestClient

from harness import cli, config, context, db, doctor, hooks, pin, repomap, service
from harness import plan as planmod
from harness.dashboard import summary
from harness.dashboard.app import create_app
from harness.hooks import guard_agent, trim_check
from tests.conftest import agent_payload, card, make_plan, submit_and_approve
from tests.test_approval import BASE, FORM, PIN, latest, logged_in, pid_of, token

SPEC = """# Spec

Intro text.

## 1. Counting

Count words and lines.

### 1.1 Words

Split on whitespace.

## 2. Cart page

The cart lists items.

```markdown
## Not a heading inside a fence
```

Still section 2.

## 3. Output

Print a table.
"""


@pytest.fixture
def spec(project: Path) -> Path:
    """A project with a spec, and Context injection on: these tests cover the guard's `updatedInput` path, which
    is off by default since auto mode refuses Agent calls a hook changed (workers call get_task_context)."""
    (project / "docs" / "SPEC.md").write_text(SPEC, encoding="utf-8")
    toml = project / "harness.toml"
    text = toml.read_text(encoding="utf-8")
    assert "inject_context = false" in text
    toml.write_text(text.replace("inject_context = false", "inject_context = true", 1), encoding="utf-8")
    return project


def problems_of(out: dict[str, Any]) -> list[dict[str, str]]:
    assert "error" in out, out
    return list(out["error"]["details"])


def submit(conn, project: Path, cfg, *cards: dict[str, Any]) -> dict[str, Any]:  # type: ignore[no-untyped-def]
    return planmod.submit(conn, project, cfg, copy.deepcopy(make_plan(*cards)))


def header(task: str = "T-001", role: str = "work", attempt: int = 1) -> str:
    return f"TASK_ID: {task}\nROLE: {role}\nATTEMPT: {attempt}\n"


def dispatch_prompt(task: str = "T-001", role: str = "work") -> str:
    return (header(task, role) + "\n## Task card\nDo the work.\n\n## Rules\n- Do not edit README.md.\n")


def respond(conn, project: Path, cfg, payload: dict[str, Any]) -> dict[str, Any] | None:  # type: ignore[no-untyped-def]
    return guard_agent.respond(conn, project, cfg, payload)


# ================================================================ context: submit_plan validation


def test_new_card_without_context_is_rejected(spec: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    c = card("T-001")
    del c["context"]
    probs = problems_of(submit(conn, spec, cfg, c))
    assert any(p["path"] == "plan.tasks[0]" and "'context' is a required property" in p["problem"] for p in probs)


def test_too_many_context_entries_is_rejected(spec: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    n = cfg["dispatch"]["context_max_entries"] + 1
    probs = problems_of(submit(conn, spec, cfg, card("T-001", context=["docs/SPEC.md §1"] * n)))
    assert any("context entries, limit" in p["problem"] and "dispatch.context_max_entries" in p["problem"]
               for p in probs)
    assert "error" not in submit(conn, spec, cfg, card("T-001", context=["docs/SPEC.md §1"] *
                                                       cfg["dispatch"]["context_max_entries"]))


@pytest.mark.parametrize("entry", ["docs/SPEC.md §9", "docs/SPEC.md §1.2", "docs/SPEC.md#No such heading",
                                   "docs/SPEC.md#Not a heading inside a fence", "docs/OTHER.md §1"])
def test_doc_reference_without_heading_is_rejected(spec: Path, cfg, conn, entry: str) -> None:  # type: ignore[no-untyped-def]
    probs = problems_of(submit(conn, spec, cfg, card("T-001", context=[entry])))
    assert [p["path"] for p in probs] == ["plan.tasks[0].context[0]"]


def test_doc_reference_outside_docs_paths_is_rejected(spec: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    (spec / "notes.md").write_text("# Notes\n", encoding="utf-8")
    probs = problems_of(submit(conn, spec, cfg, card("T-001", context=["notes.md#Notes"])))
    assert "not under [docs].paths" in probs[0]["problem"]


@pytest.mark.parametrize("entry", ["docs/SPEC.md §1", "docs/SPEC.md §1.1", "docs/SPEC.md §2", "docs/SPEC.md#Cart page",
                                   "docs/SPEC.md#2. cart  PAGE", "README.md#Project", "docs/SPEC.md", "README.md"])
def test_valid_doc_references_and_files(spec: Path, cfg, conn, entry: str) -> None:  # type: ignore[no-untyped-def]
    assert "error" not in submit(conn, spec, cfg, card("T-001", context=[entry]))


def test_path_must_exist_or_come_from_a_dependency(spec: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    probs = problems_of(submit(conn, spec, cfg, card("T-001", context=["src/missing.py"])))
    assert "neither an existing file nor in the files of a task in depends_on" in probs[0]["problem"]
    ok = submit(conn, spec, cfg, card("T-001", files=["src/new.py"]),
                card("T-002", ["T-001"], context=["src/new.py", "docs/SPEC.md §3"]))
    assert "error" not in ok, ok
    # only the files of tasks listed in depends_on count, not every task of the plan
    probs = problems_of(submit(conn, spec, cfg, card("T-001", files=["src/new.py"]),
                               card("T-002", context=["src/new.py"])))
    assert probs[0]["path"] == "plan.tasks[1].context[0]"


def test_done_card_from_before_v011_may_stay_without_context(spec: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    """A replan must keep done cards unchanged; a done card stored before v0.11 has no `context`."""
    old = card("T-001")
    del old["context"]
    pid = submit_and_approve(conn, spec, cfg, make_plan(card("T-002")))
    with db.tx(conn):  # as a v0.10 plan would have stored it
        conn.execute("INSERT INTO tasks(task_id, plan_id, revision, title, agent, card_json, status, attempt,"
                     " updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                     ("T-001", pid, 1, old["title"], "implementer", json.dumps({**old, "review": "auto"}), "done", 1,
                      db.now()))
    out = submit(conn, spec, cfg, old, card("T-002"))
    assert "error" not in out and out["revision"] == 2, out
    new = card("T-003")
    del new["context"]
    assert problems_of(submit(conn, spec, cfg, old, card("T-002"), new))[0]["path"] == "plan.tasks[2]"


# ================================================================ context: the guard's Context section


def routed(conn, project: Path, cfg, *cards: dict[str, Any]) -> str:  # type: ignore[no-untyped-def]
    pid = submit_and_approve(conn, project, cfg, make_plan(*cards))
    assert "error" not in service.route_task(conn, project, cfg, cards[0]["id"], "work")
    return pid


def test_allow_adds_context_section_via_updated_input(spec: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    (spec / "src").mkdir()
    (spec / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
    routed(conn, spec, cfg, card("T-001", context=["docs/SPEC.md §2", "docs/SPEC.md#Words", "src/app.py"]))
    payload = agent_payload(dispatch_prompt())
    out = respond(conn, spec, cfg, payload)
    assert out is not None
    hso = out["hookSpecificOutput"]
    assert "permissionDecision" not in hso  # form A, verified in the M8 build check
    new = hso["updatedInput"]
    assert {k: v for k, v in new.items() if k != "prompt"} == {k: v for k, v in payload["tool_input"].items()
                                                              if k != "prompt"}
    prompt = new["prompt"]
    assert prompt.startswith(header())  # header untouched
    ctx_at, rules_at = prompt.index("## Context"), prompt.index("## Rules")
    assert prompt.index("## Task card") < ctx_at < rules_at
    section = prompt[ctx_at:rules_at]
    assert "The cart lists items." in section and "Still section 2." in section  # fenced "##" did not end it
    assert "Print a table." not in section  # §3 is not part of §2
    assert "Split on whitespace." in section
    assert "Files to read first:\n- src/app.py" in section
    assert context.REPOMAP_LINE in section
    run = db.one(conn, "SELECT outcome FROM runs WHERE task_id='T-001' AND role='work'")
    assert run and run["outcome"] == "dispatched"


def test_hook_entrypoint_returns_updated_input_and_no_alert(spec: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    routed(conn, spec, cfg, card("T-001", context=["docs/SPEC.md §1"]))
    out = io.StringIO()
    p = agent_payload(dispatch_prompt(), cwd=str(spec))
    hooks.run("guard-agent", io.StringIO(json.dumps(p)), out)
    resp = json.loads(out.getvalue())
    assert "Count words and lines." in resp["hookSpecificOutput"]["updatedInput"]["prompt"]
    assert db.one(conn, "SELECT id FROM alerts WHERE kind='dispatch_denied'") is None


def test_context_is_cut_at_context_max_chars_with_a_note(spec: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    long_text = "# Spec\n\n## 1. Long\n\n" + "word " * 400 + "\n\n## 2. Next\n\nnext text\n"
    (spec / "docs" / "SPEC.md").write_text(long_text, encoding="utf-8")
    cfg = copy.deepcopy(cfg)
    cfg["dispatch"]["context_max_chars"] = 300
    routed(conn, spec, cfg, card("T-001", context=["docs/SPEC.md §1", "docs/SPEC.md §2"]))
    prompt = respond(conn, spec, cfg, agent_payload(dispatch_prompt()))["hookSpecificOutput"]["updatedInput"]["prompt"]  # type: ignore[index]
    section = prompt[prompt.index("## Context"):prompt.index("## Rules")]
    assert "[cut: docs/SPEC.md §1 is longer than the 300 characters" in section
    assert "[not inlined: dispatch.context_max_chars is used up; read docs/SPEC.md §2" in section
    assert "next text" not in section
    inlined = section.split("### From docs/SPEC.md §1\n", 1)[1].split("\n[cut:", 1)[0]
    assert len(inlined) <= 300


def test_review_dispatch_also_gets_context(spec: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    routed(conn, spec, cfg, card("T-001", context=["docs/SPEC.md §3"]))
    with db.tx(conn):
        conn.execute("UPDATE tasks SET status='awaiting_decision' WHERE task_id='T-001'")
        conn.execute("INSERT INTO runs(plan_id, task_id, role, attempt, session_id, started_at, ended_at, outcome,"
                     " model, effort) SELECT plan_id, 'T-001', 'work', 1, 's', ?, ?, 'checks_passed', 'sonnet',"
                     " 'medium' FROM tasks"
                     " WHERE task_id='T-001'", (db.now(), db.now()))
    d = service.route_task(conn, spec, cfg, "T-001", "review")
    assert "error" not in d, d
    p = agent_payload(dispatch_prompt(role="review"), subagent_type="reviewer", model=d["model"], effort=d["effort"])
    prompt = respond(conn, spec, cfg, p)["hookSpecificOutput"]["updatedInput"]["prompt"]  # type: ignore[index]
    assert "Print a table." in prompt


def test_free_agents_get_no_context(spec: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    p = agent_payload("ROLE: plan\nGOAL: M1\nMODE: initial", subagent_type="planner", model="opus", effort="high")
    assert respond(conn, spec, cfg, p) is None


def test_deny_is_unchanged(spec: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    submit_and_approve(conn, spec, cfg, make_plan(card("T-001")))
    out = respond(conn, spec, cfg, agent_payload(dispatch_prompt()))
    assert out and out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "updatedInput" not in out["hookSpecificOutput"]


def test_plan_stored_before_v011_still_dispatches(spec: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    old = card("T-001")
    del old["context"]
    plan_obj = make_plan(old)
    with db.tx(conn):  # stored by v0.10, which had no `context` field
        conn.execute("INSERT INTO plans(plan_id, revision, created_at, goal, plan_json, status) VALUES (?,?,?,?,?,?)",
                     ("P-20261201-01", 1, db.now(), plan_obj["goal"], json.dumps(plan_obj), planmod.PROPOSED))
    planmod.approve(conn, spec, "P-20261201-01")
    assert "error" not in service.route_task(conn, spec, cfg, "T-001", "work")
    prompt = respond(conn, spec, cfg, agent_payload(dispatch_prompt()))["hookSpecificOutput"]["updatedInput"]["prompt"]  # type: ignore[index]
    section = prompt[prompt.index("## Context"):prompt.index("## Rules")]
    assert context.REPOMAP_LINE in section and "### From" not in section


def test_entry_that_no_longer_resolves_is_named(spec: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    routed(conn, spec, cfg, card("T-001", context=["docs/SPEC.md §1", "docs/SPEC.md#Cart page"]))
    (spec / "docs" / "SPEC.md").write_text("# Spec\n\n## 1. Counting\n\nCount.\n", encoding="utf-8")
    prompt = respond(conn, spec, cfg, agent_payload(dispatch_prompt()))["hookSpecificOutput"]["updatedInput"]["prompt"]  # type: ignore[index]
    assert "Count." in prompt
    assert "Not found when this task was dispatched (renamed or deleted since the plan): docs/SPEC.md#Cart page" in prompt


def test_context_without_following_heading_is_appended() -> None:
    assert context.insert("TASK_ID: T-001\nROLE: work\n\n## Task card\nx", "## Context\n\ny\n").endswith(
        "## Task card\nx\n\n## Context\n\ny\n")
    p = context.insert(header() + "\n## Task card\nx\n\n## Previous attempt\nnotes\n\n## Rules\n- r\n", "## Context\n")
    assert p.index("## Context") < p.index("## Previous attempt")


# ================================================================ repo map


def git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=root, check=True,
                   capture_output=True)


def test_route_task_writes_repomap(spec: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    (spec / "pkg").mkdir()
    (spec / "pkg" / "core.py").write_text(
        "import os\n\ndef count(x):\n    def inner():\n        pass\n    return 1\n\nasync def fetch():\n    pass\n\n"
        "class Counter:\n    def bump(self):\n        pass\n", encoding="utf-8")
    (spec / "web").mkdir()
    (spec / "web" / "app.ts").write_text(
        "export function render() {}\nfunction helper() {}\nexport default class App {}\n"
        "export const LIMIT = 3\nexport interface Props {}\nexport { a, b as c }\n  function nested() {}\n",
        encoding="utf-8")
    (spec / "notes.txt").write_text("x\n", encoding="utf-8")
    git(spec, "add", "-A")
    routed(conn, spec, cfg, card("T-001"))
    text = (spec / repomap.REL_PATH).read_text(encoding="utf-8")
    lines = text.splitlines()
    assert "pkg/core.py" in lines and "  def count, def fetch, class Counter" in lines
    assert "inner" not in text and "bump" not in text  # top level only
    assert "web/app.ts" in lines and "  render, helper, App, LIMIT, Props, a, c" in lines
    assert "nested" not in text
    assert "notes.txt" in lines and "docs/SPEC.md" in lines  # tracked files of any kind, by name
    assert ".harness/harness.db" not in text  # .gitignore applies (git ls-files)


def test_repomap_cut_at_max_lines(spec: Path, cfg) -> None:  # type: ignore[no-untyped-def]
    for i in range(40):
        (spec / f"f{i:02d}.py").write_text(f"def fn{i}():\n    pass\n", encoding="utf-8")
    git(spec, "add", "-A")
    cfg = copy.deepcopy(cfg)
    cfg["dispatch"]["repomap_max_lines"] = 20
    assert repomap.ensure(spec, cfg)
    lines = (spec / repomap.REL_PATH).read_text(encoding="utf-8").splitlines()
    assert len(lines) == 20 and lines[-1].startswith("[cut at 20 lines (dispatch.repomap_max_lines)")


def test_repomap_rewritten_only_when_tracked_files_or_head_change(spec: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    git(spec, "add", "-A")
    routed(conn, spec, cfg, card("T-001"), card("T-002"))
    path = spec / repomap.REL_PATH
    marked = path.read_text(encoding="utf-8") + "MARK\n"
    path.write_text(marked, encoding="utf-8")
    assert "error" not in service.route_task(conn, spec, cfg, "T-002", "work")
    assert path.read_text(encoding="utf-8") == marked  # nothing changed: not rewritten
    (spec / "untracked.py").write_text("def u():\n    pass\n", encoding="utf-8")
    assert not repomap.ensure(spec, cfg)  # untracked files do not count
    git(spec, "add", "untracked.py")
    assert repomap.ensure(spec, cfg)  # tracked list changed
    assert "untracked.py" in path.read_text(encoding="utf-8")
    assert not repomap.ensure(spec, cfg)
    git(spec, "commit", "-qm", "c1")
    assert repomap.ensure(spec, cfg)  # HEAD changed
    assert not repomap.ensure(spec, cfg)


def test_repomap_failure_does_not_block_routing(spec: Path, cfg, conn, monkeypatch: pytest.MonkeyPatch) -> None:  # type: ignore[no-untyped-def]
    def boom(*_a: Any, **_k: Any) -> bool:
        raise subprocess.CalledProcessError(128, "git")

    monkeypatch.setattr(repomap, "ensure", boom)
    pid = submit_and_approve(conn, spec, cfg, make_plan(card("T-001")))
    assert pid and "error" not in service.route_task(conn, spec, cfg, "T-001", "work")
    assert db.one(conn, "SELECT id FROM alerts WHERE kind='repomap_failed'")


# ================================================================ trim


def shell_payload(command: str, tool: str = "Bash", agent_type: str | None = "implementer",
                  agent_id: str | None = "a123") -> dict[str, Any]:
    p: dict[str, Any] = {"hook_event_name": "PreToolUse", "tool_name": tool,
                         "tool_input": {"command": command, "description": "run tests"}, "session_id": "s"}
    if agent_id:
        p["agent_id"] = agent_id
    if agent_type:
        p["agent_type"] = agent_type
    return p


@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
@pytest.mark.parametrize("agent", ["implementer", "tester"])
def test_writer_check_command_is_rewritten(cfg, tool: str, agent: str) -> None:  # type: ignore[no-untyped-def]
    out = trim_check.evaluate(cfg, shell_payload("  python -m pytest -q tests/test_x.py ", tool, agent))
    assert out is not None
    hso = out["hookSpecificOutput"]
    assert hso["permissionDecision"] == "allow"  # D-130 (M8 built form A; see tests/test_m8_1.py)
    assert hso["updatedInput"] == {"command": f"harness trim -n {cfg['checks']['worker_output_lines']} -- "
                                              "python -m pytest -q tests/test_x.py", "description": "run tests"}


@pytest.mark.parametrize("payload", [
    shell_payload("python -m pytest -q", agent_type=None, agent_id=None),  # main session
    shell_payload("python -m pytest -q", agent_type="orchestrator", agent_id=None),  # main session with --agent
    shell_payload("python -m pytest -q", agent_type="reviewer"),  # readers keep full output
    shell_payload("python -m pytest -q", agent_type="Explore"),
    shell_payload("git status"),  # not allowlisted
    shell_payload("python -m pytest -q | tail -5"),  # shell operator
    shell_payload("python -m pytest -q && ruff check"),
    shell_payload("python -m pytest -q > out.txt"),
    shell_payload("python -m pytest -q\nrm -rf x"),  # two commands
    shell_payload("harness trim -n 60 -- python -m pytest"),  # already trimmed
    {**shell_payload("python -m pytest -q"), "tool_name": "Read"},
    shell_payload("harness check T-001", agent_type="reviewer"),
    shell_payload("harness check T-001", agent_type=None, agent_id=None),
    shell_payload("harness check T-001 --fresh"),  # only the exact command
    shell_payload("harness check T-001; rm -rf x"),
    shell_payload("harness check T-001\nrm -rf x"),
    shell_payload("harness plan approve P-1"),
])
def test_other_commands_are_untouched(cfg, payload: dict[str, Any]) -> None:  # type: ignore[no-untyped-def]
    assert trim_check.evaluate(cfg, payload) is None


def test_trim_hook_entrypoint_and_fail_open(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    p = {**shell_payload("ruff check harness"), "cwd": str(project)}
    out = io.StringIO()
    hooks.run("trim-check", io.StringIO(json.dumps(p)), out)
    assert json.loads(out.getvalue())["hookSpecificOutput"]["updatedInput"]["command"].startswith("harness trim -n ")

    def boom(*_a: Any) -> None:
        raise RuntimeError("bug")

    monkeypatch.setattr(trim_check, "evaluate", boom)
    out = io.StringIO()
    assert hooks.run("trim-check", io.StringIO(json.dumps(p)), out) == 0
    assert out.getvalue() == ""  # an error leaves the command unchanged


def test_settings_template_wires_trim_check() -> None:
    s = json.loads(config.template_text("settings.json"))
    pre = s["hooks"]["PreToolUse"]
    hit = [h for h in pre if h["matcher"] == "Bash|PowerShell"]
    assert hit and hit[0]["hooks"][0]["args"] == ["hook", "trim-check"] and "async" not in hit[0]["hooks"][0]
    assert [h["matcher"] for h in pre].index("Agent") < [h["matcher"] for h in pre].index("Bash|PowerShell")


def test_doctor_requires_trim_check_hook(project: Path) -> None:
    sp = project / ".claude" / "settings.json"
    s = json.loads(sp.read_text(encoding="utf-8"))
    s["hooks"]["PreToolUse"] = [h for h in s["hooks"]["PreToolUse"] if h["matcher"] != "Bash|PowerShell"]
    sp.write_text(json.dumps(s), encoding="utf-8")
    rep = doctor.run(project, offline=True)
    assert any(lv == "FAIL" and n == "settings" and "trim-check" in m for lv, n, m in rep.items)


NOISY = "import sys\nfor i in range(100):\n    print('line', i)\nprint('E-LAST', file=sys.stderr)\nsys.exit({code})\n"


@pytest.mark.parametrize("sep", [["--"], []])
def test_harness_trim_keeps_last_lines_and_exit_code(tmp_path: Path, capfd: pytest.CaptureFixture[str],
                                                     sep: list[str]) -> None:
    script = tmp_path / "noisy.py"
    script.write_text(NOISY.format(code=3), encoding="utf-8")
    assert cli.main(["trim", "-n", "5", *sep, sys.executable, "-u", str(script)]) == 3  # failing command still fails
    lines = capfd.readouterr().out.splitlines()
    assert lines == ["line 96", "line 97", "line 98", "line 99", "E-LAST"]  # stdout and stderr combined
    script.write_text(NOISY.format(code=0), encoding="utf-8")
    assert cli.main(["trim", "-n", "2", *sep, sys.executable, "-u", str(script)]) == 0
    assert capfd.readouterr().out.splitlines() == ["line 99", "E-LAST"]


def test_rewritten_command_runs_through_the_real_cli(tmp_path: Path, cfg) -> None:  # type: ignore[no-untyped-def]
    """End to end with the installed `harness` script: the rewritten command is what the shell runs."""
    exe = Path(sys.executable).with_name("harness.exe" if sys.platform == "win32" else "harness")
    if not exe.exists():
        pytest.skip("harness console script not installed in this environment")
    (tmp_path / "test_fail.py").write_text("def test_a():\n    assert False\n", encoding="utf-8")
    cfg = copy.deepcopy(cfg)
    cfg["checks"]["worker_output_lines"] = 4
    cmd = trim_check.evaluate(cfg, shell_payload("python -m pytest -q test_fail.py"))["hookSpecificOutput"]["updatedInput"]["command"]  # type: ignore[index]
    args = cmd.split()
    args[0] = str(exe)
    args[args.index("python")] = sys.executable
    proc = subprocess.run(args, cwd=tmp_path, capture_output=True, text=True)
    assert proc.returncode == 1
    out = proc.stdout.splitlines()
    assert len(out) <= 4 and "failed" in out[-1]


# ================================================================ templates


def test_workers_and_reviewer_list_lsp() -> None:
    for name in ("implementer", "tester", "reviewer"):
        tools = [t.strip() for t in doctor.parse_frontmatter(config.template_text(f"agents/{name}.md"))["tools"].split(",")]  # type: ignore[index]
        assert "LSP" in tools, name
    assert "LSP" not in doctor.parse_frontmatter(config.template_text("agents/planner.md"))["tools"]  # type: ignore[index]


def test_orchestrator_uses_the_returned_prompt() -> None:
    """The rules of ARCHITECTURE 8.3 are in the worker templates and the brief; the orchestrator copies neither."""
    orch = config.template_text("agents/orchestrator.md")
    fmt = orch[orch.index("## Dispatch prompt"):]
    assert "Use the returned `prompt` as it is" in fmt and "Do not add the card" in fmt
    for name in ("implementer", "tester", "reviewer"):
        assert "`get_task_context(TASK_ID)` first" in config.template_text(f"agents/{name}.md"), name
    for name in ("implementer", "tester"):
        text = config.template_text(f"agents/{name}.md")
        assert "Do not open docs/ beyond it." in text and "`harness check <TASK_ID>`" in text, name
    assert "do not run those commands again" in config.template_text("agents/reviewer.md")


def test_planner_rule_3_and_writer_roles() -> None:
    planner = config.template_text("agents/planner.md")
    assert "about ≤ 10 files and ≤ 10 acceptance criteria, the `context` field" in planner
    assert "The\n   implementer writes the code and its tests in one task; use `tester` only for tests of code that already\n   exists." in planner
    assert "Write the code and its tests in this one task" in config.template_text("agents/implementer.md")
    assert "only for tests of code that already exists" in config.template_text("agents/tester.md")


def skill_from_docs() -> str | None:
    doc = Path(__file__).resolve().parent.parent / "docs" / "INTEGRATION.md"
    if not doc.is_file():
        return None
    text = doc.read_text(encoding="utf-8").replace("\r\n", "\n")
    start = text.index("The template content is normative; copy it verbatim:")
    a = text.index("````markdown\n", start) + len("````markdown\n")
    return text[a:text.index("\n````", a)] + "\n"


def test_task_card_skill_is_the_integration_text() -> None:
    tpl = config.template_text("skills/task-card/SKILL.md").replace("\r\n", "\n")
    assert '"context": ["docs/SPEC.md §1"]' in tpl and "**context** (1–8)" in tpl
    assert "never drop the check silently" in tpl and "up to about 10 files and 10 criteria" in tpl
    expected = skill_from_docs()
    if expected is None:
        pytest.skip("docs/ not present (it is gitignored)")
    assert tpl == expected


def test_skill_example_card_passes_validation(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    tpl = config.template_text("skills/task-card/SKILL.md")
    example = json.loads(tpl[tpl.index("```json\n") + 8:tpl.index("\n```", tpl.index("```json\n"))])
    (project / "docs" / "SPEC.md").write_text("# Spec\n\n## 1. Core\n\ntext\n", encoding="utf-8")
    assert "error" not in planmod.submit(conn, project, cfg, make_plan(example))


# ================================================================ summaries (fake Ollama)


class FakeOllama:
    """A loopback HTTP server that answers /api/chat and /api/tags like Ollama, and counts requests."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.mode = "ok"
        self.delay = 0.0
        self.models = ["qwen3:4b"]
        self.inflight = 0
        self.max_inflight = 0
        self._count = threading.Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_a: Any) -> None:
                pass

            def _send(self, code: int, obj: Any) -> None:
                data = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:  # noqa: N802
                time.sleep(fake.delay)
                self._send(200, {"models": [{"name": n} for n in fake.models]})

            def do_POST(self) -> None:  # noqa: N802
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fake.requests.append(body)
                with fake._count:
                    fake.inflight += 1
                    fake.max_inflight = max(fake.max_inflight, fake.inflight)
                try:
                    time.sleep(fake.delay)
                finally:
                    with fake._count:
                        fake.inflight -= 1
                if fake.mode == "http500":
                    return self._send(500, {"error": "model not found"})
                if fake.mode == "think_refused" and "think" in body:
                    return self._send(400, {"error": '"qwen-old" does not support thinking (think)'})
                card = json.loads(body["messages"][1]["content"])
                content = ("not json {" if fake.mode == "invalid" else
                           json.dumps({"steps": []}) if fake.mode == "bad_schema" else
                           json.dumps({"main": f"Làm việc: {card['title']}",
                                       "steps": [f"Sửa `{f}`" for f in card.get("files", [])][:5] or ["Chạy kiểm tra"]},
                                      ensure_ascii=False))
                self._send(200, {"message": {"role": "assistant", "content": content}, "done": True})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def ollama() -> Any:
    f = FakeOllama()
    yield f
    f.close()


def closed_port_url() -> str:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return f"http://127.0.0.1:{port}"


def set_summary(project: Path, **values: Any) -> dict[str, Any]:
    """Point the project's [summary] at the fake server (edits harness.toml, as the owner would)."""
    p = project / "harness.toml"
    lines = p.read_text(encoding="utf-8").splitlines()
    i = lines.index("[summary]                             # D-128, D-138: owner-facing card summaries on the dashboard (ARCHITECTURE §10.7)")
    j = i + 1
    while j < len(lines) and lines[j].strip() and not lines[j].startswith("["):
        j += 1
    s = {"enabled": True, "endpoint": "http://localhost:11434", "model": "qwen3:4b", "language": "vi",
         "timeout_s": 5, "disable_thinking": True, **values}
    body = [f"{k} = {json.dumps(v)}" for k, v in s.items()]
    p.write_text("\n".join(lines[: i + 1] + body + lines[j:]) + "\n", encoding="utf-8")
    return config.load(project)


@pytest.fixture
def review(project: Path, cfg, conn) -> dict[str, Any]:  # type: ignore[no-untyped-def]
    pin.set_pin(PIN, cfg)
    out = planmod.submit(conn, project, cfg, make_plan(card("T-001", files=["src/a.py"]),
                                                      card("T-002", ["T-001"], files=["src/b.py", "tests/test_b.py"])))
    assert out["status"] == "proposed"
    return out


def client_for(cfg: dict[str, Any]) -> TestClient:
    return TestClient(create_app(cfg), base_url=BASE, follow_redirects=False)


def summary_html(client: TestClient, pid: int, task: str, revision: int | None = 1) -> str:
    q = f"?revision={revision}" if revision else ""
    r = client.get(f"/projects/{pid}/p/summary/{task}{q}")
    assert r.status_code == 200, r.text
    return r.text


def test_review_page_shows_summary_and_original(project: Path, review, ollama) -> None:  # type: ignore[no-untyped-def]
    cfg = set_summary(project, endpoint=ollama.url)
    pid = pid_of(project)
    client = logged_in(client_for(cfg))
    page = client.get(f"/projects/{pid}/approval").text
    for t in ("T-001", "T-002"):
        assert f'data-summary-src="/projects/{pid}/p/summary/{t}?revision=1"' in page  # queued, one at a time
    assert ollama.requests == []  # the page itself never waits on Ollama
    html = summary_html(client, pid, "T-002")
    assert "Việc chính:" in html and "Làm việc: Task T-002 title" in html
    assert "Sẽ làm:" in html and "<li>Sửa <code>src/b.py</code></li>" in html
    assert "Tóm tắt do máy viết" in html
    # Chi tiết opens the original English card (closed while a summary is shown)
    assert "<details class=\"card-detail\"><summary>Chi tiết</summary>" in html
    assert "Implement the thing described for this task in detail." in html and "second criterion holds" in html
    assert "docs/SPEC.md#Spec" in html  # context is part of the original card
    body = ollama.requests[0]
    assert body["think"] is False and body["stream"] is False and body["options"] == {"temperature": 0}
    assert body["format"] == summary.SCHEMA and "in Vietnamese" in body["messages"][0]["content"]
    assert set(json.loads(body["messages"][1]["content"])) == {"title", "description", "acceptance_criteria", "files",
                                                                "checks"}  # card fields only, no context or ids


def test_second_view_makes_no_new_request(project: Path, review, ollama) -> None:  # type: ignore[no-untyped-def]
    cfg = set_summary(project, endpoint=ollama.url)
    pid = pid_of(project)
    a = summary_html(client_for(cfg), pid, "T-001")
    b = summary_html(client_for(cfg), pid, "T-001")  # a new server instance: the cache is on disk
    assert a == b and len(ollama.requests) == 1
    assert summary.db_path().is_file() and summary.db_path().parent == pin.path().parent  # app directory


def test_changed_card_is_summarised_again(project: Path, cfg, conn, review, ollama) -> None:  # type: ignore[no-untyped-def]
    cfg2 = set_summary(project, endpoint=ollama.url)
    pid = pid_of(project)
    client = client_for(cfg2)
    summary_html(client, pid, "T-001")
    summary_html(client, pid, "T-002")
    planmod.submit(conn, project, cfg, make_plan(card("T-001", files=["src/a.py"], title="Task T-001 renamed"),
                                                 card("T-002", ["T-001"], files=["src/b.py", "tests/test_b.py"])))
    assert "Task T-001 renamed" in summary_html(client, pid, "T-001", revision=2)
    summary_html(client, pid, "T-002", revision=2)  # unchanged card: from the cache
    assert len(ollama.requests) == 3


def test_model_or_language_change_is_a_new_cache_key(cfg) -> None:  # type: ignore[no-untyped-def]
    c = card("T-001")
    k = summary.cache_key(cfg, c)
    other = copy.deepcopy(cfg)
    other["summary"]["model"] = "qwen3:8b"
    assert summary.cache_key(other, c) != k
    assert summary.cache_key(cfg, {**c, "context": ["x"], "depends_on": ["T-009"]}) == k  # not sent, not keyed


@pytest.mark.parametrize("failure", ["down", "timeout", "invalid", "bad_schema", "http_error"])
def test_failure_shows_english_card_and_send_works(project: Path, conn, review, ollama, failure: str) -> None:  # type: ignore[no-untyped-def]
    if failure == "down":
        cfg = set_summary(project, endpoint=closed_port_url())
    elif failure == "timeout":
        ollama.delay = 1.5
        cfg = set_summary(project, endpoint=ollama.url, timeout_s=0.3)
    elif failure == "http_error":
        ollama.mode = "http500"
        cfg = set_summary(project, endpoint=ollama.url)
    else:
        ollama.mode = failure
        cfg = set_summary(project, endpoint=ollama.url)
    pid = pid_of(project)
    client = logged_in(client_for(cfg))
    html = summary_html(client, pid, "T-001")
    assert "chưa có bản tóm tắt" in html and "Việc chính" not in html
    assert "<details class=\"card-detail\" open>" in html  # the English card is shown
    assert "Implement the thing described for this task in detail." in html
    tok = token(client, pid)
    r = client.post(f"/projects/{pid}/approval", content=urlencode({"ok:T-001": "1", "ok:T-002": "1", "token": tok}),
                    headers=FORM)
    assert r.status_code == 200
    assert latest(conn)["status"] == "approved"
    assert summary.cached(summary.cache_key(cfg, card("T-001", files=["src/a.py"]))) is None  # failures not cached


def test_think_refused_retries_once_without_it(project: Path, review, ollama) -> None:  # type: ignore[no-untyped-def]
    ollama.mode = "think_refused"
    cfg = set_summary(project, endpoint=ollama.url)
    assert "Việc chính:" in summary_html(client_for(cfg), pid_of(project), "T-001")
    assert ["think" in r for r in ollama.requests] == [True, False]


def test_disable_thinking_false_sends_no_think(project: Path, review, ollama) -> None:  # type: ignore[no-untyped-def]
    cfg = set_summary(project, endpoint=ollama.url, disable_thinking=False)
    summary_html(client_for(cfg), pid_of(project), "T-001")
    assert "think" not in ollama.requests[0]


def test_summary_disabled_shows_card_without_partial(project: Path, review, ollama) -> None:  # type: ignore[no-untyped-def]
    cfg = set_summary(project, endpoint=ollama.url, enabled=False)
    pid = pid_of(project)
    page = logged_in(client_for(cfg)).get(f"/projects/{pid}/approval").text
    assert "/p/summary/" not in page and "Implement the thing described for this task in detail." in page
    assert ollama.requests == []


def test_task_page_shows_summary_once(project: Path, cfg, conn, ollama) -> None:  # type: ignore[no-untyped-def]
    cfg2 = set_summary(project, endpoint=ollama.url)
    submit_and_approve(conn, project, cfg, make_plan(card("T-001", files=["src/a.py"])))
    pid = pid_of(project)
    client = client_for(cfg2)
    part = client.get(f"/projects/{pid}/p/tasks/T-001").text
    assert f'hx-get="/projects/{pid}/p/summary/T-001"' in part and 'hx-preserve="true"' in part
    html = summary_html(client, pid, "T-001", revision=None)
    assert "Việc chính:" in html and 'id="sum-T-001"' in html and 'hx-preserve="true"' in html
    assert "hx-get" not in html  # the loaded summary does not load again


def test_summaries_never_reach_the_project(project: Path, review, ollama) -> None:  # type: ignore[no-untyped-def]
    cfg = set_summary(project, endpoint=ollama.url)
    summary_html(client_for(cfg), pid_of(project), "T-001")
    conn = db.connect(project, cfg)
    try:
        dump = "\n".join(str(r) for table in ("plans", "tasks", "events", "alerts", "owner_messages")
                         for r in conn.execute(f"SELECT * FROM {table}").fetchall())  # noqa: S608
    finally:
        conn.close()
    assert "Làm việc" not in dump
    assert not any("Làm việc" in p.read_text(encoding="utf-8", errors="ignore")
                   for p in (project / ".harness").rglob("*") if p.is_file() and p.suffix in (".md", ".json"))


# ================================================================ config and doctor check 15


@pytest.mark.parametrize("endpoint", ["http://192.168.1.5:11434", "http://example.com:11434", "http://0.0.0.0:11434",
                                      "ftp://127.0.0.1:11434", "localhost:11434", ""])
def test_config_rejects_non_loopback_summary_endpoint(endpoint: str) -> None:
    cfg = config.defaults()
    cfg["summary"]["endpoint"] = endpoint
    assert any(p.startswith("summary.endpoint must be") for p in config.validate(cfg))


@pytest.mark.parametrize("endpoint", ["http://localhost:11434", "http://127.0.0.1:11434", "http://[::1]:11434",
                                      "http://127.0.0.2:8080/"])
def test_config_accepts_loopback_summary_endpoint(endpoint: str) -> None:
    cfg = config.defaults()
    cfg["summary"]["endpoint"] = endpoint
    assert config.validate(cfg) == []


def test_config_load_refuses_remote_endpoint(project: Path) -> None:
    with pytest.raises(config.ConfigError, match="summary.endpoint"):
        set_summary(project, endpoint="http://10.0.0.7:11434")


def summary_items(rep: doctor.Report) -> list[tuple[str, str]]:
    return [(lv, m) for lv, n, m in rep.items if n == "card summaries"]


def test_doctor_15_warns_when_ollama_down(cfg) -> None:  # type: ignore[no-untyped-def]
    cfg = copy.deepcopy(cfg)
    cfg["summary"]["endpoint"] = closed_port_url()
    r = doctor.Report()
    doctor.check_summary(r, cfg)
    [(lv, msg)] = summary_items(r)
    assert lv == "WARN" and "does not answer" in msg and "ollama list" in msg and "English" in msg


def test_doctor_15_warns_when_model_missing_ok_when_present(cfg, ollama) -> None:  # type: ignore[no-untyped-def]
    cfg = copy.deepcopy(cfg)
    cfg["summary"]["endpoint"] = ollama.url
    cfg["summary"]["model"] = "qwen3:4b"
    ollama.models = ["qwen3:4b-instruct-2507-q4_K_M"]
    r = doctor.Report()
    doctor.check_summary(r, cfg)
    [(lv, msg)] = summary_items(r)
    assert lv == "WARN" and "'qwen3:4b' is not in Ollama (qwen3:4b-instruct-2507-q4_K_M)" in msg
    ollama.models = ["qwen3:4b"]
    r = doctor.Report()
    doctor.check_summary(r, cfg)
    assert summary_items(r)[0][0] == "OK"
    cfg["summary"]["model"] = "llama3"
    ollama.models = ["llama3:latest"]
    r = doctor.Report()
    doctor.check_summary(r, cfg)
    assert summary_items(r)[0][0] == "OK"


def test_doctor_15_fails_on_remote_endpoint_and_skips_when_off() -> None:
    cfg = config.defaults()
    cfg["summary"]["endpoint"] = "http://192.168.1.5:11434"
    r = doctor.Report()
    doctor.check_summary(r, cfg, models=lambda _c: pytest.fail("must not contact a remote host"))  # type: ignore[arg-type,return-value]
    assert summary_items(r)[0][0] == "FAIL"
    cfg["summary"]["enabled"] = False
    r = doctor.Report()
    doctor.check_summary(r, cfg, models=lambda _c: pytest.fail("off"))  # type: ignore[arg-type,return-value]
    assert summary_items(r) == [("OK", "off (summary.enabled = false): the dashboard shows the English cards")]


def test_doctor_run_includes_check_15(project: Path) -> None:
    set_summary(project, endpoint=closed_port_url())
    assert summary_items(doctor.run(project, offline=True))[0][0] == "WARN"
