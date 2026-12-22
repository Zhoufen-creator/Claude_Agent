"""Owner messages (D-126, ARCHITECTURE §9 `owner_messages`, §10.5, §10.6).

Two directions:
- `to_owner`: questions the orchestrator asks with `ask_owner`, shown in the dashboard inbox (open | answered).
- `to_orchestrator`: plan decisions and answers the owner sends from the dashboard, delivered by the channel
  (pending -> sent -> seen). `get_status(ack)` marks them seen; until then every `get_status` returns them.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from typing import Any

from . import db

TO_OWNER = "to_owner"
TO_ORCHESTRATOR = "to_orchestrator"
ASK_KINDS = ("plan_questions", "usage_limit", "max_attempts", "blocked", "other")
SEND_KINDS = ("plan_decided", "answer", "task_moved")
MAX_OPTIONS = 6  # INTEGRATION §3 ask_owner: "up to 6 options" (contract, not a tuned value)
MAX_OPEN = 10  # INTEGRATION §3 ask_owner: too_many_open above 10 open questions (contract)
# usage_limit questions always offer these two answers; OPT_CONTINUE lets dispatches go on past the stops reached
# now, until each of those windows resets (status.allow_over_limits).
OPT_CONTINUE = "Continue past the limit until it resets"
OPT_WAIT = "Wait for the reset"


def add_to_orchestrator(conn: sqlite3.Connection, kind: str, body: str, *, plan_id: str | None = None,
                        revision: int | None = None, task_id: str | None = None,
                        reply_to: int | None = None) -> int:
    """Store a message for the orchestrator. Call inside the caller's transaction."""
    assert kind in SEND_KINDS, kind
    cur = conn.execute(
        "INSERT INTO owner_messages(ts, direction, kind, plan_id, revision, task_id, reply_to, body, status)"
        " VALUES (?,?,?,?,?,?,?,?, 'pending')",
        (db.now(), TO_ORCHESTRATOR, kind, plan_id, revision, task_id, reply_to, body))
    return int(cur.lastrowid or 0)


def ask(conn: sqlite3.Connection, cfg: dict[str, Any], kind: str, question: str, task_id: str | None = None,
        options: list[str] | None = None) -> dict[str, Any]:
    """`ask_owner` (INTEGRATION §3): store an open question for the dashboard inbox."""
    from .service import err

    if kind not in ASK_KINDS:
        return err("invalid_kind", f"kind must be one of {', '.join(ASK_KINDS)}")
    question = (question or "").strip()
    if not question:
        return err("invalid_question", "give the question text")
    limit = cfg["channel"]["max_message_chars"]
    if len(question) > limit:
        return err("too_long", f"the question has {len(question)} characters; the limit is {limit} "
                               "(channel.max_message_chars). Shorten it.")
    opts = [str(o).strip() for o in (options or []) if str(o).strip()]
    if kind == "usage_limit":
        opts = [OPT_CONTINUE, OPT_WAIT] + [o for o in opts if o not in (OPT_CONTINUE, OPT_WAIT)][:MAX_OPTIONS - 2]
    if len(opts) > MAX_OPTIONS:
        return err("too_many_options", f"give at most {MAX_OPTIONS} options")
    with db.tx(conn):
        n = db.one(conn, "SELECT COUNT(*) AS n FROM owner_messages WHERE direction=? AND status='open'", (TO_OWNER,))
        if n and n["n"] >= MAX_OPEN:
            return err("too_many_open", f"{n['n']} questions are already open; wait for the owner's answers")
        from . import plan as planmod

        pid = planmod.current_plan_id(conn)
        rev = planmod.latest_revision(conn, pid) if pid else None
        cur = conn.execute(
            "INSERT INTO owner_messages(ts, direction, kind, plan_id, revision, task_id, body, options_json, status)"
            " VALUES (?,?,?,?,?,?,?,?, 'open')",
            (db.now(), TO_OWNER, kind, pid, rev["revision"] if rev else None, task_id, question,
             json.dumps(opts) if opts else None))
    return {"message_id": cur.lastrowid, "status": "open",
            "next": "end your turn; the answer arrives as a harness channel event or in the terminal"}


def answer(conn: sqlite3.Connection, question_id: int, text: str,
           cfg: dict[str, Any] | None = None) -> tuple[bool, str]:
    """The owner answers an open question: mark it answered and queue one `answer` message, one transaction.
    OPT_CONTINUE on a usage_limit question (with `cfg`) also lifts the stops reached now until their windows reset."""
    text = text.strip()
    if not text:
        return False, "write an answer first"
    with db.tx(conn):
        q = db.one(conn, "SELECT * FROM owner_messages WHERE id=? AND direction=?", (question_id, TO_OWNER))
        if q is None:
            return False, "unknown question"
        if q["status"] != "open":
            return False, "this question was already answered"
        conn.execute("UPDATE owner_messages SET status='answered' WHERE id=?", (question_id,))
        note = ""
        if q["kind"] == "usage_limit" and text == OPT_CONTINUE and cfg is not None:
            from . import status

            allowed = status.allow_over_limits(conn, cfg)
            note = (f" (the harness now allows dispatches past the {' and '.join(status.WINDOW_LABELS[a] for a in allowed)} limit until it resets)"
                    if allowed else " (no limit is reached right now, so nothing was lifted)")
        add_to_orchestrator(conn, "answer", f"Answer to question {question_id} ({q['kind']}): {text}{note}",
                            plan_id=q["plan_id"], revision=q["revision"], task_id=q["task_id"], reply_to=question_id)
    return True, "answer sent to the orchestrator" + note


def allow_usage(conn: sqlite3.Connection, cfg: dict[str, Any]) -> tuple[bool, str]:
    """The Board's "Continue past the limit" button: lift the stops reached now until their windows reset, and tell
    the orchestrator, in one transaction."""
    from . import plan as planmod
    from . import status

    with db.tx(conn):
        allowed = status.allow_over_limits(conn, cfg)
        if not allowed:
            return False, "no usage limit with a known reset time is reached right now; nothing changed"
        names = " and ".join(status.WINDOW_LABELS[a] for a in allowed)
        pid = planmod.current_plan_id(conn)
        rev = planmod.latest_revision(conn, pid) if pid else None
        add_to_orchestrator(conn, "answer", f"The owner allows dispatches past the {names} limit until it resets: "
                            "continue.", plan_id=pid, revision=rev["revision"] if rev else None)
    return True, f"Dispatches may go past the {names} limit until it resets; the orchestrator is told"


def ack(conn: sqlite3.Connection, ids: list[int]) -> int:
    """`get_status(ack=[...])`: the orchestrator received these messages."""
    clean = [int(i) for i in ids if str(i).lstrip("-").isdigit()]
    if not clean:
        return 0
    with db.tx(conn):
        cur = conn.execute(
            f"UPDATE owner_messages SET status='seen', seen_at=? WHERE direction=? AND status!='seen'"
            f" AND id IN ({','.join('?' * len(clean))})", (db.now(), TO_ORCHESTRATOR, *clean))
    return cur.rowcount


def unseen(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """`owner_messages` in get_status: every to_orchestrator message not yet seen, oldest first."""
    return db.rows(conn, "SELECT id, kind, plan_id, revision, task_id, reply_to, body, status FROM owner_messages"
                         " WHERE direction=? AND status!='seen' ORDER BY id", (TO_ORCHESTRATOR,))


def open_questions(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return db.rows(conn, "SELECT id, kind, task_id, body FROM owner_messages WHERE direction=? AND status='open'"
                         " ORDER BY id", (TO_OWNER,))


def pending(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Messages the channel has not pushed yet, oldest first."""
    return db.rows(conn, "SELECT * FROM owner_messages WHERE direction=? AND status='pending' ORDER BY id",
                   (TO_ORCHESTRATOR,))


def mark_sent(conn: sqlite3.Connection, message_id: int) -> None:
    with db.tx(conn):
        conn.execute("UPDATE owner_messages SET status='sent', sent_at=? WHERE id=? AND status='pending'",
                     (db.now(), message_id))


def age_s(ts: str | None, now: datetime | None = None) -> float:
    if not ts:
        return 0.0
    then = datetime.fromisoformat(ts)
    if then.tzinfo is None:
        then = then.replace(tzinfo=UTC)
    return ((now or datetime.now(UTC)) - then).total_seconds()


def check_unseen(conn: sqlite3.Connection, cfg: dict[str, Any], now: datetime | None = None) -> list[dict[str, Any]]:
    """Messages not seen within `channel.ack_timeout_s`; raises one `owner_message_unseen` alert per message."""
    late = [m for m in db.rows(conn, "SELECT id, ts, kind, status FROM owner_messages WHERE direction=?"
                                     " AND status IN ('pending', 'sent') ORDER BY id", (TO_ORCHESTRATOR,))
            if age_s(m["ts"], now) > cfg["channel"]["ack_timeout_s"]]
    for m in late:
        tag = f"owner message {m['id']} "
        if not db.one(conn, "SELECT id FROM alerts WHERE kind='owner_message_unseen' AND message LIKE ?", (tag + "%",)):
            db.add_alert(conn, "warn", "owner_message_unseen",
                         f"{tag}({m['kind']}) was not picked up by the orchestrator after "
                         f"{cfg['channel']['ack_timeout_s']} s: write \"continue\" in the terminal or run harness up")
    return late


def deliveries(conn: sqlite3.Connection, cfg: dict[str, Any], limit: int,
               now: datetime | None = None) -> list[dict[str, Any]]:
    """Recent `to_orchestrator` messages, newest first, with `late` when not seen within `channel.ack_timeout_s`
    (the page then says it was not picked up, §10.5). Read-only."""
    out = db.rows(conn, "SELECT id, ts, kind, plan_id, revision, task_id, reply_to, body, status, sent_at, seen_at"
                        " FROM owner_messages WHERE direction=? ORDER BY id DESC LIMIT ?", (TO_ORCHESTRATOR, limit))
    for m in out:
        m["late"] = m["status"] != "seen" and age_s(m["ts"], now) > cfg["channel"]["ack_timeout_s"]
    return out


def inbox(conn: sqlite3.Connection, history: int) -> dict[str, Any]:
    """Open questions (newest first, with their options) and the last answered ones with their answers."""
    def with_options(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        for r in rows:
            r["options"] = json.loads(r["options_json"]) if r.get("options_json") else []
        return rows

    open_q = with_options(db.rows(conn, "SELECT * FROM owner_messages WHERE direction=? AND status='open'"
                                        " ORDER BY id DESC", (TO_OWNER,)))
    done = with_options(db.rows(conn, "SELECT * FROM owner_messages WHERE direction=? AND status='answered'"
                                      " ORDER BY id DESC LIMIT ?", (TO_OWNER, history)))
    for q in done:
        a = db.one(conn, "SELECT body, status, ts FROM owner_messages WHERE reply_to=? ORDER BY id DESC LIMIT 1",
                   (q["id"],))
        q["answer"] = a
    return {"open": open_q, "answered": done}


def open_count(conn: sqlite3.Connection) -> int:
    r = db.one(conn, "SELECT COUNT(*) AS n FROM owner_messages WHERE direction=? AND status='open'", (TO_OWNER,))
    return int(r["n"]) if r else 0


def open_ids(conn: sqlite3.Connection) -> list[int]:
    """Ids of the open questions to the owner, newest first (the inbox page reloads when they change)."""
    return [int(r["id"]) for r in db.rows(conn, "SELECT id FROM owner_messages WHERE direction=? AND status='open'"
                                                " ORDER BY id DESC", (TO_OWNER,))]
