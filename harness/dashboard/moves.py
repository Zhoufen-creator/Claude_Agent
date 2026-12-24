"""Board drag and drop: the owner moves a task card between columns (session and same-origin already checked).

Only moves that cannot skip verification are allowed. A task never reaches Done, In progress or Needs attention
from the board: those states come from real runs, checks and the orchestrator's decisions. It cannot leave Waiting
either: only finished dependencies make a task ready (D-142).

| from (column)                         | to    | effect                                                       |
|---------------------------------------|-------|--------------------------------------------------------------|
| In progress (running, reviewing, ...) | Ready | open runs closed as `interrupted`; same attempt starts again |
| Needs attention: checks failed        | Ready | same attempt starts again                                    |

Each move adds an `owner_moved` alert and one `task_moved` message for the orchestrator, in one transaction.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .. import db, gitops, owner, resume, status, worktree
from .. import plan as planmod
from ..dashboard.queries import COLUMN_OF, COLUMNS

TITLES = {key: title for key, title, _, _ in COLUMNS}
# (from column, to column) -> statuses (effective) the move applies to
ALLOWED: dict[tuple[str, str], tuple[str, ...]] = {
    ("progress", "ready"): ("running", "reviewing", "awaiting_decision"),
    ("attention", "ready"): ("checks_failed", "merge_failed"),
}


def allowed_moves() -> dict[str, list[str]]:
    """Column -> columns a card may be dropped on (the page uses it to mark drop targets)."""
    out: dict[str, list[str]] = {}
    for src, dst in ALLOWED:
        out.setdefault(src, []).append(dst)
    return out


def move(root: Path, cfg: dict[str, Any], task_id: str, to: str) -> tuple[bool, str]:
    if not db.db_path(root).exists():
        return False, "this project has no harness database yet"
    conn = db.connect(root, cfg)
    try:
        ok, msg = _move(conn, task_id, to)
        pid = planmod.current_plan_id(conn)
        if ok and pid:
            try:  # like an interrupted run: the work goes to the task branch, and the next run continues from it
                worktree.release(conn, root, cfg, pid, task_id)
            except (gitops.GitError, OSError) as e:
                db.add_alert(conn, "warn", "worktree_kept", f"{task_id}: its worktree was not removed: {e}", task_id)
        return ok, msg
    finally:
        conn.close()


def _move(conn: Any, task_id: str, to: str) -> tuple[bool, str]:
    with db.tx(conn):
        pid = planmod.current_plan_id(conn)
        rev = planmod.latest_revision(conn, pid) if pid else None
        if not pid or rev is None:
            return False, "there is no plan"
        if not db.one(conn, "SELECT 1 FROM plans WHERE plan_id=? AND status='approved'", (pid,)):
            return False, "the plan is not approved yet"
        t = status.task(conn, pid, task_id)
        if t is None:
            return False, f"unknown task {task_id}"
        st = t["effective_status"]
        src = COLUMN_OF.get(st, "abandoned")
        if src == to:
            return False, f"{task_id} is already in {TITLES.get(to, to)}"
        sts = ALLOWED.get((src, to))
        if not sts or st not in sts:
            if st == "needs_refinement":
                return False, f"{task_id} needs a corrected task card: ask the orchestrator for a new plan revision"
            return False, f"{task_id} cannot move from {TITLES.get(src, src)} to {TITLES.get(to, to)}"
        now = db.now()
        closed = 0
        if src == "progress":
            closed = conn.execute(
                "UPDATE runs SET outcome=?, ended_at=? WHERE plan_id=? AND task_id=? AND ended_at IS NULL AND"
                f" outcome IN ({','.join('?' * len(resume.OPEN_RUN))})",
                (resume.INTERRUPTED, now, pid, task_id, *resume.OPEN_RUN)).rowcount
        # `ready` is derived from the dependencies, so the task is stored as `pending`, like a retry
        conn.execute("UPDATE tasks SET status='pending', updated_at=? WHERE plan_id=? AND task_id=?", (now, pid, task_id))
        conn.execute("UPDATE task_branches SET merge_fixes=0 WHERE plan_id=? AND task_id=?", (pid, task_id))
        what = f"Owner moved {task_id} from {TITLES[src]} to {TITLES[to]} on the dashboard board"
        if closed:
            what += f"; {closed} open run(s) closed as interrupted"
        conn.execute("INSERT INTO alerts(ts, level, kind, task_id, message) VALUES (?,?,?,?,?)",
                     (now, "info", "owner_moved", task_id, what))
        owner.add_to_orchestrator(conn, "task_moved", what + ".", plan_id=pid, revision=rev["revision"],
                                  task_id=task_id)
    return True, what
