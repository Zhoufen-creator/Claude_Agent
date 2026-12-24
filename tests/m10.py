"""Helpers for the M10 tests: a project with a commit and worktrees on, and a stand-in for what Claude Code does around a
subagent (guard -> WorktreeCreate -> get_task_context -> SubagentStop), driven through the real hook entry points."""

from __future__ import annotations

import io
import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from harness import config, db, hooks, service, status, worktree
from tests.conftest import agent_payload, card, load_payload, make_plan, submit_and_approve

REPORT = ("## Result: done\n## Changes\nthe listed files\n## Acceptance criteria\n0: met\n1: met\n## Open issues\nNone\n")


SESSION = "11111111-2222-3333-4444-555555555555"


def git(where: Path, *args: str, ok: bool = True) -> str:
    p = subprocess.run(["git", *args], cwd=where, capture_output=True, text=True, encoding="utf-8")
    assert not ok or p.returncode == 0, f"git {args}: {p.stderr}{p.stdout}"
    return p.stdout.strip()


def hook(name: str, payload: dict[str, Any]) -> tuple[int, str]:
    out = io.StringIO()
    code = hooks.run(name, io.StringIO(json.dumps(payload)), out)
    return code, out.getvalue()


def denied(text: str) -> str:
    """The reason of a PreToolUse answer that denies, "" when it does not."""
    hso = json.loads(text)["hookSpecificOutput"] if text else {}
    return str(hso.get("permissionDecisionReason", "")) if hso.get("permissionDecision") == "deny" else ""


@dataclass
class Agent:
    env: Env
    task_id: str
    agent_id: str
    agent_type: str
    work: Path
    role: str = "work"

    def write(self, files: dict[str, str]) -> Agent:
        for rel, text in files.items():
            p = self.work / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text, encoding="utf-8", newline="\n")
        return self

    def ask(self, task_id: str | None = None) -> str:
        """The get_task_context call: the hook, then the tool. Returns the brief, or the reason of the deny."""
        p = load_payload("pre_get_task_context")
        p.update(cwd=str(self.work), agent_id=self.agent_id, agent_type=self.agent_type, transcript_path="")
        p["tool_input"]["task_id"] = task_id or self.task_id
        reason = denied(hook("bind-worktree", p)[1])
        if reason:
            return reason
        out = service.get_task_context(self.env.conn, self.env.root, self.env.cfg, task_id or self.task_id)
        assert "error" not in out, out
        return str(out["context"])

    def stop(self, message: str = REPORT) -> dict[str, Any] | None:
        p = load_payload("subagent_stop")
        p.update(cwd=str(self.work), agent_id=self.agent_id, agent_type=self.agent_type, transcript_path="",
                 agent_transcript_path="", last_assistant_message=message)
        _code, text = hook("subagent-stop", p)
        return json.loads(text) if text else None

    @property
    def run(self) -> dict[str, Any]:
        r = db.one(self.env.conn, "SELECT * FROM runs WHERE task_id=? AND role=? ORDER BY id DESC LIMIT 1",
                   (self.task_id, self.role))
        assert r
        return r


@dataclass
class Env:
    root: Path
    conn: Any
    cfg: dict[str, Any]
    pid: str = ""
    count: int = field(default=0)

    def plan(self, *cards: dict[str, Any]) -> Env:
        self.pid = submit_and_approve(self.conn, self.root, self.cfg, make_plan(*cards))
        return self

    def git(self, *args: str, ok: bool = True) -> str:
        return git(self.root, *args, ok=ok)

    def batch(self) -> dict[str, Any]:
        out = service.dispatch_batch(self.conn, self.root, self.cfg)
        assert "error" not in out, out
        return out

    def entries(self) -> dict[str, dict[str, Any]]:
        return {e["task_id"]: e["agent"] for e in self.batch()["dispatch"]}

    def guard(self, agent: dict[str, Any], **changes: Any) -> str:
        """The reason the guard denies this dispatch, "" when it allows it."""
        a = {**agent, **changes}
        self.count += 1
        p = agent_payload(a["prompt"], a["subagent_type"], a["model"], a["effort"], cwd=str(self.root),
                          tool_use_id=f"toolu_{self.count}", session_id=SESSION)
        if a.get("isolation"):
            p["tool_input"]["isolation"] = a["isolation"]
        return denied(hook("guard-agent", p)[1])

    def create(self, name: str) -> Path:
        p = load_payload("worktree_create")
        p.update(cwd=str(self.root), name=name, session_id=SESSION)
        code, text = hook("worktree-create", p)
        assert code == 0, text
        return Path(text.strip().splitlines()[-1])

    def start(self, tid: str, agent: dict[str, Any] | None = None) -> Agent:
        """Dispatch a task the way Claude Code does, up to the running subagent; it has not asked for its task yet."""
        a = agent or self.entries()[tid]
        assert self.guard(a) == ""
        self.count += 1
        role = a["prompt"].split("ROLE: ")[1].split()[0]
        return self.start_agent(tid, f"a{self.count:016x}", a["subagent_type"], bool(a.get("isolation")), role)

    def start_agent(self, tid: str, aid: str, kind: str = "implementer", isolated: bool = True, role: str = "work") -> Agent:
        work = self.create(f"agent-{aid}") if isolated else self.root
        s = load_payload("subagent_start")
        s.update(cwd=str(work), agent_id=aid, agent_type=kind, transcript_path="")
        hook("subagent-start", s)
        return Agent(self, tid, aid, kind, work, role)

    def worker(self, tid: str, files: dict[str, str] | None = None, agent: dict[str, Any] | None = None) -> Agent:
        """`start`, then the worker asks for its task and writes files."""
        w = self.start(tid, agent)
        text = w.ask()
        assert text.startswith(f"# {tid} "), text
        return w.write(files or {})

    def finished(self, tid: str, files: dict[str, str]) -> Agent:
        w = self.worker(tid, files)
        out = w.stop()
        assert out is None, out
        return w

    def accept(self, tid: str) -> dict[str, Any]:
        return service.decide_and_continue(self.conn, self.root, self.cfg, tid, "accept", "looks good")

    def status(self, tid: str) -> str:
        t = status.task(self.conn, self.pid, tid)
        assert t
        return str(t["effective_status"])

    def alerts(self, kind: str) -> list[str]:
        return [r["message"] for r in db.rows(self.conn, "SELECT message FROM alerts WHERE kind=? ORDER BY id", (kind,))]

    def branch(self, tid: str) -> dict[str, Any] | None:
        return worktree.row(self.conn, self.pid, tid)

    def trees(self) -> list[str]:
        """Folders of the project's linked worktrees."""
        return git(self.root, "worktree", "list", "--porcelain").count("worktree ") - 1 and sorted(
            x.name for x in (self.root / self.cfg["worktree"]["dir"]).iterdir()) or []

    def restart(self) -> str:
        """The orchestrator's session starts again."""
        _code, text = hook("session-start", {**load_payload("session_start"), "cwd": str(self.root), "source": "startup",
                                             "agent_type": "orchestrator", "agent_id": None})
        return text


def reload(env: Env) -> Env:
    env.cfg = config.load(env.root)
    return env


def simple(tid: str, deps: list[str] | None = None, **kw: Any) -> dict[str, Any]:
    kw.setdefault("review", "auto")
    return card(tid, deps, **kw)
