"""Match a subagent (agent_id) to the run opened by the guard (ARCHITECTURE §7.3, decided by spike S2).

Method A (exact): the subagent transcript's first user message is the delegation prompt; its TASK_ID/ROLE
header identifies the open run. Spike S2 showed the transcript does not exist yet at SubagentStart, but does
at SubagentStop (whose payload carries `agent_transcript_path`). PostToolUse(Agent) also returns `agentId` for
the `tool_use_id`, which is an exact match for foreground dispatches.
Method C (heuristic): oldest open run with the same agent type; marked correlation='heuristic'.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from .. import db
from .. import platform as plat
from .guard_agent import parse_header


def find_run(conn: sqlite3.Connection, payload: dict[str, Any]) -> dict[str, Any] | None:
    agent_id = payload.get("agent_id")
    agent_type = payload.get("agent_type")
    if not agent_id:
        return None
    run = db.one(conn, "SELECT * FROM runs WHERE agent_id = ? ORDER BY id DESC LIMIT 1", (agent_id,))
    if run:
        return run
    transcript = plat.subagent_transcript(payload)
    prompt = plat.first_user_prompt(transcript) if transcript and transcript.exists() else None
    if prompt:
        task_id, role = parse_header(prompt)
        if task_id and role:
            run = db.one(conn, "SELECT * FROM runs WHERE task_id=? AND role=? AND agent_id IS NULL AND ended_at IS NULL"
                               " ORDER BY id DESC LIMIT 1", (task_id, role))
            if run:
                return _claim(conn, run, agent_id, agent_type, "exact")
    run = db.one(conn, "SELECT * FROM runs WHERE agent_id IS NULL AND ended_at IS NULL AND agent_type = ?"
                       " ORDER BY id ASC LIMIT 1", (agent_type,))
    if run:
        return _claim(conn, run, agent_id, agent_type, "heuristic")
    return None


def _claim(conn: sqlite3.Connection, run: dict[str, Any], agent_id: str, agent_type: str | None, how: str) -> dict[str, Any]:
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
    conn.execute("UPDATE runs SET agent_id=?, correlation='exact' WHERE tool_use_id=? AND (agent_id IS NULL OR"
                 " correlation='heuristic')", (agent_id, tool_use_id))
