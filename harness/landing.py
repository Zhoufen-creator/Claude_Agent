"""The merge queue: bringing an accepted task from its branch to the plan branch (D-145, ARCHITECTURE §5.4).

Everything is tried in the task's worktree. The project folder changes in one step at the end, a fast-forward to a commit
that already exists: either it happens, or the folder is as it was.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from . import checks, db, gitops, planbranch, status, worktree
from . import platform as plat
from .gitops import GitError, git, names

LOCK_REL = ".harness/land.lock"
MERGE_FAILED = "merge_failed"  # task status, and the kind of the alert


def error(code: str, message: str, details: list[Any] | None = None) -> dict[str, Any]:
    return {"error": {"code": code, "message": message, "details": details or []}}


def lock_wait_s(cfg: dict[str, Any]) -> float:
    """As long as the landing before this one may take."""
    return float(cfg["checks"]["total_timeout_s"] + cfg["git"]["timeout_s"])


# ---------------------------------------------------------------- what else landed


def landed_since(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], plan_id: str, task_id: str) -> list[dict[str, Any]]:
    """Tasks that landed on the plan branch after this one was last checked against it, oldest first."""
    r = worktree.row(conn, plan_id, task_id)
    if r is None:
        return []
    ref = worktree.plan_ref(conn, root, cfg, plan_id)
    order = git(root, cfg["git"]["timeout_s"], "rev-list", "--reverse", f"{r['base_sha']}..{ref}").split()
    rows = db.rows(conn, "SELECT b.task_id, b.landed_sha, t.title, t.card_json FROM task_branches b JOIN tasks t ON"
                         " t.plan_id=b.plan_id AND t.task_id=b.task_id WHERE b.plan_id=? AND b.landed_sha IS NOT NULL", (plan_id,))
    return sorted((x for x in rows if x["landed_sha"] in order), key=lambda x: order.index(x["landed_sha"]))


def commands(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], run: dict[str, Any], card: dict[str, Any]) -> list[str]:
    """The checks a run must pass. A merge fix also answers for the tasks that landed meanwhile."""
    own = list(card.get("checks") or [])
    if run["role"] != "merge":
        return own
    others = landed_since(conn, root, cfg, run["plan_id"], run["task_id"])
    return _once(own, others)


def _once(own: list[str], others: list[dict[str, Any]]) -> list[str]:
    return list(dict.fromkeys([*own, *(c for o in others for c in json.loads(o["card_json"]).get("checks") or [])]))


def failures(failed: list[checks.CheckResult], cfg: dict[str, Any]) -> dict[str, Any]:
    return {"failed": [{"check": r.name, "output": checks.tail(r.output, cfg["checks"]["feedback_lines"])} for r in failed]}


def files_of(root: Path, cfg: dict[str, Any], sha: str) -> set[str]:
    """Files one landed commit changed."""
    return set(names(git(root, cfg["git"]["timeout_s"], "diff", "--name-only", "--no-renames", "-z", f"{sha}^", sha)))


# ---------------------------------------------------------------- merge fixes


def fixable(conn: sqlite3.Connection, cfg: dict[str, Any], plan_id: str, task_id: str) -> bool:
    r = worktree.row(conn, plan_id, task_id)
    return r is not None and r["merge_fixes"] < cfg["git"]["max_merge_fixes"]


def problem(conn: sqlite3.Connection, plan_id: str, task_id: str) -> dict[str, Any] | None:
    """Why the task did not land, as `decide_task` answers it."""
    r = worktree.row(conn, plan_id, task_id)
    if r is None or not r["failure"]:
        return None
    return {"reason": r["failure"], "merge_fixes": r["merge_fixes"], **json.loads(r["failure_json"] or "{}")}


# ---------------------------------------------------------------- landing


def land(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], plan_id: str, t: dict[str, Any]) -> dict[str, Any]:
    """Land one task, one at a time per project. Returns {"merge": {...}}, or an error after which nothing changed."""
    with plat.file_lock(root / LOCK_REL, lock_wait_s(cfg), cfg["checks"]["lock_poll_s"]) as held:
        if not held:
            return error("busy", "another task is still being merged; accept this one again")
        try:
            return _land(conn, root, cfg, plan_id, t)
        except (GitError, worktree.PrepareError, OSError) as e:
            return error("merge_error", f"{t['task_id']} was not merged, nothing changed: {e}. Ask the owner if it stays")


def _land(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], pid: str, t: dict[str, Any]) -> dict[str, Any]:
    tid, limit = t["task_id"], cfg["git"]["timeout_s"]
    off = planbranch.off_branch(conn, root, cfg, pid)
    if off:
        return error("branch_changed", f"{tid} was not merged, nothing changed: {off}, then accept {tid} again")
    row = worktree.row(conn, pid, tid)
    if row and row["landed_sha"]:  # accepted twice at once, or a crash before the task was marked done
        return {"merge": {"landed": True, "sha": git(root, limit, "rev-parse", "--short", row["landed_sha"]).strip()}}
    tip = git(root, limit, "rev-parse", worktree.plan_ref(conn, root, cfg, pid)).strip()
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
        return _failed(conn, pid, t, worktree.CONFLICT, {"files": sorted(set(conflicting))})
    files = names(git(top, limit, "diff", "--name-only", "--no-renames", "-z", tip, tree))
    dirty = sorted(set(files) & set(gitops.repo_changes(root, limit)))
    if dirty:
        return error("folder_dirty", f"{tid} was not merged, nothing changed: the project folder has uncommitted changes in "
                                    f"files it lands on. Ask the owner to commit or stash them, then accept {tid} again",
                    dirty[: cfg["git"]["list_max"]])
    if row["base_sha"] != tip:  # other work landed since this task was checked: both together must still pass
        others = landed_since(conn, root, cfg, pid, tid)
        if not planbranch.is_ancestor(top, cfg, tip, "HEAD"):
            worktree.merge_in(cfg, top, tip, f"Merge the plan branch into {row['branch']}")
        cmds = _once(list(json.loads(t["card_json"]).get("checks") or []), others)
        failed = [r for r in checks.run_task_checks(root, cfg, cmds, conn, work=work) if not r.passed]
        if failed:
            return _failed(conn, pid, t, worktree.CHECKS, failures(failed, cfg))
    sha = _squash(root, top, cfg, row["branch"], tip, f"{tid}: {t['title']}") if files else tip
    if files:
        code, _out, err = gitops.run(root, limit, "merge", "-q", "--ff-only", "--no-overwrite-ignore", sha)
        if code != 0:
            git(top, limit, "switch", "-q", row["branch"])
            if git(root, limit, "rev-parse", "HEAD").strip() != tip:
                return error("busy", f"{tid} was not merged: the plan branch moved meanwhile; accept {tid} again")
            return error("folder_dirty", f"{tid} was not merged, nothing changed: git could not update the project folder: "
                                        f"{err.strip()}")
    prefix = git(root, limit, "rev-parse", "--show-prefix").strip()
    card_files = [prefix + f for f in json.loads(t["card_json"]).get("files") or []]
    more = [f for f in files if not gitops.named(f, card_files)]  # everything lands; what nobody planned is worth a look
    conn.execute("UPDATE task_branches SET landed_sha=?, failure=NULL, failure_json=NULL WHERE plan_id=? AND task_id=?",
                 (sha, pid, tid))
    worktree.release(conn, root, cfg, pid, tid)
    return {"merge": {"landed": True, "sha": git(root, limit, "rev-parse", "--short", sha).strip() if files else None,
                      "files": len(files), **({"not_on_card": more[: cfg["git"]["list_max"]]} if more else {})}}


def _failed(conn: sqlite3.Connection, pid: str, t: dict[str, Any], reason: str, details: dict[str, Any]) -> dict[str, Any]:
    """The task cannot land as it is: a merge fix is next, and the plan branch has not moved."""
    tid = t["task_id"]
    what = (", ".join(details["files"]) if reason == worktree.CONFLICT else ", ".join(x["check"] for x in details["failed"]))
    with db.tx(conn):
        conn.execute("UPDATE tasks SET status=?, updated_at=? WHERE plan_id=? AND task_id=?", (MERGE_FAILED, db.now(), pid, tid))
        worktree.set_failure(conn, pid, tid, reason, details)
        db.add_alert(conn, "warn", MERGE_FAILED,
                     f"{tid}: {'conflicts with work that landed before it, in' if reason == worktree.CONFLICT else 'merged, but checks fail:'} {what}",
                     tid)
    return {"task_id": tid, "status": MERGE_FAILED, "attempt": t["attempt"],
            "merge": {"landed": False, "reason": reason, **details}}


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
    return error("protected_path_violation", f"{msg}. The task is now checks_failed; retry it with notes to undo these "
                                            "changes, and propose doc changes in the report", bad)


def _squash(root: Path, top: Path, cfg: dict[str, Any], branch: str, tip: str, message: str) -> str:
    """One commit on top of the plan branch with everything the task branch changed, made in the worktree. The project's
    commit hooks run on it, as for a commit in the project folder: a relative `core.hooksPath` (husky) means the folder
    there, which a worktree does not have. The task branch itself stays as it is."""
    limit = cfg["git"]["timeout_s"]
    hooks = git(root, limit, "rev-parse", "--path-format=absolute", "--git-path", "hooks").strip()
    git(top, limit, "switch", "-q", "--detach", tip)
    try:
        git(top, limit, "merge", "-q", "--squash", branch)
        git(top, limit, "commit", "-q", "-m", message, conf={"core.hooksPath": hooks})
        return git(top, limit, "rev-parse", "HEAD").strip()
    except GitError:
        git(top, limit, "reset", "-q", "--hard")
        git(top, limit, "switch", "-q", branch)
        raise


def record_alone(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], plan_id: str, task_id: str, sha: str) -> None:
    """A task that worked in the project folder landed with its commit: later merges are checked against it too."""
    limit = cfg["git"]["timeout_s"]
    full = git(root, limit, "rev-parse", sha).strip()
    conn.execute("INSERT INTO task_branches(plan_id, task_id, branch, base_sha, landed_sha) VALUES (?,?,?,?,?)"
                 " ON CONFLICT(plan_id, task_id) DO UPDATE SET landed_sha=excluded.landed_sha, failure=NULL, failure_json=NULL",
                 (plan_id, task_id, worktree.task_branch(plan_id, task_id), git(root, limit, "rev-parse", f"{full}^").strip(), full))
