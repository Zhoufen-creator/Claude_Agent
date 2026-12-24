"""Merging or leaving a finished plan from the Board (D-143, ARCHITECTURE §10.10).

A merge may have to run the final checks again, which takes minutes, so merges and checks run in the background: one at a
time per project. Their progress is kept in this server only; what they decide is in the project's database.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .. import db, finish

Work = Callable[[Any, Callable[[str], None]], tuple[bool, str]]


class Endings:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jobs: dict[int, dict[str, Any]] = {}

    def state(self, pid: int) -> dict[str, Any] | None:
        """{running, text, ok, at} of the project's last merge or check since the server started."""
        with self._lock:
            job = self._jobs.get(pid)
            return dict(job) if job else None

    def _set(self, pid: int, **values: Any) -> None:
        with self._lock:
            self._jobs[pid] = {**self._jobs.get(pid, {}), **values}

    def start(self, pid: int, root: Path, cfg: dict[str, Any], text: str, work: Work) -> bool:
        """Run `work` in the background; False when something of this project is still running."""
        with self._lock:
            if (self._jobs.get(pid) or {}).get("running"):
                return False
            self._jobs[pid] = {"running": True, "text": text, "ok": None, "at": db.now()}

        def run() -> None:
            try:
                conn = db.connect(root, cfg)
                try:
                    ok, said = work(conn, lambda line: self._set(pid, text=line))
                finally:
                    conn.close()
            except Exception as e:  # noqa: BLE001 — the owner must see it, whatever it is
                ok, said = False, f"{type(e).__name__}: {e}"
            self._set(pid, running=False, ok=ok, text=said, at=db.now())

        threading.Thread(target=run, name=f"plan-end-{pid}", daemon=True).start()
        return True

    def act(self, pid: int, root: Path, cfg: dict[str, Any], action: str, plan_id: str) -> tuple[bool, str]:
        """What a button of the panel does: `merge`, `checks` or `leave`. Returns (accepted, text for the owner)."""
        if not db.db_path(root).exists():
            return False, "this project has no harness database yet"
        if action == "merge":  # the usual refusals are answered at once
            conn = db.connect(root, cfg)
            try:
                seen = finish.view(conn, root, cfg)
            finally:
                conn.close()
            if seen and seen["plan_id"] == plan_id and seen["blocked"]:
                return False, "Not merged: " + "; ".join(seen["blocked"])

        def merge(c: Any, say: Callable[[str], None]) -> tuple[bool, str]:
            return finish.merge(c, root, cfg, plan_id, say)

        def leave(c: Any, _say: Callable[[str], None]) -> tuple[bool, str]:
            return finish.leave(c, root, cfg, plan_id)

        def check(c: Any, say: Callable[[str], None]) -> tuple[bool, str]:
            out = finish.run_checks(c, root, cfg, plan_id, again=True, progress=say)
            if "error" in out:
                return False, str(out["error"]["message"])
            return bool(out["passed"]), "The final checks passed" if out["passed"] else "The final checks failed"

        work: dict[str, tuple[str, Work]] = {"merge": ("Merging…", merge), "leave": ("Switching back…", leave),
                                             "checks": ("Running the final checks…", check)}
        if action not in work:
            return False, "action must be merge, leave or checks"
        text, fn = work[action]
        return (True, text) if self.start(pid, root, cfg, text, fn) else (False, "A merge or check of this plan is still running")
