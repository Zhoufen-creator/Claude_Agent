"""What a subagent needs to start one task: the card, its doc sections, notes from earlier attempts and, for a
reviewer, the writer's report and the check results.

The subagent fetches it with `get_task_context`, so the orchestrator's `Agent` prompt is only the header: a card copied
into the prompt is written by the most expensive model and then stays in its context for the rest of the session.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from . import checks, db, resume, status
from . import context as ctx

TOOL = "mcp__harness__get_task_context"
CARD_HEADING = "## Task card"


def header(task_id: str, role: str, attempt: int) -> str:
    return f"TASK_ID: {task_id}\nROLE: {role}\nATTEMPT: {attempt}"


def can_fetch(root: Path, agent: str) -> bool:
    """The installed agent definition lets the subagent call `get_task_context`. Projects set up before the tool
    existed list their tools without it: their prompts must carry the brief itself."""
    from .doctor import frontmatter_list, parse_frontmatter

    try:
        text = (root / ".claude" / "agents" / f"{agent}.md").read_text(encoding="utf-8")
    except OSError:
        return False
    fm = parse_frontmatter(text)
    if fm is None:
        return False
    return "tools" not in fm or TOOL in frontmatter_list(text, "tools")  # no `tools` key: every tool is allowed


def prompt(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], plan_id: str, t: dict[str, Any], role: str,
           agent: str) -> str:
    """The complete `Agent` prompt for one dispatch."""
    head = header(t["task_id"], role, t["attempt"])
    if can_fetch(root, agent):
        return f'{head}\n\nCall {TOOL}("{t["task_id"]}") first: it returns your task card and context.'
    return f"{head}\n\n{text(conn, root, cfg, plan_id, t, role)}"


def _numbered(items: list[Any]) -> list[str]:
    return [f"{i}. {x}" for i, x in enumerate(items)]


def _card(t: dict[str, Any], card: dict[str, Any], role: str) -> list[str]:
    out = [CARD_HEADING, "", str(card.get("description", "")), "",
           "Acceptance criteria (numbered from 0):", *_numbered(card.get("acceptance_criteria") or []), ""]
    if card.get("files"):
        out.append("Files: " + ", ".join(card["files"]))
    cmds = card.get("checks") or []
    if role == "work":
        out.append(f"Checks, run with `harness check {t['task_id']}`: " + "; ".join(f"`{c}`" for c in cmds) if cmds
                   else "Checks: none on this card")
    return [*out, ""]


def _notes(conn: sqlite3.Connection, plan_id: str, t: dict[str, Any]) -> list[str]:
    out: list[str] = []
    if t["attempt"] > 1:
        prev = db.one(conn, "SELECT reason, notes FROM decisions WHERE plan_id=? AND task_id=? AND action='retry'"
                            " ORDER BY id DESC LIMIT 1", (plan_id, t["task_id"]))
        if prev:
            out += ["## Previous attempt", "", prev["reason"]]
            if prev["notes"] and prev["notes"] != prev["reason"]:
                out.append(prev["notes"])
            out.append("")
    note = resume.prompt_notes(conn, plan_id, t["task_id"], t["attempt"])
    if note:
        out += ["## Interrupted run", "", note, ""]
    return out


def _review(conn: sqlite3.Connection, root: Path, plan_id: str, t: dict[str, Any]) -> list[str]:
    run = status.last_run(conn, plan_id, t["task_id"], "work", t["attempt"])
    latest: dict[str, dict[str, Any]] = {}
    for e in db.rows(conn, "SELECT name, passed, details_json FROM evals WHERE run_id=? AND kind='check' ORDER BY id",
                     (run["id"] if run else 0,)):
        latest[e["name"]] = e
    out = ["## Check results", ""]
    if latest:
        out.append("The harness ran these itself on the finished work. Do not run them again.")
        out += [f"- {name}: {'passed' if e['passed'] else 'FAILED'}" for name, e in latest.items()]
    else:
        out.append("No check results are recorded for this attempt.")
    path = checks.report_path(root, t["task_id"], t["attempt"])
    out += ["", "## Writer's report (claims to verify, not evidence)", ""]
    out.append(path.read_text(encoding="utf-8", errors="replace").strip() if path.is_file() else "No report was saved.")
    return [*out, ""]


def text(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], plan_id: str, t: dict[str, Any], role: str) -> str:
    card = json.loads(t["card_json"])
    lines = [f"# {t['task_id']} {t['title']} ({role}, attempt {t['attempt']})", "", *_card(t, card, role)]
    if role == "review":
        lines += _review(conn, root, plan_id, t)
    lines.append(ctx.section(root, cfg, card.get("context")))
    if role == "work":
        lines += _notes(conn, plan_id, t)
    return "\n".join(lines).rstrip() + "\n"
