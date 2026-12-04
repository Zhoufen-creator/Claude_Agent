"""Read-only queries behind the dashboard pages (FR-DASH-1..5)."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from .. import db, status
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
    out = []
    for t in status.tasks(conn, pid):
        d = status.last_decision(conn, pid, t["task_id"])
        run = status.last_run(conn, pid, t["task_id"], "work", t["attempt"])
        out.append({
            "id": t["task_id"], "title": t["title"], "status": t["effective_status"], "agent": t["agent"],
            "attempt": t["attempt"], "decision": d, "checks": status.check_summary(conn, run["id"] if run else None),
            "review": status.review_verdict(conn, pid, t["task_id"], t["attempt"]),
        })
    return {"plan": rev, "tasks": out}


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
