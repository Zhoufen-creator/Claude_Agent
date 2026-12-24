"""Read-only queries behind the dashboard pages (FR-DASH-1..5)."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from .. import checks, db, finish, landing, owner, status
from .. import plan as planmod
from ..config import TIERS


def overview(conn: sqlite3.Connection, cfg: dict[str, Any]) -> dict[str, Any]:
    s = status.get_status(conn, cfg)
    snaps = db.rows(conn, "SELECT ts, five_hour_pct, seven_day_pct FROM usage_snapshots ORDER BY id DESC LIMIT 60")
    snaps.reverse()
    counts = s.get("counts", {}) if s.get("plan") else {}
    total = sum(counts.values())
    alerts = db.rows(conn, "SELECT ts, level, kind, task_id, message FROM alerts ORDER BY id DESC LIMIT 15")
    denied = db.one(conn, "SELECT COUNT(*) AS n FROM alerts WHERE kind='dispatch_denied'")
    return {"s": s, "snaps": snaps, "done": counts.get("done", 0), "total": total, "alerts": alerts,
            "denied": denied["n"] if denied else 0, "sparkline": sparkline([x["five_hour_pct"] for x in snaps]),
            "sparkline_week": sparkline([x["seven_day_pct"] for x in snaps])}


def sparkline(values: list[float | None], width: int = 160, height: int = 28) -> str:
    pts = [v for v in values if v is not None]
    if len(pts) < 2:
        return ""
    step = width / (len(pts) - 1)
    coords = " ".join(f"{i * step:.1f},{height - (v / 100) * height:.1f}" for i, v in enumerate(pts))
    return coords


def tasks(conn: sqlite3.Connection, cfg: dict[str, Any]) -> dict[str, Any]:
    pid = planmod.current_plan_id(conn)
    if not pid:
        return {"plan": None, "tasks": []}
    rev = planmod.latest_revision(conn, pid)
    out: list[dict[str, Any]] = []
    rows = status.tasks(conn, pid)
    by_id = {t["task_id"]: t for t in rows}
    for t in rows:
        d = status.last_decision(conn, pid, t["task_id"])
        run = status.last_run(conn, pid, t["task_id"], "work", t["attempt"])
        st = t["effective_status"]
        ck = checks_of(conn, run)
        rv = status.review_verdict(conn, pid, t["task_id"], t["attempt"])
        out.append({
            "id": t["task_id"], "title": t["title"], "status": st, "agent": t["agent"],
            "attempt": t["attempt"], "decision": d, "checks": ck, "review": rv, "column": COLUMN_OF.get(st, "abandoned"),
            "story": story(st, waiting_for(json.loads(t["card_json"]), by_id), ck, rv["verdict"] if rv else None),
        })
    order = [("attention", "Needs attention"), ("progress", "In progress"), ("ready", "Ready to start"),
             ("waiting", "Waiting"), ("done", "Done"), ("abandoned", "Dropped")]
    groups = [{"key": k, "title": title, "tasks": [t for t in out if t["column"] == k]} for k, title in order]
    return {"plan": rev, "tasks": out, "groups": [g for g in groups if g["tasks"]]}


def task_detail(conn: sqlite3.Connection, cfg: dict[str, Any], task_id: str) -> dict[str, Any] | None:
    pid = planmod.current_plan_id(conn)
    if not pid:
        return None
    t = status.task(conn, pid, task_id)
    if t is None:
        return None
    decisions = db.rows(conn, "SELECT * FROM routing_decisions WHERE plan_id=? AND task_id=? ORDER BY id", (pid, task_id))
    for d in decisions:
        d["jev"] = json.loads(d["jev_answers_json"]) if d["jev_answers_json"] else None
    runs = db.rows(conn, "SELECT * FROM runs WHERE plan_id=? AND task_id=? ORDER BY id", (pid, task_id))
    for r in runs:
        evs = db.rows(conn, "SELECT * FROM evals WHERE run_id=? ORDER BY id", (r["id"],))
        for e in evs:
            e["details"] = json.loads(e["details_json"]) if e["details_json"] else {}
        r["checks"] = [e for e in evs if e["kind"] == "check"]
        r["review"] = [e for e in evs if e["kind"] == "review"]
    decs = db.rows(conn, "SELECT * FROM decisions WHERE plan_id=? AND task_id=? ORDER BY id", (pid, task_id))
    return {"task": t, "card": json.loads(t["card_json"]), "decisions": decisions, "runs": runs, "orch": decs}


def activity(conn: sqlite3.Connection, cfg: dict[str, Any]) -> list[dict[str, Any]]:
    return db.rows(conn, "SELECT id, ts, session_id, agent_id, agent_type, hook_event, tool_name, task_id FROM events"
                         " ORDER BY id DESC LIMIT ?", (cfg["dashboard"]["activity_limit"],))


def analytics(conn: sqlite3.Connection, cfg: dict[str, Any]) -> dict[str, Any]:
    pricing = cfg.get("pricing", {})
    tiers = []
    for tier in TIERS:
        runs = db.rows(conn, "SELECT r.*, d.computed_model FROM runs r LEFT JOIN routing_decisions d ON d.id = r.decision_id"
                             " WHERE r.role='work' AND r.model=?", (tier,))
        if not runs:
            tiers.append({"tier": tier, "tasks": 0, "runs": 0})
            continue
        task_ids = {(r["plan_id"], r["task_id"]) for r in runs}
        first = [r for r in runs if r["attempt"] == 1]
        first_decided = []
        for r in first:
            dec = db.one(conn, "SELECT action FROM decisions WHERE plan_id=? AND task_id=? AND attempt=1 ORDER BY id DESC LIMIT 1",
                         (r["plan_id"], r["task_id"]))
            if dec and dec["action"] in ("accept", "retry", "abandon", "refine"):
                first_decided.append(dec["action"] == "accept")
        tokens = [(r["input_tokens"] or 0) + (r["output_tokens"] or 0) + (r["cache_write_tokens"] or 0) for r in runs]
        p = pricing.get(tier, {})
        cost = sum(((r["input_tokens"] or 0) + (r["cache_write_tokens"] or 0)) * p.get("input", 0)
                   + (r["output_tokens"] or 0) * p.get("output", 0)
                   + (r["cache_read_tokens"] or 0) * p.get("cache_read", 0) for r in runs) / 1_000_000
        tiers.append({
            "tier": tier, "tasks": len(task_ids), "runs": len(runs),
            "first_pass_rate": (sum(first_decided) / len(first_decided)) if first_decided else None,
            "first_decided": len(first_decided),
            "avg_tokens": sum(tokens) / len(tokens) if tokens else 0,
            "escalations": sum(1 for r in runs if (r["attempt"] or 1) > 1),
            "api_equiv_usd": cost,
        })
    dec = db.one(conn, "SELECT COUNT(*) AS n, SUM(source='fallback') AS fb, SUM(override_reason IS NOT NULL) AS ov,"
                       " SUM(source='refine') AS rf FROM routing_decisions WHERE role='work'")
    dec = dec or {}
    n = dec.get("n") or 0
    return {"tiers": tiers, "decisions": n, "fallback_rate": ((dec.get("fb") or 0) / n) if n else None,
            "overrides": dec.get("ov") or 0, "refinements": dec.get("rf") or 0}


def project_summary(conn: sqlite3.Connection, cfg: dict[str, Any]) -> dict[str, Any]:
    """One row of the all-projects page: plan, progress, running subagents, alerts and last activity."""
    pid = planmod.current_plan_id(conn)
    plan = None
    proposed = 0
    counts: dict[str, int] = {}
    if pid:
        rev = planmod.latest_revision(conn, pid)
        if rev is not None:
            plan = {"plan_id": pid, "revision": rev["revision"], "status": rev["status"], "goal": rev["goal"]}
            proposed = len(json.loads(rev["plan_json"]).get("tasks", []))
        for t in status.tasks(conn, pid):
            counts[t["effective_status"]] = counts.get(t["effective_status"], 0) + 1
    running = len(status.running_runs(conn, cfg))
    last = db.one(conn, "SELECT MAX(ts) AS ts FROM events")
    last_ts = last["ts"] if last else None
    age = db.age_s(last_ts)
    problems = open_alerts(conn, pid)
    alerts = {"warn": [a for a in problems if a["level"] == "warn"], "error": [a for a in problems if a["level"] == "error"]}
    # tasks the plan dropped (abandoned) are not part of the work left: 20 of 20 done, not 20 of 21
    total = sum(n for st, n in counts.items() if st != "abandoned")
    done = counts.get("done", 0)
    final = final_state(conn)
    if running:
        state = "running"
    elif plan and plan["status"] == planmod.PROPOSED:
        state = "awaiting approval"
    elif final["to_merge"]:
        state = "ready to merge"
    elif total and done == total:
        state = "done"
    elif age is not None and age <= cfg["dashboard"]["active_window_s"]:
        state = "active"
    else:
        state = "idle"
    groups: dict[str, int] = {}
    for st, n in counts.items():
        col = COLUMN_OF.get(st, "abandoned")
        groups[col] = groups.get(col, 0) + n
    segments = [{"key": k, "title": title, "n": groups.get(k, 0)} for k, title, _, _ in reversed(COLUMNS)]
    return {"plan": plan, "done": done, "total": total, "counts": counts, "running": running, "state": state,
            "last_event": last_ts, "warn": len(alerts["warn"]), "error": len(alerts["error"]),
            "errors": alerts["error"], "abandoned": counts.get("abandoned", 0),
            "segments": segments, "attention": groups.get("attention", 0), "proposed": proposed,
            **final_state(conn),
            **owner_state(conn, cfg)}


def final_state(conn: sqlite3.Connection) -> dict[str, bool]:
    """Whether a finished plan waits for the owner to merge it, or for a replan because its final checks failed."""
    r = finish.waiting(conn)
    final = finish.result(r) if r else None
    return {"to_merge": bool(final and final["passed"]), "final_failed": bool(final and not final["passed"])}


def open_alerts(conn: sqlite3.Connection, pid: str | None, limit: int | None = None) -> list[dict[str, Any]]:
    """Warnings and errors that still need the owner, newest first. Alerts from before the current plan belong to
    an older plan, and an alert on a task that is done, abandoned or not in the current plan is history: both
    stay on the Activity page but are not counted as open problems."""
    if not pid:
        return []
    first = db.one(conn, "SELECT MIN(created_at) AS ts FROM plans WHERE plan_id = ?", (pid,))
    since = (first or {}).get("ts") or ""
    open_ids = {t["task_id"] for t in status.tasks(conn, pid) if t["status"] not in planmod.TERMINAL_TASK}
    out = []
    for a in db.rows(conn, "SELECT id, ts, level, kind, task_id, message FROM alerts WHERE level IN ('warn','error')"
                           " AND ts >= ? ORDER BY id DESC", (since,)):
        if a["task_id"] is None or a["task_id"] in open_ids:
            out.append(a)
            if limit is not None and len(out) >= limit:
                break
    return out


BANNER_TYPES = ("permission_prompt", "elicitation_dialog", "elicitation_url_dialog", "agent_needs_input")  # §10.5


def terminal_banner(conn: sqlite3.Connection) -> dict[str, Any] | None:
    """"Claude Code is waiting for you in the terminal": the newest event of the newest orchestrator session is a
    Notification of a waiting type (§10.5). `idle_prompt` and any later event of that session clear it."""
    s = db.one(conn, "SELECT session_id FROM sessions WHERE agent_type='orchestrator' ORDER BY started_at DESC LIMIT 1")
    if not s:
        return None
    ev = db.one(conn, "SELECT ts, hook_event, payload_json FROM events WHERE session_id=? ORDER BY id DESC LIMIT 1",
                (s["session_id"],))
    if not ev or ev["hook_event"] != "Notification":
        return None
    try:
        p = json.loads(ev["payload_json"] or "{}")
    except ValueError:
        return None
    if p.get("notification_type") not in BANNER_TYPES:
        return None
    return {"ts": ev["ts"], "type": p.get("notification_type"), "message": p.get("message") or ""}


def terminal_waiting(conn: sqlite3.Connection) -> int:
    """Id of the event since which the orchestrator waits for the owner in the terminal, or 0: a prompt on screen, or
    a turn that ended with no subagent running. A question in the terminal shows on the dashboard this way."""
    s = db.one(conn, "SELECT session_id FROM sessions WHERE agent_type='orchestrator' ORDER BY started_at DESC LIMIT 1")
    ev = s and db.one(conn, "SELECT id, hook_event FROM events WHERE session_id=? ORDER BY id DESC LIMIT 1",
                      (s["session_id"],))
    if not s or not ev:
        return 0
    if terminal_banner(conn):
        return int(ev["id"])
    if ev["hook_event"] not in ("Stop", "Notification"):
        return 0
    if db.one(conn, "SELECT id FROM runs WHERE ended_at IS NULL AND outcome IN ('dispatched','running') LIMIT 1"):
        return 0
    stop = db.one(conn, "SELECT MAX(id) AS id FROM events WHERE session_id=? AND hook_event='Stop'", (s["session_id"],))
    return int(stop["id"] or 0) if stop else 0


def owner_state(conn: sqlite3.Connection, cfg: dict[str, Any]) -> dict[str, Any]:
    """Open-question count, terminal banner and recent deliveries (D-126). A project database from before
    schema 3 has no owner_messages table yet: report nothing rather than fail the page."""
    try:
        return {"open_questions": owner.open_count(conn), "banner": terminal_banner(conn),
                "deliveries": owner.deliveries(conn, cfg, cfg["dashboard"]["owner_rows"])}
    except sqlite3.OperationalError:
        return {"open_questions": 0, "banner": None, "deliveries": []}


def latest_usage(conn: sqlite3.Connection) -> dict[str, Any] | None:
    """Pro usage is per account, so the all-projects page shows the newest snapshot from any project."""
    return db.one(conn, "SELECT ts, five_hour_pct, five_hour_resets_at, seven_day_pct, seven_day_resets_at"
                        " FROM usage_snapshots ORDER BY ts DESC LIMIT 1")


def usage_view(u: dict[str, Any] | None) -> dict[str, Any] | None:
    """A reading as the tiles show it: once a window's reset time has passed, its old percentage means nothing."""
    if u is None:
        return None
    now = datetime.now().timestamp()
    out = dict(u)
    for key in ("five_hour", "seven_day"):
        out[f"{key}_over"] = bool(u[f"{key}_resets_at"]) and u[f"{key}_resets_at"] <= now
        if out[f"{key}_over"]:
            out[f"{key}_pct"] = None
    return out


# Board columns: each groups task statuses that need the same kind of attention.
COLUMNS = (
    ("waiting", "Waiting", ("pending",), "on other tasks"),
    ("ready", "Ready", ("ready", "routed"), "can start now"),
    ("progress", "In progress", ("running", "reviewing", "awaiting_decision"), "being worked on or reviewed"),
    ("attention", "Needs attention", ("checks_failed", "merge_failed", "needs_refinement"),
     "failed checks, a failed merge or an unclear card"),
    ("done", "Done", ("done",), ""),
)
STATUS_LABEL = {
    "pending": "waiting", "ready": "ready", "routed": "model chosen", "running": "working", "reviewing": "in review",
    "awaiting_decision": "confirming", "checks_failed": "checks failed", "needs_refinement": "needs refinement",
    "merge_failed": "merge failed", "done": "done", "abandoned": "abandoned",
}
COLUMN_OF = {st: key for key, _, sts, _ in COLUMNS for st in sts}
# what each agent does and what each orchestrator decision means, in the owner's words
JOB = {"implementer": "Coding", "tester": "Testing", "reviewer": "Review", "review": "Review", "planner": "Planning",
       "work": "Work", "merge": "Merge fix"}
DECISION = {"accept": "Task done", "retry": "Sent back for another try", "refine": "Sent back: the card needs more detail",
            "abandon": "Task dropped", "recheck": "Checks run again"}


def without_id(message: str, task_id: str | None) -> str:
    """An alert message without the task id in front: the page shows the task's title next to it."""
    return message.removeprefix(f"{task_id}: ") if task_id else message


CHECK_NAME = {"report_valid": "report format", "docs_unchanged": "protected files changed"}


def checks_of(conn: sqlite3.Connection, run: dict[str, Any] | None) -> dict[str, Any] | None:
    """The run's check results with readable names. `fixing`: some failed but the run is still open, so the harness
    sent them back and the subagent is working on them (ARCHITECTURE §7.4); only a run that ended failed has failed."""
    ck = status.check_summary(conn, run["id"] if run else None)
    if run is None or ck is None:
        return None
    return {"passed": ck["passed"], "failed": [CHECK_NAME.get(n, n) for n in ck["failed"]],
            "fixing": not ck["passed"] and run["ended_at"] is None}


def merge_problem(conn: sqlite3.Connection, plan_id: str, task_id: str) -> str | None:
    """Why the task could not be merged, in one sentence."""
    try:
        why = landing.problem(conn, plan_id, task_id)
    except sqlite3.OperationalError:  # database from before schema 7
        return None
    if why is None:
        return None
    if why["reason"] == "conflict":
        return "Changes the same lines as a task that finished before it: " + ", ".join(why.get("files") or [])
    return "Breaks something together with the tasks finished before it: " + ", ".join(
        CHECK_NAME.get(x["check"], x["check"]) for x in why.get("failed") or [])


def story(st: str, waiting_for: list[str], ck: dict[str, Any] | None, review: str | None, merge: str | None = None) -> str:
    """One plain sentence on where a task stands (`st` is its effective status)."""
    failed = ck["failed"] if ck else []
    if st == "running" and ck and ck["fixing"]:
        return "Fixing before hand-in: " + ", ".join(failed)
    if st == "pending":
        return "Waiting for: " + ", ".join(waiting_for) if waiting_for else "Waiting for other tasks"
    if st == "checks_failed":
        return "Checks failed: " + ", ".join(failed) if failed else "Checks failed"
    if st == "merge_failed":
        return merge or "Could not be merged"
    if st == "done":
        return "Finished, review passed" if review == "pass" else "Finished"
    return {"ready": "Can start any time", "routed": "Model chosen, about to start", "running": "Being worked on now",
            "reviewing": "Being reviewed", "awaiting_decision": "Finished and checked, waiting for the orchestrator to confirm",
            "needs_refinement": "The task card is unclear and needs more detail",
            "abandoned": "Dropped from the plan"}.get(st, st.replace("_", " "))


def waiting_for(card: dict[str, Any], by_id: dict[str, dict[str, Any]]) -> list[str]:
    """Titles of the tasks this one still waits for."""
    return [by_id[i]["title"] if i in by_id else i for i in card.get("depends_on") or []
            if i not in by_id or by_id[i]["status"] != "done"]


def plan_header(conn: sqlite3.Connection) -> dict[str, Any] | None:
    """The current plan as the owner sees it: goal, source docs, who planned it, approval state."""
    pid = planmod.current_plan_id(conn)
    if not pid:
        return None
    rev = planmod.latest_revision(conn, pid)
    if rev is None:
        return None
    body = json.loads(rev["plan_json"])
    planner = db.one(conn, "SELECT model, effort FROM runs WHERE agent_type='planner' AND started_at <= ?"
                           " ORDER BY started_at DESC LIMIT 1", (rev["created_at"],))
    return {"plan_id": pid, "revision": rev["revision"], "status": rev["status"], "goal": rev["goal"],
            "created_at": rev["created_at"], "decided_at": rev["decided_at"], "reject_reason": rev["reject_reason"],
            "source_docs": body.get("source_docs") or [], "planner": planner,
            "proposed": [{"id": t["id"], "title": t["title"], "agent": t["agent"]} for t in body.get("tasks", [])]}


def board(conn: sqlite3.Connection, cfg: dict[str, Any]) -> dict[str, Any]:
    plan = plan_header(conn)
    pid = plan["plan_id"] if plan else None
    cards: list[dict[str, Any]] = []
    if pid:
        live = {r["task_id"]: r for r in status.running_runs(conn, cfg) if r["task_id"]}
        rows = status.tasks(conn, pid)
        by_id = {t["task_id"]: t for t in rows}
        for t in rows:
            card = json.loads(t["card_json"])
            d = status.last_decision(conn, pid, t["task_id"])
            run = status.last_writer_run(conn, pid, t["task_id"], t["attempt"])
            st = t["effective_status"]
            cards.append({
                "id": t["task_id"], "title": t["title"], "agent": t["agent"], "status": st,
                "label": STATUS_LABEL.get(st, st), "column": COLUMN_OF.get(st, "abandoned"),
                "attempt": t["attempt"], "max_attempts": cfg["routing"]["max_attempts"],
                "waiting_for": waiting_for(card, by_id), "criteria": len(card.get("acceptance_criteria") or []),
                "model": d["final_model"] if d else None, "effort": d["final_effort"] if d else None,
                "checks": checks_of(conn, run),
                "review": status.review_verdict(conn, pid, t["task_id"], t["attempt"]),
                "live": live.get(t["task_id"]), "updated_at": t["updated_at"],
            })
    columns = [{"key": k, "title": title, "hint": hint, "cards": [c for c in cards if c["column"] == k]}
               for k, title, _, hint in COLUMNS]
    abandoned = [c for c in cards if c["column"] == "abandoned"]
    total = len(cards) - len(abandoned)  # dropped tasks are not work left to do
    counts = {c["key"]: len(c["cards"]) for c in columns}
    counts["abandoned"] = len(abandoned)
    segments = [{"key": c["key"], "title": c["title"], "n": counts[c["key"]],
                 "pct": (100 * counts[c["key"]] / total) if total else 0} for c in reversed(columns)]
    titles = {c["id"]: c["title"] for c in cards}
    attention = [{**a, "title": titles.get(a["task_id"]), "message": without_id(a["message"], a["task_id"])}
                 for a in open_alerts(conn, pid, cfg["dashboard"]["board_alert_rows"])]
    return {"plan": plan, "columns": columns, "abandoned": abandoned, "total": total, "counts": counts, **final_state(conn),
            "segments": segments, "budget": status.budget(conn, cfg, pid), "alerts": attention,
            "pct_done": (100 * counts["done"] / total) if total else 0, **owner_state(conn, cfg)}


def card_of(conn: sqlite3.Connection, task_id: str, revision: int | None = None) -> dict[str, Any] | None:
    """A task card of the current plan: from that plan revision when given, else as synced into `tasks`."""
    pid = planmod.current_plan_id(conn)
    if not pid:
        return None
    if revision is not None:
        rev = planmod.get_revision(conn, pid, revision)
        if rev is None:
            return None
        return next((t for t in json.loads(rev["plan_json"]).get("tasks", []) if t.get("id") == task_id), None)
    row = db.one(conn, "SELECT card_json FROM tasks WHERE plan_id = ? AND task_id = ?", (pid, task_id))
    return json.loads(row["card_json"]) if row else None


def task_page(conn: sqlite3.Connection, cfg: dict[str, Any], task_id: str, root: Path) -> dict[str, Any] | None:
    """Task detail grouped by attempt: model chosen, work run, checks, review, orchestrator decision, report."""
    d = task_detail(conn, cfg, task_id)
    if d is None:
        return None
    t = d["task"]
    attempts: dict[int, dict[str, Any]] = {}

    def slot(n: int | None) -> dict[str, Any]:
        n = n or 1
        return attempts.setdefault(n, {"n": n, "route": None, "work": None, "review": None, "decision": None,
                                        "report": None, "merges": []})

    for x in d["decisions"]:
        if x["role"] == "work":
            slot(x["attempt"])["route"] = x
    for r in d["runs"]:
        a = slot(r["attempt"])
        r["duration_s"] = _duration(r["started_at"], r["ended_at"])
        r["tokens"] = sum((r[k] or 0) for k in ("input_tokens", "output_tokens", "cache_write_tokens"))
        if r["role"] == "merge":
            a["merges"].append(r)
        else:
            a["work" if r["role"] == "work" else "review"] = r
    for x in d["orch"]:
        slot(x["attempt"])["decision"] = x
    for n, a in attempts.items():
        rp = checks.report_path(root, task_id, n)
        if rp.is_file():
            a["report"] = rp.read_text(encoding="utf-8", errors="replace")
    # Acceptance criteria with the latest reviewer verdict for each, when there is one.
    latest_review = next((a["review"] for a in sorted(attempts.values(), key=lambda a: -a["n"]) if a["review"]), None)
    met: dict[int, dict[str, Any]] = {}
    if latest_review:
        for e in latest_review["review"]:
            name = str(e["name"])
            if name.startswith("criterion ") and name[len("criterion "):].isdigit():
                met[int(name[len("criterion "):])] = e
    criteria = [{"text": c, "review": met.get(i)} for i, c in enumerate(d["card"].get("acceptance_criteria") or [])]
    by_id = {x["task_id"]: x for x in status.tasks(conn, t["plan_id"])}
    ck = checks_of(conn, (attempts.get(t["attempt"]) or {}).get("work"))
    rv = status.review_verdict(conn, t["plan_id"], task_id, t["attempt"])
    said = story(t["effective_status"], waiting_for(d["card"], by_id), ck, rv["verdict"] if rv else None,
                 merge_problem(conn, t["plan_id"], task_id))
    return {**d, "story": said, "titles": {i: x["title"] for i, x in by_id.items()},
            "status_label": STATUS_LABEL.get(t["effective_status"], t["effective_status"]),
            "attempts": sorted(attempts.values(), key=lambda a: -a["n"]), "criteria": criteria,
            "max_attempts": cfg["routing"]["max_attempts"]}


def _duration(start: str | None, end: str | None) -> float | None:
    a, b = db.parse_ts(start), db.parse_ts(end)
    return (b - a).total_seconds() if a and b else None


def _day(ts: str | None) -> str:
    """The local day of an event as a heading: Today, Yesterday, else the date."""
    d = db.parse_ts(ts)
    if d is None:
        return "Unknown date"
    day = d.astimezone().date()
    ago = (datetime.now().date() - day).days
    return {0: "Today", 1: "Yesterday"}.get(ago) or day.strftime("%A, %d %B %Y")


RUN_FINISHED = (None, "checks_passed", "reviewed", "completed")  # any other outcome of an ended run is a problem (D-142)


def _event(ts: str | None, kind: str, text: str, detail: str | None = None, plan_id: str | None = None,
           task_id: str | None = None, show: str = "step") -> dict[str, Any]:
    return {"ts": ts, "kind": kind, "text": text, "detail": detail, "plan_id": plan_id, "task_id": task_id, "show": show}


def timeline(conn: sqlite3.Connection, cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """Readable history, newest first: plan changes, model choices, runs, reviews and orchestrator decisions. Each
    entry names its task by title. `show` is the page's filter: `result`, `problem`, or `step` (only under All)."""
    lim = cfg["dashboard"]["activity_limit"]
    items: list[dict[str, Any]] = []
    plans = db.rows(conn, "SELECT plan_id, revision, created_at, decided_at, status, goal, reject_reason FROM plans"
                          " ORDER BY created_at")
    for p in plans:
        items.append(_event(p["created_at"], "plan", f"New plan to review (revision {p['revision']})", p["goal"],
                            show="result"))
        if p["decided_at"]:
            text = {planmod.APPROVED: "Plan approved", planmod.REJECTED: "Plan sent back"}.get(
                p["status"], "Plan replaced by a newer one")
            items.append(_event(p["decided_at"], "plan", f"{text} (revision {p['revision']})", p["reject_reason"],
                                show="result"))
    for x in db.rows(conn, "SELECT ts, plan_id, task_id, role, attempt, final_model, final_effort, source"
                           " FROM routing_decisions ORDER BY id DESC LIMIT ?", (lim,)):
        if x["source"] == "refine":  # no model was chosen
            items.append(_event(x["ts"], "warn", "Task card is unclear, needs more detail", None, x["plan_id"],
                                x["task_id"], "problem"))
            continue
        who = JOB.get(x["role"], "Work")
        items.append(_event(x["ts"], "route", f"{who} assigned to {x['final_model']} · {x['final_effort']} effort", None,
                            x["plan_id"], x["task_id"]))
    for r in db.rows(conn, "SELECT plan_id, task_id, role, attempt, agent_type, model, started_at, ended_at, outcome"
                           " FROM runs ORDER BY id DESC LIMIT ?", (lim,)):
        job = "merge" if r["role"] == "merge" else r["agent_type"] or r["role"]
        name = JOB.get(job, job)
        again = f" (attempt {r['attempt']})" if (r["attempt"] or 1) > 1 else ""
        if r["started_at"]:
            items.append(_event(r["started_at"], "start", f"{name} started{again}", None, r["plan_id"], r["task_id"]))
        if r["ended_at"]:
            ok = r["outcome"] in RUN_FINISHED
            items.append(_event(r["ended_at"], "end" if ok else "warn",
                                f"{name} finished{again}" if ok else f"{name} stopped early{again}",
                                None if ok else str(r["outcome"]).replace("_", " "), r["plan_id"], r["task_id"],
                                "result" if ok else "problem"))
    for x in db.rows(conn, "SELECT ts, plan_id, task_id, action, reason FROM decisions ORDER BY id DESC LIMIT ?", (lim,)):
        items.append(_event(x["ts"], "done" if x["action"] == "accept" else "decision",
                            DECISION.get(x["action"], x["action"]), x["reason"], x["plan_id"], x["task_id"], "result"))
    for a in db.rows(conn, "SELECT ts, level, task_id, message FROM alerts WHERE level IN ('warn','error')"
                           " ORDER BY id DESC LIMIT ?", (lim,)):
        # alerts carry no plan id: they belong to the plan that was current then. One raised in the same millisecond as
        # a new plan is about the plan before it: a new plan has no work to raise an alert about yet
        pid = (next((p["plan_id"] for p in reversed(plans) if p["created_at"] < a["ts"]), None)
               or next((p["plan_id"] for p in plans if p["created_at"] == a["ts"]), None))
        items.append(_event(a["ts"], a["level"], "Error" if a["level"] == "error" else "Warning",
                            without_id(a["message"], a["task_id"]), pid, a["task_id"], "problem"))
    items.sort(key=lambda i: i["ts"] or "", reverse=True)
    items = items[:lim]
    current = planmod.current_plan_id(conn)
    titles = {(t["plan_id"], t["task_id"]): t["title"] for t in db.rows(conn, "SELECT plan_id, task_id, title FROM tasks")}
    for i in items:
        i["title"] = titles.get((i["plan_id"], i["task_id"]))
        # ids start again in each plan and task pages show the current plan only: never link to another plan's task
        i["linked"] = i["title"] is not None and i["plan_id"] == current
        i["day"] = _day(i["ts"])
    return items


def nav_badges(conn: sqlite3.Connection) -> dict[str, Any]:
    """Numbers for the top navigation (polled by every project page): what needs the owner's eye on each page.

    `alert_ids` lets the page count problems newer than the owner's last visit to Activity (kept in the browser).
    """
    pid = planmod.current_plan_id(conn)
    attention = 0
    proposed = 0
    proposal = None
    if pid:
        attention = sum(1 for t in status.tasks(conn, pid) if COLUMN_OF.get(t["effective_status"]) == "attention")
        rev = planmod.latest_revision(conn, pid)
        proposed = 1 if rev is not None and rev["status"] == planmod.PROPOSED else 0
        proposal = f"{pid}:{rev['revision']}" if proposed and rev is not None else None
    try:
        inbox_ids = owner.open_ids(conn)
    except sqlite3.OperationalError:  # database from before schema 3
        inbox_ids = []
    ids = [r["id"] for r in db.rows(conn, "SELECT id FROM alerts WHERE level IN ('warn','error') ORDER BY id DESC"
                                         " LIMIT 99")]
    # `inbox_ids` and `proposal` let the Inbox and Approval pages (not polled) reload when what they show changes
    return {"overview": attention, "approval": proposed, "inbox": len(inbox_ids), "alert_ids": ids,
            "inbox_ids": inbox_ids, "proposal": proposal, "terminal_id": terminal_waiting(conn)}
