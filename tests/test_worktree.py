"""Task worktrees (D-144, PROJECT_SPEC M10 step 2), on real temporary repositories."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import venv
from pathlib import Path
from typing import Any

import pytest

from harness import checks, config, db, service, status, worktree
from harness.dashboard import moves
from tests.conftest import set_config
from tests.m10 import REPORT, Env, git, hook, simple

PY = Path(sys.executable).as_posix()


def setting(env: Env, values: dict[str, Any]) -> None:
    env.cfg = set_config(env.root, values)
    env.git("commit", "-q", "-am", "settings")


def allow(env: Env, *commands: str) -> None:
    setting(env, {"checks.allowlist": [*env.cfg["checks"]["allowlist"], *commands]})


# ---------------------------------------------------------------- dispatch


def test_batch_gives_isolation_and_the_guard_requires_it(env: Env) -> None:
    env.plan(simple("T-001"), simple("T-002"))
    agents = env.entries()
    assert {t: a["isolation"] for t, a in agents.items()} == {"T-001": "worktree", "T-002": "worktree"}
    a = agents["T-001"]
    assert "isolation='worktree'" in env.guard(a, isolation=None)
    assert "isolation='worktree'" in env.guard(a, isolation="remote")
    assert env.guard(a) == ""


def test_off_means_no_isolation(env: Env) -> None:
    setting(env, {"worktree.enabled": False})
    env.plan(simple("T-001"))
    a = env.entries()["T-001"]
    assert "isolation" not in a
    assert "without isolation" in env.guard(a, isolation="worktree")
    w = env.start("T-001", a)
    assert w.work == env.root and "## Work folder" not in w.ask()
    w.write({"src/t-001.py": "A = 1\n"})
    assert w.stop() is None
    out = env.accept("T-001")
    assert out["commit"]["files"] == 1 and "merge" not in out
    assert env.branch("T-001") is None and not (env.root / ".harness" / "wt").exists()


def test_reviewer_runs_without_a_worktree_and_reads_the_task_one(env: Env) -> None:
    env.plan(simple("T-001", review="required"))
    w = env.finished("T-001", {"src/t-001.py": "A = 1\n"})
    r = service.route_task(env.conn, env.root, env.cfg, "T-001", "review")["dispatch"]
    assert "isolation" not in r
    assert "without isolation" in env.guard(r, isolation="worktree")
    rev = env.start("T-001", r)
    text = rev.ask()
    assert w.work.as_posix() in text and "...HEAD" in text and rev.run["correlation"] == "exact"


def test_old_harness_files_are_reported_instead_of_dispatched(env: Env) -> None:
    env.plan(simple("T-001"))
    a = env.entries()["T-001"]
    p = env.root / ".claude" / "settings.json"
    p.write_text(p.read_text(encoding="utf-8").replace("bind-worktree", "x"), encoding="utf-8")
    out = service.dispatch_batch(env.conn, env.root, env.cfg)
    assert out["error"]["code"] == "worktree_setup" and "harness init --force" in out["error"]["message"]
    assert "bind-worktree" in env.guard(a)


# ---------------------------------------------------------------- create and tie


def test_two_writers_at_once_each_tied_to_its_own_task(env: Env) -> None:
    env.plan(simple("T-001"), simple("T-002"))
    agents = env.entries()
    one, two = env.start("T-001", agents["T-001"]), env.start("T-002", agents["T-002"])
    assert one.work != two.work and git(one.work, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"
    # they ask in the other order; SubagentStart guessed first come, first served
    assert f"task/{env.pid}/T-002" in two.ask()
    assert f"task/{env.pid}/T-001" in one.ask()
    for w in (one, two):
        assert (w.run["agent_id"], w.run["correlation"], w.run["worktree"]) == (w.agent_id, "exact", w.work.as_posix())
        assert git(w.work, "rev-parse", "--abbrev-ref", "HEAD") == f"task/{env.pid}/{w.task_id}"


def test_a_wrong_guess_at_subagent_start_is_corrected(env: Env) -> None:
    env.plan(simple("T-001"), simple("T-002"))
    agents = env.entries()
    assert env.guard(agents["T-001"]) == "" and env.guard(agents["T-002"]) == ""
    one = env.start_agent("T-001", "a1")  # claimed T-001 by order...
    two = env.start_agent("T-002", "a2")
    one.task_id, two.task_id = "T-002", "T-001"  # ...but Claude Code started them the other way round
    assert "T-002" in one.ask() and "T-001" in two.ask()
    assert (one.run["agent_id"], one.run["correlation"]) == ("a1", "exact")
    assert (two.run["agent_id"], two.run["correlation"]) == ("a2", "exact")


def test_asking_for_another_task_ties_nothing(env: Env) -> None:
    env.plan(simple("T-001"), simple("T-002"))
    agents = env.entries()
    one = env.worker("T-001", agent=agents["T-001"])
    two = env.start("T-002", agents["T-002"])
    one.ask("T-002")
    assert two.run["worktree"] is None and one.run["worktree"] == one.work.as_posix()
    two.ask()
    assert two.run["worktree"] == two.work.as_posix()


def test_asking_twice_changes_nothing(env: Env) -> None:
    env.plan(simple("T-001"))
    w = env.worker("T-001", {"src/t-001.py": "A = 1\n"})
    before = git(w.work, "status", "--porcelain"), git(w.work, "rev-parse", "HEAD")
    assert "A = 1" not in w.ask()
    assert before == (git(w.work, "status", "--porcelain"), git(w.work, "rev-parse", "HEAD"))


def test_no_state_folder_in_a_worktree(env: Env) -> None:
    allow(env, PY)
    env.plan(simple("T-001", checks=[f"{PY} -c pass"]))
    w = env.worker("T-001", {"src/t-001.py": "A = 1\n"})
    p = subprocess.run([sys.executable, "-m", "harness", "check", "T-001"], cwd=w.work / "src", capture_output=True, text=True)
    assert p.returncode == 0, p.stdout + p.stderr
    rows = db.rows(env.conn, "SELECT tree FROM check_results")
    assert [r["tree"] for r in rows] == [w.work.as_posix()]
    hook("record", {"cwd": str(w.work), "hook_event_name": "PostToolUse", "tool_name": "Read", "agent_id": w.agent_id})
    assert w.stop() is None
    assert db.one(env.conn, "SELECT COUNT(*) AS n FROM check_results")["n"] == 1  # the stop hook used the worker's own pass
    assert not (w.work / ".harness").exists()
    assert config.find_root(w.work / "src") == env.root


def test_a_run_outside_a_worktree_is_refused(env: Env) -> None:
    env.plan(simple("T-001"))
    w = env.start("T-001")
    w.work = env.root
    assert "not a worktree made by the harness" in w.ask()
    assert env.alerts("worktree_failed")
    assert w.stop("## Result: blocked") is None  # no fix round: the worker cannot repair this
    assert (w.run["outcome"], w.run["fix_rounds"], env.status("T-001")) == ("checks_failed", 0, "checks_failed")
    out = service.decide_task(env.conn, env.root, env.cfg, "T-001", "recheck", "again")
    assert out["error"]["code"] == "blocked"


def test_a_worker_that_never_asked_for_its_task_is_told_to(env: Env) -> None:
    env.plan(simple("T-001"))
    w = env.start("T-001").write({"src/t-001.py": "A = 1\n"})
    out = w.stop()
    assert out and "get_task_context" in out["reason"] and out["decision"] == "block"
    w.ask()
    assert w.stop() is None
    assert git(env.root, "show", f"task/{env.pid}/T-001:src/t-001.py") == "A = 1"


def test_a_hook_error_denies(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    env.plan(simple("T-001"))
    w = env.start("T-001")
    monkeypatch.setattr(worktree, "bind", lambda *_a: 1 / 0)
    assert "ZeroDivisionError" in w.ask()


def test_project_in_a_subfolder_of_its_repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from harness import cli
    from tests.conftest import submit_and_approve  # noqa: F401

    monkeypatch.delenv("HARNESS_PROJECT", raising=False)
    root = tmp_path / "apps" / "shop"
    (root / "docs").mkdir(parents=True)
    (root / "docs" / "SPEC.md").write_text("# Spec\n", encoding="utf-8")
    (root / "README.md").write_text("# Shop\n", encoding="utf-8")
    git(tmp_path, "init", "-q")
    cli.init_project(root)
    for a in (["config", "user.name", "t"], ["config", "user.email", "t@example.invalid"], ["add", "-A"], ["commit", "-qm", "x"]):
        git(tmp_path, *a)
    cfg = config.load(root)
    conn = db.connect(root, cfg)
    try:
        env = Env(root, conn, cfg).plan(simple("T-001"))
        w = env.finished("T-001", {"src/t-001.py": "A = 1\n"})
        assert w.work.parts[-2:] == ("apps", "shop") and config.find_root(w.work) == root
        out = env.accept("T-001")
        assert out["merge"]["landed"] and (root / "src" / "t-001.py").read_text(encoding="utf-8") == "A = 1\n"
    finally:
        conn.close()


# ---------------------------------------------------------------- the owner's own worktrees


def test_without_a_waiting_writer_the_default_is_kept(env: Env) -> None:
    (env.root / ".worktreeinclude").write_text(".env\nnotes.txt\n", encoding="utf-8")
    (env.root / ".gitignore").write_text(".harness/\n.env\n.claude/worktrees/\n", encoding="utf-8")
    env.git("add", "-A")
    env.git("commit", "-qm", "include")
    (env.root / ".env").write_text("KEY=1\n", encoding="utf-8")
    (env.root / "notes.txt").write_text("not ignored\n", encoding="utf-8")
    top = env.create("feature")
    assert top == env.root / ".claude" / "worktrees" / "feature"
    assert git(top, "branch", "--show-current") == "worktree-feature"
    assert git(top, "rev-parse", "HEAD") == env.git("rev-parse", "HEAD")  # no remote: from HEAD
    assert (top / ".env").is_file() and not (top / "notes.txt").exists()
    (top / "x.txt").write_text("x", encoding="utf-8")
    assert env.create("feature") == top and (top / "x.txt").is_file()


def test_the_default_starts_from_the_remote_branch(env: Env, tmp_path_factory: pytest.TempPathFactory,
                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path_factory.mktemp("claude")))
    remote = tmp_path_factory.mktemp("remote")
    git(remote, "init", "-q", "--bare")
    branch = env.git("branch", "--show-current")
    env.git("remote", "add", "origin", str(remote))
    env.git("push", "-q", "origin", branch)
    env.git("remote", "set-head", "origin", branch)
    other = tmp_path_factory.mktemp("other")
    git(other, "clone", "-q", "-b", branch, str(remote), "c")
    for a in (["config", "user.name", "o"], ["config", "user.email", "o@example.invalid"],
              ["commit", "-q", "--allow-empty", "-m", "newer"], ["push", "-q"]):
        git(other / "c", *a)
    env.git("commit", "-q", "--allow-empty", "-m", "local only")
    one = env.create("one")
    assert git(one, "log", "-1", "--format=%s") == "newer"  # fetched
    p = env.root / ".claude" / "settings.local.json"
    p.write_text('{"worktree": {"baseRef": "head"}}', encoding="utf-8")
    assert git(env.create("two"), "log", "-1", "--format=%s") == "local only"


def test_a_worktree_the_owner_makes_while_a_writer_waits(env: Env) -> None:
    env.plan(simple("T-001"))
    assert env.guard(env.entries()["T-001"]) == ""
    code, text = hook("worktree-create", {"session_id": "another", "cwd": str(env.root), "name": "mine"})
    assert code == 0 and Path(text.strip()) == env.root / ".claude" / "worktrees" / "mine"


@pytest.mark.parametrize("name", ["", "../out", "C:/x" if os.name == "nt" else "/x"])
def test_unusable_names_fail(env: Env, name: str) -> None:
    assert hook("worktree-create", {"session_id": "s", "cwd": str(env.root), "name": name}) == (1, "")


# ---------------------------------------------------------------- checks

PROBE = '''import pathlib, sys, time
d, name = pathlib.Path(sys.argv[1]), sys.argv[2]
(d / f"{name}.start").write_text("")
end, seen = time.time() + float(sys.argv[3]), False
while time.time() < end and not seen:
    seen = any(p.stem != name and not (d / f"{p.stem}.end").exists() for p in d.glob("*.start"))
    time.sleep(0.02)
(d / f"{name}.{'together' if seen else 'apart'}").write_text("")
time.sleep(0.3 if seen else 0)
(d / f"{name}.end").write_text("")
'''


@pytest.mark.parametrize("parallel", [True, False])
def test_checks_of_two_worktrees_overlap_only_when_allowed(env: Env, parallel: bool,
                                                           tmp_path_factory: pytest.TempPathFactory) -> None:
    out = tmp_path_factory.mktemp("probe")
    (env.root / "probe.py").write_text(PROBE, encoding="utf-8")
    env.git("add", "-A")
    setting(env, {"checks.allowlist": [f"{PY} probe.py"], "worktree.parallel_checks": parallel})
    wait = "20" if parallel else "1"
    env.plan(*(simple(t, checks=[f"{PY} probe.py {out.as_posix()} {t} {wait}"]) for t in ("T-001", "T-002")))
    agents = env.entries()
    workers = [env.worker(t, {f"src/{t.lower()}.py": "A = 1\n"}, agents[t]) for t in ("T-001", "T-002")]
    threads = [threading.Thread(target=w.stop) for w in workers]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert [w.run["outcome"] for w in workers] == ["checks_passed"] * 2
    assert len(list(out.glob("*.together" if parallel else "*.apart"))) == 2


def test_an_editable_install_does_not_hide_the_worktree(env: Env, tmp_path_factory: pytest.TempPathFactory) -> None:
    """The environment's .pth names the project folder's src/, as `pip install -e .` leaves it."""
    where = tmp_path_factory.mktemp("venv")
    venv.create(where, with_pip=False)
    py = where / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    site = subprocess.run([str(py), "-c", "import site; print(site.getsitepackages()[-1])"], capture_output=True, text=True)
    Path(site.stdout.strip(), "shop.pth").write_text(f"{env.root / 'src'}\n", encoding="utf-8")
    (env.root / "check_app.py").write_text("import app, sys\nsys.exit(0 if app.VALUE == 2 else 3)\n", encoding="utf-8")
    env.git("add", "-A")
    allow(env, py.as_posix())
    cmd = f"{py.as_posix()} check_app.py"
    env.plan(simple("T-001", checks=[cmd]))
    w = env.worker("T-001", {"src/app.py": "VALUE = 2\n"})
    assert subprocess.run([str(py), "check_app.py"], cwd=w.work).returncode == 3  # what happens without the harness
    assert w.stop() is None and w.run["outcome"] == "checks_passed"
    assert not checks.run_task_checks(env.root, env.cfg, [cmd])[0].passed  # the project folder still has the old code


def test_results_of_one_folder_are_not_reused_in_another(env: Env) -> None:
    allow(env, PY)
    cmd = f"{PY} -c pass"
    work = env.create("mine")
    assert checks.run_task_checks(env.root, env.cfg, [cmd], env.conn)[0].status != "reused"
    first, again = (checks.run_task_checks(env.root, env.cfg, [cmd], env.conn, work=work)[0] for _ in range(2))
    assert "reused" not in first.details and "reused" in again.details


# ---------------------------------------------------------------- protected files


def test_editing_docs_in_a_worktree_is_undone_without_failing_the_run(env: Env) -> None:
    env.plan(simple("T-001"))
    w = env.worker("T-001", {"src/t-001.py": "A = 1\n", "docs/SPEC.md": "# Mine\n", "docs/NEW.md": "x\n"})
    assert w.stop() is None and w.run["outcome"] == "checks_passed"
    assert git(env.root, "diff", "--name-only", "HEAD", f"task/{env.pid}/T-001").split() == ["src/t-001.py"]
    assert "docs/SPEC.md" in env.alerts("protected_left_out")[0]
    assert env.accept("T-001")["merge"]["landed"]
    assert (env.root / "docs" / "SPEC.md").read_text(encoding="utf-8") == "# Spec\n"


def test_a_branch_that_changes_a_protected_file_is_refused(env: Env) -> None:
    env.plan(simple("T-001"))
    w = env.worker("T-001", {"src/t-001.py": "A = 1\n", "docs/SPEC.md": "# Mine\n"})
    git(w.work, "commit", "-qam", "by the worker")
    assert w.stop() is None
    before = env.git("rev-parse", "HEAD"), env.git("status", "--porcelain")
    out = env.accept("T-001")
    assert out["error"]["code"] == "protected_path_violation" and out["error"]["details"] == ["docs/SPEC.md"]
    assert before == (env.git("rev-parse", "HEAD"), env.git("status", "--porcelain"))
    assert env.status("T-001") == "checks_failed" and env.alerts("protected_path_violation")
    assert env.accept("T-001")["error"]["code"] == "not_acceptable"


# ---------------------------------------------------------------- node_modules and other linked or copied paths


@pytest.mark.parametrize("ignore", ["node_modules/\n", ""])
def test_linked_node_modules(env: Env, ignore: str) -> None:
    (env.root / ".gitignore").write_text(f".harness/\n.env\n{ignore}", encoding="utf-8")
    for d in ("", "web/"):
        (env.root / f"{d}node_modules" / "lib").mkdir(parents=True)
        (env.root / f"{d}node_modules" / "lib" / "index.js").write_text("1", encoding="utf-8")
        (env.root / f"{d}package.json").write_text("{}", encoding="utf-8")
        env.git("add", f"{d}package.json")
    (env.root / ".env").write_text("KEY=1", encoding="utf-8")
    env.git("add", ".gitignore")
    setting(env, {"worktree.copy": [".env"], "git.exclude": ["*.log"]})
    env.plan(simple("T-001"))
    w = env.worker("T-001", {"src/t-001.py": "A = 1\n", "debug.log": "x"})
    for d in ("", "web/"):
        assert (w.work / f"{d}node_modules" / "lib" / "index.js").is_file()
    assert (w.work / ".env").read_text(encoding="utf-8") == "KEY=1"
    assert git(w.work, "status", "--porcelain", "--untracked-files=all").split() == ["??", "debug.log", "??", "src/t-001.py"]
    # a worker that commits everything by force, the links included
    git(w.work, "add", "-f", ".env", "debug.log", "src")
    git(w.work, "commit", "-qm", "all of it")
    assert w.stop() is None
    assert git(env.root, "diff", "--name-only", "HEAD", f"task/{env.pid}/T-001").split() == ["src/t-001.py"]
    assert env.accept("T-001")["merge"]["landed"]
    assert not w.work.exists() and env.trees() == []
    for d in ("", "web/"):
        assert (env.root / f"{d}node_modules" / "lib" / "index.js").read_text(encoding="utf-8") == "1"
    assert env.git("show", "--name-only", "--format=", "HEAD").split() == ["src/t-001.py"]


def test_setup_commands_run_in_the_worktree(env: Env) -> None:
    (env.root / "gen.py").write_text("open('made.txt', 'w').write('1')\n", encoding="utf-8")
    env.git("add", "-A")
    setting(env, {"worktree.setup": [f"{PY} gen.py"]})
    env.plan(simple("T-001"))
    w = env.worker("T-001")
    assert (w.work / "made.txt").is_file() and not (env.root / "made.txt").exists()


def test_a_failing_setup_blocks_the_run(env: Env) -> None:
    (env.root / "gen.py").write_text("print('no network'); raise SystemExit(4)\n", encoding="utf-8")
    env.git("add", "-A")
    setting(env, {"worktree.setup": [f"{PY} gen.py"]})
    env.plan(simple("T-001"))
    w = env.start("T-001")
    reason = w.ask()
    assert "exit code 4" in reason and "no network" in reason and "Result: blocked" in reason
    assert w.stop("## Result: blocked") is None and env.status("T-001") == "checks_failed"


def test_setup_has_a_time_limit(env: Env) -> None:
    (env.root / "gen.py").write_text("import time; time.sleep(30)\n", encoding="utf-8")
    env.git("add", "-A")
    setting(env, {"worktree.setup": [f"{PY} gen.py"], "worktree.setup_timeout_s": 1})
    env.plan(simple("T-001"))
    assert "longer than 1 s" in env.start("T-001").ask()


# ---------------------------------------------------------------- tasks that run alone


@pytest.mark.parametrize(("files", "why"), [(["package.json", "src/x.js"], "dependency files"),
                                            (["data/local.db"], "git ignores")])
def test_a_task_that_runs_alone(env: Env, files: list[str], why: str) -> None:
    (env.root / ".gitignore").write_text(".harness/\ndata/\n", encoding="utf-8")
    env.git("commit", "-qam", "ignore")
    env.plan(simple("T-001", files=files), simple("T-002"), simple("T-003", ["T-001"]))
    out = env.batch()
    assert [e["task_id"] for e in out["dispatch"]] == ["T-001"] and "isolation" not in out["dispatch"][0]["agent"]
    held = {h["task_id"]: h["reason"] for h in out["held"]}
    assert "runs alone in the project folder" in held["T-002"] and why in held["T-002"]
    a = out["dispatch"][0]["agent"]
    assert "without isolation" in env.guard(a, isolation="worktree")
    w = env.start("T-001", a)
    assert w.work == env.root
    w.ask()
    w.write({f: "{}\n" for f in files})
    assert env.batch()["dispatch"] == []  # nothing beside it
    d = service.route_task(env.conn, env.root, env.cfg, "T-002", "work")["dispatch"]
    assert "runs alone" in env.guard(d)
    assert w.stop() is None
    out = env.accept("T-001")
    assert "merge" not in out and env.status("T-001") == "done"
    assert {e["task_id"] for e in out["next_batch"]["dispatch"]} == {"T-002", "T-003"}


# ---------------------------------------------------------------- interrupted and finished work


def test_interrupted_work_is_kept_on_the_branch_and_continued(env: Env) -> None:
    env.plan(simple("T-001"), simple("T-002"))
    agents = env.entries()
    one = env.worker("T-001", {"src/t-001.py": "HALF = 1\n", "src/app.py": "VALUE = 5\n"}, agents["T-001"])
    git(one.work, "add", "src/app.py")
    lock = Path(git(one.work, "rev-parse", "--path-format=absolute", "--git-path", "index.lock"))
    lock.write_text("", encoding="utf-8")  # a git process that died with the session
    env.start("T-002", agents["T-002"])  # closed before it asked for its task
    env.restart()
    assert env.status("T-001") == "ready" and env.trees() == []
    assert git(env.root, "show", f"task/{env.pid}/T-001:src/t-001.py") == "HALF = 1"
    assert env.git("status", "--porcelain") == ""
    again = env.start("T-001")
    text = again.ask()
    assert (again.work / "src" / "t-001.py").read_text(encoding="utf-8") == "HALF = 1\n"
    assert "interrupted" in text and "already holds work of an earlier run" in text and "...HEAD" in text
    again.write({"src/t-001.py": "WHOLE = 1\n"})
    assert again.stop() is None and env.accept("T-001")["merge"]["landed"]
    assert (env.root / "src" / "t-001.py").read_text(encoding="utf-8") == "WHOLE = 1\n"


def test_nothing_of_a_finished_or_abandoned_task_remains(env: Env) -> None:
    env.plan(simple("T-001"), simple("T-002"))
    agents = env.entries()
    for t in ("T-001", "T-002"):
        assert env.worker(t, {f"src/{t.lower()}.py": "A = 1\n"}, agents[t]).stop() is None
    assert len(env.trees()) == 2
    env.accept("T-001")
    assert len(env.trees()) == 1
    service.decide_task(env.conn, env.root, env.cfg, "T-002", "abandon", "not needed", owner_confirmed=True)
    env.restart()
    assert env.trees() == [] and list((env.root / ".harness" / "wt").iterdir()) == []
    assert db.rows(env.conn, "SELECT * FROM check_results") == []


def test_a_retry_continues_on_the_branch(env: Env) -> None:
    env.plan(simple("T-001"))
    env.finished("T-001", {"src/t-001.py": "ONE = 1\n"})
    service.decide_and_continue(env.conn, env.root, env.cfg, "T-001", "retry", "wrong", notes="do it better")
    w = env.start("T-001")
    assert "do it better" in w.ask() and (w.work / "src" / "t-001.py").is_file()
    assert len(env.trees()) == 1  # the first attempt's folder is gone


def test_a_removed_worktree_is_made_again_when_needed(env: Env) -> None:
    allow(env, PY)
    env.plan(simple("T-001", checks=[f'{PY} -c "import app"'], review="required"))
    w = env.finished("T-001", {"src/t-001.py": "A = 1\n"})
    assert worktree.remove(env.conn, env.root, env.cfg, w.work)
    rev = env.start("T-001", service.route_task(env.conn, env.root, env.cfg, "T-001", "review")["dispatch"])
    assert (env.root / ".harness" / "wt" / "t-001").as_posix() in rev.ask()


def test_work_no_task_claims_is_not_deleted(env: Env) -> None:
    env.plan(simple("T-001"))
    w = env.start("T-001").write({"src/t-001.py": "A = 1\n"})  # never asked for its task, then the session closed
    env.restart()
    env.restart()
    assert w.work.is_dir() and len(env.alerts("worktree_kept")) == 1
    (w.work / "src" / "t-001.py").unlink()
    env.restart()
    assert not w.work.exists()


def test_a_folder_that_is_still_open_goes_later(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    env.plan(simple("T-001"))
    w = env.finished("T-001", {"src/t-001.py": "A = 1\n"})

    def busy(*_a: Any) -> None:
        raise PermissionError("in use")

    with monkeypatch.context() as m:
        m.setattr(worktree, "_unlink_folders", busy)
        assert env.accept("T-001")["merge"]["landed"]
    assert w.work.exists() and env.branch("T-001")["worktree"] is None
    env.restart()
    assert not w.work.exists()


def test_a_worker_that_commits_and_switches_branch(env: Env) -> None:
    env.plan(simple("T-001"))
    w = env.worker("T-001", {"src/t-001.py": "A = 1\n"})
    git(w.work, "switch", "-qc", "my-feature")
    git(w.work, "add", "-A")
    git(w.work, "commit", "-qm", "feature")
    w.write({"src/more.py": "B = 1\n"})
    assert w.stop() is None
    assert git(env.root, "diff", "--name-only", "HEAD", f"task/{env.pid}/T-001").split() == ["src/more.py", "src/t-001.py"]


def test_drag_to_ready_keeps_the_work_on_the_branch(env: Env) -> None:
    env.plan(simple("T-001"))
    w = env.worker("T-001", {"src/t-001.py": "HALF = 1\n"})
    env.conn.execute("UPDATE runs SET started_at='2020-01-01T00:00:00.000+00:00'")
    ok, msg = moves.move(env.root, env.cfg, "T-001", "ready")
    assert ok, msg
    assert not w.work.exists() and git(env.root, "show", f"task/{env.pid}/T-001:src/t-001.py") == "HALF = 1"


# ---------------------------------------------------------------- the plan moved on while the task waited


def test_the_next_run_gets_what_landed_meanwhile(env: Env) -> None:
    env.plan(simple("T-001"), simple("T-002"))
    agents = env.entries()
    one = env.worker("T-001", {"src/app.py": "VALUE = 1\nONE = 1\n"}, agents["T-001"])
    assert env.worker("T-002", {"src/t-002.py": "B = 1\n", "src/app.py": "VALUE = 9\n"}, agents["T-002"]).stop() is None
    assert env.accept("T-002")["merge"]["landed"]
    env.restart()
    assert not one.work.exists()
    w = env.start("T-001")
    text = w.ask()
    assert "## Merge" in text and "src/app.py" in text and (w.work / "src" / "t-002.py").is_file()
    out = w.stop()
    assert out and "conflict markers are left in: src/app.py" in out["reason"]
    w.write({"src/app.py": "VALUE = 9\nONE = 1\n"})
    assert w.stop() is None and env.branch("T-001")["failure"] is None
    assert env.accept("T-001")["merge"]["landed"]
    assert (env.root / "src" / "app.py").read_text(encoding="utf-8") == "VALUE = 9\nONE = 1\n"


# ---------------------------------------------------------------- usage


def test_one_writer_at_a_time_when_usage_is_high(env: Env) -> None:
    env.plan(simple("T-001"), simple("T-002"))
    env.conn.execute("INSERT INTO usage_snapshots(ts, five_hour_pct, seven_day_pct) VALUES (?, ?, 1)",
                     (db.now(), env.cfg["budget"]["five_hour_warn"]))
    out = env.batch()
    assert [e["task_id"] for e in out["dispatch"]] == ["T-001"] and "writers_over_warn=1" in out["held"][0]["reason"]
    assert env.guard(out["dispatch"][0]["agent"]) == ""
    assert "writers_over_warn=1" in env.guard(service.route_task(env.conn, env.root, env.cfg, "T-002", "work")["dispatch"])
    env.conn.execute("UPDATE usage_snapshots SET five_hour_pct=five_hour_pct-1")
    assert status.writer_cap(env.conn, env.cfg)[0] == env.cfg["limits"]["max_parallel_writers"]


def test_the_lower_cap_is_only_for_worktrees_and_fresh_data(env: Env) -> None:
    env.conn.execute("INSERT INTO usage_snapshots(ts, five_hour_pct, seven_day_pct) VALUES ('2020-01-01T00:00:00+00:00', 99, 1)")
    assert status.writer_cap(env.conn, env.cfg)[0] == 3
    env.conn.execute("UPDATE usage_snapshots SET ts=?", (db.now(),))
    assert status.writer_cap(env.conn, env.cfg)[0] == 1
    env.cfg["worktree"]["enabled"] = False
    assert status.writer_cap(env.conn, env.cfg)[0] == 3


# ---------------------------------------------------------------- configuration and database


@pytest.mark.parametrize(("values", "problem"), [
    ({"worktree.dir": "../wt"}, "worktree.dir"), ({"worktree.dir": "docs/wt"}, "worktree.dir"),
    ({"git.plan_branch": False}, "git.plan_branch"), ({"git.commit_on_accept": False}, "git.commit_on_accept"),
    ({"worktree.setup_timeout_s": 700}, "worktree.setup_timeout_s"), ({"worktree.link": ["../x"]}, "worktree.link")])
def test_settings_that_cannot_work_are_refused(env: Env, values: dict[str, Any], problem: str) -> None:
    with pytest.raises(config.ConfigError, match=problem):
        set_config(env.root, values)


def test_check_results_of_an_older_database_are_dropped(project: Path) -> None:
    cfg = config.load(project)
    conn = db.connect(project, cfg)
    conn.execute("DROP TABLE check_results")
    conn.execute("CREATE TABLE check_results(command TEXT PRIMARY KEY, fingerprint TEXT, duration_s REAL, ts TEXT)")
    conn.execute("ALTER TABLE runs DROP COLUMN worktree")
    conn.execute("UPDATE meta SET value='6' WHERE key='schema_version'")
    conn.close()
    conn = db.connect(project, cfg)
    assert "tree" in {r[1] for r in conn.execute("PRAGMA table_info(check_results)")}
    assert "worktree" in {r[1] for r in conn.execute("PRAGMA table_info(runs)")}
    conn.close()


def test_snapshots_do_not_read_worktrees(env: Env) -> None:
    from harness import platform as plat

    env.plan(simple("T-001"))
    env.worker("T-001")
    files = list(plat.iter_protected_files(env.root, env.cfg["protect"]["paths"], []))
    assert "docs/SPEC.md" in files and ".harness/harness.db" in files and not any("/wt/" in f for f in files)


def test_the_report_is_saved_in_the_project_folder(env: Env) -> None:
    env.plan(simple("T-001"))
    env.finished("T-001", {"src/t-001.py": "A = 1\n"})
    assert (env.root / ".harness" / "runs" / "T-001" / "a1" / "report.md").read_text(encoding="utf-8").endswith(REPORT)
