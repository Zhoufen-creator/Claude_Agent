"""Status derivation, budget state and the get_status payload (ARCHITECTURE §5.1, §7.6; INTEGRATION §3)."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Any

from . import db, owner
from . import plan as planmod

ACTIVE_RUN = ("dispatched", "running")
WRITER_ROLES = ("work", "merge")  # a merge fix changes files like any writer (D-145)


def effective_status(task: dict[str, Any], done_ids: set[str]) -> str:
    """`ready` is derived: a pending task whose dependencies are all done."""
    if task["status"] == "pending":
        deps = json.loads(task["card_json"]).get("depends_on", []) or []
        if all(d in done_ids for d in deps):
            return "ready"
    return str(task["status"])


def tasks(conn: sqlite3.Connection, plan_id: str) -> list[dict[str, Any]]:
    rows = db.rows(conn, "SELECT * FROM tasks WHERE plan_id = ? ORDER BY task_id", (plan_id,))
    done = {r["task_id"] for r in rows if r["status"] == "done"}
    for r in rows:
        r["effective_status"] = effective_status(r, done)
    return rows


def task(conn: sqlite3.Connection, plan_id: str, task_id: str) -> dict[str, Any] | None:
    for t in tasks(conn, plan_id):
        if t["task_id"] == task_id:
            return t
    return None


def last_decision(conn: sqlite3.Connection, plan_id: str, task_id: str, role: str = "work") -> dict[str, Any] | None:
    return db.one(conn, "SELECT * FROM routing_decisions WHERE plan_id=? AND task_id=? AND role=? AND source != 'refine'"
                        " ORDER BY id DESC LIMIT 1", (plan_id, task_id, role))


def last_run(conn: sqlite3.Connection, plan_id: str, task_id: str, role: str, attempt: int | None = None) -> dict[str, Any] | None:
    if attempt is None:
        return db.one(conn, "SELECT * FROM runs WHERE plan_id=? AND task_id=? AND role=? ORDER BY id DESC LIMIT 1",
                      (plan_id, task_id, role))
    return db.one(conn, "SELECT * FROM runs WHERE plan_id=? AND task_id=? AND role=? AND attempt=? ORDER BY id DESC LIMIT 1",
                  (plan_id, task_id, role, attempt))


def last_writer_run(conn: sqlite3.Connection, plan_id: str, task_id: str, attempt: int) -> dict[str, Any] | None:
    """The run that last changed the task's files in this attempt: its writer, or a merge fix after it. Dispatches that
    never started and interrupted merge fixes changed nothing about the result."""
    return db.one(conn, "SELECT * FROM runs WHERE plan_id=? AND task_id=? AND attempt=? AND (role='work' OR (role='merge'"
                        " AND outcome NOT IN ('not_started','interrupted'))) ORDER BY id DESC LIMIT 1",
                  (plan_id, task_id, attempt))


def writers(runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [r for r in runs if r["role"] in WRITER_ROLES]


def check_summary(conn: sqlite3.Connection, run_id: int | None) -> dict[str, Any] | None:
    if run_id is None:
        return None
    ev = db.rows(conn, "SELECT name, passed FROM evals WHERE run_id = ? AND kind = 'check' ORDER BY id", (run_id,))
    if not ev:
        return None
    # the latest result per check name wins (fix rounds re-run checks)
    latest: dict[str, int] = {}
    for e in ev:
        latest[e["name"]] = e["passed"]
    failed = [n for n, p in latest.items() if not p]
    return {"passed": not failed, "failed": failed}


def review_verdict(conn: sqlite3.Connection, plan_id: str, task_id: str, attempt: int) -> dict[str, Any] | None:
    r = db.one(
        conn,
        "SELECT e.passed, e.details_json FROM evals e JOIN runs r ON r.id = e.run_id"
        " WHERE r.plan_id=? AND r.task_id=? AND r.attempt=? AND e.kind='review' AND e.name='verdict'"
        " ORDER BY e.id DESC LIMIT 1",
        (plan_id, task_id, attempt),
    )
    if not r:
        return None
    return {"verdict": "pass" if r["passed"] else "fail", **json.loads(r["details_json"] or "{}")}


def review_required(conn: sqlite3.Connection, plan_id: str, t: dict[str, Any]) -> bool:
    card = json.loads(t["card_json"])
    if card.get("review") == "required":
        return True
    d = db.one(conn, "SELECT review_required FROM routing_decisions WHERE plan_id=? AND task_id=? AND role='work'"
                     " AND attempt=? AND consumed_at IS NOT NULL AND source != 'refine' ORDER BY id DESC LIMIT 1",
               (plan_id, t["task_id"], t["attempt"]))
    return bool(d and d["review_required"])


# ---------------------------------------------------------------- budget (§7.6)


def latest_snapshot(conn: sqlite3.Connection) -> dict[str, Any] | None:
    return db.one(conn, "SELECT * FROM usage_snapshots ORDER BY id DESC LIMIT 1")


RESET_MOVE_S = 3600  # the weekly reset time moving forward by more than this is a new week
RESET_DROP_PCT = 10.0  # without reset times, a drop larger than this is a new week


def plan_weekly_share(conn: sqlite3.Connection, plan_id: str | None) -> float | None:
    """Weekly % used since the plan started; a weekly reset starts a new segment and segments are summed."""
    if not plan_id:
        return None
    start = db.one(conn, "SELECT MIN(created_at) AS ts FROM plans WHERE plan_id = ?", (plan_id,))
    if not start or not start["ts"]:
        return None
    snaps = db.rows(conn, "SELECT seven_day_pct, seven_day_resets_at FROM usage_snapshots"
                          " WHERE ts >= ? AND seven_day_pct IS NOT NULL ORDER BY id", (start["ts"],))
    if not snaps:
        return None
    # Several Claude Code sessions write snapshots, and one may lag behind another (58% after 59%). A small drop is
    # that noise, not a reset: each segment counts from its start to its highest value. A weekly reset is the reset
    # time moving forward (by about a week); without reset times, only a large drop counts as one.
    total = 0.0
    seg_start = seg_max = float(snaps[0]["seven_day_pct"])
    reset_at = snaps[0]["seven_day_resets_at"] or 0
    for s in snaps[1:]:
        pct = float(s["seven_day_pct"])
        r = s["seven_day_resets_at"] or 0
        if r and reset_at:
            reset = r - reset_at > RESET_MOVE_S
        else:
            reset = pct < seg_max - RESET_DROP_PCT
        if reset:
            total += max(0.0, seg_max - seg_start)
            seg_start, seg_max = 0.0, pct
        else:
            seg_max = max(seg_max, pct)
        if r:
            reset_at = max(reset_at, r)
    total += max(0.0, seg_max - seg_start)
    return round(total, 2)


def plan_tokens(conn: sqlite3.Connection, plan_id: str | None) -> int:
    if plan_id:
        r = db.one(conn, "SELECT COALESCE(SUM(COALESCE(input_tokens,0)+COALESCE(output_tokens,0)+COALESCE(cache_write_tokens,0)),0)"
                         " AS n FROM runs WHERE plan_id = ?", (plan_id,))
    else:
        r = None
    return int(r["n"]) if r else 0


def fmt_reset(epoch: int | None) -> str:
    if not epoch:
        return "?"
    return datetime.fromtimestamp(epoch).strftime("%H:%M")


# The owner may let work go on past a stop (answer "continue" to a usage_limit question, or `harness usage allow`).
# The permission is stored per window with that window's reset time, so it ends by itself when the window resets.
OVERRIDE_KEY = "usage_override"
WINDOWS = (("five_hour", "five_hour_pct", "five_hour_resets_at", "five_hour_stop", "5-hour"),
           ("weekly", "seven_day_pct", "seven_day_resets_at", "weekly_stop", "weekly"))
WINDOW_LABELS = {w[0]: w[4] for w in WINDOWS}


def usage_override(conn: sqlite3.Connection) -> dict[str, int]:
    """Windows the owner allowed past their stop: window name -> that window's reset time (epoch)."""
    r = db.one(conn, "SELECT value FROM meta WHERE key=?", (OVERRIDE_KEY,))
    try:
        d = json.loads(r["value"]) if r else {}
    except ValueError:
        d = {}
    return {k: int(v) for k, v in d.items() if isinstance(v, (int, float)) and not isinstance(v, bool)}


def _same_window(granted: int | None, current: int | None) -> bool:
    return bool(granted and current and abs(current - granted) <= RESET_MOVE_S)


def windows_over(conn: sqlite3.Connection, cfg: dict[str, Any]) -> dict[str, int | None]:
    """Windows at or above their stop in the latest snapshot: window name -> reset time."""
    snap = latest_snapshot(conn)
    if not snap:
        return {}
    b = cfg["budget"]
    return {name: snap[reset] for name, pct, reset, stop, _label in WINDOWS
            if snap[pct] is not None and snap[pct] >= b[stop]}


def allow_over_limits(conn: sqlite3.Connection, cfg: dict[str, Any]) -> list[str]:
    """The owner allows going on past the stops reached now, until each window resets. Call inside a transaction.
    A window without a known reset time cannot be allowed (the permission could never end)."""
    over = {k: v for k, v in windows_over(conn, cfg).items() if v}
    if not over:
        return []
    cur = usage_override(conn)
    cur.update({k: int(v) for k, v in over.items() if v})
    conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (OVERRIDE_KEY, json.dumps(cur)))
    return sorted(over)


def budget(conn: sqlite3.Connection, cfg: dict[str, Any], plan_id: str | None) -> dict[str, Any]:
    b = cfg["budget"]
    snap = latest_snapshot(conn)
    age = db.age_s(snap["ts"]) if snap else None
    stale = snap is None or age is None or age > b["stale_after_s"]
    used = plan_tokens(conn, plan_id)
    cap = b["plan_tokens_fallback"]
    out: dict[str, Any] = {
        "mode": b["mode"],
        "used_tokens": used,
        "cap": cap,
        "fraction": round(used / cap, 4) if cap else None,
        "stale": stale,
        "snapshot_age_s": round(age) if age is not None else None,
        "five_hour_pct": snap["five_hour_pct"] if snap else None,
        "five_hour_resets_at": snap["five_hour_resets_at"] if snap else None,
        "weekly_pct": snap["seven_day_pct"] if snap else None,
        "weekly_resets_at": snap["seven_day_resets_at"] if snap else None,
        "plan_weekly_share": plan_weekly_share(conn, plan_id),
        "warnings": [],
        "stop": None,
    }
    use_pct = b["mode"] == "subscription" and not stale
    if use_pct:
        fh, wk = out["five_hour_pct"], out["weekly_pct"]
        allowed = usage_override(conn)
        out["owner_allowed"] = []
        for name, pct_key, reset_key, stop_key, label in (
                ("five_hour", "five_hour_pct", "five_hour_resets_at", "five_hour_stop", "5-hour"),
                ("weekly", "weekly_pct", "weekly_resets_at", "weekly_stop", "weekly")):
            pct, reset = out[pct_key], out[reset_key]
            if pct is None or pct < b[stop_key]:
                continue
            if _same_window(allowed.get(name), reset):
                out["owner_allowed"].append(name)
                out["warnings"].append(f"{label} usage {pct:.0f}% >= {b[stop_key]}%: the owner allowed going on "
                                       f"until it resets ({fmt_reset(reset)})")
            elif out["stop"] is None:
                out["stop"] = f"{label} usage {pct:.0f}% >= {b[stop_key]}% (resets {fmt_reset(reset)})"
        if fh is not None and fh >= b["five_hour_warn"]:
            out["warnings"].append(f"5-hour usage {fh:.0f}% (warn at {b['five_hour_warn']}%)")
        if wk is not None and wk >= b["weekly_warn"]:
            out["warnings"].append(f"weekly usage {wk:.0f}% (warn at {b['weekly_warn']}%)")
    else:
        if used >= cap:
            out["stop"] = f"plan used {used:,} tokens >= cap {cap:,} (budget.plan_tokens_fallback)"
        if b["mode"] == "subscription":
            out["warnings"].append("usage data missing or stale: token cap applies (check the status line)")
    return out


def writer_cap(conn: sqlite3.Connection, cfg: dict[str, Any]) -> tuple[int, str]:
    """(writers that may run at once, the setting that says so with its value). With worktrees, fewer start once 5-hour usage is high,
    so that hitting the limit does not cut off several tasks at once (D-144)."""
    lim = cfg["limits"]
    cap = int(lim["max_parallel_writers"])
    why = f"max_parallel_writers={cap}"
    snap = latest_snapshot(conn) if cfg["worktree"]["enabled"] and cfg["budget"]["mode"] == "subscription" else None
    age = db.age_s(snap["ts"]) if snap else None
    if snap and age is not None and age <= cfg["budget"]["stale_after_s"]:
        pct = snap["five_hour_pct"]
        if pct is not None and pct >= cfg["budget"]["five_hour_warn"] and lim["writers_over_warn"] < cap:
            cap = int(lim["writers_over_warn"])
            why = f"writers_over_warn={cap}: 5-hour usage is {pct:.0f}%, at or above {cfg['budget']['five_hour_warn']}%"
    return cap, why


# ---------------------------------------------------------------- get_status


def alerts(conn: sqlite3.Connection, limit: int = 10) -> list[dict[str, Any]]:
    return db.rows(conn, "SELECT ts, level, kind, task_id, message FROM alerts ORDER BY id DESC LIMIT ?", (limit,))


def running_runs(conn: sqlite3.Connection, cfg: dict[str, Any]) -> list[dict[str, Any]]:
    stale = cfg["limits"]["run_stale_after_s"]
    out = []
    for r in db.rows(conn, "SELECT * FROM runs WHERE ended_at IS NULL AND outcome IN ('dispatched','running') ORDER BY id"):
        a = db.age_s(r["started_at"])
        if a is not None and a > stale:
            continue
        out.append(r)
    return out


def get_status(conn: sqlite3.Connection, cfg: dict[str, Any], verbose: bool = False) -> dict[str, Any]:
    from . import finish  # it imports this module

    pid = planmod.current_plan_id(conn)
    if not pid:
        return {"plan": None, "message": "no plan yet: dispatch the planner (ROLE: plan) to create one",
                "budget": budget(conn, cfg, None), "alerts": alerts(conn), **owner_part(conn)}
    rev = planmod.latest_revision(conn, pid)
    appr = planmod.approved_revision(conn, pid)
    assert rev is not None
    ts = tasks(conn, pid)
    counts: dict[str, int] = {}
    out_tasks = []
    for t in ts:
        st = t["effective_status"]
        counts[st] = counts.get(st, 0) + 1
        d = last_decision(conn, pid, t["task_id"])
        run = last_writer_run(conn, pid, t["task_id"], t["attempt"])
        item: dict[str, Any] = {
            "id": t["task_id"], "title": t["title"], "status": st, "attempt": t["attempt"], "agent": t["agent"],
            "last_decision": {"model": d["final_model"], "effort": d["final_effort"], "source": d["source"]} if d else None,
            "last_checks": check_summary(conn, run["id"] if run else None),
            "last_review": review_verdict(conn, pid, t["task_id"], t["attempt"]),
        }
        if verbose:
            item["card"] = json.loads(t["card_json"])
            item["signals"] = json.loads(d["jev_answers_json"]) if d and d["jev_answers_json"] else None
        out_tasks.append(item)
    proposed_tasks = None
    if rev["status"] != planmod.APPROVED:
        proposed_tasks = [{"id": t["id"], "title": t["title"], "agent": t["agent"]}
                          for t in json.loads(rev["plan_json"])["tasks"]]
    running = [{"task_id": r["task_id"], "role": r["role"], "agent_type": r["agent_type"], "model": r["model"],
                "effort": r["effort"], "attempt": r["attempt"]} for r in running_runs(conn, cfg)]
    return {
        "plan": {"plan_id": pid, "revision": rev["revision"], "goal": rev["goal"], "status": rev["status"],
                 "reject_reason": rev["reject_reason"]},
        "finished_plan": finish.line(conn),  # what the end of a finished plan waits for, None when nothing does
        "approved_revision": appr["revision"] if appr else None,
        "proposed_tasks": proposed_tasks,
        "budget": budget(conn, cfg, pid),
        "counts": counts,
        "ready": [t["task_id"] for t in ts if t["effective_status"] == "ready"],
        "running": running,
        "tasks": out_tasks,
        "alerts": alerts(conn),
        **owner_part(conn),
    }


def orchestrator_view(conn: sqlite3.Connection, cfg: dict[str, Any], verbose: bool = False,
                      task_ids: list[str] | None = None) -> dict[str, Any]:
    """`get_status` for the orchestrator. It stays in the most expensive context of all, so finished tasks are ids
    only, waiting tasks name what they wait for, and a review shows its verdict and what is not met. `task_ids`
    returns those tasks in full; `verbose` adds the cards and routing signals of the tasks listed under `tasks`."""
    full = get_status(conn, cfg, verbose)
    if not full.get("plan"):
        return full
    asked = set(task_ids or [])
    finished = {t["id"]: t["status"] for t in full["tasks"] if t["status"] in planmod.TERMINAL_TASK}
    deps = {t["task_id"]: json.loads(t["card_json"]).get("depends_on") or [] for t in tasks(conn, full["plan"]["plan_id"])}
    out_tasks, waiting = [], {}
    for t in full["tasks"]:
        if asked and t["id"] not in asked:
            continue
        if not asked and t["id"] in finished:
            continue
        if not asked and t["status"] == "pending":
            waiting[t["id"]] = [d for d in deps[t["id"]] if finished.get(d) != "done"]
            continue
        item = {k: v for k, v in t.items() if v is not None}
        rv = t["last_review"]
        if rv and not asked:
            item["last_review"] = {"verdict": rv["verdict"],
                                   "not_met": [c for c in rv.get("criteria") or [] if not c.get("met")],
                                   **({"notes": rv["notes"]} if rv.get("notes") else {})}
        out_tasks.append(item)
    out = {k: v for k, v in full.items() if v is not None and k != "ready"}
    out["tasks"] = out_tasks
    out["alerts"] = [a for a in full["alerts"] if a["level"] != "info" and a["task_id"] not in finished]
    if not asked:
        out["waiting"] = waiting
        for st in planmod.TERMINAL_TASK:
            out[st] = [tid for tid, s in finished.items() if s == st]
    return out


def owner_part(conn: sqlite3.Connection) -> dict[str, Any]:
    """D-126: messages the owner sent that the orchestrator has not acknowledged, and its unanswered questions."""
    return {"owner_messages": owner.unseen(conn), "open_questions": owner.open_questions(conn)}


def owner_lines(conn: sqlite3.Connection, width: int = 300) -> list[str]:
    """Digest lines for owner messages not yet seen and open questions (FR-CHAN-2)."""
    out = []
    for m in owner.unseen(conn):
        body = " ".join(m["body"].split())
        out.append(f"Owner message {m['id']} ({m['kind']}, not acknowledged): "
                   f"{body[:width]}{'…' if len(body) > width else ''} -> act on it, then get_status with ack [{m['id']}]")
    q = owner.open_questions(conn)
    if q:
        out.append(f"Open questions to the owner: {', '.join(str(x['id']) for x in q)} (waiting for answers on the dashboard)")
    return out


def digest(conn: sqlite3.Connection, cfg: dict[str, Any], header: bool = True) -> str:
    """Status digest injected by the SessionStart hook: after compaction, and at an orchestrator start (§7.5)."""
    s = get_status(conn, cfg)
    lines = ["[harness] Status after context compaction — state lives in the harness, not in this conversation."] if header else []
    if not s.get("plan"):
        lines.append("No plan yet. Dispatch the planner (ROLE: plan) with the owner's goal.")
    else:
        p = s["plan"]
        lines.append(f"Plan {p['plan_id']} r{p['revision']} ({p['status']}): {p['goal']}")
        lines.append("Counts: " + ", ".join(f"{k} {v}" for k, v in sorted(s["counts"].items())))
        lines.append("Ready: " + (", ".join(s["ready"]) or "none"))
        lines.append("Running: " + (", ".join(f"{r['task_id'] or r['agent_type']} ({r['role']})" for r in s["running"]) or "none"))
        if s["finished_plan"]:
            lines.append(s["finished_plan"])
    b = s["budget"]
    lines.append(f"Budget: 5h {b['five_hour_pct']}% · weekly {b['weekly_pct']}% · plan share {b['plan_weekly_share']}"
                 + (f" · STOP: {b['stop']}" if b["stop"] else "")
                 + ("".join(f" · warn: {w}" for w in b["warnings"])))
    lines.extend(owner_lines(conn))
    for a in s["alerts"][:3]:
        lines.append(f"Alert [{a['level']}] {a['kind']}: {a['message']}")
    lines.append("Protocol: get_ready_batch -> Agent for each entry of `dispatch`, exactly as given -> route_task(id, 'review') if "
                 "review_required -> decide_task, whose next_batch is dispatched the same way. Never edit docs. Ask the owner when "
                 "a plan awaits approval, docs are ambiguous, or a usage limit is reached.")
    return "\n".join(lines)
