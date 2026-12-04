"""`subagent-start`: SubagentStart hook. Records the event and tries to correlate the run (ARCHITECTURE §7.3).

Spike S2: the subagent transcript is not written yet when SubagentStart fires, so exact correlation usually
happens later (PostToolUse(Agent) or SubagentStop). Here we only claim a run when exactly one open run of
that agent type exists, which cannot be ambiguous.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from .. import db
from .correlate import _claim
from .record import record


def handle(conn: sqlite3.Connection, cfg: dict[str, Any], payload: dict[str, Any]) -> None:
    record(conn, cfg, payload)
    aid, atype = payload.get("agent_id"), payload.get("agent_type")
    if not aid:
        return
    with db.tx(conn):
        if db.one(conn, "SELECT id FROM runs WHERE agent_id=?", (aid,)):
            return
        open_runs = db.rows(conn, "SELECT * FROM runs WHERE agent_id IS NULL AND ended_at IS NULL AND agent_type=?",
                            (atype,))
        if len(open_runs) == 1:
            _claim(conn, open_runs[0], aid, atype, "exact")
