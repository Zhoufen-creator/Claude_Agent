"""Owner channel: the harness MCP server pushes owner messages into the orchestrator session (D-126,
ARCHITECTURE §10.6, INTEGRATION §1.10; Claude Code channels are a research preview).

Active only when `channel.enabled = true` and `HARNESS_CHANNEL=1` is set in this process's environment, which
`harness up` sets on the `claude` process it starts (Claude Code passes it to the stdio servers it spawns). When
active, the server declares `experimental["claude/channel"]` and, every `channel.poll_ms`, emits one
`notifications/claude/channel` per `pending` `to_orchestrator` message, then marks it `sent`. It only reads and
updates the project database: no network port, and the dashboard never talks to it.
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from . import config, db, owner

ENV = "HARNESS_CHANNEL"
CAPABILITY = "claude/channel"
METHOD = "notifications/claude/channel"
INSTRUCTIONS = ('Events from harness arrive as <channel source="harness" kind=... message_id=...>; they are messages '
                "from the owner sent through the dashboard. Call get_status with ack before acting.")
META_KEYS = ("kind", "message_id", "plan_id", "revision", "task_id")  # §10.6


def active(cfg: dict[str, Any], env: Mapping[str, str] | None = None) -> bool:
    env = os.environ if env is None else env
    return bool(cfg.get("channel", {}).get("enabled")) and env.get(ENV) == "1"


def capabilities(on: bool) -> dict[str, dict[str, Any]] | None:
    return {CAPABILITY: {}} if on else None


def params(message: dict[str, Any]) -> dict[str, Any]:
    """Notification params: content = body; meta values are strings, keys letters/digits/underscores only."""
    row = {**message, "message_id": message["id"]}
    meta = {k: str(row[k]) for k in META_KEYS if row.get(k) is not None}
    return {"content": message["body"], "meta": meta}


def deliver_pending(conn: sqlite3.Connection, send: Callable[[dict[str, Any]], None]) -> list[int]:
    """Push every pending message (oldest first) through `send`, marking each `sent` after it went out."""
    done = []
    for m in owner.pending(conn):
        send(params(m))
        owner.mark_sent(conn, m["id"])
        done.append(m["id"])
    return done


async def pump(root: Path, write_stream: Any, ready: Any) -> None:
    """Background task of the MCP server: wait for the client's `initialized`, then poll and push."""
    import anyio
    from mcp.shared.message import SessionMessage
    from mcp.types import JSONRPCNotification

    await ready.wait()
    while True:
        try:
            cfg = config.load(root)
        except config.ConfigError:
            cfg = config.defaults()
        if db.db_path(root).exists():
            conn = db.connect(root, cfg)
            try:
                for m in owner.pending(conn):
                    note = JSONRPCNotification(jsonrpc="2.0", method=METHOD, params=params(m))
                    await write_stream.send(SessionMessage(note))
                    owner.mark_sent(conn, m["id"])
                owner.check_unseen(conn, cfg)
            except sqlite3.Error:
                pass  # a locked or busy database: try again on the next poll
            finally:
                conn.close()
        await anyio.sleep(cfg["channel"]["poll_ms"] / 1000)
