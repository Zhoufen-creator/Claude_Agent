"""Fewer tokens and less waiting: the subagent fetches its own brief, a passed check is not run twice, a failure the
work did not cause is checked again without a new writer, an accept commits and returns the next dispatches."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from harness import brief, checks, cli, config, db, doctor, gitops, service, status
from harness import plan as planmod
from harness import platform as plat
from harness.hooks import trim_check
from harness.hooks.guard_agent import evaluate, respond
from harness.router.jev_client import JevClient
from tests.conftest import agent_payload, card, make_plan, submit_and_approve
from tests.test_flow import REPORT, dispatch, stop

COUNTER = "import pathlib, sys\np = pathlib.Path('.harness/count.txt')\nn = int(p.read_text()) if p.exists() else 0\n" \
          "p.write_text(str(n + 1))\nsys.exit(0 if pathlib.Path('ok.flag').exists() else 1)\n"
CHECK = "python counter.py"


def runs_of_check(project: Path) -> int:
    p = project / ".harness" / "count.txt"
    return int(p.read_text()) if p.exists() else 0


def git(project: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=project, check=True, capture_output=True, text=True, encoding="utf-8").stdout


def write(project: Path, rel: str, text: str = "x = 1\n") -> None:
    p = project / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


@pytest.fixture
def counted(project: Path) -> dict[str, Any]:
    """A project whose check counts its runs (in .harness/, so the count is no file change) and passes with ok.flag."""
    write(project, "counter.py", COUNTER)
    write(project, "ok.flag")
    toml = project / "harness.toml"
    toml.write_text(toml.read_text(encoding="utf-8").replace('allowlist = ["pytest"', f'allowlist = ["{CHECK}", "pytest"'),
                    encoding="utf-8")
    return config.load(project)


@pytest.fixture
def repo(project: Path) -> Path:
    git(project, "config", "user.email", "t@example.invalid")
    git(project, "config", "user.name", "t")
    git(project, "config", "commit.gpgsign", "false")
    git(project, "add", "-A")
    git(project, "commit", "-q", "-m", "start")
    return project


def independent(cfg: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> JevClient:
    """A fake Jev: every pair is unrelated, routing questions fail (so routing uses the fallback table)."""
    cfg["jev"].update(enabled=True, retries=0)
    monkeypatch.setenv(cfg["jev"]["api_key_env"], "test-key")

    def answer(request: httpx.Request) -> httpx.Response:
        if set(json.loads(request.content)["questions"]) != {"related"}:
            return httpx.Response(500, text="down")
        return httpx.Response(200, json={"model": "jev-1", "answers": {"related": {"type": "noul", "noul": 0.0}}})

    return JevClient(cfg, httpx.MockTransport(answer))


def finish(conn, project: Path, cfg: dict[str, Any], task_id: str, report: str = REPORT, agent: str = "w1") -> Any:  # type: ignore[no-untyped-def]
    """Route, dispatch and stop one writer. Returns the stop hook's answer."""
    d = service.route_task(conn, project, cfg, task_id, "work")
    tr = dispatch(project, task_id, "work", agent, d, tool_use_id=f"toolu_{agent}")
    return stop(project, agent, "implementer", tr, report)


def fail_attempt(conn, project: Path, cfg: dict[str, Any], task_id: str, report: str = REPORT) -> None:  # type: ignore[no-untyped-def]
    d = service.route_task(conn, project, cfg, task_id, "work")
    tr = dispatch(project, task_id, "work", "w1", d)
    for _ in range(cfg["checks"]["max_fix_rounds"] + 1):
        stop(project, "w1", "implementer", tr, report)
    t = status.task(conn, planmod.current_plan_id(conn), task_id)  # type: ignore[arg-type]
    assert t and t["effective_status"] == "checks_failed"


# ---------------------------------------------------------------- the brief


def test_brief_of_a_writer(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    write(project, "docs/SPEC.md", "# Spec\n\n## 1. Counting\n\nCount words.\n")
    submit_and_approve(conn, project, cfg, make_plan(card("T-001", context=["docs/SPEC.md §1"], checks=["pytest -q tests/a.py"])))
    out = service.get_task_context(conn, project, cfg, "T-001")
    text = out["context"]
    assert out["role"] == "work"
    for part in ("Implement the thing described", "0. first criterion holds", "1. second criterion holds", "src/t-001.py",
                 "`harness check T-001`", "`pytest -q tests/a.py`", "Count words."):
        assert part in text, part
    assert "## Previous attempt" not in text and "## Interrupted run" not in text


def test_brief_carries_retry_notes(project: Path, counted, conn) -> None:  # type: ignore[no-untyped-def]
    submit_and_approve(conn, project, counted, make_plan(card("T-001")))
    assert finish(conn, project, counted, "T-001") is None
    service.decide_task(conn, project, counted, "T-001", "retry", "wrong unit", "use seconds, not minutes")
    text = service.get_task_context(conn, project, counted, "T-001")["context"]
    assert "attempt 2" in text and "wrong unit" in text and "use seconds, not minutes" in text


def test_brief_of_the_open_run_mentions_the_interrupted_one(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    pid = submit_and_approve(conn, project, cfg, make_plan(card("T-001")))
    with db.tx(conn):
        conn.execute("UPDATE tasks SET status='running' WHERE task_id='T-001'")
        for outcome, ended in (("interrupted", db.now()), ("not_started", db.now()), ("running", None)):
            conn.execute("INSERT INTO runs(plan_id, task_id, role, attempt, session_id, agent_type, started_at, ended_at,"
                         " outcome) VALUES (?, 'T-001', 'work', 1, 's', 'implementer', ?, ?, ?)",
                         (pid, db.now(), ended, outcome))
    assert "## Interrupted run" in service.get_task_context(conn, project, cfg, "T-001")["context"]


def test_brief_of_a_reviewer(project: Path, counted, conn) -> None:  # type: ignore[no-untyped-def]
    submit_and_approve(conn, project, counted, make_plan(card("T-001", checks=[CHECK], review="required")))
    assert finish(conn, project, counted, "T-001") is None
    dispatch(project, "T-001", "review", "r1", service.route_task(conn, project, counted, "T-001", "review"), tool_use_id="t2")
    out = service.get_task_context(conn, project, counted, "T-001")
    assert out["role"] == "review"
    assert f"- {CHECK}: passed" in out["context"] and "Do not run them again" in out["context"]
    assert "Implemented T-001" in out["context"]  # the report


def test_prompt_is_the_header_or_the_whole_brief(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    submit_and_approve(conn, project, cfg, make_plan(card("T-001")))
    short = service.route_task(conn, project, cfg, "T-001", "work")["dispatch"]["prompt"]
    assert short.startswith("TASK_ID: T-001\nROLE: work\nATTEMPT: 1\n") and brief.TOOL in short and "## Task card" not in short
    p = project / ".claude" / "agents" / "implementer.md"  # an agent installed before the tool existed
    p.write_text(p.read_text(encoding="utf-8").replace(f", {brief.TOOL}", ""), encoding="utf-8")
    full = service.route_task(conn, project, cfg, "T-001", "work")["dispatch"]["prompt"]
    assert full.startswith("TASK_ID: T-001\nROLE: work\nATTEMPT: 1\n") and "## Task card" in full and "## Context" in full
    rep = doctor.run(project, offline=True)
    assert any(lv == "WARN" and n == "agents" and "implementer.md" in m for lv, n, m in rep.items)


def test_injection_gives_a_header_only_prompt_the_brief(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    submit_and_approve(conn, project, cfg, make_plan(card("T-001")))
    d = service.route_task(conn, project, cfg, "T-001", "work")
    cfg["dispatch"]["inject_context"] = True
    sent = d["dispatch"]["prompt"] + "\n\nThe owner prefers tabs."
    out = respond(conn, project, cfg, agent_payload(sent, model=d["model"], effort=d["effort"]))
    prompt = out["hookSpecificOutput"]["updatedInput"]["prompt"]  # type: ignore[index]
    assert prompt.startswith("TASK_ID: T-001\nROLE: work") and "## Task card" in prompt and "## Context" in prompt
    assert "The owner prefers tabs." in prompt and brief.TOOL not in prompt


def test_mcp_returns_the_brief_as_text(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    from harness.mcp_server import build_server

    submit_and_approve(conn, project, cfg, make_plan(card("T-001", title="Đếm số từ trong câu")))
    server = build_server(project)
    brief_text = str(asyncio.run(server.call_tool("get_task_context", {"task_id": "T-001"})))
    assert "Đếm số từ" in brief_text and "## Task card" in brief_text
    assert "\\u0110" not in str(asyncio.run(server.call_tool("get_status", {})))


# ---------------------------------------------------------------- get_status for the orchestrator


def test_status_lists_finished_and_waiting_tasks_briefly(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    submit_and_approve(conn, project, cfg, make_plan(card("T-001"), card("T-002"), card("T-003", ["T-001", "T-002"]), card("T-004")))
    with db.tx(conn):
        conn.execute("UPDATE tasks SET status='done' WHERE task_id='T-001'")
        conn.execute("UPDATE tasks SET status='abandoned' WHERE task_id='T-004'")
    s = service.get_status(conn, cfg)
    assert [t["id"] for t in s["tasks"]] == ["T-002"]
    assert (s["done"], s["abandoned"], s["waiting"]) == (["T-001"], ["T-004"], {"T-003": ["T-002"]})
    assert "card" not in s["tasks"][0]
    asked = service.get_status(conn, cfg, verbose=True, task_ids=["T-001"])
    assert [t["id"] for t in asked["tasks"]] == ["T-001"] and asked["tasks"][0]["card"]["files"] == ["src/t-001.py"]
    assert len(status.get_status(conn, cfg)["tasks"]) == 4  # the CLI and the dashboard still see every task


# ---------------------------------------------------------------- checks are not run twice


def test_a_pass_is_reused_until_a_file_changes(project: Path, counted, conn) -> None:  # type: ignore[no-untyped-def]
    submit_and_approve(conn, project, counted, make_plan(card("T-001", checks=[CHECK])))
    d = service.route_task(conn, project, counted, "T-001", "work")
    tr = dispatch(project, "T-001", "work", "w1", d)
    write(project, "src/t-001.py")
    assert cli.main(["--project", str(project), "check", "T-001"]) == 0  # the writer, before it hands in
    assert runs_of_check(project) == 1
    assert stop(project, "w1", "implementer", tr, REPORT) is None  # the hook accepts that pass
    assert runs_of_check(project) == 1
    ev = db.one(conn, "SELECT * FROM evals WHERE name=? ORDER BY id DESC LIMIT 1", (CHECK,))
    assert ev and ev["passed"] == 1 and "reused" in ev["details_json"]
    write(project, "src/t-001.py", "x = 22\n")
    assert checks.run_task_checks(project, counted, [CHECK], conn)[0].passed and runs_of_check(project) == 2
    checks.run_task_checks(project, counted, [CHECK], conn, fresh=True)
    assert runs_of_check(project) == 3
    counted["checks"]["reuse_max_age_s"] = 0
    checks.run_task_checks(project, counted, [CHECK], conn)
    assert runs_of_check(project) == 4


def test_a_failure_is_never_reused(project: Path, counted, conn, capsys) -> None:  # type: ignore[no-untyped-def]
    submit_and_approve(conn, project, counted, make_plan(card("T-001", checks=[CHECK]), card("T-002")))
    (project / "ok.flag").unlink()
    for n in (1, 2):
        assert cli.main(["--project", str(project), "check", "T-001"]) == 1 and runs_of_check(project) == n
    assert f"FAIL {CHECK}" in capsys.readouterr().out
    assert cli.main(["--project", str(project), "check", "T-002"]) == 0  # no checks on the card
    assert cli.main(["--project", str(project), "check", "T-404"]) == 2


def test_a_pass_is_not_kept_when_files_changed_meanwhile(project: Path, counted, conn) -> None:  # type: ignore[no-untyped-def]
    write(project, "counter.py", COUNTER.replace("sys.exit", "pathlib.Path('made.txt').write_text(str(n) * (n + 1))\nsys.exit"))
    for n in (1, 2):
        assert checks.run_task_checks(project, counted, [CHECK], conn)[0].passed and runs_of_check(project) == n
    assert db.rows(conn, "SELECT * FROM check_results") == []


def test_no_reuse_without_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    assert checks.tree_fingerprint(tmp_path) is None


def test_fingerprint_ignores_harness_state(project: Path) -> None:
    before = checks.tree_fingerprint(project)
    write(project, ".harness/runs/T-001/a1/report.md", "report")
    assert before and checks.tree_fingerprint(project) == before
    write(project, "src/new.py")
    assert checks.tree_fingerprint(project) != before


def test_one_set_of_checks_at_a_time(project: Path, counted) -> None:  # type: ignore[no-untyped-def]
    lock = project / checks.LOCK_REL
    code = ("import sys, time\nfrom pathlib import Path\nfrom harness import platform as p\n"
            "with p.file_lock(Path(sys.argv[1]), 5, 0.05) as held:\n    print(held, flush=True)\n    sys.stdin.read()\n")
    other = subprocess.Popen([sys.executable, "-c", code, str(lock)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert other.stdout and other.stdout.readline().strip() == "True"
        with plat.file_lock(lock, 0.2, 0.05) as held:
            assert held is False  # another process has it
        counted["checks"]["lock_wait_s"] = 0
        assert checks.run_task_checks(project, counted, [CHECK])[0].passed  # after the wait it runs anyway
        threading.Timer(0.5, lambda: other.communicate("")).start()
        start = time.monotonic()
        with plat.file_lock(lock, 20, 0.05) as held:
            assert held is True and time.monotonic() - start > 0.2
    finally:
        other.kill()
        other.wait()


def test_writer_may_run_harness_check_unasked(cfg) -> None:  # type: ignore[no-untyped-def]
    from tests.test_m8 import shell_payload

    for tool in ("Bash", "PowerShell"):
        out = trim_check.evaluate(cfg, shell_payload("harness check T-001", tool))
        assert out and out["hookSpecificOutput"]["permissionDecision"] == "allow"
        assert "updatedInput" not in out["hookSpecificOutput"]


# ---------------------------------------------------------------- recheck


def test_recheck_needs_no_new_writer(project: Path, counted, conn) -> None:  # type: ignore[no-untyped-def]
    pid = submit_and_approve(conn, project, counted, make_plan(card("T-001", checks=[CHECK], review="required"), card("T-002")))
    assert service.decide_task(conn, project, counted, "T-002", "recheck", "x")["error"]["code"] == "blocked"
    (project / "ok.flag").unlink()
    fail_attempt(conn, project, counted, "T-001")
    still = service.decide_task(conn, project, counted, "T-001", "recheck", "clash of two test runs")
    assert still["status"] == "checks_failed" and still["failed"][0]["check"] == CHECK
    write(project, "ok.flag")
    out = service.decide_task(conn, project, counted, "T-001", "recheck", "clash of two test runs")
    assert (out["status"], out["attempt"]) == ("awaiting_decision", 1) and "review" in out["next"]
    assert db.one(conn, "SELECT COUNT(*) AS n FROM runs WHERE plan_id=? AND role='work'", (pid,))["n"] == 1  # type: ignore[index]
    assert service.decide_task(conn, project, counted, "T-001", "accept", "ok")["error"]["code"] == "not_acceptable"  # review first
    assert service.route_task(conn, project, counted, "T-001", "review")["model"]


def test_recheck_sets_a_report_problem_aside(project: Path, counted, conn) -> None:  # type: ignore[no-untyped-def]
    submit_and_approve(conn, project, counted, make_plan(card("T-001")))
    fail_attempt(conn, project, counted, "T-001", report="done, all good")
    assert service.decide_task(conn, project, counted, "T-001", "recheck", "only the report's form")["status"] == "awaiting_decision"
    assert service.decide_task(conn, project, counted, "T-001", "accept", "fine")["status"] == "done"


def test_recheck_of_a_protected_file_needs_the_owner(project: Path, counted, conn) -> None:  # type: ignore[no-untyped-def]
    submit_and_approve(conn, project, counted, make_plan(card("T-001")))
    d = service.route_task(conn, project, counted, "T-001", "work")
    tr = dispatch(project, "T-001", "work", "w1", d)
    write(project, "README.md", "# edited while the task ran\n")
    for _ in range(counted["checks"]["max_fix_rounds"] + 1):
        stop(project, "w1", "implementer", tr, REPORT)
    out = service.decide_task(conn, project, counted, "T-001", "recheck", "the owner's edit")
    assert out["error"]["code"] == "owner_confirmation_needed" and "README.md" in json.dumps(out)
    ok = service.decide_task(conn, project, counted, "T-001", "recheck", "the owner said so", owner_confirmed=True)
    assert ok["status"] == "awaiting_decision"
    ev = db.one(conn, "SELECT * FROM evals WHERE name='docs_unchanged' ORDER BY id DESC LIMIT 1")
    assert ev and ev["passed"] == 1 and "the owner said so" in ev["details_json"] and "true" in ev["details_json"]


def test_claude_codes_own_lock_file_is_not_a_docs_change(project: Path, cfg) -> None:  # type: ignore[no-untyped-def]
    p = cfg["protect"]
    before = plat.snapshot_protected(project, p["paths"], p["snapshot_exclude"])
    write(project, ".claude/scheduled_tasks.lock", "{}")
    assert plat.snapshot_protected(project, p["paths"], p["snapshot_exclude"]) == before
    write(project, ".claude/agents/implementer.md", "changed")
    assert plat.snapshot_protected(project, p["paths"], p["snapshot_exclude"]) != before


# ---------------------------------------------------------------- commit on accept


def test_commit_takes_only_the_tasks_files(repo: Path, cfg) -> None:  # type: ignore[no-untyped-def]
    for f in ("src/a.py", "src/old.py", "src/gone.py", "src/[id].tsx", "other/b.py", "stray.txt"):
        write(repo, f)
    git(repo, "add", "src/old.py", "src/gone.py")
    git(repo, "commit", "-q", "-m", "more")
    git(repo, "rm", "-q", "src/old.py")
    (repo / "src" / "gone.py").unlink()
    git(repo, "add", "other/b.py")  # staged by someone else: must stay out
    write(repo, "README.md", "# changed\n")
    write(repo, "src/CLAUDE.md", "notes")
    out = gitops.commit_task(repo, cfg, 'T-001: Đếm "từ"', ["src/**", "README.md"], others=["other/**"])
    assert out["committed"] is True and out["files"] == 4 and out["left_uncommitted"] == ["stray.txt"]
    assert git(repo, "log", "-1", "--format=%s").strip() == 'T-001: Đếm "từ"'
    names = set(git(repo, "show", "--no-renames", "--name-only", "--format=", "HEAD").split())
    assert names == {"src/a.py", "src/old.py", "src/gone.py", "src/[id].tsx"}
    assert "A  other/b.py" in git(repo, "status", "--porcelain")
    again = gitops.commit_task(repo, cfg, "T-001: again", ["src/**"])
    assert again["committed"] is False and "reason" in again


def test_only_deleted_files(repo: Path, cfg) -> None:  # type: ignore[no-untyped-def]
    write(repo, "src/a.py")
    git(repo, "add", "src/a.py")
    git(repo, "commit", "-q", "-m", "a")
    write(repo, "keep.txt")
    git(repo, "rm", "-q", "src/a.py")
    assert gitops.commit_task(repo, cfg, "T-001: drop", ["src/a.py"])["files"] == 1
    assert "?? keep.txt" in git(repo, "status", "--porcelain")  # nothing else was added


def test_project_in_a_subfolder_of_the_repository(repo: Path, cfg) -> None:  # type: ignore[no-untyped-def]
    write(repo, "app/src/a.py")
    write(repo, "src/a.py")
    assert gitops.commit_task(repo / "app", cfg, "T-001: a", ["src/a.py"])["files"] == 1
    assert git(repo, "show", "--name-only", "--format=", "HEAD").split() == ["app/src/a.py"]


def test_accept_commits_and_returns_the_next_dispatch(repo: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    submit_and_approve(conn, repo, cfg, make_plan(card("T-001"), card("T-002", ["T-001"])))
    write(repo, "src/t-001.py")
    write(repo, "src/helper.py")
    assert finish(conn, repo, cfg, "T-001") is None
    out = service.decide_and_continue(conn, repo, cfg, "T-001", "accept", "good", files=["src/helper.py"])
    assert out["status"] == "done" and out["commit"]["committed"] and out["commit"]["files"] == 2 and "next" not in out
    entry = out["next_batch"]["dispatch"][0]
    assert entry["task_id"] == "T-002" and set(entry["agent"]) == {"subagent_type", "model", "effort", "prompt"}
    assert entry["agent"]["prompt"].startswith("TASK_ID: T-002\n")


def test_a_failed_commit_does_not_undo_the_accept(repo: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\necho lint says no >&2\nexit 1\n", encoding="utf-8", newline="\n")
    hook.chmod(0o755)
    pid = submit_and_approve(conn, repo, cfg, make_plan(card("T-001")))
    write(repo, "src/t-001.py")
    finish(conn, repo, cfg, "T-001")
    out = service.decide_and_continue(conn, repo, cfg, "T-001", "accept", "good")
    assert out["commit"]["committed"] is False and "lint says no" in out["commit"]["error"]
    assert status.task(conn, pid, "T-001")["status"] == "done" and out["next_batch"]["plan_finished"] is True  # type: ignore[index]


def test_commit_can_be_turned_off(repo: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    cfg["git"]["commit_on_accept"] = False
    submit_and_approve(conn, repo, cfg, make_plan(card("T-001")))
    write(repo, "src/t-001.py")
    finish(conn, repo, cfg, "T-001")
    out = service.decide_and_continue(conn, repo, cfg, "T-001", "accept", "good")
    assert "commit" not in out and "git commit" in out["next"] and git(repo, "log", "-1", "--format=%s").strip() == "start"


# ---------------------------------------------------------------- the next batch, already routed


def test_dispatch_batch_routes_each_task_once(project: Path, cfg, conn, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    jev = independent(cfg, monkeypatch)
    submit_and_approve(conn, project, cfg, make_plan(card("T-001"), card("T-002"), card("T-003", files=["src/t-001.py"])))
    first = service.dispatch_batch(conn, project, cfg, jev)
    assert [d["task_id"] for d in first["dispatch"]] == ["T-001", "T-002"]
    assert [h["task_id"] for h in first["held"]] == ["T-003"]
    again = service.dispatch_batch(conn, project, cfg, jev)
    assert again["dispatch"] == first["dispatch"]
    assert db.one(conn, "SELECT COUNT(*) AS n FROM routing_decisions")["n"] == 2  # type: ignore[index]
    a = first["dispatch"][0]["agent"]  # and the guard accepts exactly what was returned
    out = evaluate(conn, project, cfg, agent_payload(a["prompt"], a["subagent_type"], a["model"], a["effort"], cwd=str(project)))
    assert out is None or out["hookSpecificOutput"].get("permissionDecision") != "deny"


def test_retry_comes_back_as_the_next_dispatch(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    submit_and_approve(conn, project, cfg, make_plan(card("T-001")))
    finish(conn, project, cfg, "T-001")
    out = service.decide_and_continue(conn, project, cfg, "T-001", "retry", "wrong", "do it the other way")
    prompt = out["next_batch"]["dispatch"][0]["agent"]["prompt"]
    assert "ATTEMPT: 2" in prompt and "commit" not in out


def test_dispatch_batch_stops_at_the_usage_limit(project: Path, cfg, conn, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    submit_and_approve(conn, project, cfg, make_plan(card("T-001")))
    monkeypatch.setattr(status, "budget", lambda *_a: {"stop": ["5-hour usage 88% >= 85%"], "warnings": []})
    out = service.dispatch_batch(conn, project, cfg)
    assert out == {"dispatch": [], "usage_stop": ["5-hour usage 88% >= 85%"]}
    assert db.rows(conn, "SELECT id FROM routing_decisions") == []


# ---------------------------------------------------------------- plan advice


def test_plan_advice(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    ids = [f"T-{i:03d}" for i in range(1, 7)]
    narrow = [card(t, checks=[f"pytest -q tests/{t}.py"]) for t in ids]
    assert planmod.advice(make_plan(*narrow), cfg, set()) == []
    chained = [card(t, ids[i - 1:i] if i else [], files=["src/vi.ts"], checks=["pytest -q"]) for i, t in enumerate(ids)]
    out = planmod.submit(conn, project, cfg, make_plan(*chained))
    files, chain, cmds = out["advice"]
    assert "src/vi.ts (6 tasks)" in files and "6 of 6" in chain and "T-001 ... T-006" in chain and "pytest -q (6 tasks)" in cmds
    assert planmod.advice(make_plan(*chained), cfg, set(ids[:4])) == []  # finished tasks do not count


# ---------------------------------------------------------------- a refused plan is a draft


def test_only_the_fixes_of_a_refused_plan_are_sent(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    bad = make_plan(card("T-001"), card("T-002", checks=["rm -rf x"]), card("T-003", context=["docs/NONE.md §1"]))
    bad["owner_notes"] = "look at T-003"
    first = service.submit_plan(conn, project, cfg, bad)["error"]
    assert first["code"] == "invalid_plan" and f"draft={first['draft']}" in first["message"]
    second = service.submit_plan(conn, project, cfg, changes={"upsert": [card("T-002")]}, draft=first["draft"])["error"]
    assert len(second["details"]) == 1 and second["draft"] != first["draft"]
    wrong = service.submit_plan(conn, project, cfg, changes={"upsert": [{"title": "no id"}]}, draft=second["draft"])["error"]
    assert wrong["code"] == "invalid_changes" and wrong["draft"] == second["draft"]  # nothing lost
    stale = service.submit_plan(conn, project, cfg, changes={"upsert": [card("T-003")]}, draft=first["draft"])["error"]
    assert stale["code"] == "unknown_draft"
    out = service.submit_plan(conn, project, cfg, changes={"upsert": [card("T-003")]}, draft=second["draft"])
    assert (out["status"], out["revision"], out["task_count"]) == ("proposed", 1, 3)
    stored = json.loads(db.one(conn, "SELECT plan_json FROM plans")["plan_json"])  # type: ignore[index]
    assert [t["id"] for t in stored["tasks"]] == ["T-001", "T-002", "T-003"] and stored["owner_notes"] == "look at T-003"
    assert db.rows(conn, "SELECT id FROM plan_drafts") == []


def test_draft_of_refused_changes_and_misuse(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    submit_and_approve(conn, project, cfg, make_plan(card("T-001")))
    e = service.submit_plan(conn, project, cfg, changes={"upsert": [card("T-002", checks=["rm -rf x"])]})["error"]
    assert service.submit_plan(conn, project, cfg, draft=e["draft"], plan_obj=make_plan(card("T-001")))["error"]["code"] == "invalid_request"
    out = service.submit_plan(conn, project, cfg, changes={"upsert": [card("T-002")]}, draft=e["draft"])
    assert out["revision"] == 2 and out["task_count"] == 2
    e = service.submit_plan(conn, project, cfg, changes={"upsert": [card("T-003", checks=["rm -rf x"])]})["error"]
    assert "error" not in service.submit_plan(conn, project, cfg, changes={"upsert": [card("T-004")]})  # the plan moved on
    late = service.submit_plan(conn, project, cfg, changes={"upsert": [card("T-003")]}, draft=e["draft"])["error"]
    assert late["code"] == "unknown_draft"
    twice = service.submit_plan(conn, project, cfg, make_plan(card("T-001"), card("T-001")))["error"]
    assert "draft" not in twice  # cannot be fixed card by card


@pytest.mark.parametrize("entry,inlined", [
    ("docs/SPEC.md D-018", ["Eighteen."]), ("docs/SPEC.md#D-018", ["Eighteen."]), ("docs/SPEC.md §3.3, §3.4", ["Three three.", "Three four."]),
    ("docs/SPEC.md §3.3 and D-018", ["Three three.", "Eighteen."]),
])
def test_looser_doc_references(project: Path, cfg, conn, entry: str, inlined: list[str]) -> None:  # type: ignore[no-untyped-def]
    write(project, "docs/SPEC.md", "# Spec\n\n## 3.3 A\n\nThree three.\n\n## 3.4 B\n\nThree four.\n\n"
                                   "## D-0189 Other\n\nWrong.\n\n## D-018 Reports — Accepted\n\nEighteen.\n")
    submit_and_approve(conn, project, cfg, make_plan(card("T-001", context=[entry])))
    text = service.get_task_context(conn, project, cfg, "T-001")["context"]
    assert all(x in text for x in inlined) and "Wrong." not in text and "Not found" not in text
    out = planmod.submit(conn, project, cfg, make_plan(card("T-001", context=[entry.replace("D-018", "D-999").replace("§3.4", "§9")]),
                                                       card("T-002")))
    assert "no heading matches" in out["error"]["details"][0]["problem"]


# ---------------------------------------------------------------- config


def test_init_force_moves_old_defaults_once(tmp_path: Path) -> None:
    tpl = config.template_text("harness.toml")
    now = config.defaults()
    a, b = tpl.index("[summary.gemini]"), tpl.index("[summary.groq]")
    old = (tpl[:a] + tpl[b:]).replace("max_words = 450", "max_words = 300", 1)
    old = old.replace("risk_review_at_or_above = 1.0", "risk_review_at_or_above = 0.5")  # the owner's own value
    old = old.replace("complexity_review_at_or_above = 2.4", "complexity_review_at_or_above = 2.0")
    (tmp_path / "harness.toml").write_text(old, encoding="utf-8")
    msgs = cli.init_project(tmp_path, force=True)
    cfg = config.load(tmp_path)
    assert cfg["reports"]["max_words"] == now["reports"]["max_words"]
    assert cfg["routing"]["complexity_review_at_or_above"] == 2.4 and cfg["routing"]["risk_review_at_or_above"] == 0.5
    assert any("old defaults replaced" in m and "reports.max_words = 450" in m for m in msgs)
    f = tmp_path / "harness.toml"  # from now on the same value is a choice
    f.write_text(f.read_text(encoding="utf-8").replace("max_words = 450", "max_words = 300", 1), encoding="utf-8")
    cli.init_project(tmp_path, force=True)
    assert config.load(tmp_path)["reports"]["max_words"] == 300


@pytest.mark.parametrize("before_gemini", [False, True])
@pytest.mark.parametrize("provider", ["gemini", "groq"])
def test_init_force_keeps_an_online_summary_provider(tmp_path: Path, provider: str, before_gemini: bool) -> None:
    """D-138: the default is the local model, and a file that names an online service keeps it, however old it is."""
    tpl = config.template_text("harness.toml")
    assert config.defaults()["summary"]["provider"] == "ollama"
    if before_gemini:  # written before [summary.gemini] existed, when groq was the default
        tpl = tpl[:tpl.index("[summary.gemini]")] + tpl[tpl.index("[summary.groq]"):]
    f = tmp_path / "harness.toml"
    f.write_text(tpl.replace('provider = "ollama"', f'provider = "{provider}"'), encoding="utf-8")
    for _ in range(2):
        cli.init_project(tmp_path, force=True)
        assert config.load(tmp_path)["summary"]["provider"] == provider


def test_model_pins_are_5_6_and_init_force_moves_the_old_ones(tmp_path: Path) -> None:
    """D-141: values equal to the 5.5 defaults move, the owner's own ID stays, and doctor's pin check passes afterwards."""
    pins = {"opus": "claude-opus-5-6", "sonnet": "claude-sonnet-5-6", "haiku": "claude-haiku-5-5"}
    assert config.defaults()["models"] == pins
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    cli.init_project(tmp_path)
    f, s = tmp_path / "harness.toml", tmp_path / ".claude" / "settings.json"
    for p in (f, s):  # a project installed before M9
        p.write_text(p.read_text(encoding="utf-8").replace("-5-6", "-5-5"), encoding="utf-8")
    assert config.load(tmp_path)["models"]["opus"] == "claude-opus-5-5"
    msgs = cli.init_project(tmp_path, force=True)
    assert config.load(tmp_path)["models"] == pins
    assert any("models.opus = claude-opus-5-6" in m and "models.sonnet = claude-sonnet-5-6" in m for m in msgs)
    by = {name: (lv, msg) for lv, name, msg in doctor.run(tmp_path, offline=True).items}
    assert by["model pins"][0] == "OK", by["model pins"]
    f.write_text(f.read_text(encoding="utf-8").replace("claude-opus-5-6", "claude-opus-5-1"), encoding="utf-8")
    cli.init_project(tmp_path, force=True)
    assert config.load(tmp_path)["models"]["opus"] == "claude-opus-5-1"


@pytest.mark.parametrize("section,key,value", [
    ("reports", "hard_max_words", 0), ("checks", "reuse_max_age_s", -1), ("checks", "lock_wait_s", "x"), ("checks", "lock_poll_s", 0),
    ("plan", "shared_warn_tasks", 0), ("plan", "chain_warn_share", 1.5), ("git", "timeout_s", 0), ("git", "exclude", "CLAUDE.md"),
    ("git", "commit_on_accept", "yes"), ("session", "auto_compact_window", 50000), ("session", "claudeai_connectors", 1),
])
def test_new_keys_are_validated(section: str, key: str, value: Any) -> None:
    cfg = config.defaults()
    assert config.validate(cfg) == []
    cfg[section][key] = value
    assert any(f"{section}.{key}" in p for p in config.validate(cfg))
