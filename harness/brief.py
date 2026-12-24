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

from . import checks, db, gitops, landing, resume, status, worktree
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
    if role in status.WRITER_ROLES:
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
    run = status.last_writer_run(conn, plan_id, t["task_id"], t["attempt"])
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


def _work_folder(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], plan_id: str, t: dict[str, Any],
                 role: str) -> tuple[Path | None, list[str]]:
    """The task's worktree and what the subagent must know about it; (None, []) for work in the project folder."""
    work: Path | None = None
    if role == "review":
        last = status.last_writer_run(conn, plan_id, t["task_id"], t["attempt"])
        if last is None or last["isolation"] != worktree.ISOLATION:
            return None, []
        try:
            work = worktree.ensure(conn, root, cfg, plan_id, t["task_id"])
        except (worktree.PrepareError, gitops.GitError, OSError) as e:
            r = worktree.row(conn, plan_id, t["task_id"])
            return None, ["## Work folder", "", f"The worktree could not be made ({e}). The work is on branch "
                                                f"`{r['branch'] if r else '?'}`: read it with `git show <branch>:<file>`.", ""]
    else:
        run = db.one(conn, "SELECT worktree FROM runs WHERE plan_id=? AND task_id=? AND role != 'review' AND ended_at IS NULL"
                           " ORDER BY id DESC LIMIT 1", (plan_id, t["task_id"]))
        work = Path(run["worktree"]) if run and run["worktree"] else None
    r = worktree.row(conn, plan_id, t["task_id"])
    if r is None or r["landed_sha"]:
        return None, []
    ref = worktree.plan_ref(conn, root, cfg, plan_id)
    out = ["## Work folder", ""]
    if work is None:  # the task runs in the project folder now (its files changed, or worktrees were turned off)
        return None, [*out, f"An earlier run of this task worked on branch `{r['branch']}`: `git diff {ref}...{r['branch']}` "
                            "shows its changes. Bring over what you need with `git restore --source=<branch> <file>`.", ""]
    if role == "review":
        out.append(f"The work is in the git worktree `{work.as_posix()}` (branch `{r['branch']}`), not in the project "
                   f"folder: read the files there. `git -C \"{work.as_posix()}\" diff {ref}...HEAD` shows what the task changed.")
        return work, [*out, ""]
    out.append(f"You work in `{work.as_posix()}`, a git worktree of the project on branch `{r['branch']}`. Paths are "
               "relative to it; change files only there. The harness commits what you changed when you finish: do not "
               "commit, switch branches, merge or push.")
    links, _copies = worktree.attached(root, cfg)
    if links:
        out.append(f"{', '.join(f'`{x}`' for x in links)}: shared with the project folder. Do not install, update or "
                   "delete packages.")
    if gitops.run(work, cfg["git"]["timeout_s"], "diff", "--quiet", f"{ref}...HEAD")[0] != 0:
        out.append(f"The branch already holds work of an earlier run: `git diff {ref}...HEAD` shows it.")
    return work, [*out, "", *_merge(conn, root, cfg, plan_id, t, role)]


def _merge(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], plan_id: str, t: dict[str, Any], role: str) -> list[str]:
    """Why the work does not fit on the plan branch, and whose changes it meets there."""
    why = landing.problem(conn, plan_id, t["task_id"])
    if why is None:
        return []
    out = ["## Merge", ""]
    if role == "merge":
        out += ["This task is finished and was accepted, but it does not fit together with work that landed on the plan branch "
                "after it started. Your job is only to make both work together; do not redo or extend the task.", ""]
    files = why.get("files") or []
    if why["reason"] == worktree.CONFLICT:
        out += ["The plan branch is being merged into your branch, with conflicts in: " + ", ".join(f"`{f}`" for f in files)
                + ". Resolve them first: keep what both sides want, and leave no `<<<<<<<` or `>>>>>>>` line. The harness "
                "commits the merge.", ""]
    else:
        out += ["The plan branch is merged into your branch without conflicts, but then these checks fail:", ""]
        for x in why["failed"]:
            out += [f"### {x['check']}", "", "```", x["output"], "```", ""]
    limit = cfg["git"]["list_max"]
    others = []
    for o in landing.landed_since(conn, root, cfg, plan_id, t["task_id"]):
        changed = sorted(landing.files_of(root, cfg, o["landed_sha"]))
        both = [f for f in changed if f in files] or changed
        others.append(f"- {o['task_id']} {o['title']}: " + ", ".join(f"`{f}`" for f in both[:limit])
                      + (" ..." if len(both) > limit else "") + f" (`git show {o['landed_sha'][:12]}`)")
    if others:
        out += ["What landed meanwhile; keep the intent of these tasks too:", *others, ""]
    if role == "merge":
        out += [f"`harness check {t['task_id']}` also runs the checks of those tasks: all of them must pass.", ""]
    return out


def text(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], plan_id: str, t: dict[str, Any], role: str) -> str:
    card = json.loads(t["card_json"])
    work, where = _work_folder(conn, root, cfg, plan_id, t, role)
    lines = [f"# {t['task_id']} {t['title']} ({role}, attempt {t['attempt']})", "", *_card(t, card, role), *where]
    if role == "review":
        lines += _review(conn, root, plan_id, t)
    lines.append(ctx.section(root, cfg, card.get("context"), work))
    if role == "work":
        lines += _notes(conn, plan_id, t)
    return "\n".join(lines).rstrip() + "\n"
