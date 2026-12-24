"""The end of a plan (D-143, ARCHITECTURE §5.4 and §10.10): the final checks on its branch, then the owner merges the
branch into the base branch or leaves it. Only the owner does the last step, on the dashboard or in a terminal; the
harness never pushes.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path
from typing import Any

from . import checks, db, gitops, landing, owner, planbranch, status, worktree
from . import plan as planmod
from . import platform as plat
from .gitops import GitError, git, names

Progress = Callable[[str], None]


def _quiet(_text: str) -> None:
    pass


def waiting(conn: sqlite3.Connection) -> dict[str, Any] | None:
    """The branch row of the finished plan that is neither merged nor left; None when there is none. It need not be the
    current plan: the owner may have approved the next one already."""
    try:
        rows = db.rows(conn, "SELECT * FROM plan_branches WHERE closed_at IS NULL ORDER BY created_at")
    except sqlite3.OperationalError:  # database from before schema 7
        return None
    return next((r for r in rows if not planmod.tasks_open(conn, r["plan_id"])), None)


# ---------------------------------------------------------------- final checks


def commands(conn: sqlite3.Connection, cfg: dict[str, Any], plan_id: str) -> list[str]:
    """`git.final_checks`, else every different check of the plan's done tasks."""
    if cfg["git"]["final_checks"]:
        return list(cfg["git"]["final_checks"])
    cards = [json.loads(t["card_json"]) for t in status.tasks(conn, plan_id) if t["status"] == "done"]
    return list(dict.fromkeys(c for card in cards for c in card.get("checks") or []))


def _tip(root: Path, cfg: dict[str, Any], r: dict[str, Any]) -> str:
    return git(root, cfg["git"]["timeout_s"], "rev-parse", r["branch"]).strip()


def result(r: dict[str, Any]) -> dict[str, Any] | None:
    """The stored final checks as `get_ready_batch` answers them."""
    if r["final_passed"] is None:
        return None
    return {"passed": bool(r["final_passed"]), "failed": json.loads(r["final_json"] or "{}").get("failed", [])}


def run_checks(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], plan_id: str, again: bool = False,
               progress: Progress = _quiet) -> dict[str, Any]:
    """Run the final checks on the plan branch and store the result. A pass on the same commit is not repeated, unless
    `again`. Returns `result`, or {"error": ...} when they cannot run."""
    with _exclusive(root, cfg) as held:
        if not held:
            return landing.error("busy", "another merge or check of this project is still running")
        try:
            return _run_checks(conn, root, cfg, plan_id, again, progress)
        except (GitError, OSError) as e:
            return landing.error("git_error", str(e))


def _exclusive(root: Path, cfg: dict[str, Any]) -> Any:
    """Shared with the merge queue: only one thing at a time moves the plan branch or needs it to stand still."""
    return plat.file_lock(root / landing.LOCK_REL, landing.lock_wait_s(cfg), cfg["checks"]["lock_poll_s"])


def _run_checks(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], plan_id: str, again: bool,
                progress: Progress) -> dict[str, Any]:
    r = planbranch.open_row(conn, plan_id)
    if r is None:
        return landing.error("plan_closed", f"plan {plan_id} has no open branch")
    off = planbranch.off_branch(conn, root, cfg, plan_id)
    if off:
        return landing.error("branch_changed", off)
    tip = _tip(root, cfg, r)
    stored = result(r)
    if stored and stored["passed"] and r["final_sha"] == tip and not again and not _uncommitted(r):
        return stored
    cmds = commands(conn, cfg, plan_id)
    dirty = gitops.repo_changes(root, cfg["git"]["timeout_s"], untracked=False)
    failed = []
    for i, cmd in enumerate(cmds, 1):
        progress(f"Running final check {i} of {len(cmds)}: {cmd}")
        # one by one: each has checks.timeout_s for itself, there is no hook here that has to end in time
        failed += [x for x in checks.run_task_checks(root, cfg, [cmd], conn, fresh=again) if not x.passed]
    out = {**landing.failures(failed, cfg), "commands": cmds, "uncommitted": dirty[: cfg["git"]["list_max"]]}
    conn.execute("UPDATE plan_branches SET final_sha=?, final_passed=?, final_json=? WHERE plan_id=?",
                 (tip, int(not failed), json.dumps(out), plan_id))
    planmod.export(conn, root)
    return {"passed": not failed, "failed": out["failed"]}


def _uncommitted(r: dict[str, Any]) -> list[str]:
    return list(json.loads(r["final_json"] or "{}").get("uncommitted", []))


# ---------------------------------------------------------------- what the owner sees


@lru_cache(maxsize=32)
def _content(root: Path, timeout_s: float, base: str, tip: str) -> tuple[list[dict[str, str]], list[str]]:
    """(the plan's own commits, the files it changes) between two commits; that never changes, and the Board asks every
    few seconds. A merge commit on the way only brings the base branch in."""
    log = git(root, timeout_s, "log", "--first-parent", "--no-merges", "--format=%h%x09%s", f"{base}..{tip}")
    commits = [dict(zip(("sha", "subject"), line.split("\t", 1), strict=True)) for line in log.splitlines()]
    return commits, names(git(root, timeout_s, "diff", "--name-only", "-z", f"{base}...{tip}"))


def view(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any]) -> dict[str, Any] | None:
    """The Board's panel of a finished plan: what it holds, the final checks, and why it cannot be merged yet."""
    r = waiting(conn)
    if r is None:
        return None
    rev = planmod.latest_revision(conn, r["plan_id"])
    out = {"plan_id": r["plan_id"], "goal": rev["goal"] if rev else "", "branch": r["branch"], "base": r["base_branch"],
           "commits": [], "files": [], "final": None, "blocked": [], "base_moved": False, "by_hand": None}
    try:
        ended = planbranch.ended_by_hand(root, cfg, r)
        if ended:
            out["by_hand"] = ended[0]
            return out
        tip = _tip(root, cfg, r)
        t = cfg["git"]["timeout_s"]
        base = r["base_branch"] if planbranch.exists(root, cfg, r["base_branch"]) else r["base_sha"]
        commits, files = _content(root, t, git(root, t, "rev-parse", base).strip(), tip)
        out.update(commits=commits, files=files, blocked=blockers(conn, root, cfg, r["plan_id"]),
                   base_moved=_base_moved(root, cfg, r))
    except GitError as e:
        out["blocked"] = [str(e)]
        return out
    stored = result(r)
    if stored:
        out["final"] = {**stored, "outdated": r["final_sha"] != tip or bool(_uncommitted(r)),
                        "commands": json.loads(r["final_json"]).get("commands", [])}
    return out


def closed(conn: sqlite3.Connection) -> dict[str, Any] | None:
    """How the current plan ended, for the Board; None while it is open or when it had no branch."""
    pid = planmod.current_plan_id(conn)
    try:
        r = planbranch.row(conn, pid) if pid else None
    except sqlite3.OperationalError:  # database from before schema 7
        return None
    return r if r and r["closed_at"] else None


def _base_moved(root: Path, cfg: dict[str, Any], r: dict[str, Any]) -> bool:
    return planbranch.exists(root, cfg, r["base_branch"]) and not planbranch.is_ancestor(root, cfg, r["base_branch"], r["branch"])


def _not_now(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], r: dict[str, Any] | None, plan_id: str) -> list[str]:
    """Reasons that hold for merging and for leaving."""
    if r is None:
        old = planbranch.row(conn, plan_id)
        return [f"plan {plan_id} was already {old['closed_how']}" if old else f"plan {plan_id} has no branch"]
    out = []
    left = [t["task_id"] for t in status.tasks(conn, plan_id) if t["status"] not in planmod.TERMINAL_TASK]
    if left:
        out.append(f"the plan is not finished: {', '.join(left)} still open")
    elif planmod.tasks_open(conn, plan_id):
        out.append("a new revision of the plan is not decided yet")
    running = status.running_runs(conn, cfg)
    if running:
        out.append("a subagent is working: " + ", ".join(str(x["task_id"] or x["agent_type"]) for x in running))
    dirty = gitops.repo_changes(root, cfg["git"]["timeout_s"], untracked=False)
    if dirty:
        shown = dirty[: cfg["git"]["list_max"]]
        out.append("the project folder has uncommitted changes, commit or stash them: " + ", ".join(shown)
                   + (f" and {len(dirty) - len(shown)} more" if len(dirty) > len(shown) else ""))
    if not planbranch.exists(root, cfg, r["base_branch"]):
        out.append(f"the base branch {r['base_branch']} does not exist any more")
    return out


def blockers(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], plan_id: str) -> list[str]:
    """Every reason why the plan cannot be merged now, in the owner's words."""
    r = planbranch.open_row(conn, plan_id)
    out = _not_now(conn, root, cfg, r, plan_id)
    if r is None:
        return out
    off = planbranch.off_branch(conn, root, cfg, plan_id)
    if off:
        out.append(f"the project folder is on {planbranch.current(root, cfg) or 'no branch'}, switch it to {r['branch']}")
    stored = result(r)
    if stored is None:
        out.append("the final checks have not run yet")
    elif r["final_sha"] != _tip(root, cfg, r):
        out.append("the plan branch changed after the final checks: run them again")
    elif _uncommitted(r):
        out.append("the final checks ran while files were uncommitted: run them again")
    elif not stored["passed"]:
        out.append("the final checks failed: " + ", ".join(x["check"] for x in stored["failed"]))
    return out


# ---------------------------------------------------------------- merge


def merge(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], plan_id: str, progress: Progress = _quiet) -> tuple[bool, str]:
    """The owner merges a finished plan into its base branch. Returns (done, what happened)."""
    with _exclusive(root, cfg) as held:
        if not held:
            return False, "another merge or check of this project is still running"
        try:
            return _merge(conn, root, cfg, plan_id, progress)
        except (GitError, OSError) as e:
            return False, f"not merged: {e}"


def _merge(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], plan_id: str, progress: Progress) -> tuple[bool, str]:
    r = planbranch.open_row(conn, plan_id)
    if r is not None and planbranch.ended_by_hand(root, cfg, r):
        return _record(conn, root, cfg, r)
    why = blockers(conn, root, cfg, plan_id)
    if why:
        return False, "not merged: " + "; ".join(why)
    assert r is not None
    t, base, branch = cfg["git"]["timeout_s"], r["base_branch"], r["branch"]
    if _base_moved(root, cfg, r):
        progress(f"{base} has new commits: bringing them into {branch}")
        code, out, err = gitops.run(root, t, "merge-tree", "--write-tree", "--name-only", "--no-messages", "-z", branch, base)
        if code == 1:
            return False, (f"not merged, nothing changed: {base} got commits that conflict with the plan in "
                           f"{', '.join(sorted(set(names(out)[1:])))}. Merge {base} into {branch} yourself, commit, then run "
                           "the final checks again")
        if code != 0:
            raise GitError(f"git merge-tree failed: {err.strip()}")
        _merge_or_undo(root, cfg, base, f"Merge {base} into {branch}")
        final = _run_checks(conn, root, cfg, plan_id, False, progress)
        if "error" in final:
            return False, f"not merged: {final['error']['message']}"
        if not final["passed"]:
            cmds = ", ".join(x["check"] for x in final["failed"])
            _tell(conn, plan_id, f"The owner tried to merge plan {plan_id}: {base} has new commits, now part of {branch}, and the "
                                 f"final checks fail with them ({cmds}). Call get_ready_batch for the output, then dispatch the "
                                 "planner for a replan.")
            return False, (f"not merged: together with the new commits of {base} the final checks fail: {cmds}. The orchestrator "
                           "was told to plan the repair")
        why = blockers(conn, root, cfg, plan_id)  # the checks took their time
        if why:
            return False, "not merged: " + "; ".join(why)
    progress(f"Merging {branch} into {base}")
    rev = planmod.latest_revision(conn, plan_id)
    goal = " ".join(str(rev["goal"]).split()) if rev else ""
    empty = planbranch.is_ancestor(root, cfg, branch, base)
    git(root, t, "switch", "-q", "--no-overwrite-ignore", base)
    if not empty:  # else every task was abandoned: there is nothing to merge
        try:
            _merge_or_undo(root, cfg, branch, f"Plan {plan_id}: {goal}", "--no-ff")
        except GitError:
            git(root, t, "switch", "-q", branch)
            raise
    sha = git(root, t, "rev-parse", "HEAD").strip()
    _close(conn, root, cfg, plan_id, planbranch.MERGED, None if empty else sha, f"The owner merged plan {plan_id} into {base}.")
    kept = _clean(conn, root, cfg, plan_id, [branch, *_task_branches(root, cfg, plan_id)])
    return True, (f"merged into {base}" + ("" if empty else f" as {sha[:12]}") + ". Nothing was pushed"
                  + (f". Not deleted: {', '.join(kept)}" if kept else ""))


def _record(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], r: dict[str, Any]) -> tuple[bool, str]:
    """The owner merged or deleted the plan branch with git: only close the plan and clean up."""
    ended = planbranch.ended_by_hand(root, cfg, r)
    assert ended is not None
    how, sha = ended
    pid, merged = r["plan_id"], how == planbranch.MERGED
    did = f"merged into {r['base_branch']}" if merged else "deleted"
    _close(conn, root, cfg, pid, how, sha, f"The owner closed plan {pid}: its branch was {did} with git.")
    _clean(conn, root, cfg, pid, [r["branch"], *_task_branches(root, cfg, pid)] if merged else [])
    return True, f"plan {pid} is closed: {r['branch']} was already {did} with git"


def _merge_or_undo(root: Path, cfg: dict[str, Any], what: str, message: str, *flags: str) -> None:
    """`git merge` in the project folder, which is as before when it fails (a commit hook, a file in the way)."""
    t = cfg["git"]["timeout_s"]
    try:
        git(root, t, "merge", "-q", "--no-overwrite-ignore", *flags, "-m", message, what)
    except GitError:
        gitops.run(root, t, "merge", "--abort")
        raise


def _task_branches(root: Path, cfg: dict[str, Any], plan_id: str) -> list[str]:
    return git(root, cfg["git"]["timeout_s"], "for-each-ref", "--format=%(refname:short)", f"refs/heads/task/{plan_id}/").split()


def _close(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], plan_id: str, how: str, sha: str | None, said: str) -> None:
    with db.tx(conn):
        conn.execute("UPDATE plan_branches SET closed_at=?, closed_how=?, merged_sha=? WHERE plan_id=?",
                     (db.now(), how, sha, plan_id))
        _tell(conn, plan_id, said + " If another approved plan was waiting for this, continue it with get_ready_batch; otherwise "
                                    "there is nothing to do.")
    planmod.export(conn, root)


def _tell(conn: sqlite3.Connection, plan_id: str, text: str) -> None:
    """A message for the orchestrator, delivered like the owner's other decisions about a plan (D-126)."""
    rev = planmod.latest_revision(conn, plan_id)
    owner.add_to_orchestrator(conn, "plan_decided", text, plan_id=plan_id, revision=rev["revision"] if rev else None)


def _clean(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], plan_id: str, branches: list[str]) -> list[str]:
    """Remove the plan's worktrees, then these branches. Returns the branches git refused to delete."""
    try:
        worktree.tidy(conn, root, cfg)
        for r in db.rows(conn, "SELECT task_id FROM task_branches WHERE plan_id=? AND worktree IS NOT NULL", (plan_id,)):
            worktree.release(conn, root, cfg, plan_id, r["task_id"])
    except (GitError, OSError):  # the plan is closed all the same; the next orchestrator start tries again
        pass
    return [b for b in branches if gitops.run(root, cfg["git"]["timeout_s"], "branch", "-q", "-D", b)[0] != 0]


# ---------------------------------------------------------------- leave


def leave(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], plan_id: str) -> tuple[bool, str]:
    """The owner does not want the plan merged: back to the base branch, the plan branch stays."""
    with _exclusive(root, cfg) as held:
        if not held:
            return False, "another merge or check of this project is still running"
        try:
            r = planbranch.open_row(conn, plan_id)
            if r is not None and planbranch.ended_by_hand(root, cfg, r):
                return _record(conn, root, cfg, r)
            why = _not_now(conn, root, cfg, r, plan_id)
            if why:
                return False, "nothing changed: " + "; ".join(why)
            assert r is not None
            if planbranch.current(root, cfg) == r["branch"]:
                git(root, cfg["git"]["timeout_s"], "switch", "-q", "--no-overwrite-ignore", r["base_branch"])
            _close(conn, root, cfg, plan_id, planbranch.LEFT, None, f"The owner left plan {plan_id} unmerged on {r['branch']}.")
            landed = [x["branch"] for x in db.rows(conn, "SELECT branch FROM task_branches WHERE plan_id=? AND landed_sha IS NOT NULL",
                                                   (plan_id,)) if planbranch.exists(root, cfg, x["branch"])]
            _clean(conn, root, cfg, plan_id, landed)
            return True, f"left unmerged; the project folder is on {planbranch.current(root, cfg)} and the work stays on {r['branch']}"
        except (GitError, OSError) as e:
            return False, f"nothing changed: {e}"


# ---------------------------------------------------------------- for the orchestrator


def line(conn: sqlite3.Connection) -> str | None:
    """One line of the status digest about a finished plan that waits."""
    r = waiting(conn)
    if r is None:
        return None
    stored = result(r)
    if stored is None:
        return f"Plan {r['plan_id']}: every task is done, its final checks have not run: call get_ready_batch."
    if not stored["passed"]:
        return (f"Plan {r['plan_id']}: its final checks fail ({', '.join(x['check'] for x in stored['failed'])}): call "
                "get_ready_batch for the output, then dispatch the planner for a replan.")
    return f"Plan {r['plan_id']} is finished: the owner merges it on the dashboard, or with `harness plan merge {r['plan_id']}`."
