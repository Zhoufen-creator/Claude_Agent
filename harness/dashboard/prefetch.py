"""Background owner summaries (D-130, ARCHITECTURE §10.7).

The dashboard server watches every registered project. When it sees a plan revision that is `proposed` and that it
has not handled yet, it summarises that revision's cards in the background. Requests go through `summary.get`,
which holds the process-wide lock (one request to Ollama at a time, shared with on-view requests) and the cache,
so the review page later finds them ready. A card not ready yet still loads on view.
"""

from __future__ import annotations

import queue
import sqlite3
import sys
import threading
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .. import config, db, registry
from . import approval, summary

Job = tuple[dict[str, Any], dict[str, Any]]  # (project config, card)


class Prefetcher:
    def __init__(self, server_cfg: dict[str, Any],
                 get: Callable[[dict[str, Any], dict[str, Any]], Any] = summary.get) -> None:
        self.server_cfg = server_cfg
        self.get = get
        self.seen: set[tuple[str, str, int]] = set()  # (project root, plan id, revision) already queued
        self.jobs: queue.Queue[Job] = queue.Queue()
        self._stop = threading.Event()
        self.thread: threading.Thread | None = None

    def scan_once(self) -> int:
        """Queue the cards of every newly seen proposed revision. Returns how many cards were queued."""
        queued = 0
        for proj in registry.projects(self.server_cfg):
            root = Path(proj["root"])
            try:
                cfg = config.load(root)
            except config.ConfigError:
                continue
            if not cfg["summary"]["enabled"]:
                continue
            conn = db.connect_ro(root, cfg)
            if conn is None:
                continue
            try:
                prop = approval.proposal(conn)
            except sqlite3.Error:
                prop = None
            finally:
                conn.close()
            if not prop:
                continue
            key = (str(root), str(prop["plan_id"]), int(prop["revision"]))
            if key in self.seen:
                continue
            self.seen.add(key)
            for card in prop["review_tasks"]:  # unchanged cards were summarised for an earlier revision
                self.jobs.put((cfg, card))
                queued += 1
        return queued

    def drain(self) -> int:
        """Summarise queued cards one after another (cached cards cost nothing). Returns how many were handled."""
        n = 0
        while not self._stop.is_set():
            try:
                cfg, card = self.jobs.get_nowait()
            except queue.Empty:
                break
            try:
                self.get(cfg, card)
            except Exception:  # noqa: BLE001 — one bad card must not stop the others
                traceback.print_exc(file=sys.stderr)
            n += 1
        return n

    def run(self, interval_s: float) -> None:
        while not self._stop.is_set():
            try:
                self.scan_once()
                self.drain()
            except Exception:  # noqa: BLE001 — the watcher keeps running; pages still summarise on view
                traceback.print_exc(file=sys.stderr)
            self._stop.wait(interval_s)

    def start(self) -> threading.Thread:
        """Watch at the dashboard's polling interval (`dashboard.poll_ms`)."""
        interval = self.server_cfg["dashboard"]["poll_ms"] / 1000
        self.thread = threading.Thread(target=self.run, args=(interval,), name="summary-prefetch", daemon=True)
        self.thread.start()
        return self.thread

    def stop(self, timeout_s: float | None = None) -> None:
        self._stop.set()
        if self.thread is not None:
            self.thread.join(timeout_s)
