"""`trim-check`: PreToolUse hook on Bash and PowerShell (D-129, ARCHITECTURE §8.5 item 3, INTEGRATION §1.4).

In a writer subagent, a command that starts with a `[checks].allowlist` prefix and has no shell operator is
rewritten into `harness trim -n <checks.worker_output_lines> -- <command>` through `updatedInput` with
`permissionDecision: "allow"` (D-130), so the worker sees only the tail of the output. Anything else gets no
output. Fail open (the caller catches every error).
"""

from __future__ import annotations

import re
from typing import Any

from .. import checks

SHELL_TOOLS = ("Bash", "PowerShell")
TRIM_PREFIX = "harness trim"
REASON = "harness trim-check: allowlisted check command, output trimmed (D-129, D-130)"


# The card's own checks, already allowlisted and approved with the plan; the stop hook runs the same ones unasked.
CHECK_COMMAND = re.compile(r"harness check T-\d+")
CHECK_REASON = "harness trim-check: runs only the task card's allowlisted checks"


def rewrite(command: str, lines: int) -> str:
    return f"{TRIM_PREFIX} -n {lines} -- {command}"


def evaluate(cfg: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any] | None:
    if payload.get("tool_name") not in SHELL_TOOLS:
        return None
    # writers only: the main session has no agent_id, and readers (reviewer, free agents) keep full output
    if not payload.get("agent_id") or payload.get("agent_type") not in cfg["agents"]["writers"]:
        return None
    ti = payload.get("tool_input") or {}
    command = ti.get("command")
    if not isinstance(command, str):
        return None
    command = command.strip()
    if not command or "\n" in command or "\r" in command or checks.has_shell_ops(command):
        return None
    if CHECK_COMMAND.fullmatch(command):
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow",
                                       "permissionDecisionReason": CHECK_REASON}}
    if not checks.is_allowed(command, cfg["checks"]["allowlist"]):
        return None
    updated = dict(ti)
    updated["command"] = rewrite(command, int(cfg["checks"]["worker_output_lines"]))
    # `allow` (D-130): without it Claude Code judges the rewritten `harness trim ...` against permission rules written
    # for the original command; deny rules still win over a hook's allow (verified in M8 and M8.1)
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow",
                                   "permissionDecisionReason": REASON, "updatedInput": updated}}
