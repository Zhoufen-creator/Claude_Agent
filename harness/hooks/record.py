"""Async event recorder (ARCHITECTURE §7.2). Fails open: errors never stop Claude Code."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from .. import db
from ..redact import redact_obj
from .correlate import claim_by_tool_use
from .header import parse_header

DROP_KEYS = ("env", "environment")


HANDBACK_TOOL = "SubagentHandback"
HANDBACK_CAP = 64000


def redact_payload(payload: dict[str, Any], max_chars: int) -> str:
    """Payload as stored in events.payload_json: env dropped, secrets redacted, size capped at max_chars."""
    p = redact_obj({k: v for k, v in payload.items() if k not in DROP_KEYS})
    text = json.dumps(p, ensure_ascii=False)
    if len(text) <= max_chars:
        return text
    # drop large tool_response bodies first, then truncate the rest
    if "tool_response" in p:
        resp = json.dumps(p["tool_response"], ensure_ascii=False)
        keep = max(200, max_chars - (len(text) - len(resp)) - 50)
        p["tool_response"] = {"truncated": True, "head": resp[:keep]}
        text = json.dumps(p, ensure_ascii=False)
    if len(text) > max_chars and isinstance(p.get("tool_input"), dict):
        ti = json.dumps(p["tool_input"], ensure_ascii=False)
        keep = max(200, max_chars - (len(text) - len(ti)) - 50)
        p["tool_input"] = {"truncated": True, "head": ti[:keep]}
        text = json.dumps(p, ensure_ascii=False)
    keep = max_chars
    while len(text) > max_chars and keep > 0:
        # escaping inflates the head, so shrink until the encoded result fits
        keep -= max(1, len(text) - max_chars)
        text = json.dumps({"truncated": True, "head": json.dumps(p, ensure_ascii=False)[: max(0, keep)]},
                          ensure_ascii=False)
    return text


def _cap(cfg: dict[str, Any], payload: dict[str, Any]) -> int:
    """A hand-back call carries the writer's report: keep it whole (the stop hook may read it from here)."""
    cap = int(cfg["recording"]["max_payload_chars"])
    return max(cap, HANDBACK_CAP) if payload.get("tool_name") == HANDBACK_TOOL else cap


def task_for(conn: sqlite3.Connection, payload: dict[str, Any]) -> str | None:
    ti = payload.get("tool_input") or {}
    if payload.get("tool_name") == "Agent" and isinstance(ti, dict):
        task_id, _ = parse_header(ti.get("prompt") or "")
        if task_id:
            return task_id
    aid = payload.get("agent_id")
    if aid:
        r = db.one(conn, "SELECT task_id FROM runs WHERE agent_id=? ORDER BY id DESC LIMIT 1", (aid,))
        if r:
            return r["task_id"]
    return None


def record(conn: sqlite3.Connection, cfg: dict[str, Any], payload: dict[str, Any]) -> None:
    ev = payload.get("hook_event_name") or "unknown"
    sid = payload.get("session_id") or "unknown"

    def write() -> None:
        with db.tx(conn):
            if ev == "PostToolUse" and payload.get("tool_name") == "Agent":
                resp = payload.get("tool_response") or {}
                if isinstance(resp, dict):
                    claim_by_tool_use(conn, payload.get("tool_use_id"), resp.get("agentId") or resp.get("agent_id"))
            conn.execute(
                "INSERT INTO events(ts, session_id, agent_id, agent_type, hook_event, tool_name, tool_use_id, task_id,"
                " payload_json) VALUES (?,?,?,?,?,?,?,?,?)",
                (db.now(), sid, payload.get("agent_id"), payload.get("agent_type"), ev, payload.get("tool_name"),
                 payload.get("tool_use_id"), task_for(conn, payload),
                 redact_payload(payload, _cap(cfg, payload))),
            )
            if ev == "SessionStart":
                conn.execute("INSERT OR IGNORE INTO sessions(session_id, started_at, cwd, agent_type) VALUES (?,?,?,?)",
                             (sid, db.now(), payload.get("cwd"), payload.get("agent_type")))
            elif ev == "SessionEnd":
                conn.execute("INSERT OR IGNORE INTO sessions(session_id, started_at, cwd, agent_type) VALUES (?,?,?,?)",
                             (sid, db.now(), payload.get("cwd"), payload.get("agent_type")))
                conn.execute("UPDATE sessions SET ended_at=? WHERE session_id=?", (db.now(), sid))

    rec = cfg["recording"]
    db.with_retry(write, rec["db_retries"], rec["db_retry_delay_s"])
    if ev == "Stop" and not payload.get("agent_id"):
        # the main session's turn ended: an Agent call of it that never started a subagent was refused
        from ..resume import release_unstarted

        db.with_retry(lambda: release_unstarted(conn), rec["db_retries"], rec["db_retry_delay_s"])
