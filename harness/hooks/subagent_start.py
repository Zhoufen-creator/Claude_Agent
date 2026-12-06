"""`subagent-start`: SubagentStart hook. Records the event and tries to correlate the run (ARCHITECTURE §7.3).

Spike S2: the subagent transcript is not written yet when SubagentStart fires, so the header cannot be checked
here. When exactly one open run of that agent type exists we still claim it, labelled `heuristic` (method C);
PostToolUse(Agent) or SubagentStop upgrades it to `exact` once the pairing or the header is verified.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from .. import db
from .correlate import HEURISTIC, claim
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
            claim(conn, open_runs[0], aid, atype, HEURISTIC)
