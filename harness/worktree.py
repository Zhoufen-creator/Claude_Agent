"""A git worktree for each writer (D-144, ARCHITECTURE §5.3).

Two folders: the *project folder* holds the state, the config, the docs and the plan branch; the *work folder* is where a
task's files are, its worktree or, for a task that runs alone, the project folder itself.

A worktree goes through: `create` (the WorktreeCreate hook, at the plan branch, not knowing the task) -> `bind` (the hook
on the worker's `get_task_context`, which names agent, folder and task: puts it on the task's branch and prepares it) ->
`save` (when the writer stops: everything it changed is committed to the task branch) -> removed by `release` or `tidy`.
The task branch, not the folder, is what is kept: a removed worktree can be made again with `ensure`.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import compat, config, db, gitops, status
from . import plan as planmod
from . import platform as plat
from .gitops import GitError, git, names
from .router import conflicts

ISOLATION = "worktree"  # the Agent tool's `isolation` value, also stored in runs.isolation
READY_CHECK = "worktree_ready"  # check result of a run whose worktree could not be prepared
CONFLICT = "conflict"
# a worktree is kept while the task may still need the folder: to review it, check it again or merge it
KEEP = ("running", "reviewing", "awaiting_decision", "checks_failed", "merge_failed")
EXCLUDE_NOTE = "# harness: linked or copied into task worktrees, never committed (D-144)"
TO_DELETE = "worktrees_to_delete"  # meta key: folders whose removal did not finish (a program still had them open)


class PrepareError(Exception):
    pass


# ---------------------------------------------------------------- which tasks get one


def active(cfg: dict[str, Any]) -> bool:
    return bool(cfg["worktree"]["enabled"])


def alone(root: Path, cfg: dict[str, Any], cards: dict[str, dict[str, Any]]) -> dict[str, str]:
    """Tasks that run in the project folder with nothing beside them, and why:
    - it changes dependency files, and the real `node_modules` or environment is the one that must change;
    - it writes files git ignores: a branch cannot carry them, so they would be lost with the worktree."""
    if not active(cfg):
        return {}
    out = {tid: "changes dependency files" for tid, c in cards.items()
           if conflicts.files_overlap(c.get("files") or [], cfg["worktree"]["exclusive_files"])}
    files = {tid: [plat.to_posix_rel(f) for f in c.get("files") or []] for tid, c in cards.items() if tid not in out}
    inside = [f for fs in files.values() for f in fs if config.inside(f)]  # git fails on a path outside the project
    ignored = gitops.ignored(root, cfg["git"]["timeout_s"], inside)
    for tid, fs in files.items():
        if ignored.intersection(fs):
            out[tid] = f"writes {next(f for f in fs if f in ignored)}, which git ignores"
    return out


def isolation(root: Path, cfg: dict[str, Any], card: dict[str, Any]) -> str | None:
    """The `isolation` value of a writer dispatch, None for one in the project folder."""
    return ISOLATION if active(cfg) and not alone(root, cfg, {"": card}) else None


def setup_problem(root: Path, cfg: dict[str, Any], agents: list[str]) -> str | None:
    """Why this project cannot use worktrees yet: harness files installed before M10 have no hook that makes the
    worktree (Claude Code would make its own, from another commit, under a protected path) or that ties it to its task."""
    from . import brief

    text = ""
    for name in ("settings.json", "settings.local.json"):
        try:
            text += (root / ".claude" / name).read_text(encoding="utf-8")
        except OSError:
            continue
    missing = [f"the {h} hook in .claude/settings.json" for h in ("worktree-create", "bind-worktree") if h not in text]
    missing += [f"{brief.TOOL} in the tools of .claude/agents/{a}.md" for a in agents if not brief.can_fetch(root, a)]
    if not missing:
        return None
    return (f"task worktrees need {' and '.join(missing)}. Ask the owner to run `harness init --force` and start Claude "
            "Code again, or to set worktree.enabled = false in harness.toml")


# ---------------------------------------------------------------- names, rows


def task_branch(plan_id: str, task_id: str) -> str:
    return f"task/{plan_id}/{task_id}"


def row(conn: sqlite3.Connection, plan_id: str, task_id: str) -> dict[str, Any] | None:
    return db.one(conn, "SELECT * FROM task_branches WHERE plan_id=? AND task_id=?", (plan_id, task_id))


def plan_ref(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], plan_id: str) -> str:
    """What task branches start from and land on: the plan branch, or the commit the project folder is on."""
    r = db.one(conn, "SELECT branch FROM plan_branches WHERE plan_id=? AND closed_at IS NULL", (plan_id,))
    return str(r["branch"]) if r else git(root, cfg["git"]["timeout_s"], "rev-parse", "HEAD").strip()


def top_of(work: Path) -> Path:
    linked = config.linked_worktree(work)
    if linked is None:
        raise GitError(f"{work} is not a git worktree")
    return linked[0]


def folder(conn: sqlite3.Connection, root: Path, plan_id: str, task_id: str) -> Path | None:
    """The task's work folder when it has a worktree that still exists."""
    r = row(conn, plan_id, task_id)
    work = Path(r["worktree"]) if r and r["worktree"] else None
    return work if work and work.is_dir() else None


def _dir(root: Path, cfg: dict[str, Any]) -> Path:
    return root / cfg["worktree"]["dir"]


# ---------------------------------------------------------------- create (WorktreeCreate hook)


def _waiting(conn: sqlite3.Connection, session_id: str | None = None) -> bool:
    """A writer the guard allowed with a worktree has not been tied to one yet."""
    sql = ("SELECT 1 AS x FROM runs WHERE isolation=? AND worktree IS NULL AND ended_at IS NULL AND outcome IN"
           " ('dispatched','running')")
    if session_id is None:
        return db.one(conn, sql, (ISOLATION,)) is not None
    return db.one(conn, sql + " AND session_id=?", (ISOLATION, session_id)) is not None


def create(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], payload: dict[str, Any]) -> Path:
    """Make the worktree Claude Code asks for and return its path. Which task it is for is not known yet, and need not
    be: every new one starts at the same commit."""
    name = str(payload.get("name") or "").strip()
    if not name or not config.inside(name):
        raise GitError(f"unusable worktree name {name!r}")
    # the session id keeps the owner's own `claude --worktree`, started while a writer is on its way, out of this
    if not (active(cfg) and _waiting(conn, payload.get("session_id") or "unknown")):
        return _create_default(root, cfg, name)
    pid = planmod.current_plan_id(conn)
    assert pid
    return _add(root, cfg, _dir(root, cfg) / name, "--detach", plan_ref(conn, root, cfg, pid))


def _add(root: Path, cfg: dict[str, Any], top: Path, *args: str) -> Path:
    """`git worktree add`; returns the folder in it that matches the project folder."""
    t = cfg["git"]["timeout_s"]
    if not (top / ".git").is_file():
        flags, ref = args[:-1], args[-1]
        top.parent.mkdir(parents=True, exist_ok=True)
        git(root, t, "worktree", "add", "-q", *flags, str(top), ref)
    return config.work_folder(top, root)


def _create_default(root: Path, cfg: dict[str, Any], name: str) -> Path:
    """What Claude Code does without the hook (its docs, "Choose the base branch"): `.claude/worktrees/<name>` on branch
    `worktree-<name>` from the remote's default branch, or from HEAD (no remote, or `worktree.baseRef: "head"`), with the
    ignored files named by `.worktreeinclude`. An existing worktree of that name is opened again."""
    t = cfg["git"]["timeout_s"]
    repo = Path(git(root, t, "rev-parse", "--show-toplevel").strip())
    top = repo / compat.DEFAULT_WORKTREE_DIR / name
    if (top / ".git").is_file():
        return top
    branch = f"worktree-{name}"
    if gitops.run(root, t, "rev-parse", "-q", "--verify", f"refs/heads/{branch}")[0] == 0:
        _add(root, cfg, top, branch)  # Claude Code starts that branch over; going on with it loses nobody's commits
    else:
        _add(root, cfg, top, "--no-track", "-b", branch, _default_base(root, t))
    include = repo / compat.WORKTREE_INCLUDE
    if include.is_file():
        others = names(git(repo, t, "ls-files", "-z", "--others", "--ignored", f"--exclude-from={include}"))
        for rel in gitops.ignored(repo, t, others):
            _copy(repo / rel, top / rel)
    return top


def _default_base(root: Path, timeout_s: float) -> str:
    if _base_ref(root) == "head":
        return "HEAD"
    head = gitops.run(root, timeout_s, "symbolic-ref", "-q", "--short", "refs/remotes/origin/HEAD")[1].strip()
    if not head:
        return "HEAD"
    fetched = Path(git(root, timeout_s, "rev-parse", "--path-format=absolute", "--git-path", "FETCH_HEAD").strip())
    age = time.time() - fetched.stat().st_mtime if fetched.exists() else None
    if age is None or age > compat.DEFAULT_WORKTREE_FETCH_AGE_S:
        try:  # the ref already here is used when this fails
            gitops.run(root, compat.DEFAULT_WORKTREE_FETCH_TIMEOUT_S, "fetch", "-q", "origin", head.partition("/")[2])
        except GitError:
            pass
    return head


def _base_ref(root: Path) -> str | None:
    """`worktree.baseRef` of the settings files, the nearest one first."""
    for p in (root / ".claude" / "settings.local.json", root / ".claude" / "settings.json",
              Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "settings.json"):
        try:
            value = (json.loads(p.read_text(encoding="utf-8")).get("worktree") or {}).get("baseRef")
        except (OSError, ValueError, AttributeError):
            continue
        if value:
            return str(value)
    return None


# ---------------------------------------------------------------- bind (hook on get_task_context)


def _claim(conn: sqlite3.Connection, payload: dict[str, Any], task_id: str) -> dict[str, Any] | None:
    """The open run of `task_id` that this agent works on, tied to it for certain: the agent itself asks for the task.
    None when the call is not about its own task."""
    from .hooks import correlate

    aid = payload["agent_id"]
    pid = planmod.current_plan_id(conn)
    run = db.one(conn, "SELECT * FROM runs WHERE plan_id=? AND task_id=? AND ended_at IS NULL AND role != 'free'"
                       " ORDER BY id DESC LIMIT 1", (pid, task_id)) if pid else None
    if run is None or (run["agent_type"] and payload.get("agent_type") not in (None, run["agent_type"])):
        return None
    if run["agent_id"] == aid and run["correlation"] == correlate.EXACT:
        return run
    if run["agent_id"] not in (None, aid) and run["correlation"] == correlate.EXACT:
        return None  # another agent's task
    own = db.one(conn, "SELECT id FROM runs WHERE agent_id=? AND correlation=? AND ended_at IS NULL", (aid, correlate.EXACT))
    named, _role = correlate.transcript_header(payload)
    if own or (named and named != task_id):
        return None  # it looks at a task that is not its own
    # a guess made at SubagentStart that this call proves wrong
    conn.execute("UPDATE runs SET agent_id=NULL, correlation=NULL WHERE agent_id=? AND id != ? AND ended_at IS NULL"
                 " AND correlation=?", (aid, run["id"], correlate.HEURISTIC))
    return correlate.claim(conn, run, aid, payload.get("agent_type"), correlate.EXACT)


def bind(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], payload: dict[str, Any]) -> str | None:
    """Tie the worktree a writer sits in to its task and make it ready. Returns why it could not, else None."""
    task_id = (payload.get("tool_input") or {}).get("task_id")
    if not payload.get("agent_id") or not isinstance(task_id, str):
        return None
    with db.tx(conn):
        run = _claim(conn, payload, task_id)
    if run is None or run["isolation"] != ISOLATION or run["worktree"]:
        return None
    try:
        _bind(conn, root, cfg, run, Path(payload.get("cwd") or os.getcwd()))
        return None
    except (GitError, PrepareError, OSError) as e:
        reason = f"the worktree of {task_id} could not be prepared: {e}"
        with db.tx(conn):
            conn.execute("INSERT INTO evals(run_id, kind, name, passed, details_json, ts) VALUES (?,?,?,?,?,?)",
                         (run["id"], "check", READY_CHECK, 0, json.dumps({"status": "error", "output": reason}), db.now()))
            db.add_alert(conn, "error", "worktree_failed", reason, task_id)
        return reason


def _bind(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], run: dict[str, Any], cwd: Path) -> None:
    pid, tid = run["plan_id"], run["task_id"]
    work = config.work_folder(cwd, root)
    if work == root or not work.is_relative_to(_dir(root, cfg).resolve()):
        raise PrepareError(f"the subagent works in {cwd}, which is not a worktree made by the harness")
    old = row(conn, pid, tid)
    if old and old["worktree"] and Path(old["worktree"]) != work:
        release(conn, root, cfg, pid, tid)
    branch = task_branch(pid, tid)
    ref = plan_ref(conn, root, cfg, pid)
    tip = git(root, cfg["git"]["timeout_s"], "rev-parse", ref).strip()
    fresh, left = _attach(cfg, top_of(work), branch, tip, old["base_sha"] if old else None)
    earlier = json.loads(old["failure_json"] or "{}").get("files", []) if old and old["failure"] == CONFLICT else []
    left += [f for f in earlier if f not in left and has_markers(top_of(work) / f)]
    with db.tx(conn):
        if old is None:
            conn.execute("INSERT INTO task_branches(plan_id, task_id, branch, base_sha) VALUES (?,?,?,?)", (pid, tid, branch, tip))
        elif fresh:
            conn.execute("UPDATE task_branches SET base_sha=? WHERE plan_id=? AND task_id=?", (tip, pid, tid))
        conn.execute("UPDATE task_branches SET worktree=? WHERE plan_id=? AND task_id=?", (work.as_posix(), pid, tid))
        if left:
            conn.execute("UPDATE task_branches SET failure=?, failure_json=? WHERE plan_id=? AND task_id=?",
                         (CONFLICT, json.dumps({"files": left}), pid, tid))
    prepare(root, cfg, work)
    conn.execute("UPDATE runs SET worktree=? WHERE id=?", (work.as_posix(), run["id"]))


def _attach(cfg: dict[str, Any], top: Path, branch: str, tip: str, base_sha: str | None) -> tuple[bool, list[str]]:
    """Put the worktree on the task's branch, with the plan branch (`tip`) merged into it. Returns whether the branch
    holds no work yet, and the files left in conflict (their markers stay for the worker)."""
    t = cfg["git"]["timeout_s"]
    if gitops.run(top, t, "symbolic-ref", "-q", "--short", "HEAD")[1].strip() != branch:
        gitops.run(top, t, "worktree", "prune")  # a folder deleted by hand would still count as using the branch
        if gitops.run(top, t, "rev-parse", "-q", "--verify", f"refs/heads/{branch}")[0] == 0:
            # also when a folder that could not be saved still has it: that folder is reported to the owner
            git(top, t, "switch", "-q", "--ignore-other-worktrees", branch)
        else:
            git(top, t, "switch", "-q", "-c", branch)
    fresh = base_sha is None or gitops.run(top, t, "diff", "--quiet", base_sha, "HEAD")[0] == 0
    if gitops.run(top, t, "merge-base", "--is-ancestor", tip, "HEAD")[0] == 0:
        return fresh, []
    return fresh, merge_in(cfg, top, tip, f"Merge the plan branch into {branch}")


def merge_in(cfg: dict[str, Any], top: Path, commit: str, message: str) -> list[str]:
    """Merge `commit` into the branch checked out in a worktree. Returns the files in conflict; the merge then stays open.
    `--no-verify`: these commits are the harness's own bookkeeping, the project's commit hooks run when a task lands."""
    t = cfg["git"]["timeout_s"]
    code, out, err = gitops.run(top, t, "merge", "-q", "--no-verify", "-m", message, commit)
    if code == 0:
        return []
    files = names(git(top, t, "diff", "--name-only", "--diff-filter=U", "-z"))
    if not files:
        raise GitError(f"git merge failed: {(err + out).strip()}")
    return files


# ---------------------------------------------------------------- prepare


def attached(root: Path, cfg: dict[str, Any]) -> tuple[list[str], list[str]]:
    """(`worktree.link` folders, `worktree.copy` files) that exist in the project folder, relative to it. A link name is
    looked for next to each tracked package.json and in the project folder itself; tracked paths are left alone, the
    worktree has them already."""
    w = cfg["worktree"]
    if not w["link"] and not w["copy"]:
        return [], []
    tracked = names(git(root, cfg["git"]["timeout_s"], "ls-files", "-z"))
    dirs = {"", *(f.rpartition("/")[0] for f in tracked if f.rpartition("/")[2] == "package.json")}
    has = set(tracked) | {f[:i] for f in tracked for i, ch in enumerate(f) if ch == "/"}
    links = sorted({"/".join(x for x in (d, plat.to_posix_rel(name)) if x) for d in dirs for name in w["link"]} - has)
    copies = sorted({plat.to_posix_rel(c) for c in w["copy"]} - has)
    return [x for x in links if (root / x).exists()], [x for x in copies if (root / x).exists()]


def prepare(root: Path, cfg: dict[str, Any], work: Path) -> None:
    """Give a new worktree what git does not: linked and copied paths, then the owner's `worktree.setup` commands."""
    links, copies = attached(root, cfg)
    if links or copies:
        _exclude(root, cfg, [*links, *copies])  # before they exist in the worktree: git must never see them as new files
    for rel in links:
        dst = work / rel
        if not os.path.lexists(dst) and dst.parent.is_dir():
            _link(root / rel, dst)
    for rel in copies:
        if not (work / rel).exists():
            _copy(root / rel, work / rel)
    _setup(cfg, work)


def _exclude(root: Path, cfg: dict[str, Any], paths: list[str]) -> None:
    """Add the paths to .git/info/exclude, which holds for every worktree. A `node_modules/` line in .gitignore is not
    enough: on Linux a link of that name is not a folder, and git would commit it."""
    t = cfg["git"]["timeout_s"]
    prefix = git(root, t, "rev-parse", "--show-prefix").strip()
    p = Path(git(root, t, "rev-parse", "--path-format=absolute", "--git-path", "info/exclude").strip())
    want = ["/" + re.sub(r"([\\*?\[\]!# ])", r"\\\1", prefix + x) for x in paths]
    with plat.file_lock(root / gitops.LOCK_REL, t, cfg["checks"]["lock_poll_s"]):
        text = p.read_text(encoding="utf-8") if p.is_file() else ""
        have = set(text.splitlines())
        new = [x for x in want if x not in have]
        if not new:
            return
        head = [] if EXCLUDE_NOTE in have else [EXCLUDE_NOTE]
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text + ("" if not text or text.endswith("\n") else "\n") + "\n".join([*head, *new]) + "\n", encoding="utf-8")


def _link(src: Path, dst: Path) -> None:
    if not src.is_dir():
        _copy(src, dst)
    elif sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(src), str(dst))  # a symbolic link would need administrator rights
    else:
        os.symlink(src, dst, target_is_directory=True)


def _copy(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.is_dir():
        shutil.copytree(src, dst)
    else:
        shutil.copy2(src, dst)


def _setup(cfg: dict[str, Any], work: Path) -> None:
    from . import checks

    end = time.monotonic() + cfg["worktree"]["setup_timeout_s"]
    for cmd in cfg["worktree"]["setup"]:
        args = checks.split(cmd)
        try:
            p = subprocess.run([shutil.which(args[0]) or args[0], *args[1:]], cwd=work, stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=max(0.0, end - time.monotonic()))
        except subprocess.TimeoutExpired as e:
            raise PrepareError(f"worktree.setup ran longer than {cfg['worktree']['setup_timeout_s']} s at `{cmd}`") from e
        if p.returncode != 0:
            out = checks.tail(p.stdout.decode("utf-8", errors="replace"), cfg["checks"]["feedback_lines"])
            raise PrepareError(f"worktree.setup `{cmd}` failed with exit code {p.returncode}:\n{out}")


# ---------------------------------------------------------------- save


@dataclass
class Saved:
    sha: str  # the task branch after it
    protected: list[str] = field(default_factory=list)  # uncommitted edits of protected files, undone
    unresolved: list[str] = field(default_factory=list)  # files with conflict markers left in them


_MARKERS = re.compile(rb"^<{7} .*?^>{7} ", re.M | re.S)


def has_markers(path: Path) -> bool:
    try:
        return _MARKERS.search(path.read_bytes()) is not None
    except OSError:
        return False


def unresolved(conn: sqlite3.Connection, plan_id: str, task_id: str, work: Path) -> list[str]:
    """Files the merge of the plan branch left in conflict that still hold markers."""
    r = row(conn, plan_id, task_id)
    if r is None or r["failure"] != CONFLICT:
        return []
    top = top_of(work)
    return [f for f in json.loads(r["failure_json"] or "{}").get("files", []) if has_markers(top / f)]


def resolved(conn: sqlite3.Connection, plan_id: str, task_id: str) -> None:
    conn.execute("UPDATE task_branches SET failure=NULL, failure_json=NULL WHERE plan_id=? AND task_id=? AND failure=?",
                 (plan_id, task_id, CONFLICT))


def commit_work(root: Path, cfg: dict[str, Any], work: Path, branch: str, ref: str, message: str) -> Saved:
    """Commit everything a task changed in its worktree to its branch, whether the worker committed some of it or not.
    Never part of it: linked and copied paths and `git.exclude`, also when the worker committed them itself, and edits of
    protected files. A protected file the worker *committed* stays in the branch, and landing refuses it."""
    t = cfg["git"]["timeout_s"]
    top = top_of(work)
    on = gitops.run(top, t, "symbolic-ref", "-q", "--short", "HEAD")[1].strip()
    if on != branch:  # the worker switched away: its commits belong to the task all the same
        if gitops.run(top, t, "merge-base", "--is-ancestor", f"refs/heads/{branch}", "HEAD")[0] != 0:
            raise GitError(f"the worktree is on {on or 'no branch'}, which does not continue {branch}")
        git(top, t, "switch", "-q", "-C", branch)
    prefix = "" if work == top else work.relative_to(top).as_posix()
    links, copies = attached(root, cfg)
    ours = [*links, *copies]

    def inner(f: str) -> str | None:  # the path inside the project folder; None for files beside it in the repository
        return f if not prefix else f[len(prefix) + 1:] if f.startswith(prefix + "/") else None

    def is_ours(f: str) -> bool:
        rel = inner(f)
        return rel is not None and any(rel == x or rel.startswith(x + "/") for x in ours)

    def kept_out(f: str) -> bool:
        rel = inner(f)
        return rel is not None and (is_ours(f) or plat.matches_any(rel, [*cfg["git"]["exclude"], gitops.STATE_PATTERN]))

    def protected(f: str) -> bool:
        rel = inner(f)
        return rel is not None and plat.matches_any(rel, cfg["protect"]["paths"])

    marked = [f for f in names(git(top, t, "diff", "--name-only", "--diff-filter=U", "-z")) if has_markers(top / f)]
    git(top, t, "add", "-A")
    merging = gitops.run(top, t, "rev-parse", "-q", "--verify", "MERGE_HEAD")[0] == 0
    # during a merge the plan's side counts for files the task may not change: the owner's own edits arrive that way
    source = "MERGE_HEAD" if merging else "HEAD"
    base = git(top, t, "merge-base", ref, source).strip()
    edits = [(s, f) for s, f in _staged(top, t, source) if protected(f)]
    _undo(top, t, source, edits, is_ours)
    _undo(top, t, base, [(s, f) for s, f in _staged(top, t, base) if kept_out(f)], is_ours)
    if merging or gitops.run(top, t, "diff", "--cached", "--quiet")[0] != 0:
        git(top, t, "commit", "-q", "--no-verify", "--allow-empty", "-m", message)
    return Saved(git(top, t, "rev-parse", "HEAD").strip(), sorted(f for _, f in edits), sorted(marked))


def _staged(top: Path, timeout_s: float, against: str) -> list[tuple[str, str]]:
    """(A | M | D, path) of the index against a commit."""
    parts = names(git(top, timeout_s, "diff", "--cached", "--name-status", "--no-renames", "-z", against))
    return list(zip(parts[::2], parts[1::2], strict=True))


def _undo(top: Path, timeout_s: float, source: str, changes: list[tuple[str, str]], index_only: Any) -> None:
    """Take changes out of the index, and out of the folder when `source` has the file. A new file stays in the folder;
    nothing under a link is ever written through it."""
    from_stdin = ("--pathspec-from-file=-", "--pathspec-file-nul")
    in_index = [f for s, f in changes if s == "A" or index_only(f)]
    both = [f for s, f in changes if f not in in_index]
    for files, where in ((in_index, ("--staged",)), (both, ("--staged", "--worktree"))):
        if files:
            git(top, timeout_s, "restore", f"--source={source}", *where, *from_stdin, stdin="\0".join(files).encode("utf-8"))


def save(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], plan_id: str, task_id: str) -> Saved | None:
    """Commit what the task's worktree holds. None when it has none. Raises GitError when that is not possible."""
    r = row(conn, plan_id, task_id)
    work = folder(conn, root, plan_id, task_id)
    if r is None or work is None or r["landed_sha"]:
        return None
    t = status.task(conn, plan_id, task_id)
    title = t["title"] if t else ""
    saved = commit_work(root, cfg, work, r["branch"], plan_ref(conn, root, cfg, plan_id), f"{task_id}: {title}")
    if saved.protected:
        db.add_alert(conn, "warn", "protected_left_out", f"{task_id} edited protected files in its worktree; the edits were "
                                                         f"undone: {', '.join(saved.protected)}", task_id)
    return saved


# ---------------------------------------------------------------- remove


def _is_link(path: str) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISLNK(st.st_mode) or getattr(st, "st_reparse_tag", 0) == getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", -1)


def _unlink_folders(top: Path) -> None:
    """Remove every link to a folder below `top`, never what it points to."""
    for here, dirs, _files in os.walk(top):
        for d in list(dirs):
            p = os.path.join(here, d)
            if _is_link(p):
                dirs.remove(d)
                (os.rmdir if os.name == "nt" else os.unlink)(p)


def _delete(folder: Path) -> None:
    def writable(func: Any, path: str, _exc: Any) -> None:  # Windows refuses to delete a read-only file
        os.chmod(path, stat.S_IWRITE)
        func(path)

    how: dict[str, Any] = {"onexc" if sys.version_info >= (3, 12) else "onerror": writable}
    shutil.rmtree(folder, **how)


def remove(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], work: Path) -> bool:
    """Remove a worktree whose work is saved: links first, so that the real folders behind them are not touched. False
    when something still has it open; it is tried again later."""
    from . import checks

    linked = config.linked_worktree(work)
    top = linked[0] if linked else work
    t = cfg["git"]["timeout_s"]
    done = not top.exists()
    if not done:
        _remember(conn, work, True)
        try:
            _unlink_folders(top)
            if linked:
                gitops.run(top, t, "switch", "-q", "--detach")  # the branch is free even if the folder cannot go yet
                gitops.run(root, t, "worktree", "remove", "--force", str(top))
            if top.exists():
                _delete(top)
        except (GitError, OSError):
            pass
        done = not top.exists()
    if done:
        gitops.run(root, t, "worktree", "prune")
        checks.forget(conn, root, work)
        _remember(conn, work, False)
    return done


def _to_delete(conn: sqlite3.Connection) -> list[str]:
    r = db.one(conn, "SELECT value FROM meta WHERE key=?", (TO_DELETE,))
    return list(json.loads(r["value"])) if r else []


def _remember(conn: sqlite3.Connection, work: Path, pending: bool) -> None:
    with db.tx(conn):
        paths = [p for p in _to_delete(conn) if p != work.as_posix()] + ([work.as_posix()] if pending else [])
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (TO_DELETE, json.dumps(paths)))


def _unlock(cfg: dict[str, Any], work: Path) -> None:
    """A git process that died with its session leaves its lock behind; nothing works in this folder any more."""
    lock = git(work, cfg["git"]["timeout_s"], "rev-parse", "--path-format=absolute", "--git-path", "index.lock").strip()
    Path(lock).unlink(missing_ok=True)


def release(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], plan_id: str, task_id: str) -> bool:
    """Save the task's worktree to its branch, then remove it. When it cannot be saved it stays, and an alert says so."""
    work = folder(conn, root, plan_id, task_id)
    if work is not None:
        try:
            _unlock(cfg, work)
            save(conn, root, cfg, plan_id, task_id)
        except (GitError, OSError) as e:
            db.add_alert(conn, "error", "worktree_kept", f"{task_id}: the work in {work.as_posix()} could not be committed to its branch, "
                                                         f"so the folder stays: {e}", task_id)
            conn.execute("UPDATE task_branches SET worktree=NULL WHERE plan_id=? AND task_id=?", (plan_id, task_id))
            return False
    conn.execute("UPDATE task_branches SET worktree=NULL WHERE plan_id=? AND task_id=?", (plan_id, task_id))
    return remove(conn, root, cfg, work) if work is not None else True


def tidy(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], within_s: float | None = None) -> None:
    """Remove the worktrees no task needs any more: of tasks that ended, that wait for a new run, or that a crash left
    behind. What they hold is committed to the task branch first, for all of them, before the first one is removed;
    `within_s` limits only the removing."""
    if not _dir(root, cfg).is_dir():
        return
    open_folders = {r["worktree"] for r in db.rows(conn, "SELECT worktree FROM runs WHERE ended_at IS NULL")}
    rows = db.rows(conn, "SELECT b.plan_id, b.task_id, b.worktree, t.status FROM task_branches b LEFT JOIN tasks t"
                         " ON t.plan_id=b.plan_id AND t.task_id=b.task_id WHERE b.worktree IS NOT NULL")
    current = planmod.current_plan_id(conn)
    old = [r for r in rows if r["worktree"] not in open_folders and (r["status"] not in KEEP or r["plan_id"] != current)]
    for r in old:
        try:
            _unlock(cfg, Path(r["worktree"]))
            save(conn, root, cfg, r["plan_id"], r["task_id"])
        except (GitError, OSError):
            pass  # `release` tries again and raises the alert
    end = None if within_s is None else time.monotonic() + within_s

    def late() -> bool:
        return end is not None and time.monotonic() > end

    for r in old:
        if late():
            return
        release(conn, root, cfg, r["plan_id"], r["task_id"])
    in_use = {r["worktree"] for r in rows if r not in old} | open_folders
    todo = [Path(p) for p in _to_delete(conn) if p not in in_use]
    known = in_use | {r["worktree"] for r in old} | {p.as_posix() for p in todo}
    if not _waiting(conn):  # else a new folder may belong to a writer that has not asked for its task yet
        todo += [w for w in _worktrees(root, cfg) if w.as_posix() not in known and _nothing_to_lose(conn, root, cfg, w)]
    for work in todo:
        if late():
            return
        remove(conn, root, cfg, work)


def _worktrees(root: Path, cfg: dict[str, Any]) -> list[Path]:
    """Work folders of every git worktree under `worktree.dir`."""
    listing = names(git(root, cfg["git"]["timeout_s"], "worktree", "list", "--porcelain", "-z"))
    tops = [Path(x.removeprefix("worktree ")) for x in listing if x.startswith("worktree ")]
    here = _dir(root, cfg).resolve()
    return [config.work_folder(p, root) for p in tops if p.is_dir() and p.resolve().is_relative_to(here)]


def _nothing_to_lose(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], work: Path) -> bool:
    """A worktree no task claims (its worker never asked for its task) goes only when it holds no work of its own."""
    t = cfg["git"]["timeout_s"]
    try:
        top = top_of(work)
        if not names(git(top, t, "status", "--porcelain", "-z")) and git(
                top, t, "for-each-ref", "--contains", "HEAD", "--count=1", "refs/heads").strip():
            return True
    except GitError:
        pass
    where = plat.to_posix_rel(work, root)
    if not db.one(conn, "SELECT 1 AS x FROM alerts WHERE kind='worktree_kept' AND message LIKE ? LIMIT 1", (f"%{where}%",)):
        db.add_alert(conn, "warn", "worktree_kept", f"{where} holds changes that belong to no task; look at them, then remove "
                                                    f"it with `git worktree remove --force {where}`")
    return False


def ensure(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], plan_id: str, task_id: str) -> Path | None:
    """The task's work folder, made again from its branch when it was removed. None for a task without a branch."""
    r = row(conn, plan_id, task_id)
    if r is None or r["landed_sha"]:
        return None
    work = folder(conn, root, plan_id, task_id)
    if work is not None:
        return work
    top = _dir(root, cfg) / task_id.lower()
    n = 1
    while top.exists():
        n += 1
        top = _dir(root, cfg) / f"{task_id.lower()}-{n}"
    work = _add(root, cfg, top, r["branch"])
    conn.execute("UPDATE task_branches SET worktree=? WHERE plan_id=? AND task_id=?", (work.as_posix(), plan_id, task_id))
    prepare(root, cfg, work)
    return work
