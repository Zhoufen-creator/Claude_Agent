"""The end of a plan (D-143, PROJECT_SPEC M10 step 4): final checks, merge, leave, on real temporary repositories."""

from __future__ import annotations

import json
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from harness import cli, config, db, doctor, finish, pin, planbranch, registry, resume, service, status
from harness import plan as planmod
from harness.dashboard.app import create_app
from tests.conftest import set_config
from tests.m10 import SESSION, Env, git, simple
from tests.test_approval import BASE, PIN, logged_in

PY = Path(sys.executable).as_posix()
WHOLE = f"{PY} t_whole.py"  # passes while LIMIT stays below 10, wherever it is set
JSON = {"Origin": BASE, "Content-Type": "application/json"}


@pytest.fixture
def shop(env: Env) -> Env:
    (env.root / "limit.py").write_text("LIMIT = 1\n" + "# keep\n" * 8 + "MORE = 0\n", encoding="utf-8", newline="\n")
    (env.root / "t_whole.py").write_text(
        "from limit import LIMIT, MORE\nprint('limit is', LIMIT + MORE)\nraise SystemExit(LIMIT + MORE >= 10)\n", encoding="utf-8")
    (env.root / ".gitignore").write_text(".harness/\n__pycache__/\n", encoding="utf-8")
    env.cfg = set_config(env.root, {"checks.allowlist": [PY], "git.final_checks": [WHOLE]})
    env.git("add", "-A")
    env.git("commit", "-qm", "shop")
    return env


def limit(first: int, more: int = 0) -> str:
    return f"LIMIT = {first}\n" + "# keep\n" * 8 + f"MORE = {more}\n"


def done(env: Env, files: dict[str, str] | None = None) -> dict[str, Any]:
    """A plan of one task, accepted. Returns the answer that finishes the plan."""
    files = files or {"limit.py": limit(5)}
    env.plan(simple("T-001", files=list(files)))
    env.finished("T-001", files)
    out = env.accept("T-001")
    assert out["merge"]["landed"], out
    return dict(out["next_batch"])


def ref(env: Env, name: str) -> str:
    return env.git("rev-parse", name)


def merge(env: Env) -> tuple[bool, str]:
    return finish.merge(env.conn, env.root, env.cfg, env.pid)


def everything(env: Env) -> tuple[str, ...]:
    """What a refused merge must not change."""
    return (env.git("branch", "--show-current"), env.git("for-each-ref"), env.git("status", "--porcelain", "-uall"),
            env.git("stash", "list"))


def on_base(env: Env, files: dict[str, str]) -> None:
    """Someone commits to the base branch while the project folder is on the plan branch."""
    env.git("switch", "-q", "main")
    for name, text in files.items():
        (env.root / name).write_text(text, encoding="utf-8", newline="\n")
    env.git("add", "-A")
    env.git("commit", "-qm", "on main")
    env.git("switch", "-q", planbranch.branch_name(env.pid))


@pytest.fixture(autouse=True)
def main_branch(env: Env) -> None:
    env.git("branch", "-M", "main")


# ---------------------------------------------------------------- final checks


def test_the_last_accept_runs_the_final_checks(shop: Env) -> None:
    out = done(shop)
    assert out["plan_finished"] and out["final_checks"] == {"passed": True, "failed": []}
    assert "the owner merges it" in service.get_status(shop.conn, shop.cfg)["finished_plan"]
    r = planbranch.row(shop.conn, shop.pid)
    assert r and r["final_passed"] == 1 and r["final_sha"] == ref(shop, r["branch"])
    seen = finish.view(shop.conn, shop.root, shop.cfg)
    assert seen and seen["blocked"] == [] and seen["base"] == "main" and seen["files"] == ["limit.py"]
    assert [c["subject"] for c in seen["commits"]] == [f"T-001: {status.task(shop.conn, shop.pid, 'T-001')['title']}"]  # type: ignore[index]


def test_without_a_list_every_check_of_the_plan_runs_once(shop: Env) -> None:
    shop.cfg = set_config(shop.root, {"git.final_checks": []})
    shop.git("commit", "-qam", "settings")
    a, b = f"{PY} -c pass", f"{PY} t_whole.py"
    shop.plan(simple("T-001", files=["a.py"], checks=[a, b]), simple("T-002", files=["b.py"], checks=[b]),
              simple("T-003", files=["c.py"], checks=[f"{PY} -c 1"]))
    for tid in ("T-001", "T-002"):
        shop.finished(tid, {f"{tid}.py": "x = 1\n"})
        shop.accept(tid)
    service.decide_task(shop.conn, shop.root, shop.cfg, "T-003", "abandon", "not needed")
    assert finish.commands(shop.conn, shop.cfg, shop.pid) == [a, b]


def test_failed_final_checks_reopen_the_plan(shop: Env) -> None:
    out = done(shop, {"limit.py": limit(12)})
    failed = out["final_checks"]["failed"]
    assert not out["final_checks"]["passed"] and failed[0]["check"] == WHOLE and "limit is 12" in failed[0]["output"]
    assert "final checks fail" in status.digest(shop.conn, shop.cfg)
    assert resume.plan_in_progress(shop.conn) == shop.pid
    ok, why = merge(shop)
    assert not ok and "the final checks failed" in why

    # every task is done, and the plan still takes a revision instead of a new plan
    assert planmod.submit(shop.conn, shop.root, shop.cfg, {}, new_plan=True)["error"]["code"] == "plan_open"
    rev = service.submit_plan(shop.conn, shop.root, shop.cfg, changes={"upsert": [simple("T-002", files=["limit.py"])]})
    assert rev.get("plan_id") == shop.pid and rev["revision"] == 2, rev
    planmod.approve(shop.conn, shop.root, shop.pid)
    shop.finished("T-002", {"limit.py": limit(4)})
    out = shop.accept("T-002")["next_batch"]
    assert out["plan_finished"] and out["final_checks"]["passed"]
    assert merge(shop)[0]


def test_a_usage_stop_does_not_hold_back_the_final_checks(shop: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    done(shop)
    monkeypatch.setattr(status, "budget", lambda *a, **k: {"stop": "5-hour usage is at 95%", "warnings": []})
    assert shop.batch()["final_checks"]["passed"]


def test_uncommitted_files_make_the_final_checks_outdated(shop: Env) -> None:
    done(shop)
    (shop.root / "limit.py").write_text(limit(5) + "# mine\n", encoding="utf-8")
    assert finish.run_checks(shop.conn, shop.root, shop.cfg, shop.pid, again=True)["passed"]
    shop.git("checkout", "--", "limit.py")
    ok, why = merge(shop)
    assert not ok and "while files were uncommitted" in why
    assert shop.batch()["final_checks"]["passed"]  # asked again, they run on the clean folder
    assert merge(shop)[0]


# ---------------------------------------------------------------- merge


def test_merge_makes_one_merge_commit_and_cleans_up(shop: Env, tmp_path_factory: pytest.TempPathFactory) -> None:
    remote = tmp_path_factory.mktemp("remote") / "remote.git"
    git(shop.root, "init", "-q", "--bare", str(remote))
    shop.git("remote", "add", "origin", str(remote))
    shop.git("push", "-q", "-u", "origin", "main")
    done(shop)
    base, tip = ref(shop, "main"), ref(shop, planbranch.branch_name(shop.pid))
    ok, said = merge(shop)
    assert ok, said
    assert shop.git("branch", "--show-current") == "main"
    assert shop.git("log", "-1", "--format=%P") == f"{base} {tip}"
    goal = planmod.latest_revision(shop.conn, shop.pid)["goal"]  # type: ignore[index]
    assert shop.git("log", "-1", "--format=%s") == f"Plan {shop.pid}: {goal}"
    assert (shop.root / "limit.py").read_text(encoding="utf-8") == limit(5)
    assert shop.git("for-each-ref", "--format=%(refname:short)", "refs/heads") == "main"
    assert shop.trees() == [] and shop.git("status", "--porcelain", "-uall") == ""
    assert git(remote, "rev-parse", "main") == base  # nothing was pushed
    r = planbranch.row(shop.conn, shop.pid)
    assert r and r["closed_how"] == planbranch.MERGED and r["merged_sha"] == ref(shop, "main")
    assert finish.view(shop.conn, shop.root, shop.cfg) is None and finish.closed(shop.conn)
    assert merge(shop) == (False, f"not merged: plan {shop.pid} was already merged")
    assert shop.batch()["plan_finished"]


def _failed(env: Env) -> None:
    env.conn.execute("UPDATE plan_branches SET final_passed=0, final_json=?",
                     (json.dumps({"failed": [{"check": "pytest", "output": "x"}]}),))


def _commit(env: Env) -> None:
    (env.root / "later.py").write_text("x = 1\n", encoding="utf-8")
    env.git("add", "later.py")
    env.git("commit", "-qm", "by hand")


def _run(env: Env) -> None:
    env.conn.execute("INSERT INTO runs(plan_id, task_id, role, attempt, agent_type, started_at, session_id,"
                     " outcome) VALUES (?,?,?,?,?,?,?,'running')",
                     (env.pid, "T-001", "work", 1, "implementer", db.now(), SESSION))


def _dirty(env: Env) -> None:
    (env.root / "limit.py").write_text("LIMIT = 6\n", encoding="utf-8")


def _not_run(env: Env) -> None:
    env.conn.execute("UPDATE plan_branches SET final_passed=NULL, final_sha=NULL, final_json=NULL")


def _elsewhere(env: Env) -> None:
    env.git("switch", "-q", "main")


@pytest.mark.parametrize(("spoil", "reason"), [
    (_failed, "the final checks failed: pytest"),
    (_commit, "the plan branch changed after the final checks"),
    (_run, "a subagent is working: T-001"),
    (_dirty, "uncommitted changes, commit or stash them: limit.py"),
    (_not_run, "the final checks have not run yet"),
    (_elsewhere, "the project folder is on main"),
], ids=["failed", "outdated", "open run", "dirty", "not run", "other branch"])
def test_a_refused_merge_says_why_and_changes_nothing(shop: Env, spoil: Callable[[Env], None], reason: str) -> None:
    done(shop)
    spoil(shop)
    before = everything(shop)
    ok, why = merge(shop)
    assert not ok and reason in why
    seen = finish.view(shop.conn, shop.root, shop.cfg)
    assert seen and any(reason in b for b in seen["blocked"])
    assert everything(shop) == before


def test_an_unfinished_plan_cannot_be_merged_or_left(shop: Env) -> None:
    shop.plan(simple("T-001"), simple("T-002", ["T-001"]))
    shop.finished("T-001", {"src/app.py": "VALUE = 2\n"})
    shop.accept("T-001")
    before = everything(shop)
    for ok, why in (merge(shop), finish.leave(shop.conn, shop.root, shop.cfg, shop.pid)):
        assert not ok and "T-002 still open" in why
    assert finish.view(shop.conn, shop.root, shop.cfg) is None
    assert everything(shop) == before


def test_new_commits_on_the_base_branch_are_checked_first(shop: Env) -> None:
    done(shop)
    on_base(shop, {"other.py": "x = 1\n"})
    ran: list[str] = []
    ok, said = finish.merge(shop.conn, shop.root, shop.cfg, shop.pid, ran.append)
    assert ok, said
    assert any(line.startswith("Running final check 1 of 1") for line in ran)
    assert (shop.root / "other.py").exists() and (shop.root / "limit.py").read_text(encoding="utf-8") == limit(5)
    assert shop.git("log", "-1", "--format=%s").startswith(f"Plan {shop.pid}: ")


def test_new_commits_that_break_the_plan_stop_the_merge(shop: Env) -> None:
    done(shop, {"limit.py": limit(5)})
    on_base(shop, {"limit.py": limit(1, more=7)})  # merges cleanly; 5 + 7 is too much
    base = ref(shop, "main")
    ok, why = merge(shop)
    assert not ok and "together with the new commits of main the final checks fail" in why
    assert ref(shop, "main") == base and shop.git("branch", "--show-current") == planbranch.branch_name(shop.pid)
    seen = finish.view(shop.conn, shop.root, shop.cfg)
    assert seen and not seen["final"]["passed"] and seen["files"] == ["limit.py"] and len(seen["commits"]) == 1
    assert planmod.plan_open(shop.conn, shop.pid)  # the orchestrator can add a task, and is told to
    sent = db.rows(shop.conn, "SELECT body FROM owner_messages WHERE plan_id=? ORDER BY id DESC", (shop.pid,))
    assert "dispatch the planner for a replan" in sent[0]["body"]


def test_new_commits_that_conflict_change_nothing(shop: Env) -> None:
    done(shop)
    on_base(shop, {"limit.py": limit(3)})
    before = everything(shop)
    ok, why = merge(shop)
    assert not ok and "conflict with the plan in limit.py" in why
    assert everything(shop) == before


def test_a_commit_hook_that_refuses_the_merge(shop: Env) -> None:
    done(shop)
    hook = shop.root / ".git" / "hooks" / "commit-msg"
    hook.write_text("#!/bin/sh\necho no merges today >&2\nexit 1\n", encoding="utf-8", newline="\n")
    hook.chmod(0o755)
    before = everything(shop)
    ok, why = merge(shop)
    assert not ok and "no merges today" in why
    assert everything(shop) == before


def test_the_next_plan_waits_for_the_merge(shop: Env) -> None:
    done(shop)
    first = shop.pid
    shop.plan(simple("T-001", files=["next.py"]))
    assert shop.pid != first
    out = service.dispatch_batch(shop.conn, shop.root, shop.cfg)
    assert out["error"]["code"] == "previous_plan_open" and f"harness plan merge {first}" in out["error"]["message"]
    seen = finish.view(shop.conn, shop.root, shop.cfg)
    assert seen and seen["plan_id"] == first
    assert finish.merge(shop.conn, shop.root, shop.cfg, first)[0]
    sent = db.rows(shop.conn, "SELECT body FROM owner_messages WHERE plan_id=? ORDER BY id DESC", (first,))
    assert "get_ready_batch" in sent[0]["body"]
    assert [e["task_id"] for e in shop.batch()["dispatch"]] == ["T-001"]


def test_a_plan_with_nothing_in_it_closes_without_a_commit(shop: Env) -> None:
    shop.plan(simple("T-001"))
    shop.batch()
    service.decide_task(shop.conn, shop.root, shop.cfg, "T-001", "abandon", "not needed")
    assert shop.batch()["plan_finished"]
    base = ref(shop, "main")
    ok, said = merge(shop)
    assert ok, said
    assert ref(shop, "main") == base and shop.git("branch", "--show-current") == "main"


# ---------------------------------------------------------------- leave


def test_leave_keeps_the_plan_branch(shop: Env) -> None:
    done(shop, {"limit.py": limit(12)})  # also with failed final checks
    branch, base = planbranch.branch_name(shop.pid), ref(shop, "main")
    tip = ref(shop, branch)
    ok, said = finish.leave(shop.conn, shop.root, shop.cfg, shop.pid)
    assert ok and branch in said
    assert shop.git("branch", "--show-current") == "main" and ref(shop, "main") == base and ref(shop, branch) == tip
    assert shop.git("for-each-ref", "--format=%(refname:short)", "refs/heads/task/") == ""
    assert not planmod.plan_open(shop.conn, shop.pid)
    old = shop.pid
    shop.plan(simple("T-001"))
    assert shop.pid != old and [e["task_id"] for e in shop.batch()["dispatch"]] == ["T-001"]


@pytest.mark.parametrize(("spoil", "reason"), [(_run, "a subagent is working"), (_dirty, "uncommitted changes")])
def test_a_refused_leave(shop: Env, spoil: Callable[[Env], None], reason: str) -> None:
    done(shop)
    spoil(shop)
    before = everything(shop)
    ok, why = finish.leave(shop.conn, shop.root, shop.cfg, shop.pid)
    assert not ok and reason in why and everything(shop) == before


@pytest.mark.parametrize("how", [planbranch.MERGED, planbranch.LEFT])
def test_a_plan_the_owner_ended_with_git(shop: Env, how: str) -> None:
    done(shop)
    branch = planbranch.branch_name(shop.pid)
    shop.git("switch", "-q", "main")
    shop.git(*(["merge", "-q", branch] if how == planbranch.MERGED else ["branch", "-D", branch]))
    seen = finish.view(shop.conn, shop.root, shop.cfg)
    assert seen and seen["by_hand"] == how
    assert finish.leave(shop.conn, shop.root, shop.cfg, shop.pid)[0]
    r = planbranch.row(shop.conn, shop.pid)
    assert r and r["closed_how"] == how


# ---------------------------------------------------------------- terminal and dashboard


@pytest.mark.parametrize("verb", ["merge", "leave"])
def test_the_cli_needs_a_person(shop: Env, verb: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    done(shop)
    before = everything(shop)
    args = ["plan", verb, shop.pid]
    monkeypatch.chdir(shop.root)
    monkeypatch.setattr(cli, "_interactive", lambda: False)
    assert cli.main(args) == 2 and "interactive terminal" in capsys.readouterr().err
    monkeypatch.setattr(cli, "_interactive", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _q: "yes")
    assert cli.main(args) == 2 and everything(shop) == before
    monkeypatch.setattr("builtins.input", lambda _q: shop.pid)
    assert cli.main(args) == 0, capsys.readouterr().err
    assert shop.git("branch", "--show-current") == "main"
    assert cli.main(args) == 1 and "already" in capsys.readouterr().err


def test_agents_cannot_run_the_commands() -> None:
    deny = json.loads(config.template_text("settings.json"))["permissions"]["deny"]
    assert set(doctor.PLAN_END_RULES) <= set(deny) and len(doctor.PLAN_END_RULES) == 4


@pytest.fixture
def board(shop: Env) -> tuple[TestClient, str]:
    pin.set_pin(PIN, shop.cfg)
    pid = registry.register(shop.root, shop.cfg)
    return TestClient(create_app(shop.cfg), base_url=BASE, follow_redirects=False), f"/projects/{pid}"


def settled(client: TestClient, base: str) -> str:
    """The Board once nothing runs in the background any more."""
    end = time.monotonic() + 60
    while time.monotonic() < end:
        html = client.get(f"{base}/p/overview").text
        if "↻" not in html:
            return html
        time.sleep(0.1)
    raise AssertionError("still running")


def test_merge_on_the_board(shop: Env, board: tuple[TestClient, str]) -> None:
    client, base = board
    done(shop)
    html = client.get(f"{base}/p/overview").text
    assert "The plan is finished and can be merged" in html and "Merge into main" in html and "✓ passed" in html
    assert "ready to merge" in client.get("/p/projects").text
    body = {"action": "merge", "plan_id": shop.pid}
    r = client.post(f"{base}/plan", json=body, headers={"Origin": BASE})
    assert r.status_code == 401 and "PIN" in r.json()["message"]
    logged_in(client)
    assert client.post(f"{base}/plan", json=body, headers={"Origin": "http://evil.example"}).status_code == 403
    assert client.post(f"{base}/plan", content=json.dumps(body), headers={"Origin": BASE, "Content-Type": "text/plain"}).status_code == 415
    assert client.post(f"{base}/plan", json={"action": "push", "plan_id": shop.pid}, headers=JSON).status_code == 409
    assert shop.git("branch", "--show-current") != "main"

    _dirty(shop)
    r = client.post(f"{base}/plan", json=body, headers=JSON)
    assert r.status_code == 409 and "uncommitted changes" in r.json()["message"]
    html = client.get(f"{base}/p/overview").text
    assert "cannot be merged yet" in html and 'data-plan-end="merge" data-plan="' + shop.pid + '" disabled' in html
    shop.git("checkout", "--", "limit.py")

    r = client.post(f"{base}/plan", json=body, headers=JSON)
    assert r.status_code == 200, r.text
    assert "This plan was merged into" in settled(client, base)
    assert shop.git("branch", "--show-current") == "main"


def test_final_checks_and_leave_on_the_board(shop: Env, board: tuple[TestClient, str]) -> None:
    client, base = board
    done(shop, {"limit.py": limit(12)})
    html = client.get(f"{base}/p/overview").text
    assert "its final checks failed" in html and "limit is 12" in html
    assert "final checks failed" in client.get("/p/projects").text
    logged_in(client)
    r = client.post(f"{base}/plan", json={"action": "checks", "plan_id": shop.pid}, headers=JSON)
    assert r.status_code == 200
    assert "The final checks failed" in settled(client, base)
    assert client.post(f"{base}/plan", json={"action": "leave", "plan_id": shop.pid}, headers=JSON).status_code == 200
    assert "This plan was left unmerged" in settled(client, base)


# ---------------------------------------------------------------- doctor check 16


def check16(env: Env, settings: dict[str, Any] | None = None) -> list[tuple[str, str]]:
    r = doctor.Report()
    s = settings if settings is not None else json.loads((env.root / ".claude" / "settings.json").read_text(encoding="utf-8"))
    doctor.check_worktrees(r, env.root, env.cfg, s)
    return [(level, text) for level, name, text in r.items if name == "worktrees"]


def test_doctor_accepts_a_fresh_project(shop: Env) -> None:
    shop.plan(simple("T-001"))
    shop.worker("T-001")  # a worktree of the open plan is no left-over
    assert [level for level, _ in check16(shop)] == ["OK"]


def test_doctor_reports_missing_hooks_and_rules(shop: Env) -> None:
    [(level, text)] = check16(shop, {"permissions": {"deny": []}})
    assert level == "FAIL"
    assert all(x in text for x in ("worktree-create", "bind-worktree", *doctor.PLAN_END_RULES))


def test_doctor_needs_a_new_enough_git(shop: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(doctor, "MIN_GIT_VERSION", (99, 0))
    [(level, text)] = check16(shop)
    assert level == "FAIL" and "need git >= 99.0" in text


def test_doctor_wants_the_worktree_folder_ignored(shop: Env) -> None:
    (shop.root / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
    [(level, text)] = check16(shop)
    assert level == "FAIL" and "not ignored by git" in text


def test_doctor_lists_what_belongs_to_no_open_plan(shop: Env) -> None:
    shop.git("branch", "task/P-20200101-01/T-001")
    shop.git("worktree", "add", "-q", "--detach", f"{shop.cfg['worktree']['dir']}/agent-lost")
    [(level, text)] = check16(shop)
    assert level == "WARN" and "task/P-20200101-01/T-001" in text and "agent-lost" in text


def test_doctor_with_worktrees_off(shop: Env) -> None:
    shop.cfg = set_config(shop.root, {"worktree.enabled": False})
    assert [level for level, _ in check16(shop, {})] == ["OK"]


def test_a_merge_that_ends_while_the_board_is_read(shop: Env, board: tuple[TestClient, str], monkeypatch: pytest.MonkeyPatch) -> None:
    """The page read the plan when git had merged it but the harness had not recorded it yet."""
    from harness.dashboard import ending

    client, base = board
    done(shop)
    states = iter([{"running": True, "text": "Merging", "ok": None, "at": db.now()}])
    monkeypatch.setattr(ending.Endings, "state", lambda _s, _p: next(states, {"running": False, "text": "", "ok": True, "at": ""}))
    real = finish.view

    def slow(*a: Any) -> Any:
        shop.git("switch", "-q", "main")
        shop.git("merge", "-q", planbranch.branch_name(shop.pid))
        seen = real(*a)
        ending.Endings().state(1)  # by now the merge has ended
        return seen

    monkeypatch.setattr(finish, "view", slow)
    html = client.get(f"{base}/p/overview").text
    assert "↻ Merging" in html and "merged with git" not in html
