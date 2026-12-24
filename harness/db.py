"""SQLite schema and connection helpers (ARCHITECTURE §9).

Hooks and the MCP server write; the dashboard reads with `mode=ro`. WAL + busy_timeout let several
hook processes write at once without `database is locked` errors.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# 2: plans.decided_via (D-125); 3: owner_messages (D-126); 4: pair_relations (D-131); 5: check_results;
# 6: plan_drafts
SCHEMA_VERSION = "6"

# Deviations from ARCHITECTURE §9 (reported in reports/M1-report.md):
#  runs.protected_snapshot  - hashes of protected files at dispatch, used by docs_unchanged
#  decisions.notes          - decide_task(retry) notes for the next attempt
#  runs.outcome 'completed' - free agents (planner, Explore) finished
SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS sessions (
  session_id TEXT PRIMARY KEY, started_at TEXT NOT NULL, ended_at TEXT,
  cwd TEXT, agent_type TEXT
);

CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY, ts TEXT NOT NULL, session_id TEXT NOT NULL,
  agent_id TEXT, agent_type TEXT, hook_event TEXT NOT NULL,
  tool_name TEXT, tool_use_id TEXT, task_id TEXT, payload_json TEXT
);
CREATE INDEX IF NOT EXISTS events_ts ON events(ts);

CREATE TABLE IF NOT EXISTS plans (
  plan_id TEXT NOT NULL, revision INTEGER NOT NULL, created_at TEXT NOT NULL,
  goal TEXT NOT NULL, plan_json TEXT NOT NULL,
  status TEXT NOT NULL,
  decided_at TEXT, reject_reason TEXT,
  decided_via TEXT,
  PRIMARY KEY (plan_id, revision)
);

CREATE TABLE IF NOT EXISTS tasks (
  task_id TEXT NOT NULL, plan_id TEXT NOT NULL, revision INTEGER NOT NULL,
  title TEXT NOT NULL, agent TEXT NOT NULL, card_json TEXT NOT NULL,
  status TEXT NOT NULL, attempt INTEGER NOT NULL DEFAULT 1,
  updated_at TEXT NOT NULL, PRIMARY KEY (plan_id, task_id)
);

CREATE TABLE IF NOT EXISTS routing_decisions (
  id INTEGER PRIMARY KEY, plan_id TEXT NOT NULL, task_id TEXT NOT NULL,
  role TEXT NOT NULL, attempt INTEGER NOT NULL, ts TEXT NOT NULL,
  source TEXT NOT NULL,
  jev_answers_json TEXT,
  computed_model TEXT NOT NULL, computed_effort TEXT NOT NULL,
  final_model TEXT NOT NULL, final_effort TEXT NOT NULL,
  override_reason TEXT, review_required INTEGER NOT NULL,
  jev_latency_ms INTEGER, jev_usage_json TEXT,
  consumed_at TEXT
);

CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY, plan_id TEXT, task_id TEXT, role TEXT NOT NULL,
  attempt INTEGER, decision_id INTEGER REFERENCES routing_decisions(id),
  session_id TEXT NOT NULL, tool_use_id TEXT, agent_id TEXT, agent_type TEXT,
  model TEXT, effort TEXT, correlation TEXT,
  started_at TEXT, ended_at TEXT, fix_rounds INTEGER NOT NULL DEFAULT 0,
  input_tokens INTEGER, output_tokens INTEGER,
  cache_read_tokens INTEGER, cache_write_tokens INTEGER,
  outcome TEXT,
  protected_snapshot TEXT
);

CREATE TABLE IF NOT EXISTS evals (
  id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL REFERENCES runs(id),
  kind TEXT NOT NULL,
  name TEXT NOT NULL, passed INTEGER, details_json TEXT, ts TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS decisions (
  id INTEGER PRIMARY KEY, plan_id TEXT NOT NULL, task_id TEXT NOT NULL,
  attempt INTEGER NOT NULL, action TEXT NOT NULL, reason TEXT NOT NULL, ts TEXT NOT NULL,
  notes TEXT
);

CREATE TABLE IF NOT EXISTS usage_snapshots (
  id INTEGER PRIMARY KEY, ts TEXT NOT NULL, session_id TEXT,
  five_hour_pct REAL, five_hour_resets_at INTEGER,
  seven_day_pct REAL, seven_day_resets_at INTEGER,
  session_cost_usd REAL
);
CREATE INDEX IF NOT EXISTS usage_ts ON usage_snapshots(ts);

CREATE TABLE IF NOT EXISTS alerts (
  id INTEGER PRIMARY KEY, ts TEXT NOT NULL, level TEXT NOT NULL,
  kind TEXT NOT NULL, task_id TEXT, message TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS owner_messages (
  id INTEGER PRIMARY KEY, ts TEXT NOT NULL,
  direction TEXT NOT NULL,
  kind TEXT NOT NULL,
  plan_id TEXT, revision INTEGER, task_id TEXT,
  reply_to INTEGER REFERENCES owner_messages(id),
  body TEXT NOT NULL,
  options_json TEXT,
  status TEXT NOT NULL,
  sent_at TEXT, seen_at TEXT
);
CREATE INDEX IF NOT EXISTS owner_messages_status ON owner_messages(direction, status);
CREATE TABLE IF NOT EXISTS pair_relations (
  plan_id TEXT NOT NULL,
  task_a TEXT NOT NULL,              -- task_a < task_b
  task_b TEXT NOT NULL,
  card_key TEXT NOT NULL,            -- hash of both cards: a changed card is asked again
  related INTEGER NOT NULL,
  source TEXT NOT NULL,              -- jev | fallback (Jev failed or off: counted as related)
  score REAL,
  ts TEXT NOT NULL,
  PRIMARY KEY (plan_id, task_a, task_b)
);
CREATE TABLE IF NOT EXISTS check_results (
  command TEXT PRIMARY KEY,          -- the last pass of each check command; one working tree, so one row is enough
  fingerprint TEXT NOT NULL,         -- state of the project's files when it passed (checks.tree_fingerprint)
  duration_s REAL,
  ts TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS plan_drafts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,   -- a refused submission, so that the planner sends only what it fixes
  base TEXT NOT NULL,                     -- the plan and revision it was written against (plan._base_of)
  new_plan INTEGER NOT NULL,
  plan_json TEXT NOT NULL,
  ts TEXT NOT NULL
);
"""


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def parse_ts(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts)
    except ValueError:
        return None


def age_s(ts: str | None) -> float | None:
    d = parse_ts(ts)
    if d is None:
        return None
    return (datetime.now(UTC) - d).total_seconds()


def state_dir(root: Path) -> Path:
    return root / ".harness"


def db_path(root: Path) -> Path:
    return state_dir(root) / "harness.db"


def busy_timeout_ms(cfg: dict[str, Any]) -> int:
    return int(cfg["recording"]["db_busy_timeout_ms"])


def connect(root: Path, cfg: dict[str, Any]) -> sqlite3.Connection:
    """Read-write connection; creates the database and schema if needed."""
    path = db_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    ms = busy_timeout_ms(cfg)
    conn = sqlite3.connect(path, timeout=ms / 1000, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout = {ms}")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA synchronous = NORMAL")
    _ensure_schema(conn)
    return conn


def _ensure_schema(conn: sqlite3.Connection) -> None:
    try:
        row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        if row and row[0] == SCHEMA_VERSION:
            return
    except sqlite3.OperationalError:
        pass
    conn.executescript(SCHEMA)
    _migrate(conn)
    conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', ?)", (SCHEMA_VERSION,))


def _migrate(conn: sqlite3.Connection) -> None:
    """Columns added after a database was created (CREATE TABLE IF NOT EXISTS does not add them)."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(plans)").fetchall()}
    if "decided_via" not in cols:
        conn.execute("ALTER TABLE plans ADD COLUMN decided_via TEXT")


def connect_ro(root: Path, cfg: dict[str, Any]) -> sqlite3.Connection | None:
    """Read-only connection for the dashboard; None if the database does not exist yet."""
    path = db_path(root)
    if not path.exists():
        return None
    ms = busy_timeout_ms(cfg)
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=ms / 1000)
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout = {ms}")
    return conn


@contextmanager
def tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """One write transaction (BEGIN IMMEDIATE takes the write lock up front, avoiding upgrade deadlocks)."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def with_retry(fn: Any, retries: int, delay_s: float) -> Any:
    """Run fn(); retry on 'database is locked' (recorder: retries then gives up, ARCHITECTURE §12)."""
    for i in range(retries + 1):
        try:
            return fn()
        except sqlite3.OperationalError as e:
            if "locked" not in str(e) or i == retries:
                raise
            time.sleep(delay_s)
    return None


def add_alert(conn: sqlite3.Connection, level: str, kind: str, message: str, task_id: str | None = None) -> None:
    conn.execute(
        "INSERT INTO alerts(ts, level, kind, task_id, message) VALUES (?,?,?,?,?)",
        (now(), level, kind, task_id, message),
    )


def rows(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def one(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
    r = conn.execute(sql, params).fetchone()
    return dict(r) if r else None
