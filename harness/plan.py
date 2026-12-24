"""Plan validation (JSON Schema + semantic rules), revisions, approval and export (FR-PLAN-*, INTEGRATION §4)."""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from datetime import UTC, datetime
from importlib import resources
from pathlib import Path
from typing import Any

from . import checks, db
from . import platform as plat

PROPOSED, APPROVED, REJECTED, SUPERSEDED = "proposed", "approved", "rejected", "superseded"
TERMINAL_TASK = ("done", "abandoned")


def load_schema() -> dict[str, Any]:
    try:
        text = resources.files("harness").joinpath("schemas", "plan.schema.json").read_text(encoding="utf-8")
    except (FileNotFoundError, OSError):
        text = (Path(__file__).resolve().parent.parent / "schemas" / "plan.schema.json").read_text(encoding="utf-8")
    return json.loads(text)


def _problem(path: str, problem: str, fix: str) -> dict[str, str]:
    return {"path": path, "problem": problem, "fix": fix}


def _json_path(parts: Any) -> str:
    out = "plan"
    for p in parts:
        out += f"[{p}]" if isinstance(p, int) else f".{p}"
    return out


def _legacy_context_error(err: Any, plan: Any, legacy: set[str]) -> bool:
    """A done task stored before v0.11 has no `context` and its card cannot change (D-129): not an error."""
    path = list(err.absolute_path)
    if err.validator != "required" or "'context'" not in err.message or len(path) != 2 or path[0] != "tasks":
        return False
    try:
        return plan["tasks"][path[1]].get("id") in legacy
    except (KeyError, IndexError, TypeError, AttributeError):
        return False


def validate(plan: Any, cfg: dict[str, Any], root: Path, legacy: set[str] | None = None) -> list[dict[str, str]]:
    """Every problem found, one entry each, with an actionable fix.

    `legacy`: ids of done tasks whose stored card has no `context` (plans from before v0.11).
    """
    import jsonschema  # local import keeps hook start-up fast

    from . import context as ctx

    problems: list[dict[str, str]] = []
    validator = jsonschema.Draft202012Validator(load_schema())
    for err in sorted(validator.iter_errors(plan), key=lambda e: list(e.absolute_path)):
        if legacy and _legacy_context_error(err, plan, legacy):
            continue
        problems.append(_problem(_json_path(err.absolute_path), err.message, _schema_fix(err)))
    if not isinstance(plan, dict) or not isinstance(plan.get("tasks"), list):
        return problems

    tasks = [t for t in plan["tasks"] if isinstance(t, dict)]
    ids = [t.get("id") for t in tasks]
    seen: set[Any] = set()
    for i, tid in enumerate(ids):
        if tid in seen:
            problems.append(_problem(f"plan.tasks[{i}].id", f"duplicate task id {tid}", "give every task a unique id T-xxx"))
        seen.add(tid)

    idset = set(ids)
    agents_dir = root / ".claude" / "agents"
    allowlist = cfg["checks"]["allowlist"]
    protect = cfg["protect"]["paths"]
    files_of = {x.get("id"): x.get("files") or [] for x in tasks}
    for i, t in enumerate(tasks):
        for dep in t.get("depends_on", []) or []:
            if dep not in idset:
                problems.append(_problem(f"plan.tasks[{i}].depends_on", f"unknown dependency {dep}",
                                         f"use an existing task id or remove {dep}"))
            if dep == t.get("id"):
                problems.append(_problem(f"plan.tasks[{i}].depends_on", "task depends on itself", "remove the self-dependency"))
        for j, cmd in enumerate(t.get("checks", []) or []):
            if not isinstance(cmd, str):
                continue
            why = checks.check_problem(cmd, allowlist)
            if why:
                problems.append(_problem(f"plan.tasks[{i}].checks[{j}]", f"check {cmd!r} {why}",
                                         "use a single command that starts with one of: " + ", ".join(allowlist)))
        for j, f in enumerate(t.get("files", []) or []):
            if isinstance(f, str) and plat.matches_any(f, protect):
                problems.append(_problem(f"plan.tasks[{i}].files[{j}]", f"{f} is a protected path",
                                         "agents never edit README.md, docs/**, harness.toml, .mcp.json or .claude/**; "
                                         "propose doc changes in reports/ instead"))
        entries = t.get("context")
        if isinstance(entries, list):
            max_entries = cfg["dispatch"]["context_max_entries"]
            if len(entries) > max_entries:
                problems.append(_problem(f"plan.tasks[{i}].context", f"{len(entries)} context entries, limit "
                                         f"{max_entries} (dispatch.context_max_entries)",
                                         "keep the doc sections and files the worker must read first"))
            dep_files = {f for d in (t.get("depends_on") or []) for f in files_of.get(d, []) if isinstance(f, str)}
            for j, why, fix in ctx.problems(entries, root, cfg, dep_files):
                problems.append(_problem(f"plan.tasks[{i}].context[{j}]", why, fix))
        agent = t.get("agent")
        allowed_agents = load_schema()["properties"]["tasks"]["items"]["properties"]["agent"]["enum"]
        if agent in allowed_agents and not (agents_dir / f"{agent}.md").is_file():
            problems.append(_problem(f"plan.tasks[{i}].agent", f"agent {agent!r} has no definition in .claude/agents/",
                                     "use an installed agent (implementer or tester), or ask the owner to run harness init"))

    cycle = find_cycle({t.get("id"): list(t.get("depends_on", []) or []) for t in tasks if t.get("id")})
    if cycle:
        problems.append(_problem("plan.tasks", "dependency cycle: " + " -> ".join(cycle),
                                 "remove one dependency in the cycle so tasks can run in order"))
    return problems


def _schema_fix(err: Any) -> str:
    v = err.validator
    if v == "required":
        return "add the missing field"
    if v == "additionalProperties":
        return "remove fields that the plan schema does not define"
    if v == "pattern":
        return f"match the pattern {err.validator_value}"
    if v == "enum":
        return f"use one of {err.validator_value}"
    if v in ("minLength", "maxLength", "minItems", "maxItems"):
        return f"respect {v} = {err.validator_value}"
    if v == "type":
        return f"use type {err.validator_value}"
    return "follow schemas/plan.schema.json"


def find_cycle(graph: dict[Any, list[Any]]) -> list[Any] | None:
    WHITE, GREY, BLACK = 0, 1, 2
    color = {n: WHITE for n in graph}
    stack: list[Any] = []

    def visit(n: Any) -> list[Any] | None:
        color[n] = GREY
        stack.append(n)
        for m in graph.get(n, []):
            if m not in color:
                continue
            if color[m] == GREY:
                return stack[stack.index(m):] + [m]
            if color[m] == WHITE:
                found = visit(m)
                if found:
                    return found
        stack.pop()
        color[n] = BLACK
        return None

    for n in list(graph):
        if color[n] == WHITE:
            found = visit(n)
            if found:
                return found
    return None


def _longest_chain(deps: dict[str, list[str]]) -> list[str]:
    """The longest `depends_on` chain, first task first. `deps` has no cycle (validated before)."""
    best: dict[str, list[str]] = {}

    def chain(tid: str) -> list[str]:
        if tid not in best:
            best[tid] = max((chain(d) for d in deps[tid] if d in deps), key=len, default=[]) + [tid]
        return best[tid]

    return max((chain(t) for t in deps), key=len, default=[])


def advice(plan: dict[str, Any], cfg: dict[str, Any], done: set[str]) -> list[str]:
    """What keeps the open tasks of a valid plan from running side by side, or makes each one slow. Never an error:
    sometimes the docs need it that way."""
    p = cfg["plan"]
    limit, top = p["shared_warn_tasks"], p["advice_max_items"]
    todo = [t for t in plan["tasks"] if t["id"] not in done]

    def shared(key: str) -> str:
        n = Counter(x for t in todo for x in set(t.get(key) or []))
        hot = [(x, c) for x, c in sorted(n.items(), key=lambda kv: (-kv[1], kv[0])) if c > limit]
        return ", ".join(f"{x} ({c} tasks)" for x, c in hot[:top]) + (f" and {len(hot) - top} more" if len(hot) > top else "")

    out = []
    files = shared("files")
    if files:
        out.append(f"files written by many tasks: {files}. Tasks that share a file never run at the same time: give each "
                   "task a file of its own, or let one later task write the shared file")
    chain = _longest_chain({t["id"]: list(t.get("depends_on") or []) for t in todo})
    if len(chain) > limit and len(chain) > p["chain_warn_share"] * len(todo):
        out.append(f"{len(chain)} of {len(todo)} open tasks form one dependency chain ({chain[0]} ... {chain[-1]}), so they "
                   "run one after another: keep only the depends_on a task cannot start without")
    cmds = shared("checks")
    if cmds:
        out.append(f"the same check on many tasks: {cmds}. Give each task checks for its own files and run the full "
                   "command once, in a last task that depends on the others")
    return out


# ---------------------------------------------------------------- revisions


def current_plan_id(conn: sqlite3.Connection) -> str | None:
    r = db.one(conn, "SELECT plan_id FROM plans WHERE revision = 1 ORDER BY created_at DESC, plan_id DESC LIMIT 1")
    return r["plan_id"] if r else None


def latest_revision(conn: sqlite3.Connection, plan_id: str) -> dict[str, Any] | None:
    return db.one(conn, "SELECT * FROM plans WHERE plan_id = ? ORDER BY revision DESC LIMIT 1", (plan_id,))


def approved_revision(conn: sqlite3.Connection, plan_id: str) -> dict[str, Any] | None:
    return db.one(conn, "SELECT * FROM plans WHERE plan_id = ? AND status = ? ORDER BY revision DESC LIMIT 1",
                  (plan_id, APPROVED))


def get_revision(conn: sqlite3.Connection, plan_id: str, revision: int | None = None) -> dict[str, Any] | None:
    if revision is None:
        return latest_revision(conn, plan_id)
    return db.one(conn, "SELECT * FROM plans WHERE plan_id = ? AND revision = ?", (plan_id, revision))


def plan_open(conn: sqlite3.Connection, plan_id: str) -> bool:
    """A plan stays open (new submissions become revisions) until every task is done or abandoned and, on a branch of its
    own, the final checks did not fail (D-143)."""
    return tasks_open(conn, plan_id) or db.one(conn, "SELECT 1 AS x FROM plan_branches WHERE plan_id=? AND final_passed=0"
                                                     " AND closed_at IS NULL", (plan_id,)) is not None


def tasks_open(conn: sqlite3.Connection, plan_id: str) -> bool:
    """Something of the plan is still to be done or decided."""
    rev = latest_revision(conn, plan_id)
    if rev is None:
        return False
    if rev["status"] in (PROPOSED, REJECTED):
        return True
    open_tasks = db.one(conn, "SELECT COUNT(*) AS n FROM tasks WHERE plan_id = ? AND status NOT IN ('done','abandoned')",
                        (plan_id,))
    return bool(open_tasks and open_tasks["n"] > 0)


def new_plan_id(conn: sqlite3.Connection) -> str:
    day = datetime.now(UTC).strftime("%Y%m%d")
    n = db.one(conn, "SELECT COUNT(DISTINCT plan_id) AS n FROM plans WHERE plan_id LIKE ?", (f"P-{day}-%",))
    return f"P-{day}-{(n['n'] if n else 0) + 1:02d}"


CHANGE_KEYS = ("goal", "source_docs", "milestone", "owner_notes", "upsert", "remove")


def apply_changes(base: dict[str, Any], changes: Any) -> tuple[dict[str, Any] | None, list[dict[str, str]]]:
    """The plan that results from applying a delta to `base` (the latest revision), or the problems found.

    `changes`: `upsert` (full task cards: an existing id is replaced in place, a new id is appended), `remove`
    (task ids), and optionally `goal`, `source_docs`, `milestone`, `owner_notes`. `owner_notes` belong to one
    revision, so they are not carried over from the base. The result is then validated like a full plan."""
    if not isinstance(changes, dict):
        return None, [_problem("changes", "changes must be an object", "send {upsert: [cards], remove: [ids]}")]
    problems = [_problem(f"changes.{k}", f"unknown key {k!r}", "use only: " + ", ".join(CHANGE_KEYS))
                for k in changes if k not in CHANGE_KEYS]
    upsert, remove = changes.get("upsert") or [], changes.get("remove") or []
    if not isinstance(upsert, list) or not all(isinstance(t, dict) and isinstance(t.get("id"), str) for t in upsert):
        problems.append(_problem("changes.upsert", "upsert must be a list of full task cards with an id",
                                 "send each new or changed task as its whole card"))
        upsert = []
    if not isinstance(remove, list) or not all(isinstance(x, str) for x in remove):
        problems.append(_problem("changes.remove", "remove must be a list of task ids", "send ids such as T-004"))
        remove = []
    if not upsert and not remove and not any(k in changes for k in ("goal", "source_docs", "milestone")):
        problems.append(_problem("changes", "no change given", "add upsert, remove or a top-level field"))
    tasks = [dict(t) for t in base.get("tasks", [])]
    ids = [t.get("id") for t in tasks]
    up_ids = [t["id"] for t in upsert]
    for tid in sorted({x for x in up_ids if up_ids.count(x) > 1}):
        problems.append(_problem("changes.upsert", f"{tid} appears more than once", f"send {tid} once"))
    for tid in remove:
        if tid not in ids:
            problems.append(_problem("changes.remove", f"{tid} is not in the current revision", f"drop {tid} from remove"))
        if tid in up_ids:
            problems.append(_problem("changes.remove", f"{tid} is both removed and upserted", f"keep {tid} in one list"))
    if problems:
        return None, problems
    by_id = {t["id"]: t for t in upsert}
    out = [by_id.pop(t["id"], t) for t in tasks if t.get("id") not in remove]
    out += [t for t in upsert if t["id"] in by_id]  # new ids, in the order sent
    plan = {k: v for k, v in base.items() if k not in ("tasks", "owner_notes")}
    for k in ("goal", "source_docs", "milestone", "owner_notes"):
        if k in changes:
            plan[k] = changes[k]
    plan["tasks"] = out
    return plan, []


def task_changes(old: dict[str, Any] | None, new: dict[str, Any]) -> dict[str, list[str]]:
    """Task ids of `new` grouped against `old`: added, changed, unchanged, and removed (ids only in `old`).
    With no `old` (nothing approved yet) every task is added."""
    o = {t["id"]: t for t in (old or {}).get("tasks", [])}
    out: dict[str, list[str]] = {"added": [], "changed": [], "unchanged": [], "removed": []}
    for t in new.get("tasks", []):
        if t["id"] not in o:
            out["added"].append(t["id"])
        elif _card_key(o[t["id"]]) != _card_key(t):
            out["changed"].append(t["id"])
        else:
            out["unchanged"].append(t["id"])
    new_ids = {t["id"] for t in new.get("tasks", [])}
    out["removed"] = [tid for tid in o if tid not in new_ids]
    return out


def submit_changes(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], changes: Any) -> dict[str, Any]:
    """A new revision made of only what changes against the latest revision of the open plan."""
    current = current_plan_id(conn)
    base = latest_revision(conn, current) if current and plan_open(conn, current) else None
    if base is None:
        return {"error": {"code": "no_open_plan", "message": "there is no open plan to change",
                          "details": [_problem("changes", "no open plan", "submit a full plan instead")]}}
    plan_obj, problems = apply_changes(json.loads(base["plan_json"]), changes)
    if problems or plan_obj is None:
        return {"error": {"code": "invalid_changes", "message": f"{len(problems)} problem(s); fix each and resubmit",
                          "details": problems}}
    out = submit(conn, root, cfg, plan_obj)
    if "error" not in out:
        out["based_on_revision"] = base["revision"]
    return out


def _base_of(conn: sqlite3.Connection) -> str:
    """The latest revision of the current plan, as text: a draft counts only while this stays the same."""
    current = current_plan_id(conn)
    rev = latest_revision(conn, current) if current else None
    return f"{current} r{rev['revision']}" if rev else ""


def _keep_draft(conn: sqlite3.Connection, plan_obj: Any, new_plan: bool) -> int | None:
    """Store a refused plan; None when its tasks are too malformed to be changed one by one."""
    tasks = plan_obj.get("tasks") if isinstance(plan_obj, dict) else None
    if not isinstance(tasks, list) or not all(isinstance(t, dict) and isinstance(t.get("id"), str) for t in tasks):
        return None
    if len({t["id"] for t in tasks}) != len(tasks):
        return None
    with db.tx(conn):
        conn.execute("DELETE FROM plan_drafts")  # one planner works at a time: only the latest counts
        cur = conn.execute("INSERT INTO plan_drafts(base, new_plan, plan_json, ts) VALUES (?,?,?,?)",
                           (_base_of(conn), int(new_plan), json.dumps(plan_obj), db.now()))
    return cur.lastrowid


def submit_draft(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], draft: Any, changes: Any) -> dict[str, Any]:
    """A refused submission again, with only the fixes sent."""
    row = db.one(conn, "SELECT * FROM plan_drafts WHERE id = ?", (draft,)) if isinstance(draft, int) else None
    if row is None or row["base"] != _base_of(conn):
        return {"error": {"code": "unknown_draft", "message": f"draft {draft!r} is not the latest refused submission",
                          "details": [_problem("draft", "replaced, already accepted, or the plan changed since",
                                               "use the draft id of the last error, or send the plan or changes again")]}}
    base = json.loads(row["plan_json"])
    plan_obj, problems = apply_changes(base, changes)
    if problems or plan_obj is None:
        return {"error": {"code": "invalid_changes", "message": f"{len(problems)} problem(s); fix each and resubmit",
                          "details": problems, "draft": draft}}
    if "owner_notes" in base:
        plan_obj.setdefault("owner_notes", base["owner_notes"])
    return submit(conn, root, cfg, plan_obj, new_plan=bool(row["new_plan"]))


def submit(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], plan_obj: Any, new_plan: bool = False) -> dict[str, Any]:
    current = current_plan_id(conn)
    if new_plan and current and plan_open(conn, current):
        # one active plan (D-118): a second plan would split budget share, statuses and approvals
        return {"error": {"code": "plan_open",
                          "message": f"plan {current} still has open tasks or failed final checks; new_plan=true is refused",
                          "details": [_problem("new_plan", f"{current} is not finished",
                                               "submit without new_plan to revise it, or abandon the open tasks "
                                               "with decide_task first")]}}
    plan_id = None if new_plan else current
    if plan_id and not plan_open(conn, plan_id):
        plan_id = None
    legacy = {r["task_id"] for r in db.rows(conn, "SELECT task_id, card_json FROM tasks WHERE plan_id = ? AND "
                                                  "status = 'done'", (plan_id,))
              if "context" not in json.loads(r["card_json"])} if plan_id else set()
    problems = validate(plan_obj, cfg, root, legacy)
    if plan_id and not problems:
        # done tasks are frozen (INTEGRATION §3 submit_plan rules)
        done = {r["task_id"]: json.loads(r["card_json"]) for r in
                db.rows(conn, "SELECT task_id, card_json FROM tasks WHERE plan_id = ? AND status = 'done'", (plan_id,))}
        new_cards = {t["id"]: t for t in plan_obj["tasks"]}
        for tid, card in done.items():
            if tid not in new_cards:
                problems.append(_problem("plan.tasks", f"{tid} is done and cannot be removed", f"keep {tid} unchanged"))
            elif _card_key(new_cards[tid]) != _card_key(card):
                problems.append(_problem("plan.tasks", f"{tid} is done and its card cannot change", f"restore {tid}'s card"))
    if problems:
        draft = _keep_draft(conn, plan_obj, new_plan)
        how = (f"; the rest is kept: send only the fixes with submit_plan(changes={{...}}, draft={draft})" if draft
               else " and resubmit")
        return {"error": {"code": "invalid_plan", "message": f"{len(problems)} problem(s); fix each{how}",
                          "details": problems, **({"draft": draft} if draft else {})}}
    with db.tx(conn):
        conn.execute("DELETE FROM plan_drafts")
        if plan_id is None:
            plan_id = new_plan_id(conn)
            revision = 1
        else:
            last = latest_revision(conn, plan_id)
            revision = (last["revision"] if last else 0) + 1
            # an older proposed revision is replaced by the newer one
            conn.execute("UPDATE plans SET status = ?, decided_at = ? WHERE plan_id = ? AND status = ?",
                         (SUPERSEDED, db.now(), plan_id, PROPOSED))
        conn.execute(
            "INSERT INTO plans(plan_id, revision, created_at, goal, plan_json, status) VALUES (?,?,?,?,?,?)",
            (plan_id, revision, db.now(), plan_obj["goal"], json.dumps(plan_obj), PROPOSED),
        )
    export(conn, root)
    closed = {r["task_id"] for r in db.rows(conn, "SELECT task_id FROM tasks WHERE plan_id = ? AND status IN ('done',"
                                                  "'abandoned')", (plan_id,))}
    tips = advice(plan_obj, cfg, closed)
    return {
        "plan_id": plan_id,
        "revision": revision,
        "status": PROPOSED,
        "task_count": len(plan_obj["tasks"]),
        **({"advice": tips} if tips else {}),
        "next": f"tell the owner the plan is ready for review on the dashboard (or harness plan approve {plan_id}), "
                "then end your turn",
    }


def _card_key(card: dict[str, Any]) -> str:
    c = dict(card)
    c.setdefault("review", "auto")
    return json.dumps(c, sort_keys=True)


WHERE = {"dashboard": "on the dashboard", "cli": "with harness plan in the terminal"}


def decision_body(plan_id: str, revision: int, action: str, reason: str = "", via: str = "dashboard") -> str:
    """Body of the `plan_decided` owner message (D-126; the CLI adds it too, D-127)."""
    where = WHERE.get(via, via)
    if action == "approve":
        return (f"The owner approved plan {plan_id} revision {revision} {where}. Call get_status and start "
                "the work.")
    return (f"The owner rejected plan {plan_id} revision {revision} {where}. Re-dispatch the planner "
            f"(MODE: replan) with this reason:\n{reason}")


def _notify(conn: sqlite3.Connection, plan_id: str, revision: int, body: str) -> int:
    """One `plan_decided` owner message for the orchestrator, inside the decision's transaction (D-126)."""
    from . import owner

    return owner.add_to_orchestrator(conn, "plan_decided", body, plan_id=plan_id, revision=revision)


def approve(conn: sqlite3.Connection, root: Path, plan_id: str, via: str = "cli") -> dict[str, Any]:
    """Owner approval; `via` (cli | dashboard) is stored in plans.decided_via (D-125). Both channels add the
    `plan_decided` message for the orchestrator in the same transaction (D-126, D-127)."""
    rev = latest_revision(conn, plan_id)
    if rev is None:
        raise ValueError(f"unknown plan {plan_id}")
    if rev["status"] != PROPOSED:
        raise ValueError(f"{plan_id} revision {rev['revision']} is {rev['status']}, not proposed")
    plan_obj = json.loads(rev["plan_json"])
    with db.tx(conn):
        conn.execute("UPDATE plans SET status = ?, decided_at = ? WHERE plan_id = ? AND status = ?",
                     (SUPERSEDED, db.now(), plan_id, APPROVED))
        conn.execute("UPDATE plans SET status = ?, decided_at = ?, decided_via = ? WHERE plan_id = ? AND revision = ?",
                     (APPROVED, db.now(), via, plan_id, rev["revision"]))
        _sync_tasks(conn, plan_id, rev["revision"], plan_obj)
        mid = _notify(conn, plan_id, rev["revision"], decision_body(plan_id, rev["revision"], "approve", via=via))
    export(conn, root)
    return {"plan_id": plan_id, "revision": rev["revision"], "status": APPROVED, "message_id": mid}


def _sync_tasks(conn: sqlite3.Connection, plan_id: str, revision: int, plan_obj: dict[str, Any]) -> None:
    existing = {r["task_id"]: r for r in db.rows(conn, "SELECT * FROM tasks WHERE plan_id = ?", (plan_id,))}
    new_ids = set()
    ts = db.now()
    for t in plan_obj["tasks"]:
        card = dict(t)
        card.setdefault("review", "auto")
        new_ids.add(t["id"])
        old = existing.get(t["id"])
        if old is None:
            conn.execute(
                "INSERT INTO tasks(task_id, plan_id, revision, title, agent, card_json, status, attempt, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (t["id"], plan_id, revision, t["title"], t["agent"], json.dumps(card), "pending", 1, ts),
            )
        elif old["status"] == "done":
            conn.execute("UPDATE tasks SET revision = ? WHERE plan_id = ? AND task_id = ?", (revision, plan_id, t["id"]))
        else:
            changed = _card_key(json.loads(old["card_json"])) != _card_key(card)
            status = "pending" if changed or old["status"] in ("needs_refinement",) else old["status"]
            conn.execute(
                "UPDATE tasks SET revision = ?, title = ?, agent = ?, card_json = ?, status = ?, updated_at = ?"
                " WHERE plan_id = ? AND task_id = ?",
                (revision, t["title"], t["agent"], json.dumps(card), status, ts, plan_id, t["id"]),
            )
    for tid, old in existing.items():
        if tid not in new_ids and old["status"] not in TERMINAL_TASK:
            conn.execute("UPDATE tasks SET status = 'abandoned', updated_at = ? WHERE plan_id = ? AND task_id = ?",
                         (ts, plan_id, tid))
            conn.execute("INSERT INTO decisions(plan_id, task_id, attempt, action, reason, ts) VALUES (?,?,?,?,?,?)",
                         (plan_id, tid, old["attempt"], "abandon", f"removed in revision {revision}", ts))


def reject(conn: sqlite3.Connection, root: Path, plan_id: str, reason: str, via: str = "cli") -> dict[str, Any]:
    """Owner rejection; adds the `plan_decided` message in the same transaction, whichever channel (D-127)."""
    rev = latest_revision(conn, plan_id)
    if rev is None:
        raise ValueError(f"unknown plan {plan_id}")
    if rev["status"] != PROPOSED:
        raise ValueError(f"{plan_id} revision {rev['revision']} is {rev['status']}, not proposed")
    if not reason.strip():
        raise ValueError("a reason is required")
    with db.tx(conn):
        conn.execute("UPDATE plans SET status = ?, decided_at = ?, reject_reason = ?, decided_via = ?"
                     " WHERE plan_id = ? AND revision = ?", (REJECTED, db.now(), reason, via, plan_id, rev["revision"]))
        mid = _notify(conn, plan_id, rev["revision"],
                      decision_body(plan_id, rev["revision"], "reject", reason, via=via))
    export(conn, root)
    return {"plan_id": plan_id, "revision": rev["revision"], "status": REJECTED, "reason": reason,
            "message_id": mid}


def diff(old: dict[str, Any] | None, new: dict[str, Any]) -> list[str]:
    """Human-readable differences between two plan objects."""
    if old is None:
        return ["(no approved revision to compare with: everything is new)"]
    out = []
    if old.get("goal") != new.get("goal"):
        out.append(f"~ goal: {old.get('goal')!r} -> {new.get('goal')!r}")
    o = {t["id"]: t for t in old.get("tasks", [])}
    n = {t["id"]: t for t in new.get("tasks", [])}
    for tid in sorted(set(o) | set(n)):
        if tid not in n:
            out.append(f"- {tid} {o[tid]['title']}")
        elif tid not in o:
            out.append(f"+ {tid} {n[tid]['title']}")
        else:
            for key in sorted(set(o[tid]) | set(n[tid])):
                if o[tid].get(key) != n[tid].get(key):
                    out.append(f"~ {tid}.{key}: {json.dumps(o[tid].get(key))} -> {json.dumps(n[tid].get(key))}")
    return out or ["(no changes)"]


def export(conn: sqlite3.Connection, root: Path) -> None:
    """Write .harness/plan.json for humans (FR-PLAN-3). The database stays the source of truth."""
    pid = current_plan_id(conn)
    if not pid:
        return
    revs = db.rows(conn, "SELECT plan_id, revision, status, created_at, decided_at, reject_reason, plan_json FROM plans"
                         " WHERE plan_id = ? ORDER BY revision", (pid,))
    tasks = db.rows(conn, "SELECT task_id, title, agent, status, attempt, revision FROM tasks WHERE plan_id = ?"
                          " ORDER BY task_id", (pid,))
    out = {
        "plan_id": pid,
        "revisions": [{k: v for k, v in r.items() if k != "plan_json"} for r in revs],
        "latest": json.loads(revs[-1]["plan_json"]) if revs else None,
        "tasks": tasks,
    }
    path = root / ".harness" / "plan.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(out, indent=2), encoding="utf-8")
