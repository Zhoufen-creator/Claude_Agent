"""The plan branch and the merge queue (D-143, D-145, PROJECT_SPEC M10 step 3), on real temporary repositories."""

from __future__ import annotations

import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from harness import db, landing, planbranch, service, status, worktree
from harness.dashboard import moves, queries
from tests.conftest import set_config
from tests.m10 import REPORT, Agent, Env, git, simple

PY = Path(sys.executable).as_posix()
USES = f"{PY} t_use.py"  # a check that imports helper.py, committed at the start


@pytest.fixture
def shop(env: Env) -> Env:
    """app.py with room for edits at both ends, a helper, and a check that needs the helper."""
    (env.root / "src" / "app.py").write_text("A = 1\n" + "# keep\n" * 8 + "Z = 1\n", encoding="utf-8", newline="\n")
    (env.root / "helper.py").write_text("def price():\n    return 2\n" + "# text\n" * 8, encoding="utf-8", newline="\n")
    (env.root / ".gitignore").write_text(".harness/\n__pycache__/\n", encoding="utf-8")
    env.git("add", "-A")
    env.cfg = set_config(env.root, {"checks.allowlist": [PY]})
    env.git("commit", "-qam", "shop")
    return env


def both(env: Env, one: dict[str, Any], two: dict[str, Any], *cards: dict[str, Any]) -> tuple[Agent, Agent]:
    """T-001 and T-002 finish side by side; T-002 has landed."""
    env.plan(simple("T-001", **one.pop("card", {})), simple("T-002", **two.pop("card", {})), *cards)
    agents = env.entries()
    a, b = env.worker("T-001", agent=agents["T-001"]), env.worker("T-002", agent=agents["T-002"])
    b.write(two)
    assert b.stop() is None
    a.write(one)
    assert a.stop() is None
    assert env.accept("T-002")["merge"]["landed"], env.alerts("merge_failed")
    return a, b


def folder(env: Env) -> tuple[str, str, str]:
    """What a refused landing must not change: branch, commit, and every uncommitted file."""
    return env.git("branch", "--show-current"), env.git("rev-parse", "HEAD"), env.git("status", "--porcelain", "-uall")


# ---------------------------------------------------------------- plan start


def test_first_dispatch_makes_the_plan_branch(env: Env) -> None:
    base, sha = env.git("branch", "--show-current"), env.git("rev-parse", "HEAD")
    env.plan(simple("T-001"))
    assert env.git("branch", "--show-current") == base  # approving a plan changes no branch
    env.batch()
    env.batch()
    assert env.git("branch", "--show-current") == f"plan/{env.pid}"
    r = planbranch.row(env.conn, env.pid)
    assert r and (r["base_branch"], r["base_sha"], r["closed_at"]) == (base, sha, None)


def dirty(env: Env) -> None:
    (env.root / "src" / "app.py").write_text("VALUE = 7\n", encoding="utf-8")


def untouched(env: Env) -> None:
    pass


def unborn(env: Env) -> None:
    env.git("switch", "-q", "--orphan", "empty")


def detached(env: Env) -> None:
    env.git("switch", "-q", "--detach")


def previous(env: Env) -> None:
    env.conn.execute("INSERT INTO plan_branches(plan_id, base_branch, base_sha, branch, created_at) VALUES"
                     " ('P-1', 'main', 'x', 'plan/P-1', ?)", (db.now(),))
    env.git("branch", "plan/P-1")
    env.git("commit", "-q", "--allow-empty", "-m", "x")
    env.git("branch", "-f", "plan/P-1")
    env.git("reset", "-q", "--hard", "HEAD~1")


def same_id(env: Env) -> None:
    env.git("branch", f"task/{env.pid}/T-001")


@pytest.mark.parametrize(("before", "code", "says"), [
    (dirty, "dirty_tree", "src/app.py"), (unborn, "no_commit", "first commit"),
    (previous, "previous_plan_open", "harness plan leave P-1"), (detached, "no_branch", "not on a branch"),
    (same_id, "branch_exists", "T-001")])
def test_a_plan_that_cannot_start(env: Env, before: Callable[[Env], None], code: str, says: str) -> None:
    env.plan(simple("T-001"))
    before(env)
    was = env.git("status", "--porcelain", "--branch"), env.git("branch", "--list")
    out = service.dispatch_batch(env.conn, env.root, env.cfg)
    assert out["error"]["code"] == code and says in str(out["error"])
    assert was == (env.git("status", "--porcelain", "--branch"), env.git("branch", "--list"))
    assert env.status("T-001") == "ready" and planbranch.row(env.conn, env.pid) is None


def test_a_new_file_does_not_stop_the_start(env: Env) -> None:
    (env.root / "note.txt").write_text("mine", encoding="utf-8")
    env.plan(simple("T-001"))
    assert env.entries() and (env.root / "note.txt").is_file()


@pytest.mark.parametrize("how", ["merged", "deleted"])
def test_a_plan_the_owner_closed_with_git_is_no_obstacle(env: Env, how: str) -> None:
    base = env.git("branch", "--show-current")
    env.plan(simple("T-001"))
    env.finished("T-001", {"src/t-001.py": "A = 1\n"})
    env.accept("T-001")
    old = env.pid
    env.git("switch", "-q", base)
    env.git(*(["merge", "-q", f"plan/{old}"] if how == "merged" else ["branch", "-D", f"plan/{old}"]))
    env.plan(simple("T-001"))
    assert env.pid != old and env.entries()
    r = planbranch.row(env.conn, old)
    assert r and r["closed_how"] == ("merged" if how == "merged" else "left")


def test_the_guard_wants_the_plan_branch(env: Env) -> None:
    env.plan(simple("T-001"))
    a = service.route_task(env.conn, env.root, env.cfg, "T-001", "work")["dispatch"]
    assert "get_ready_batch first" in env.guard(a)
    base = env.git("branch", "--show-current")
    env.batch()
    env.git("switch", "-q", base)
    assert f"git switch plan/{env.pid}" in env.guard(a)
    assert service.dispatch_batch(env.conn, env.root, env.cfg)["error"]["code"] == "branch_changed"


# ---------------------------------------------------------------- landing


def test_an_accepted_task_is_one_commit_on_the_plan_branch(shop: Env) -> None:
    base = shop.git("branch", "--show-current")
    before = shop.git("rev-parse", base)
    shop.plan(simple("T-001"))
    w = shop.worker("T-001", {"src/t-001.py": "A = 1\n"})
    git(w.work, "add", "-A")
    git(w.work, "commit", "-qm", "the worker's own")
    w.write({"src/more.py": "B = 1\n"})
    assert w.stop() is None
    out = shop.accept("T-001")
    assert out["status"] == "done" and out["merge"] == {"landed": True, "sha": shop.git("rev-parse", "--short", "HEAD"), "files": 2,
                                                        "not_on_card": ["src/more.py"]}
    assert shop.git("log", "--format=%s", f"{base}..plan/{shop.pid}") == "T-001: Task T-001 title"
    assert shop.git("rev-parse", base) == before and shop.git("status", "--porcelain") == ""
    assert (shop.root / "src" / "more.py").is_file()
    assert [d["action"] for d in db.rows(shop.conn, "SELECT action FROM decisions")] == ["accept"]


def test_landing_after_the_plan_branch_moved(shop: Env) -> None:
    both(shop, {"src/app.py": "A = 2\n" + "# keep\n" * 8 + "Z = 1\n", "card": {"checks": [f"{PY} -c pass"]}},
                 {"src/app.py": "A = 1\n" + "# keep\n" * 8 + "Z = 2\n", "card": {"checks": [USES]}, "t_use.py": "import helper\n"})
    assert shop.accept("T-001")["merge"]["landed"]
    assert (shop.root / "src" / "app.py").read_text(encoding="utf-8") == "A = 2\n" + "# keep\n" * 8 + "Z = 2\n"
    assert shop.git("log", "--format=%s", "-2").splitlines() == ["T-001: Task T-001 title", "T-002: Task T-002 title"]


def test_the_checks_of_tasks_that_landed_meanwhile_run(shop: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list[list[str]] = []
    real = landing.checks.run_task_checks

    def spy(root: Path, cfg: dict[str, Any], cmds: list[str], *a: Any, **kw: Any) -> Any:
        ran.append(cmds)
        return real(root, cfg, cmds, *a, **kw)

    own, other = f"{PY} -c pass", USES
    both(shop, {"src/t-001.py": "A = 1\n", "card": {"checks": [own]}},
         {"t_use.py": "import helper\n", "card": {"checks": [other, own]}})
    monkeypatch.setattr(landing.checks, "run_task_checks", spy)
    assert shop.accept("T-001")["merge"]["landed"]
    assert ran[0] == [own, other]  # each command once; after it come the final checks of the finished plan


@pytest.mark.parametrize("case", ["conflict", "rename", "owner_edit", "owner_new_file"])
def test_a_landing_that_fails_changes_nothing_in_the_project_folder(shop: Env, case: str) -> None:
    one: dict[str, Any]
    two: dict[str, Any] = {"t_use.py": "import helper\nassert helper.price() == 2\n", "card": {"checks": [USES]}}
    if case == "conflict":
        one, two["src/app.py"] = {"src/app.py": "A = 5\n" + "# keep\n" * 8 + "Z = 1\n"}, "A = 6\n" + "# keep\n" * 8 + "Z = 1\n"
    elif case == "rename":
        one = {"cost.py": "def price():\n    return 2\n" + "# text\n" * 8}
    else:
        one = {"src/app.py": "A = 5\n" + "# keep\n" * 8 + "Z = 1\n", "src/t-001.py": "A = 1\n"}
    if case != "rename":
        both(shop, one, two)
    else:  # T-001 renames helper.py, which T-002 starts to use; git merges both without a conflict
        shop.plan(simple("T-001"), simple("T-002", **two.pop("card")))
        agents = shop.entries()
        a, b = shop.worker("T-001", agent=agents["T-001"]), shop.worker("T-002", two, agents["T-002"])
        git(a.work, "mv", "helper.py", "cost.py")
        assert a.stop() is None and b.stop() is None and shop.accept("T-002")["merge"]["landed"]
    if case == "owner_edit":
        (shop.root / "src" / "app.py").write_text("OWNER = 1\n", encoding="utf-8")
    if case == "owner_new_file":
        (shop.root / "src" / "t-001.py").write_text("OWNER = 1\n", encoding="utf-8")
    (shop.root / "note.txt").write_text("the owner's", encoding="utf-8")
    was = folder(shop)
    out = shop.accept("T-001")
    assert folder(shop) == was
    if case.startswith("owner"):
        name = "src/app.py" if case == "owner_edit" else "src/t-001.py"
        assert out["error"]["code"] == "folder_dirty" and out["error"]["details"] == [name]
        assert shop.status("T-001") == "awaiting_decision"
        shop.git("stash", "-qu")
        assert shop.accept("T-001")["merge"]["landed"]
        return
    assert out["status"] == shop.status("T-001") == "merge_failed" and out["merge"]["landed"] is False
    assert out["merge"]["reason"] == ("conflict" if case == "conflict" else "checks")
    if case == "conflict":
        assert out["merge"]["files"] == ["src/app.py"]
    else:
        assert out["merge"]["failed"][0]["check"] == USES and "No module named 'helper'" in out["merge"]["failed"][0]["output"]
    assert shop.alerts("merge_failed") and out["next_batch"]["dispatch"][0]["merge_fix"] is True
    assert not db.rows(shop.conn, "SELECT 1 AS x FROM decisions WHERE task_id='T-001'")


def test_an_ignored_file_of_the_owner_is_not_overwritten(shop: Env) -> None:
    (shop.root / ".git" / "info" / "exclude").write_text("local.py\n", encoding="utf-8")
    shop.plan(simple("T-001"))
    w = shop.worker("T-001", {"local.py": "A = 1\n"})
    git(w.work, "add", "-f", "local.py")
    git(w.work, "commit", "-qm", "x")
    assert w.stop() is None
    (shop.root / "local.py").write_text("SECRET = 1\n", encoding="utf-8")
    was = folder(shop)
    out = shop.accept("T-001")
    assert out["error"]["code"] == "folder_dirty" and "local.py" in out["error"]["message"] and folder(shop) == was
    assert (shop.root / "local.py").read_text(encoding="utf-8") == "SECRET = 1\n"
    (shop.root / "local.py").unlink()
    assert shop.accept("T-001")["merge"]["landed"]


def test_a_commit_hook_that_refuses_stops_the_landing(shop: Env) -> None:
    hook = shop.root / ".git" / "hooks" / "pre-commit"
    shop.plan(simple("T-001"))
    shop.finished("T-001", {"src/t-001.py": "A = 1\n"})
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\necho 'lint: no' >&2\nexit 1\n", encoding="utf-8", newline="\n")
    hook.chmod(0o755)
    was = folder(shop)
    out = shop.accept("T-001")
    assert out["error"]["code"] == "merge_error" and "lint: no" in out["error"]["message"] and folder(shop) == was
    hook.unlink()
    assert shop.accept("T-001")["merge"]["landed"]


def test_hooks_in_a_folder_of_the_project_run_too(shop: Env) -> None:
    """husky: core.hooksPath is a relative, git-ignored folder that a worktree does not have."""
    (shop.root / ".husky" / "_").mkdir(parents=True)
    (shop.root / ".husky" / "_" / ".gitignore").write_text("*", encoding="utf-8")
    h = shop.root / ".husky" / "_" / "commit-msg"
    h.write_text("#!/bin/sh\necho checked >> \"$1\"\n", encoding="utf-8", newline="\n")
    h.chmod(0o755)
    shop.git("config", "core.hooksPath", ".husky/_")
    shop.plan(simple("T-001"))
    shop.finished("T-001", {"src/t-001.py": "A = 1\n"})
    assert shop.accept("T-001")["merge"]["landed"]
    assert "checked" in shop.git("log", "-1", "--format=%B")


def test_tasks_accepted_at_the_same_time_land_one_after_the_other(shop: Env) -> None:
    ids = ("T-001", "T-002", "T-003")
    shop.plan(*(simple(t, checks=[f"{PY} -c pass"]) for t in ids))
    agents = shop.entries()
    for t in ids:
        assert shop.worker(t, {f"src/{t.lower()}.py": "A = 1\n"}, agents[t]).stop() is None
    answers: dict[int, dict[str, Any]] = {}

    def accept(i: int, tid: str) -> None:
        conn = db.connect(shop.root, shop.cfg)
        answers[i] = service.decide_and_continue(conn, shop.root, shop.cfg, tid, "accept", "ok")
        conn.close()

    threads = [threading.Thread(target=accept, args=x) for x in enumerate([*ids, "T-001"])]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert all("merge" in a and a["merge"]["landed"] or a["error"]["code"] == "blocked" for a in answers.values()), answers
    log = shop.git("log", "--format=%s", "-3").splitlines()
    assert sorted(x[:5] for x in log) == list(ids) and shop.git("status", "--porcelain") == ""
    assert shop.git("rev-list", "--count", f"{shop.git('merge-base', 'HEAD~3', 'HEAD')}..HEAD") == "3"


def test_landing_needs_the_plan_branch_in_the_project_folder(shop: Env) -> None:
    base = shop.git("branch", "--show-current")
    shop.plan(simple("T-001"))
    shop.finished("T-001", {"src/t-001.py": "A = 1\n"})
    shop.git("switch", "-q", base)
    was = folder(shop)
    out = shop.accept("T-001")
    assert out["error"]["code"] == "branch_changed" and f"git switch plan/{shop.pid}" in out["error"]["message"]
    assert folder(shop) == was
    shop.git("switch", "-q", f"plan/{shop.pid}")
    assert shop.accept("T-001")["merge"]["landed"]


def test_a_task_that_changed_nothing_can_be_accepted(shop: Env) -> None:
    shop.plan(simple("T-001"))
    shop.finished("T-001", {})
    head = shop.git("rev-parse", "HEAD")
    out = shop.accept("T-001")
    assert out["merge"] == {"landed": True, "sha": None, "files": 0} and shop.git("rev-parse", "HEAD") == head


def test_a_task_in_the_project_folder_counts_as_landed(shop: Env) -> None:
    """T-002 changes package.json in the project folder; a check of it fails with T-001's work, which came before."""
    shop.plan(simple("T-001"), simple("T-002", files=["package.json"], checks=[USES]))
    a = shop.worker("T-001")
    git(a.work, "mv", "helper.py", "cost.py")
    assert a.stop() is None
    agent = shop.entries()["T-002"]
    b = shop.worker("T-002", {"package.json": "{}\n", "t_use.py": "import helper\n"}, agent)
    assert b.stop() is None
    out = service.decide_and_continue(shop.conn, shop.root, shop.cfg, "T-002", "accept", "ok", files=["t_use.py"])
    assert out["commit"]["committed"] and shop.branch("T-002")["landed_sha"] == shop.git("rev-parse", "HEAD")
    assert shop.accept("T-001")["merge"]["failed"][0]["check"] == USES


# ---------------------------------------------------------------- merge fixes


def conflict(env: Env, *cards: dict[str, Any]) -> dict[str, Any]:
    """T-001 failed to land on T-002; returns the entry of its merge fix."""
    both(env, {"src/app.py": "A = 5\n" + "# keep\n" * 8 + "Z = 1\n", "card": {"checks": [f"{PY} -c pass"]}},
         {"src/app.py": "A = 6\n" + "# keep\n" * 8 + "Z = 1\n", "t_use.py": "import helper\n", "card": {"checks": [USES]}}, *cards)
    out = env.accept("T-001")
    assert out["status"] == "merge_failed"
    entry = out["next_batch"]["dispatch"][0]
    assert isinstance(entry, dict)
    return entry


def test_a_merge_fix_resolves_a_conflict(shop: Env) -> None:
    entry = conflict(shop)
    work = db.one(shop.conn, "SELECT model, effort FROM runs WHERE task_id='T-001'")
    a = entry["agent"]
    assert (entry["task_id"], entry["merge_fix"]) == ("T-001", True) and work
    assert (a["model"], a["effort"], a["isolation"]) == (work["model"], work["effort"], "worktree")
    assert "ROLE: merge" in a["prompt"]
    assert db.one(shop.conn, "SELECT source FROM routing_decisions WHERE role='merge'")["source"] == "policy"
    w = shop.start("T-001", a)
    text = w.ask()
    assert text.startswith("# T-001 Task T-001 title (merge, attempt 1)") and w.role == "merge"
    assert "`src/app.py`" in text and "T-002 Task T-002 title" in text and "keep what both sides want" in text
    assert "<<<<<<<" in (w.work / "src" / "app.py").read_text(encoding="utf-8") and w.run["correlation"] == "exact"
    out = w.stop()
    assert out and "conflict markers are left" in out["reason"]
    w.write({"src/app.py": "A = 11\n" + "# keep\n" * 8 + "Z = 1\n"})
    assert w.stop() is None and w.run["outcome"] == "checks_passed" and shop.status("T-001") == "awaiting_decision"
    names = {r["name"] for r in db.rows(shop.conn, "SELECT name FROM evals WHERE run_id=?", (w.run["id"],))}
    assert USES in names  # the check of the task that landed before it
    row = shop.branch("T-001")
    assert row and (row["merge_fixes"], row["failure"]) == (1, None)
    done = shop.accept("T-001")
    assert done["merge"]["landed"] and done["attempt"] == 1
    assert (shop.root / "src" / "app.py").read_text(encoding="utf-8").startswith("A = 11\n")
    assert shop.git("log", "--format=%s", "-3").splitlines()[:2] == ["T-001: Task T-001 title", "T-002: Task T-002 title"]
    reports = shop.root / ".harness" / "runs" / "T-001" / "a1"
    assert (reports / "report.md").is_file() and (reports / "merge.md").read_text(encoding="utf-8").endswith(REPORT)


def test_after_the_last_merge_fix_the_owner_is_asked(shop: Env) -> None:
    w = shop.worker("T-001", agent=conflict(shop)["agent"])
    for _ in range(shop.cfg["checks"]["max_fix_rounds"]):
        assert w.stop() is not None
    assert w.stop() is None
    assert shop.status("T-001") == "merge_failed" and w.run["outcome"] == "checks_failed"
    out = shop.batch()
    assert out["dispatch"] == [] and "ask the owner" in out["held"][0]["reason"]
    assert shop.accept("T-001")["error"]["code"] == "not_acceptable"
    assert "merge_failed" in str(status.get_status(shop.conn, shop.cfg)["counts"])
    # the owner chooses a new attempt: it starts from the work, with the conflict in it, and may use a merge fix again
    service.decide_task(shop.conn, shop.root, shop.cfg, "T-001", "retry", "owner said so", notes="use 11")
    again = shop.start("T-001")
    text = again.ask()
    assert again.role == "work" and "use 11" in text and "## Merge" in text and shop.branch("T-001")["merge_fixes"] == 0
    again.write({"src/app.py": "A = 11\n" + "# keep\n" * 8 + "Z = 1\n"})
    assert again.stop() is None and shop.accept("T-001")["merge"]["landed"]


def test_a_merge_fix_for_failing_checks(shop: Env) -> None:
    shop.plan(simple("T-001"), simple("T-002", checks=[USES]))
    agents = shop.entries()
    a, b = shop.worker("T-001", agent=agents["T-001"]), shop.worker("T-002", {"t_use.py": "import helper\n"}, agents["T-002"])
    git(a.work, "mv", "helper.py", "cost.py")
    assert a.stop() is None and b.stop() is None and shop.accept("T-002")["merge"]["landed"]
    entry = shop.accept("T-001")["next_batch"]["dispatch"][0]
    w = shop.start("T-001", entry["agent"])
    text = w.ask()
    assert "No module named 'helper'" in text and "T-002 Task T-002 title: `t_use.py`" in text and USES in text
    out = w.stop()
    assert out and USES in out["reason"]
    w.write({"t_use.py": "import cost\n"})
    assert w.stop() is None and shop.accept("T-001")["merge"]["landed"]
    assert not (shop.root / "helper.py").exists() and (shop.root / "cost.py").is_file()


def test_the_guard_and_a_merge_fix(shop: Env) -> None:
    a = conflict(shop, simple("T-003", files=["src/app.py", "src/t-001.py"]))["agent"]
    assert shop.batch()["held"][0]["task_id"] == "T-003"  # it touches the same files: after the fix
    assert "isolation='worktree'" in shop.guard(a, isolation=None)
    assert "dispatch with exactly" in shop.guard(a, model="haiku" if a["model"] != "haiku" else "opus")
    assert "subagent_type='implementer'" in shop.guard(a, subagent_type="reviewer")
    work = service.route_task(shop.conn, shop.root, shop.cfg, "T-001", "work")
    assert work["error"]["code"] == "blocked"
    assert "needs status ready" in shop.guard({**a, "prompt": a["prompt"].replace("ROLE: merge", "ROLE: work")})
    assert shop.guard(a) == "" and shop.status("T-001") == "running"
    assert "call get_ready_batch again" in shop.guard(a)  # already dispatched
    assert [r["role"] for r in status.writers(status.running_runs(shop.conn, shop.cfg))] == ["merge"]


@pytest.mark.parametrize("started", [True, False])
def test_an_interrupted_merge_fix_is_not_used_up(shop: Env, started: bool) -> None:
    a = conflict(shop)["agent"]
    if started:
        shop.worker("T-001", {"src/app.py": "A = 11\n" + "# keep\n" * 8 + "Z = 1\n"}, a)
    else:
        assert shop.guard(a) == ""
    text = shop.restart()
    assert shop.status("T-001") == "merge_failed" and "T-001 (merge fix, attempt 1) -> merge_failed" in text
    assert shop.branch("T-001")["merge_fixes"] == 0
    w = shop.worker("T-001", agent=shop.entries()["T-001"])
    first = (w.work / "src" / "app.py").read_text(encoding="utf-8").splitlines()[0]
    assert first == "A = 11" if started else first.startswith("<<<<<<<")  # what was resolved is not lost
    assert shop.git("status", "--porcelain") == ""


def test_recheck_of_a_merge_fix(shop: Env) -> None:
    w = shop.worker("T-001", {"src/app.py": "A = 11\n" + "# keep\n" * 8 + "Z = 1\n", "helper.py": "raise SystemExit(1)\n"},
                    conflict(shop)["agent"])
    for _ in range(shop.cfg["checks"]["max_fix_rounds"] + 1):
        out = w.stop()
    assert out is None and shop.branch("T-001")["failure"] == "checks"
    first = service.decide_task(shop.conn, shop.root, shop.cfg, "T-001", "recheck", "busy machine")
    assert first["status"] == "merge_failed" and first["failed"][0]["check"] == USES
    w.write({"helper.py": "x = 1\n"})
    assert service.decide_task(shop.conn, shop.root, shop.cfg, "T-001", "recheck", "again")["status"] == "awaiting_decision"
    assert shop.accept("T-001")["merge"]["landed"]


def test_a_failed_merge_on_the_dashboard(shop: Env) -> None:
    conflict(shop)
    col = next(c for c in queries.board(shop.conn, shop.cfg)["columns"] if c["key"] == "attention")
    assert [c["label"] for c in col["cards"]] == ["merge failed"]
    assert queries.nav_badges(shop.conn)["overview"] == 1
    page = queries.task_page(shop.conn, shop.cfg, "T-001", shop.root)
    assert page and page["story"].endswith("src/app.py") and page["status_label"] == "merge failed"
    ok, msg = moves.move(shop.root, shop.cfg, "T-001", "ready")
    assert ok, msg
    assert shop.status("T-001") == "ready" and shop.branch("T-001")["merge_fixes"] == 0
    assert worktree.folder(shop.conn, shop.root, shop.pid, "T-001") is None
