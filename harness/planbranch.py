"""A plan's own branch (D-143, ARCHITECTURE §5.3): made when its first tasks are asked for, checked out in the project
folder until the owner merges or leaves the plan. Accepted tasks land on it, the base branch does not move.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from . import db, gitops
from .gitops import GitError, git

MERGED, LEFT = "merged", "left"


def branch_name(plan_id: str) -> str:
    return f"plan/{plan_id}"


def row(conn: sqlite3.Connection, plan_id: str) -> dict[str, Any] | None:
    return db.one(conn, "SELECT * FROM plan_branches WHERE plan_id=?", (plan_id,))


def open_row(conn: sqlite3.Connection, plan_id: str) -> dict[str, Any] | None:
    r = row(conn, plan_id)
    return r if r and not r["closed_at"] else None


def current(root: Path, cfg: dict[str, Any]) -> str:
    """The branch the project folder is on, "" when it is on none."""
    return gitops.run(root, cfg["git"]["timeout_s"], "symbolic-ref", "-q", "--short", "HEAD")[1].strip()


def exists(root: Path, cfg: dict[str, Any], branch: str) -> bool:
    return gitops.run(root, cfg["git"]["timeout_s"], "rev-parse", "-q", "--verify", f"refs/heads/{branch}")[0] == 0


def is_ancestor(root: Path, cfg: dict[str, Any], older: str, newer: str) -> bool:
    return gitops.run(root, cfg["git"]["timeout_s"], "merge-base", "--is-ancestor", older, newer)[0] == 0


def off_branch(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], plan_id: str) -> str | None:
    """Why the project folder is not where this plan's work belongs; None when it is, or the plan has no branch."""
    r = open_row(conn, plan_id)
    if r is None:
        return None
    here = current(root, cfg)
    if here == r["branch"]:
        return None
    return (f"the project folder is on {here or 'no branch'}, but this plan's work goes to {r['branch']}. Ask the owner to "
            f"run `git switch {r['branch']}`")


def _err(code: str, message: str, details: list[Any] | None = None) -> dict[str, Any]:
    return {"error": {"code": code, "message": message, "details": details or []}}


def start(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], plan_id: str) -> dict[str, Any] | None:
    """Make sure the plan's branch exists and is checked out. Returns an error the owner has to act on, after which
    nothing has changed; None when the plan can go on."""
    if not cfg["git"]["plan_branch"]:
        return None
    r = row(conn, plan_id)
    if r is not None:
        if r["closed_at"]:
            return _err("plan_closed", f"plan {plan_id} was already {r['closed_how']}; submit a new plan")
        off = off_branch(conn, root, cfg, plan_id)
        return _err("branch_changed", off) if off else None
    try:
        return _start(conn, root, cfg, plan_id)
    except GitError as e:
        return _err("git_error", f"the plan's branch could not be made: {e}")


def _start(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], plan_id: str) -> dict[str, Any] | None:
    t, branch = cfg["git"]["timeout_s"], branch_name(plan_id)
    if gitops.run(root, t, "rev-parse", "-q", "--verify", "HEAD^{commit}")[0] != 0:
        return _err("no_commit", "the project folder has no git commit yet, and a plan's branch starts from one. Ask the "
                                 "owner to make a first commit (`git init` before it when this is not a repository)")
    dirty = gitops.repo_changes(root, t, untracked=False)
    if dirty:
        return _err("dirty_tree", "tracked files have uncommitted changes, so the plan's branch cannot start. Ask the owner "
                                  "to commit or stash them", dirty[: cfg["git"]["list_max"]])
    for old in db.rows(conn, "SELECT * FROM plan_branches WHERE closed_at IS NULL AND plan_id != ?", (plan_id,)):
        if not _closed_by_hand(conn, root, cfg, old):
            return _err("previous_plan_open", f"plan {old['plan_id']} is not merged yet: its work is on {old['branch']}. Ask "
                                              "the owner to press Merge or Leave unmerged on the dashboard, or to run "
                                              f"`harness plan merge {old['plan_id']}` or `harness plan leave {old['plan_id']}`")
    base = current(root, cfg)
    if not base:
        return _err("no_branch", "the project folder is not on a branch, so there is nothing to merge the plan into later. "
                                 "Ask the owner to switch to the branch the work belongs to")
    left = git(root, t, "for-each-ref", "--format=%(refname:short)", f"refs/heads/{branch}", f"refs/heads/task/{plan_id}/").split()
    if left:
        return _err("branch_exists", f"branches of an earlier plan with the same id {plan_id} are still there. Ask the owner "
                                     "to rename or delete them", left[: cfg["git"]["list_max"]])
    sha = git(root, t, "rev-parse", "HEAD").strip()
    git(root, t, "switch", "-q", "-c", branch)
    conn.execute("INSERT INTO plan_branches(plan_id, base_branch, base_sha, branch, created_at) VALUES (?,?,?,?,?)",
                 (plan_id, base, sha, branch, db.now()))
    return None


def ended_by_hand(root: Path, cfg: dict[str, Any], r: dict[str, Any]) -> tuple[str, str | None] | None:
    """(how, commit) when the owner merged or deleted the plan's branch with git itself. Work that is only on it is not
    ended."""
    if not exists(root, cfg, r["branch"]):
        return LEFT, None
    tip = git(root, cfg["git"]["timeout_s"], "rev-parse", r["branch"]).strip()
    if current(root, cfg) == r["branch"] or not exists(root, cfg, r["base_branch"]) or not is_ancestor(
            root, cfg, tip, r["base_branch"]):
        return None
    return MERGED, tip


def _closed_by_hand(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], r: dict[str, Any]) -> bool:
    """Record a plan the owner ended with git."""
    ended = ended_by_hand(root, cfg, r)
    if ended is None:
        return False
    conn.execute("UPDATE plan_branches SET closed_at=?, closed_how=?, merged_sha=? WHERE plan_id=?",
                 (db.now(), *ended, r["plan_id"]))
    return True
