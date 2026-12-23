"""Plan review on the dashboard (D-125 revised, D-126, ARCHITECTURE §10.4) and owner inbox answers (§10.5).

Review: every task is marked OK or gets a comment, plus an optional general comment; one Send approves when all
tasks are OK and nothing is commented, otherwise rejects with a reason built from the comments. Either way one
`plan_decided` message for the orchestrator is stored in the same transaction (the owner channel delivers it).

The owner logs in once at `/login` with the owner PIN (constant-time, with lockout) and gets a session: a random
256-bit token held only in this server's memory, sent as an `HttpOnly`, `SameSite=Strict` cookie. It ends after
`plan.session_idle_s` without use, after `plan.session_max_s` in total, on `/logout`, or when the server restarts.

Every Send (and inbox answer) is a POST that passes, in order: `Host` is the dashboard's loopback host and port, `Origin` is
the dashboard's own origin, a valid session, and a single-use form token issued with the page to that session.
Only then does it call the same functions as `harness plan approve|reject`, in one short `BEGIN IMMEDIATE`
transaction on the one project's database. Every refusal leaves the plan unchanged. The session token is never
written to disk or logged.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from .. import db, owner, pin
from .. import plan as planmod

LOOPBACK_NAMES = ("127.0.0.1", "localhost")
COOKIE = "harness_session"
INBOX = "inbox"  # form tokens for inbox answers carry this in place of a plan id
SESSION_BYTES = 32  # 256-bit session token (ARCHITECTURE §10.4); a format fact, not a tuned value


class Sessions:
    """Login sessions held only in this server's memory; a restart ends them all (never persisted or logged)."""

    def __init__(self, idle_s: float, max_s: float) -> None:
        self.idle_s = idle_s
        self.max_s = max_s
        self._items: dict[str, tuple[float, float]] = {}  # token -> (created, last_used)
        self._lock = threading.Lock()

    def create(self, now: float | None = None) -> str:
        now = time.time() if now is None else now
        token = secrets.token_urlsafe(SESSION_BYTES)
        with self._lock:
            self._items = {k: v for k, v in self._items.items() if self._alive(v, now)}
            self._items[token] = (now, now)
        return token

    def _alive(self, item: tuple[float, float], now: float) -> bool:
        created, last = item
        return now - last < self.idle_s and now - created < self.max_s

    def touch(self, token: str | None, now: float | None = None) -> bool:
        """True if the session is valid; a valid use restarts its idle timer, an expired one is dropped."""
        if not token:
            return False
        now = time.time() if now is None else now
        with self._lock:
            item = self._items.get(token)
            if item is None:
                return False
            if not self._alive(item, now):
                del self._items[token]
                return False
            self._items[token] = (item[0], now)
            return True

    def valid(self, token: str | None, now: float | None = None) -> bool:
        """True if the session is valid, without counting as a use (the terminal checks this for output)."""
        now = time.time() if now is None else now
        with self._lock:
            item = self._items.get(token or "")
            return item is not None and self._alive(item, now)

    def end(self, token: str | None) -> None:
        if token:
            with self._lock:
                self._items.pop(token, None)


class Tokens:
    """Single-use form tokens held in server memory, bound to one session, project and plan revision."""

    def __init__(self, ttl_s: float) -> None:
        self.ttl_s = ttl_s
        self._items: dict[str, tuple[float, str, int, str, int]] = {}
        self._lock = threading.Lock()

    def issue(self, session: str, pid: int, plan_id: str, revision: int, now: float | None = None) -> str:
        now = time.time() if now is None else now
        token = secrets.token_urlsafe(32)
        with self._lock:
            self._items = {k: v for k, v in self._items.items() if v[0] > now}
            self._items[token] = (now + self.ttl_s, session, pid, plan_id, revision)
        return token

    def take(self, token: str, session: str, pid: int, now: float | None = None) -> tuple[str, int] | None:
        """Consume a token; returns (plan_id, revision) it was issued for, or None if unknown, used, expired, or
        issued to another session or project."""
        now = time.time() if now is None else now
        with self._lock:
            item = self._items.pop(token, None) if token else None
        if item is None or item[0] <= now or item[1] != session or item[2] != pid:
            return None
        return item[3], item[4]


def cookie_header(token: str) -> str:
    return f"{COOKIE}={token}; HttpOnly; SameSite=Strict; Path=/"


def clear_cookie_header() -> str:
    return f"{COOKIE}=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0"


def safe_next(target: str | None) -> str:
    """Only same-site paths are allowed after login (no open redirect)."""
    if target and target.startswith("/") and not target.startswith("//") and "\\" not in target:
        return target
    return "/"


def login(pin_text: str, cfg: dict[str, Any], alert_dbs: list[tuple[Path, dict[str, Any]]]) -> tuple[bool, str]:
    """PIN check with lockout; wrong PINs raise `pin_failed` / `pin_locked` in `alert_dbs`. Returns (ok, message)."""
    result, until = pin.check(pin_text, cfg)
    if result == "ok":
        return True, "logged in"
    if result == "unset":
        return False, "no owner PIN is set: run `harness dashboard --set-pin` in a terminal, or use the CLI"
    if result == "locked":
        return False, f"login is locked after repeated wrong PINs until {time.strftime('%H:%M:%S', time.localtime(until))}"
    for root, pcfg in alert_dbs:
        if not db.db_path(root).exists():
            continue
        conn = db.connect(root, pcfg)
        try:
            db.add_alert(conn, "warn", "pin_failed", "wrong owner PIN at the dashboard login")
            if result == "now_locked":
                db.add_alert(conn, "error", "pin_locked",
                             f"dashboard login locked for {cfg['plan']['pin_lockout_s']} s after "
                             f"{cfg['plan']['pin_max_failures']} wrong PINs")
        finally:
            conn.close()
    if result == "now_locked":
        return False, "wrong PIN; login is now locked for a while (the CLI still works)"
    return False, "wrong PIN"


def allowed_hosts(port: int) -> set[str]:
    return {f"{name}:{port}" for name in LOOPBACK_NAMES}


def request_problem(host: str | None, origin: str | None, port: int) -> str | None:
    """Host/Origin checks (DNS rebinding, other websites in the browser). None when the request may proceed."""
    hosts = allowed_hosts(port)
    if not host or host.lower() not in hosts:
        return "the request did not come to the dashboard's own address (Host header)"
    if not origin or origin.lower() not in {f"http://{h}" for h in hosts}:
        return "the request did not come from the dashboard's own page (Origin header)"
    return None


def proposal(conn: sqlite3.Connection) -> dict[str, Any] | None:
    """The latest proposed revision of the current plan, its tasks and its diff (same content as `plan show`).
    `review_tasks` are the tasks new or changed against the approved revision: only those are reviewed."""
    plan_id = planmod.current_plan_id(conn)
    if not plan_id:
        return None
    rev = planmod.latest_revision(conn, plan_id)
    if rev is None or rev["status"] != planmod.PROPOSED:
        return None
    obj = json.loads(rev["plan_json"])
    appr = planmod.approved_revision(conn, plan_id)
    base = json.loads(appr["plan_json"]) if appr else None
    tasks = [{**t, "review": t.get("review", "auto")} for t in obj.get("tasks", [])]
    ch = planmod.task_changes(base, obj)
    kind = {**{i: "new" for i in ch["added"]}, **{i: "changed" for i in ch["changed"]}}
    old_titles = {t["id"]: t.get("title", "") for t in (base or {}).get("tasks", [])}
    return {"plan_id": plan_id, "revision": rev["revision"], "created_at": rev["created_at"], "goal": obj.get("goal"),
            "source_docs": obj.get("source_docs", []), "milestone": obj.get("milestone"),
            "owner_notes": obj.get("owner_notes"), "tasks": tasks,
            "titles": {t["id"]: t["title"] for t in tasks},
            # only what this revision adds or changes is up for review; the rest was approved before
            "review_tasks": [{**t, "change": kind[t["id"]]} for t in tasks if t["id"] in kind],
            "unchanged": [t for t in tasks if t["id"] not in kind],
            "removed": [{"id": i, "title": old_titles.get(i, "")} for i in ch["removed"]],
            "approved_revision": appr["revision"] if appr else None, "diff": planmod.diff(base, obj)}


def one_line(text: str | None) -> str:
    return " ".join((text or "").split())


def build_review(revision: int, task_ids: list[str], form: dict[str, str]) -> tuple[str | None, str, str | None]:
    """(action, reason, problem) from the review form: `ok:<id>` = "1", `comment:<id>`, `general` (§10.4).

    OK and a comment exclude each other on the page (D-127). A form that still carries both (no script, or a
    scripted post) counts the task as commented: the server rejects on any comment. Any comment rejects, with the reason
    `Owner review of revision <r>:` + `- <task id>: <comment>` lines + `- General: <comment>`."""
    lines, missing = [], []
    for tid in task_ids:
        comment = one_line(form.get(f"comment:{tid}"))
        if comment:
            lines.append(f"- {tid}: {comment}")
        elif form.get(f"ok:{tid}") != "1":
            missing.append(tid)
    if missing:
        return None, "", f"mark every task OK or comment on it before sending (not done: {', '.join(missing)})"
    general = one_line(form.get("general"))
    if general:
        lines.append(f"- General: {general}")
    if not lines:
        return "approve", "", None
    return "reject", f"Owner review of revision {revision}:\n" + "\n".join(lines), None


def decide(root: Path, cfg: dict[str, Any], *, plan_id: str, revision: int,
           form: dict[str, str]) -> tuple[bool, str]:
    """Send of the review page (session and form token already checked): approve or reject the revision the
    page showed and queue one `plan_decided` message, in one transaction. Every refusal changes nothing."""
    if not cfg["plan"].get("dashboard_approval"):
        return False, "dashboard approval is turned off (plan.dashboard_approval); use harness plan approve|reject"
    if not db.db_path(root).exists():
        return False, "this project has no harness database yet"
    conn = db.connect(root, cfg)
    try:
        rev = planmod.latest_revision(conn, plan_id)
        if rev is None or rev["revision"] != revision or rev["status"] != planmod.PROPOSED:
            return False, "the plan changed since this page was loaded; reload and check it again"
        appr = planmod.approved_revision(conn, plan_id)
        ch = planmod.task_changes(json.loads(appr["plan_json"]) if appr else None, json.loads(rev["plan_json"]))
        action, reason, problem = build_review(revision, ch["added"] + ch["changed"], form)
        if action is None:
            return False, problem or "incomplete review"
        body = planmod.decision_body(plan_id, revision, action, reason, via="dashboard")
        limit = cfg["channel"]["max_message_chars"]
        if len(body) > limit:
            return False, (f"the review is too long ({len(body)} characters with the message header; the limit is "
                           f"{limit}, channel.max_message_chars): shorten the comments")
        try:
            if action == "approve":
                planmod.approve(conn, root, plan_id, via="dashboard")
                return True, f"approved {plan_id} revision {revision}"
            planmod.reject(conn, root, plan_id, reason, via="dashboard")
            return True, f"rejected {plan_id} revision {revision} with your comments"
        except ValueError as e:
            return False, str(e)
    finally:
        conn.close()


def answer(root: Path, cfg: dict[str, Any], question_id: int, text: str) -> tuple[bool, str]:
    """Inbox answer (session and form token already checked): mark the question answered and queue one `answer`
    message with `reply_to`, in one transaction."""
    if not db.db_path(root).exists():
        return False, "this project has no harness database yet"
    text = (text or "").strip()
    limit = cfg["channel"]["max_message_chars"]
    if len(text) > limit:
        return False, f"the answer has {len(text)} characters; the limit is {limit} (channel.max_message_chars)"
    conn = db.connect(root, cfg)
    try:
        return owner.answer(conn, question_id, text, cfg)
    finally:
        conn.close()
