"""Match a subagent (agent_id) to the run opened by the guard (ARCHITECTURE §7.3, decided by spike S2).

Labels in `runs.correlation`:
- `exact`: the TASK_ID/ROLE header in the subagent's own transcript (its first user message is the delegation
  prompt) matches the run (method A); or PostToolUse(Agent) returned `agentId` for the run's `tool_use_id`, a
  one-to-one pairing made by Claude Code itself.
- `heuristic`: anything not verified that way (method C). This covers the oldest open run of the same agent
  type, and the claim at SubagentStart when only one run of that type is open, because the transcript does
  not exist yet then (spike S2).

A heuristic claim is upgraded to `exact` as soon as the header can be checked (SubagentStop) or PostToolUse
pairs the tool_use_id. Nothing is ever downgraded.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from .. import db
from .. import platform as plat
from .header import parse_header

EXACT = "exact"
HEURISTIC = "heuristic"


def transcript_header(payload: dict[str, Any]) -> tuple[str | None, str | None]:
    """TASK_ID and ROLE from the subagent's transcript, or (None, None) when it is missing or has no header."""
    transcript = plat.subagent_transcript(payload)
    prompt = plat.first_user_prompt(transcript) if transcript and transcript.exists() else None
    return parse_header(prompt) if prompt else (None, None)


def find_run(conn: sqlite3.Connection, payload: dict[str, Any]) -> dict[str, Any] | None:
    agent_id = payload.get("agent_id")
    agent_type = payload.get("agent_type")
    if not agent_id:
        return None
    run = db.one(conn, "SELECT * FROM runs WHERE agent_id = ? ORDER BY id DESC LIMIT 1", (agent_id,))
    if run:
        if run["correlation"] != EXACT and run["task_id"] and transcript_header(payload) == (run["task_id"], run["role"]):
            conn.execute("UPDATE runs SET correlation=? WHERE id=?", (EXACT, run["id"]))
            run["correlation"] = EXACT
        return run
    task_id, role = transcript_header(payload)
    if task_id and role:
        run = db.one(conn, "SELECT * FROM runs WHERE task_id=? AND role=? AND agent_id IS NULL AND ended_at IS NULL"
                           " ORDER BY id DESC LIMIT 1", (task_id, role))
        if run:
            return claim(conn, run, agent_id, agent_type, EXACT)
    run = db.one(conn, "SELECT * FROM runs WHERE agent_id IS NULL AND ended_at IS NULL AND agent_type = ?"
                       " ORDER BY id ASC LIMIT 1", (agent_type,))
    if run:
        return claim(conn, run, agent_id, agent_type, HEURISTIC)
    return None


def claim(conn: sqlite3.Connection, run: dict[str, Any], agent_id: str, agent_type: str | None, how: str) -> dict[str, Any]:
    conn.execute("UPDATE runs SET agent_id=?, agent_type=COALESCE(agent_type, ?), correlation=?,"
                 " outcome=CASE WHEN outcome='dispatched' THEN 'running' ELSE outcome END WHERE id=?",
                 (agent_id, agent_type, how, run["id"]))
    run = dict(run)
    run.update(agent_id=agent_id, correlation=how)
    if run["outcome"] == "dispatched":
        run["outcome"] = "running"
    return run


def claim_by_tool_use(conn: sqlite3.Connection, tool_use_id: str | None, agent_id: str | None) -> None:
    """PostToolUse(Agent): tool_response.agentId pairs with tool_use_id exactly."""
    if not tool_use_id or not agent_id:
        return
    conn.execute("UPDATE runs SET agent_id=?, correlation=? WHERE tool_use_id=? AND (agent_id IS NULL OR"
                 " correlation=?)", (agent_id, EXACT, tool_use_id, HEURISTIC))
