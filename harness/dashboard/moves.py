"""Board drag and drop: the owner moves a task card between columns (session and same-origin already checked).

Only moves that cannot skip verification are allowed. A task never reaches Done, In progress or Needs attention
from the board: those states come from real runs, checks and the orchestrator's decisions.

| from (column)                         | to      | effect                                                        |
|---------------------------------------|---------|---------------------------------------------------------------|
| Waiting (dependencies not done)       | Ready   | stored `ready`: the owner starts it before its dependencies   |
| Ready, started early by the owner     | Waiting | stored `pending` again (undo); refused when the deps are done |
| In progress (running, reviewing, ...) | Ready   | open runs closed as `interrupted`; same attempt starts again  |
| Needs attention: checks failed        | Ready   | same attempt starts again                                     |

Each move adds an `owner_moved` alert and one `task_moved` message for the orchestrator, in one transaction.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .. import db, owner, resume, status
from .. import plan as planmod
from ..dashboard.queries import COLUMN_OF, COLUMNS

TITLES = {key: title for key, title, _, _ in COLUMNS}
# (from column, to column) -> statuses (effective) the move applies to
ALLOWED: dict[tuple[str, str], tuple[str, ...]] = {
    ("waiting", "ready"): ("pending",),
    ("ready", "waiting"): ("ready", "routed"),
    ("progress", "ready"): ("running", "reviewing", "awaiting_decision"),
    ("attention", "ready"): ("checks_failed",),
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
        return _move(conn, task_id, to)
    finally:
        conn.close()


def _deps_done(conn: Any, pid: str, card: dict[str, Any]) -> bool:
    deps = card.get("depends_on") or []
    if not deps:
        return True
    done = {r["task_id"] for r in db.rows(conn, "SELECT task_id FROM tasks WHERE plan_id=? AND status='done'", (pid,))}
    return all(d in done for d in deps)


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
        card = json.loads(t["card_json"])
        now = db.now()
        closed = 0
        if to == "waiting":
            if _deps_done(conn, pid, card):
                return False, f"{task_id} has all its dependencies done, so it is ready by itself"
            new = "pending"
        else:
            new = "ready"
            if src == "progress":
                closed = conn.execute(
                    "UPDATE runs SET outcome=?, ended_at=? WHERE plan_id=? AND task_id=? AND ended_at IS NULL AND"
                    f" outcome IN ({','.join('?' * len(resume.OPEN_RUN))})",
                    (resume.INTERRUPTED, now, pid, task_id, *resume.OPEN_RUN)).rowcount
        conn.execute("UPDATE tasks SET status=?, updated_at=? WHERE plan_id=? AND task_id=?", (new, now, pid, task_id))
        what = f"Owner moved {task_id} from {TITLES[src]} to {TITLES[to]} on the dashboard board"
        if closed:
            what += f"; {closed} open run(s) closed as interrupted"
        if to == "ready" and not _deps_done(conn, pid, card):
            what += f"; started before its dependencies ({', '.join(card.get('depends_on') or [])})"
        conn.execute("INSERT INTO alerts(ts, level, kind, task_id, message) VALUES (?,?,?,?,?)",
                     (now, "info", "owner_moved", task_id, what))
        owner.add_to_orchestrator(conn, "task_moved", what + ".", plan_id=pid, revision=rev["revision"],
                                  task_id=task_id)
    return True, what
