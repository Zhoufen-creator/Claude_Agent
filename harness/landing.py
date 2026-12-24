"""Bringing an accepted task from its branch to the plan branch (D-145, ARCHITECTURE §5.4).

Everything is tried in the task's worktree. The project folder changes in one step at the end, a fast-forward to a commit
that already exists: either it happens, or the folder is as it was.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from . import db, gitops, status, worktree
from . import platform as plat
from .gitops import GitError, git, names

LOCK_REL = ".harness/land.lock"


def _err(code: str, message: str, details: list[Any] | None = None) -> dict[str, Any]:
    return {"error": {"code": code, "message": message, "details": details or []}}


def land(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], plan_id: str, t: dict[str, Any]) -> dict[str, Any]:
    """Land one task, one at a time per project. Returns {"merge": {...}}, or an error after which nothing changed."""
    wait = cfg["checks"]["total_timeout_s"] + cfg["git"]["timeout_s"]  # as long as the landing before it may take
    with plat.file_lock(root / LOCK_REL, wait, cfg["checks"]["lock_poll_s"]) as held:
        if not held:
            return _err("busy", "another task is still being merged; accept this one again")
        try:
            return _land(conn, root, cfg, plan_id, t)
        except (GitError, worktree.PrepareError, OSError) as e:
            return _err("merge_error", f"{t['task_id']} was not merged, nothing changed: {e}. Ask the owner if it stays")


def _land(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], pid: str, t: dict[str, Any]) -> dict[str, Any]:
    tid, limit = t["task_id"], cfg["git"]["timeout_s"]
    ref = worktree.plan_ref(conn, root, cfg, pid)
    tip = git(root, limit, "rev-parse", ref).strip()
    work = worktree.ensure(conn, root, cfg, pid, tid)
    assert work is not None
    worktree.save(conn, root, cfg, pid, tid)
    row = worktree.row(conn, pid, tid)
    assert row is not None
    top = worktree.top_of(work)

    refused = _protected(conn, root, cfg, pid, t, top, tip)
    if refused:
        return refused
    code, out, err = gitops.run(top, limit, "merge-tree", "--write-tree", "--name-only", "--no-messages", "-z", tip, "HEAD")
    if code not in (0, 1):
        raise GitError(f"git merge-tree failed: {err.strip()}")
    tree, *conflicting = names(out)
    if code == 1:
        return _err("merge_conflict", f"{tid} conflicts with the plan branch", sorted(set(conflicting)))
    files = names(git(top, limit, "diff", "--name-only", "--no-renames", "-z", tip, tree))
    dirty = sorted(set(files) & set(gitops.repo_changes(root, limit)))
    if dirty:
        return _folder_dirty(cfg, tid, dirty)
    sha = _squash(top, cfg, row["branch"], tip, f"{tid}: {t['title']}") if files else tip
    if files:
        code, _out, err = gitops.run(root, limit, "merge", "-q", "--ff-only", "--no-overwrite-ignore", sha)
        if code != 0:
            git(top, limit, "switch", "-q", row["branch"])
            return _err("folder_dirty", f"{tid} was not merged, nothing changed: git could not update the project folder: "
                                        f"{err.strip()}")
    conn.execute("UPDATE task_branches SET landed_sha=?, failure=NULL, failure_json=NULL WHERE plan_id=? AND task_id=?",
                 (sha, pid, tid))
    worktree.release(conn, root, cfg, pid, tid)
    return {"merge": {"landed": True, "sha": git(root, limit, "rev-parse", "--short", sha).strip() if files else None,
                      "files": len(files)}}


def _folder_dirty(cfg: dict[str, Any], tid: str, dirty: list[str]) -> dict[str, Any]:
    return _err("folder_dirty", f"{tid} was not merged, nothing changed: the project folder has uncommitted changes in files "
                                f"it lands on. Ask the owner to commit or stash them, then accept {tid} again",
                dirty[: cfg["git"]["list_max"]])


def _protected(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], pid: str, t: dict[str, Any], top: Path,
               tip: str) -> dict[str, Any] | None:
    """A task branch that changes a protected file never lands: the task goes back to `checks_failed`."""
    limit = cfg["git"]["timeout_s"]
    prefix = git(root, limit, "rev-parse", "--show-prefix").strip()
    changed = names(git(top, limit, "diff", "--name-only", "--no-renames", "-z", f"{tip}...HEAD"))
    bad = [f for f in changed if f.startswith(prefix) and plat.matches_any(f[len(prefix):], cfg["protect"]["paths"])]
    if not bad:
        return None
    msg = f"{t['task_id']}: its branch changes protected files: {', '.join(bad)}"
    with db.tx(conn):
        conn.execute("UPDATE tasks SET status='checks_failed', updated_at=? WHERE plan_id=? AND task_id=?",
                     (db.now(), pid, t["task_id"]))
        run = status.last_writer_run(conn, pid, t["task_id"], t["attempt"])
        conn.execute("UPDATE runs SET outcome='checks_failed' WHERE id=?", (run["id"] if run else 0,))
        db.add_alert(conn, "error", "protected_path_violation", msg, t["task_id"])
    return _err("protected_path_violation", f"{msg}. The task is now checks_failed; retry it with notes to undo these "
                                            "changes, and propose doc changes in the report", bad)


def _squash(top: Path, cfg: dict[str, Any], branch: str, tip: str, message: str) -> str:
    """One commit on top of the plan branch with everything the task branch changed, made in the worktree, where the
    project's commit hooks run. The task branch itself stays as it is."""
    limit = cfg["git"]["timeout_s"]
    git(top, limit, "switch", "-q", "--detach", tip)
    try:
        git(top, limit, "merge", "-q", "--squash", branch)
        git(top, limit, "commit", "-q", "-m", message)
        return git(top, limit, "rev-parse", "HEAD").strip()
    except GitError:
        git(top, limit, "reset", "-q", "--hard")
        git(top, limit, "switch", "-q", branch)
        raise
