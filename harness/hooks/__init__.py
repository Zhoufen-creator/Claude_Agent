"""Hook entrypoint: `harness hook <name>` reads the hook payload on stdin and writes the hook response.

Enforcement hooks fail closed (guard-agent and bind-worktree deny on any internal error); recording hooks fail open
(NFR-4). worktree-create answers with its exit code: Claude Code starts no subagent when it is not 0.
"""

from __future__ import annotations

import json
import sys
import traceback
from typing import Any

HOOKS = ("guard-agent", "bind-worktree", "worktree-create", "trim-check", "record", "subagent-start", "subagent-stop",
         "session-start")


def _read_payload(stdin: Any) -> str:
    """Claude Code sends the payload as UTF-8. Read bytes and decode them as UTF-8: a text-mode stdin on Windows
    decodes with the legacy code page (cp1252), which garbles non-ASCII prompts, e.g. Vietnamese cards."""
    buf = getattr(stdin, "buffer", None)
    if buf is not None:
        return buf.read().decode("utf-8", errors="replace")
    return stdin.read()


def _load(payload: dict[str, Any]) -> tuple[Any, Any, Any]:
    from .. import config, db

    root = config.find_root(payload.get("cwd"))
    cfg = config.load(root)
    conn = db.connect(root, cfg)
    return root, cfg, conn


def _alert_denied(conn: Any, payload: dict[str, Any], out: dict[str, Any]) -> None:
    """Denied dispatches are dashboard alerts (FR-DASH-1). Best effort: never turns a deny into an error."""
    try:
        from .. import db
        from .header import parse_header

        ti = payload.get("tool_input") or {}
        task_id, _ = parse_header(ti.get("prompt") or "")
        reason = out["hookSpecificOutput"]["permissionDecisionReason"]
        db.add_alert(conn, "info", "dispatch_denied", f"{ti.get('subagent_type')}: {reason}", task_id)
    except Exception:  # noqa: BLE001
        pass


def run(name: str, stdin: Any = None, stdout: Any = None) -> int:
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    raw = _read_payload(stdin)
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        payload = {}

    if name == "guard-agent":
        try:
            from .guard_agent import respond

            root, cfg, conn = _load(payload)
            try:
                out = respond(conn, root, cfg, payload)
                if out and out["hookSpecificOutput"].get("permissionDecision") == "deny":
                    _alert_denied(conn, payload, out)
            finally:
                conn.close()
            if out:
                stdout.write(json.dumps(out))
            return 0
        except Exception as e:  # fail closed
            from .guard_agent import deny

            stdout.write(json.dumps(deny(f"harness guard error ({type(e).__name__}: {e}); dispatch denied. "
                                         "Run `harness doctor` and tell the owner.")))
            traceback.print_exc(file=sys.stderr)
            return 0

    if name == "bind-worktree":
        try:
            from ..worktree import bind

            root, cfg, conn = _load(payload)
            try:
                problem = bind(conn, root, cfg, payload)
            finally:
                conn.close()
        except Exception as e:  # fail closed: the worker would edit a folder that is not on its task's branch
            traceback.print_exc(file=sys.stderr)
            problem = f"harness bind-worktree error ({type(e).__name__}: {e})"
        if problem:
            stdout.write(json.dumps({"hookSpecificOutput": {
                "hookEventName": "PreToolUse", "permissionDecision": "deny",
                "permissionDecisionReason": f"[harness] {problem}\nYou cannot fix this and must not work around it: change "
                                            "nothing, and finish now with a report that says `## Result: blocked` and quotes "
                                            "this reason under Open issues."}}))
        return 0

    if name == "worktree-create":
        try:
            from ..worktree import create

            root, cfg, conn = _load(payload)
            try:
                stdout.write(f"{create(conn, root, cfg, payload)}\n")
            finally:
                conn.close()
            return 0
        except Exception as e:  # noqa: BLE001
            sys.stderr.write(f"[harness] no worktree could be made: {e}\n")
            return 1

    if name == "trim-check":
        try:  # fail open: an error leaves the command unchanged (D-129); no database needed
            from .. import config
            from .trim_check import evaluate as trim

            cfg = config.load(config.find_root(payload.get("cwd")))
            out = trim(cfg, payload)
            if out:
                stdout.write(json.dumps(out))
        except Exception:  # noqa: BLE001
            traceback.print_exc(file=sys.stderr)
        return 0

    try:
        root, cfg, conn = _load(payload)
        try:
            if name == "record":
                from .record import record

                record(conn, cfg, payload)
            elif name == "subagent-start":
                from .subagent_start import handle as start

                start(conn, cfg, payload)
            elif name == "subagent-stop":
                from .subagent_stop import handle as stop

                resp = stop(conn, root, cfg, payload)
                if resp:
                    stdout.write(json.dumps(resp))
            elif name == "session-start":
                from .session_start import handle as session

                text = session(conn, cfg, payload, root)
                if text:
                    stdout.write(text)
            else:
                sys.stderr.write(f"unknown hook {name!r}; expected one of {', '.join(HOOKS)}\n")
        finally:
            conn.close()
    except Exception:  # fail open
        traceback.print_exc(file=sys.stderr)
    return 0
