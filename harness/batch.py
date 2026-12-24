"""Parallel writers (D-131): which ready tasks may run together, with the Jev pair check and its cache.

`relation` decides one pair: the rules of `router/conflicts.py` first; an unclear pair uses the cache in
`pair_relations`, else Jev (`allow_ask=True`, only from `get_ready_batch`). The guard hook calls it with
`allow_ask=False`, so a hook never spends a Jev call: an unclear pair the orchestrator did not check is related.
With a worktree per writer (D-144) an unclear pair simply runs together: the checks after merging catch what goes wrong.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any

from . import db, landing, status, worktree
from .router import conflicts
from .router.jev_client import JevClient, JevError, JevNoKey, build_state


def plan_cards(conn: sqlite3.Connection, pid: str) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]],
                                                              dict[str, list[str]]]:
    """Task rows, cards by id, and `depends_on` by id, for the current plan."""
    rows = status.tasks(conn, pid)
    cards = {r["task_id"]: json.loads(r["card_json"]) for r in rows}
    deps = {tid: list(c.get("depends_on") or []) for tid, c in cards.items()}
    return rows, cards, deps


def _pair(a: str, b: str) -> tuple[str, str]:
    return (a, b) if a < b else (b, a)


def _card_key(cards: dict[str, dict[str, Any]], a: str, b: str) -> str:
    """A changed card is asked again: the key covers both cards of the pair."""
    raw = json.dumps([cards[a], cards[b]], sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _cached(conn: sqlite3.Connection, pid: str, a: str, b: str, cards: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    x, y = _pair(a, b)
    row = db.one(conn, "SELECT * FROM pair_relations WHERE plan_id=? AND task_a=? AND task_b=?", (pid, x, y))
    if row and row["card_key"] == _card_key(cards, x, y):
        return row
    return None


def jev_alert(conn: sqlite3.Connection, pid: str, e: JevError, message: str, task_id: str | None = None) -> None:
    """One alert per failed Jev call; for a missing key one per plan, since every call would say the same (D-142).
    Alerts carry no plan id: one raised since the plan was created belongs to it."""
    if isinstance(e, JevNoKey):
        if db.one(conn, "SELECT 1 AS x FROM alerts WHERE kind='jev_auth' AND ts >="
                        " (SELECT MIN(created_at) FROM plans WHERE plan_id=?) LIMIT 1", (pid,)):
            return
        message, task_id = f"{e}: this plan uses fallback routing, so its tasks do not reach Haiku and run one at a time", None
    db.add_alert(conn, "warn", f"jev_{e.kind}", message, task_id)


def relation(conn: sqlite3.Connection, cfg: dict[str, Any], pid: str, a: str, b: str,
             cards: dict[str, dict[str, Any]], deps: dict[str, list[str]], *, allow_ask: bool,
             jev: JevClient | None = None, alone: dict[str, str] | None = None) -> tuple[bool, str]:
    """(related, why) for the pair (a, b). `alone`: `worktree.alone` of these cards."""
    for x in (a, b):
        if alone and x in alone:
            return True, f"{x} {alone[x]}, so it runs alone in the project folder"
    rule = conflicts.rule_relation(a, b, cards, deps)
    if rule == conflicts.DEPENDENCY:
        return True, "one depends on the other"
    if rule == conflicts.FILES:
        return True, "they share files"
    if worktree.active(cfg):
        return False, "each works in its own worktree"
    hit = _cached(conn, pid, a, b, cards)
    if hit is not None:
        why = "Jev says related" if hit["related"] else "Jev says independent"
        if hit["source"] == "fallback":
            why = "Jev failed earlier: counted as related" if hit["related"] else "independent"
        return bool(hit["related"]), why
    if not allow_ask:
        return True, "not checked yet: call get_ready_batch first"
    if not cfg["jev"]["enabled"]:
        return True, "unclear and Jev is off ([jev] enabled = false): run one after the other"
    return _ask_jev(conn, cfg, pid, a, b, cards, jev)


def _ask_jev(conn: sqlite3.Connection, cfg: dict[str, Any], pid: str, a: str, b: str,
             cards: dict[str, dict[str, Any]], jev: JevClient | None) -> tuple[bool, str]:
    x, y = _pair(a, b)
    calls = db.one(conn, "SELECT COUNT(*) AS n FROM pair_relations WHERE plan_id=?", (pid,))
    if calls and calls["n"] >= cfg["jev"]["max_pair_calls"]:
        return True, f"Jev pair limit reached ([jev] max_pair_calls = {cfg['jev']['max_pair_calls']}): run one after the other"
    half = cfg["jev"]["max_state_chars"] // 2
    minc = cfg["jev"]["min_text_chars"]
    state = {"task": build_state(cards[x], 1, None, half, minc)["task"],
             "other_task": build_state(cards[y], 1, None, half, minc)["task"]}
    client = jev or JevClient(cfg)
    score: float | None
    try:
        score, _ = client.ask_pair(state)
        related, source = score >= cfg["jev"]["pair_related_min"], "jev"
        why = f"Jev score {score:.2f}"
    except JevNoKey as e:  # nothing was asked, so nothing is cached: the pair is asked once a key is set
        jev_alert(conn, pid, e, str(e))
        return True, f"unclear and {e}: run one after the other"
    except JevError as e:
        jev_alert(conn, pid, e, f"Jev pair check {x} / {y}: {e}; counted as related")
        score, related, source = None, True, "fallback"
        why = "Jev failed: counted as related"
    with db.tx(conn):
        conn.execute("INSERT OR REPLACE INTO pair_relations(plan_id, task_a, task_b, card_key, related, source, score, ts)"
                     " VALUES (?,?,?,?,?,?,?,?)",
                     (pid, x, y, _card_key(cards, x, y), int(related), source, score, db.now()))
    return related, why


def batch_for(conn: sqlite3.Connection, root: Path, cfg: dict[str, Any], pid: str, jev: JevClient | None = None) -> dict[str, Any]:
    """The tasks that may be routed and dispatched now, plus the held ones and why (D-131)."""
    rows, cards, deps = plan_cards(conn, pid)
    running = [r["task_id"] for r in status.writers(status.running_runs(conn, cfg))]
    cap, why = status.writer_cap(conn, cfg)
    # merge fixes first: finished work lands before new work starts
    unmerged = [r["task_id"] for r in rows if r["effective_status"] == landing.MERGE_FAILED]
    fixes = [tid for tid in unmerged if landing.fixable(conn, cfg, pid, tid)]
    candidates = fixes + [r["task_id"] for r in rows if r["effective_status"] in ("ready", "routed")]
    alone = worktree.alone(root, cfg, {tid: cards[tid] for tid in {*candidates, *running} if tid in cards})

    def related(a: str, b: str) -> tuple[bool, str]:
        return relation(conn, cfg, pid, a, b, cards, deps, allow_ask=True, jev=jev, alone=alone)

    chosen, held = conflicts.select(candidates, running, cap - len(running), related, why)
    return {"plan_id": pid, "max_parallel_writers": cap, "running": running, "batch": chosen,
            "merge_fixes": [tid for tid in chosen if tid in fixes],
            "held": [{"task_id": h.task_id, "reason": h.reason} for h in held]
            + [{"task_id": tid, "reason": "still cannot be merged after git.max_merge_fixes merge fixes: ask the owner whether to "
                                          "retry (a new attempt) or abandon it"} for tid in unmerged if tid not in fixes]}
