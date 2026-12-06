"""`harness statusline`: Claude Code status line command (ARCHITECTURE §7.6, INTEGRATION §1.9).

Stores a usage snapshot when the 5-hour or weekly percentage changed, then prints one line:
`opus · ctx 34% · 5h 42% (→16:40) · 7d 18% · plan 7/12`. Never fails visibly: on any error it prints a
minimal line and exits 0.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime
from typing import Any


def _get(d: Any, *keys: str) -> Any:
    for k in keys:
        if not isinstance(d, dict):
            return None
        d = d.get(k)
    return d


def _pct(v: Any) -> float | None:
    try:
        return None if v is None else float(v)
    except (TypeError, ValueError):
        return None


def _epoch(v: Any) -> int | None:
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return int(v)
    try:
        return int(datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp())
    except ValueError:
        return None


def render(data: dict[str, Any], progress: str | None) -> str:
    parts = []
    model = _get(data, "model", "display_name") or _get(data, "model", "id")
    if model:
        parts.append(str(model))
    ctx = _pct(_get(data, "context_window", "used_percentage"))
    if ctx is not None:
        parts.append(f"ctx {ctx:.0f}%")
    fh = _pct(_get(data, "rate_limits", "five_hour", "used_percentage"))
    if fh is not None:
        reset = _epoch(_get(data, "rate_limits", "five_hour", "resets_at"))
        parts.append(f"5h {fh:.0f}%" + (f" (→{datetime.fromtimestamp(reset).strftime('%H:%M')})" if reset else ""))
    wk = _pct(_get(data, "rate_limits", "seven_day", "used_percentage"))
    if wk is not None:
        parts.append(f"7d {wk:.0f}%")
    if progress:
        parts.append(progress)
    return " · ".join(parts) or "harness"


def record_snapshot(conn: Any, data: dict[str, Any]) -> bool:
    from . import db

    fh = _pct(_get(data, "rate_limits", "five_hour", "used_percentage"))
    wk = _pct(_get(data, "rate_limits", "seven_day", "used_percentage"))
    if fh is None and wk is None:
        return False
    last = db.one(conn, "SELECT five_hour_pct, seven_day_pct, five_hour_resets_at, seven_day_resets_at"
                        " FROM usage_snapshots ORDER BY id DESC LIMIT 1")
    fh_reset = _epoch(_get(data, "rate_limits", "five_hour", "resets_at"))
    wk_reset = _epoch(_get(data, "rate_limits", "seven_day", "resets_at"))
    if last and last["five_hour_pct"] == fh and last["seven_day_pct"] == wk \
            and last["five_hour_resets_at"] == fh_reset and last["seven_day_resets_at"] == wk_reset:
        # unchanged: refresh the timestamp of the latest snapshot so staleness reflects that data is still flowing
        conn.execute("UPDATE usage_snapshots SET ts=? WHERE id=(SELECT MAX(id) FROM usage_snapshots)", (db.now(),))
        return False
    conn.execute(
        "INSERT INTO usage_snapshots(ts, session_id, five_hour_pct, five_hour_resets_at, seven_day_pct,"
        " seven_day_resets_at, session_cost_usd) VALUES (?,?,?,?,?,?,?)",
        (db.now(), data.get("session_id"), fh, fh_reset, wk, wk_reset, _pct(_get(data, "cost", "total_cost_usd"))),
    )
    return True


def plan_progress(conn: Any) -> str | None:
    from . import db
    from . import plan as planmod

    pid = planmod.current_plan_id(conn)
    if not pid:
        return None
    r = db.one(conn, "SELECT SUM(status='done') AS done, COUNT(*) AS total FROM tasks WHERE plan_id=?", (pid,))
    if not r or not r["total"]:
        rev = planmod.latest_revision(conn, pid)
        return f"plan {rev['status']}" if rev else None
    return f"plan {r['done'] or 0}/{r['total']}"


def main(stdin: Any = None, stdout: Any = None) -> int:
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    data: dict[str, Any] = {}
    try:
        raw = stdin.read()
        data = json.loads(raw) if raw.strip() else {}
    except Exception:
        data = {}
    progress = None
    try:
        from . import config, db

        root = config.find_root(data.get("cwd") or _get(data, "workspace", "project_dir"))
        try:
            cfg = config.load(root)
        except config.ConfigError:
            cfg = config.defaults()  # a broken harness.toml must not stop usage snapshots
        conn = db.connect(root, cfg)
        try:
            record_snapshot(conn, data)
            progress = plan_progress(conn)
        finally:
            conn.close()
    except Exception:
        pass
    try:
        stdout.write(render(data, progress) + "\n")
    except Exception:
        stdout.write("harness\n")
    return 0
