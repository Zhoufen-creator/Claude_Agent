"""Machine-wide list of projects that use the harness, for the all-projects dashboard.

The registry only records where projects live. Each project's state stays in its own `.harness/harness.db`
(D-012/D-013); the dashboard opens those read-only. Location: `%LOCALAPPDATA%\\cc-harness\\registry.db` on
Windows, `$XDG_DATA_HOME/cc-harness` (or `~/.local/share/cc-harness`) elsewhere; `HARNESS_REGISTRY` overrides the
file path (tests use it).
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Any

from . import db

APP_DIR = "cc-harness"
FILE_NAME = "registry.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
  id INTEGER PRIMARY KEY,
  root_key TEXT NOT NULL UNIQUE,
  root TEXT NOT NULL,
  name TEXT NOT NULL,
  added_at TEXT NOT NULL,
  last_seen_at TEXT NOT NULL
);
"""


def path() -> Path:
    env = os.environ.get("HARNESS_REGISTRY")
    if env:
        return Path(env)
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    else:
        base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return base / APP_DIR / FILE_NAME


def app_dir() -> Path:
    return path().parent


def _key(root: Path) -> str:
    return os.path.normcase(str(root.resolve()))


def connect(cfg: dict[str, Any]) -> sqlite3.Connection:
    p = path()
    p.parent.mkdir(parents=True, exist_ok=True)
    ms = db.busy_timeout_ms(cfg)
    conn = sqlite3.connect(p, timeout=ms / 1000, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout = {ms}")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.executescript(SCHEMA)
    return conn


def register(root: Path, cfg: dict[str, Any]) -> int:
    """Add the project (or refresh its last-seen time); returns its id."""
    root = root.resolve()
    ts = db.now()
    conn = connect(cfg)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("INSERT INTO projects(root_key, root, name, added_at, last_seen_at) VALUES (?, ?, ?, ?, ?)"
                     " ON CONFLICT(root_key) DO UPDATE SET root=excluded.root, last_seen_at=excluded.last_seen_at",
                     (_key(root), str(root), root.name or str(root), ts, ts))
        conn.execute("COMMIT")
        row = conn.execute("SELECT id FROM projects WHERE root_key=?", (_key(root),)).fetchone()
        return int(row["id"])
    finally:
        conn.close()


def try_register(root: Path, cfg: dict[str, Any]) -> int | None:
    """Best effort (hooks): the registry must never break recording."""
    try:
        return register(root, cfg)
    except (OSError, sqlite3.Error):
        return None


def projects(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    if not path().exists():
        return []
    conn = connect(cfg)
    try:
        return db.rows(conn, "SELECT id, root, name, added_at, last_seen_at FROM projects ORDER BY last_seen_at DESC")
    finally:
        conn.close()


def get(pid: int, cfg: dict[str, Any]) -> dict[str, Any] | None:
    return next((p for p in projects(cfg) if p["id"] == pid), None)


def find(ref: str, cfg: dict[str, Any]) -> dict[str, Any] | None:
    """Look a project up by id or by path."""
    items = projects(cfg)
    if ref.isdigit():
        hit = next((p for p in items if p["id"] == int(ref)), None)
        if hit:
            return hit
    key = _key(Path(ref))
    return next((p for p in items if _key(Path(p["root"])) == key), None)


def remove(pid: int, cfg: dict[str, Any]) -> bool:
    """Unregister only; the project's files and database are untouched."""
    conn = connect(cfg)
    try:
        return conn.execute("DELETE FROM projects WHERE id=?", (pid,)).rowcount > 0
    finally:
        conn.close()


def rename(pid: int, name: str, cfg: dict[str, Any]) -> bool:
    """Change the name shown on the dashboard; `register` keeps it when the project is seen again."""
    conn = connect(cfg)
    try:
        return conn.execute("UPDATE projects SET name=? WHERE id=?", (name, pid)).rowcount > 0
    finally:
        conn.close()
