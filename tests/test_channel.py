"""M7 (docs v0.10, D-126): the dashboard as the owner's channel.

Review page with OK/comment per task and one Send, inbox + `ask_owner`, `get_status(ack)`, the owner channel in
`harness mcp` (checked with a raw stdio MCP client), delivery state and `owner_message_unseen`, the terminal
banner, `harness up` flags, doctor item 14, `[channel]` config, plan `owner_notes`, agent templates.
"""

from __future__ import annotations

import io
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import pytest
from fastapi.testclient import TestClient

from harness import channel, config, db, doctor, hooks, launcher, owner, pin, resume, service, status
from harness import plan as planmod
from harness.dashboard import approval, queries
from harness.dashboard.app import create_app
from tests.conftest import card, load_payload, make_plan
from tests.test_approval import BASE, FORM, PIN, latest, logged_in, pid_of

NOTES = "Risk: T-002 touches the payment flow; check its acceptance criteria before approving."


@pytest.fixture
def client(project: Path, cfg) -> TestClient:  # type: ignore[no-untyped-def]
    return TestClient(create_app(cfg), base_url=BASE, follow_redirects=False)


@pytest.fixture
def proposed(project: Path, cfg, conn) -> dict[str, Any]:  # type: ignore[no-untyped-def]
    plan = make_plan(card("T-001"), card("T-002", ["T-001"], files=["src/pay.py", "tests/test_pay.py"]))
    plan["owner_notes"] = NOTES
    out = planmod.submit(conn, project, cfg, plan)
    assert out["status"] == "proposed", out
    return out


def review_page(client: TestClient, pid: int) -> tuple[str, str]:
    html = client.get(f"/projects/{pid}/approval").text
    m = re.search(r'name="token" value="([^"]+)"', html)
    assert m, html
    return html, m.group(1)


def send(client: TestClient, pid: int, form: dict[str, str]) -> Any:
    _, tok = review_page(client, pid)
    return client.post(f"/projects/{pid}/approval", content=urlencode({**form, "token": tok}), headers=FORM)


def messages(conn, direction: str | None = None) -> list[dict[str, Any]]:  # type: ignore[no-untyped-def]
    sql = "SELECT * FROM owner_messages" + (" WHERE direction=?" if direction else "") + " ORDER BY id"
    return db.rows(conn, sql, (direction,) if direction else ())


# ---------------------------------------------------------------- review page (FR-DASH-7, D-126)


def test_review_page_shows_notes_descriptions_files_and_gates_send(project, cfg, conn, proposed, client) -> None:  # type: ignore[no-untyped-def]
    pin.set_pin(PIN, cfg)
    pid = pid_of(project)
    logged_in(client)
    html, _ = review_page(client, pid)
    assert NOTES in html  # the planner's owner_notes
    assert "Implement the thing described for this task in detail." in html  # task description
    assert "src/pay.py, tests/test_pay.py" in html  # task files
    for tid in ("T-001", "T-002"):
        assert f'name="ok:{tid}"' in html and f'name="comment:{tid}"' in html
    assert 'name="general"' in html and html.count('type="submit"') == 1  # one Send
    assert "send.disabled = open > 0" in html  # Send stays disabled until every task is OK or commented
    # the server enforces the same rule: an incomplete review changes nothing
    r = send(client, pid, {"ok:T-001": "1"})
    assert r.status_code == 403 and "T-002" in r.text
    assert latest(conn)["status"] == "proposed" and messages(conn) == []


def test_all_ok_approves_and_stores_one_plan_decided(project, cfg, conn, proposed, client) -> None:  # type: ignore[no-untyped-def]
    pin.set_pin(PIN, cfg)
    pid = pid_of(project)
    logged_in(client)
    r = send(client, pid, {"ok:T-001": "1", "ok:T-002": "1"})
    assert r.status_code == 200 and "approved" in r.text
    row = latest(conn)
    assert (row["status"], row["decided_via"]) == ("approved", "dashboard")
    msgs = messages(conn)
    assert len(msgs) == 1
    m = msgs[0]
    assert (m["direction"], m["kind"], m["status"], m["plan_id"], m["revision"]) == (
        "to_orchestrator", "plan_decided", "pending", proposed["plan_id"], 1)
    assert "approved" in m["body"]
    assert "waiting to be sent" in r.text  # the page shows the delivery state after Send


def test_any_comment_rejects_with_built_reason(project, cfg, conn, proposed, client) -> None:  # type: ignore[no-untyped-def]
    pin.set_pin(PIN, cfg)
    pid = pid_of(project)
    logged_in(client)
    r = send(client, pid, {"ok:T-001": "1", "comment:T-002": "split the refund path\ninto its own task",
                           "general": "add a smoke test task"})
    assert r.status_code == 200 and "rejected" in r.text
    reason = ("Owner review of revision 1:\n- T-002: split the refund path into its own task\n"
              "- General: add a smoke test task")
    row = latest(conn)
    assert (row["status"], row["reject_reason"], row["decided_via"]) == ("rejected", reason, "dashboard")
    msgs = messages(conn)
    assert len(msgs) == 1 and msgs[0]["kind"] == "plan_decided" and reason in msgs[0]["body"]
    assert service.get_status(conn, cfg)["plan"]["reject_reason"] == reason


def test_comment_on_ok_task_still_rejects() -> None:
    action, reason, problem = approval.build_review(3, ["T-001"], {"ok:T-001": "1", "comment:T-001": "rename it"})
    assert (action, problem) == ("reject", None)
    assert reason == "Owner review of revision 3:\n- T-001: rename it"
    assert approval.build_review(3, ["T-001"], {"ok:T-001": "1"}) == ("approve", "", None)


def test_decision_and_message_share_one_transaction(project, cfg, conn, proposed, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    def boom(*a: Any, **k: Any) -> int:
        raise RuntimeError("disk full")

    monkeypatch.setattr(owner, "add_to_orchestrator", boom)
    with pytest.raises(RuntimeError):
        approval.decide(project, cfg, plan_id=proposed["plan_id"], revision=1,
                        form={"ok:T-001": "1", "ok:T-002": "1"})
    assert latest(conn)["status"] == "proposed" and messages(conn) == []
    assert db.rows(conn, "SELECT * FROM tasks") == []  # tasks were not synced either


def test_review_longer_than_max_message_chars_is_refused(project, cfg, conn, proposed, client) -> None:  # type: ignore[no-untyped-def]
    pin.set_pin(PIN, cfg)
    pid = pid_of(project)
    logged_in(client)
    long = "x" * cfg["channel"]["max_message_chars"]
    r = send(client, pid, {"ok:T-001": "1", "ok:T-002": "1", "general": long})
    assert r.status_code == 403 and "too long" in r.text
    assert latest(conn)["status"] == "proposed" and messages(conn) == []


# ---------------------------------------------------------------- ask_owner + inbox (FR-DASH-8)


def test_ask_owner_contract(project, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    out = service.ask_owner(conn, cfg, "max_attempts", "1. Retry T-003 on opus?\n2. Or abandon it?", "T-003",
                            ["Retry on opus", "Abandon"])
    assert out["status"] == "open" and out["next"].startswith("end your turn")
    q = messages(conn, "to_owner")[0]
    assert (q["id"], q["kind"], q["task_id"], q["status"]) == (out["message_id"], "max_attempts", "T-003", "open")
    assert json.loads(q["options_json"]) == ["Retry on opus", "Abandon"]
    assert service.ask_owner(conn, cfg, "bogus", "why?")["error"]["code"] == "invalid_kind"
    assert service.ask_owner(conn, cfg, "other", "x" * (cfg["channel"]["max_message_chars"] + 1))["error"]["code"] \
        == "too_long"
    assert service.ask_owner(conn, cfg, "other", "pick", options=[str(i) for i in range(7)])["error"]["code"] \
        == "too_many_options"
    for i in range(owner.MAX_OPEN - 1):
        assert "error" not in service.ask_owner(conn, cfg, "other", f"question {i}")
    assert service.ask_owner(conn, cfg, "other", "one too many")["error"]["code"] == "too_many_open"
    assert len(messages(conn, "to_owner")) == owner.MAX_OPEN


def test_question_shows_on_inbox_overview_and_all_projects(project, cfg, conn, client) -> None:  # type: ignore[no-untyped-def]
    pid = pid_of(project)
    service.ask_owner(conn, cfg, "blocked", "Docs disagree on the currency format: which one?")
    assert "Docs disagree on the currency format" in client.get(f"/projects/{pid}/inbox").text
    projects = client.get("/p/projects").text
    assert "1</b> open question" in projects
    assert "asked you 1 question" in client.get(f"/projects/{pid}/p/overview").text
    assert queries.project_summary(conn, cfg)["open_questions"] == 1


def test_answer_after_login_marks_answered_and_queues_answer(project, cfg, conn, client) -> None:  # type: ignore[no-untyped-def]
    pin.set_pin(PIN, cfg)
    pid = pid_of(project)
    qid = service.ask_owner(conn, cfg, "plan_questions", "1. EUR or USD?", options=["EUR", "USD"])["message_id"]
    html = client.get(f"/projects/{pid}/inbox").text
    assert 'name="token"' not in html and "Log in with the owner PIN" in html  # no session: no answer form
    logged_in(client)
    html = client.get(f"/projects/{pid}/inbox").text
    tok = re.search(r'name="token" value="([^"]+)"', html).group(1)  # type: ignore[union-attr]
    assert 'value="EUR"' in html  # one button per option
    r = client.post(f"/projects/{pid}/inbox", content=urlencode({"token": tok, "option": "EUR"}), headers=FORM)
    assert r.status_code == 200, r.text
    q = db.one(conn, "SELECT status FROM owner_messages WHERE id=?", (qid,))
    assert q["status"] == "answered"
    ans = messages(conn, "to_orchestrator")
    assert len(ans) == 1 and (ans[0]["kind"], ans[0]["reply_to"], ans[0]["status"]) == ("answer", qid, "pending")
    assert "EUR" in ans[0]["body"]
    # the token was single use
    r = client.post(f"/projects/{pid}/inbox", content=urlencode({"token": tok, "answer": "USD"}), headers=FORM)
    assert r.status_code == 403 and len(messages(conn, "to_orchestrator")) == 1


def test_answer_refused_without_session_or_with_bad_request(project, cfg, conn, client) -> None:  # type: ignore[no-untyped-def]
    pin.set_pin(PIN, cfg)
    pid = pid_of(project)
    service.ask_owner(conn, cfg, "other", "Proceed?")
    r = client.post(f"/projects/{pid}/inbox", content=urlencode({"token": "x", "answer": "yes"}), headers=FORM)
    assert r.status_code == 403
    logged_in(client)
    html = client.get(f"/projects/{pid}/inbox").text
    tok = re.search(r'name="token" value="([^"]+)"', html).group(1)  # type: ignore[union-attr]
    bad_origin = {**FORM, "Origin": "http://evil.example"}
    r = client.post(f"/projects/{pid}/inbox", content=urlencode({"token": tok, "answer": "yes"}), headers=bad_origin)
    assert r.status_code == 403
    # a review-page token cannot answer a question, and an inbox token cannot decide a plan
    assert owner.open_questions(conn) and messages(conn, "to_orchestrator") == []


def test_inbox_token_cannot_send_a_review(project, cfg, conn, proposed, client) -> None:  # type: ignore[no-untyped-def]
    pin.set_pin(PIN, cfg)
    pid = pid_of(project)
    service.ask_owner(conn, cfg, "other", "Proceed?")
    logged_in(client)
    tok = re.search(r'name="token" value="([^"]+)"', client.get(f"/projects/{pid}/inbox").text).group(1)  # type: ignore[union-attr]
    r = client.post(f"/projects/{pid}/approval", content=urlencode({"token": tok, "ok:T-001": "1", "ok:T-002": "1"}),
                    headers=FORM)
    assert r.status_code == 403 and latest(conn)["status"] == "proposed"


# ---------------------------------------------------------------- get_status(ack), unseen (FR-CHAN-2)


def test_get_status_returns_unseen_and_ack_marks_seen(project, cfg, conn, proposed) -> None:  # type: ignore[no-untyped-def]
    planmod.approve(conn, project, proposed["plan_id"], via="dashboard")
    service.ask_owner(conn, cfg, "other", "Still there?")
    s = service.get_status(conn, cfg)
    assert [m["kind"] for m in s["owner_messages"]] == ["plan_decided"]
    assert [q["body"] for q in s["open_questions"]] == ["Still there?"]
    mid = s["owner_messages"][0]["id"]
    s = service.get_status(conn, cfg, ack=[mid])
    assert s["owner_messages"] == []
    row = db.one(conn, "SELECT status, seen_at FROM owner_messages WHERE id=?", (mid,))
    assert row["status"] == "seen" and row["seen_at"]


def test_unseen_message_raises_alert_and_page_note(project, cfg, conn, proposed, client) -> None:  # type: ignore[no-untyped-def]
    planmod.approve(conn, project, proposed["plan_id"], via="dashboard")
    later = datetime.now(UTC) + timedelta(seconds=cfg["channel"]["ack_timeout_s"] + 1)
    assert owner.check_unseen(conn, cfg) == []  # not late yet
    late = owner.check_unseen(conn, cfg, now=later)
    assert len(late) == 1
    owner.check_unseen(conn, cfg, now=later)  # raised once per message
    alerts = db.rows(conn, "SELECT level, message FROM alerts WHERE kind='owner_message_unseen'")
    assert len(alerts) == 1 and "continue" in alerts[0]["message"]
    d = owner.deliveries(conn, cfg, 10, now=later)
    assert d[0]["late"] is True
    # the page shows the "not picked up" note once the message is late
    with db.tx(conn):
        conn.execute("UPDATE owner_messages SET ts=?", ((datetime.now(UTC) - timedelta(hours=1)).isoformat(),))
    html = client.get(f"/projects/{pid_of(project)}/inbox").text
    assert "Not picked up" in html and "harness up" in html


def test_digests_list_unacknowledged_messages(project, cfg, conn, proposed) -> None:  # type: ignore[no-untyped-def]
    planmod.reject(conn, project, proposed["plan_id"], "Owner review of revision 1:\n- T-001: too big", via="dashboard")
    text = status.digest(conn, cfg)
    assert "Owner message 1 (plan_decided, not acknowledged)" in text and "T-001: too big" in text
    start = resume.startup_text(conn, cfg, [])
    assert start and "Owner message 1" in start and "ack" in start


# ---------------------------------------------------------------- the channel in harness mcp (FR-CHAN-1)


class RawClient:
    """Minimal stdio MCP client (as in spike S7): initialize, initialized, then collect notifications."""

    def __init__(self, project: Path, env: dict[str, str]) -> None:
        self.p = subprocess.Popen([sys.executable, "-m", "harness", "--project", str(project), "mcp"],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                  env=env, cwd=str(project))
        self.q: queue.Queue[dict[str, Any]] = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        assert self.p.stdout
        for line in self.p.stdout:
            try:
                self.q.put(json.loads(line))
            except ValueError:
                continue

    def send(self, obj: dict[str, Any]) -> None:
        assert self.p.stdin
        self.p.stdin.write((json.dumps(obj) + "\n").encode())
        self.p.stdin.flush()

    def initialize(self) -> dict[str, Any]:
        self.send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "0"}}})
        init = self.q.get(timeout=30)
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return init["result"]

    def notifications(self, seconds: float) -> list[dict[str, Any]]:
        out, end = [], time.time() + seconds
        while time.time() < end:
            try:
                m = self.q.get(timeout=0.2)
            except queue.Empty:
                continue
            if m.get("method") == channel.METHOD:
                out.append(m)
        return out

    def close(self) -> None:
        self.p.kill()
        self.p.wait(timeout=10)


def _env(**extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k != channel.ENV}
    env.update(extra)
    return env


def _set_channel(project: Path, enabled: bool, poll_ms: int = 100) -> None:
    toml = project / "harness.toml"
    text = toml.read_text(encoding="utf-8")
    text = re.sub(r"(?m)^enabled = true(\s+# needs spike S7)", f"enabled = {'true' if enabled else 'false'}\\1", text)
    text = re.sub(r"(?m)^poll_ms = 1000(\s+# how often the MCP server)", f"poll_ms = {poll_ms}\\1", text)
    toml.write_text(text, encoding="utf-8")
    c = config.load(project)
    assert c["channel"]["enabled"] is enabled and c["channel"]["poll_ms"] == poll_ms


def test_channel_declares_capability_and_delivers(project, cfg, conn, proposed) -> None:  # type: ignore[no-untyped-def]
    _set_channel(project, True)
    client = RawClient(project, _env(HARNESS_CHANNEL="1"))
    try:
        init = client.initialize()
        assert init["capabilities"].get("experimental") == {"claude/channel": {}}
        assert "get_status with ack" in init.get("instructions", "")
        planmod.approve(conn, project, proposed["plan_id"], via="dashboard")
        got = client.notifications(4)
    finally:
        client.close()
    assert len(got) == 1
    params = got[0]["params"]
    meta = params["meta"]
    assert meta["kind"] == "plan_decided" and meta["message_id"] == "1"
    assert meta["plan_id"] == proposed["plan_id"] and meta["revision"] == "1"
    assert all(isinstance(v, str) and re.fullmatch(r"[A-Za-z0-9_]+", k) for k, v in meta.items())
    assert "approved" in params["content"]
    row = db.one(conn, "SELECT status, sent_at FROM owner_messages WHERE id=1")
    assert row["status"] == "sent" and row["sent_at"]


@pytest.mark.parametrize(("enabled", "env"), [(True, {}), (False, {"HARNESS_CHANNEL": "1"})])
def test_channel_off_declares_nothing_and_sends_nothing(project, cfg, conn, proposed, enabled, env) -> None:  # type: ignore[no-untyped-def]
    _set_channel(project, enabled)
    client = RawClient(project, _env(**env))
    try:
        init = client.initialize()
        assert not (init["capabilities"].get("experimental") or {}).get("claude/channel")
        planmod.approve(conn, project, proposed["plan_id"], via="dashboard")
        got = client.notifications(1.5)
    finally:
        client.close()
    assert got == []
    assert db.one(conn, "SELECT status FROM owner_messages WHERE id=1")["status"] == "pending"
    # FR-CHAN-3: get_status still returns it, so the terminal path works without the channel
    assert [m["id"] for m in service.get_status(conn, cfg)["owner_messages"]] == [1]


def test_channel_params_and_activation() -> None:
    m = {"id": 7, "kind": "answer", "body": "EUR", "plan_id": "P-1", "revision": 2, "task_id": None, "reply_to": 3}
    assert channel.params(m) == {"content": "EUR", "meta": {"kind": "answer", "message_id": "7", "plan_id": "P-1",
                                                            "revision": "2"}}
    on = {"channel": {"enabled": True}}
    assert channel.active(on, {"HARNESS_CHANNEL": "1"}) and not channel.active(on, {})
    assert not channel.active({"channel": {"enabled": False}}, {"HARNESS_CHANNEL": "1"})
    assert channel.capabilities(True) == {"claude/channel": {}} and channel.capabilities(False) is None


# ---------------------------------------------------------------- terminal banner (§10.5)


def _hook(name: str, payload: dict[str, Any]) -> None:
    hooks.run(name, io.StringIO(json.dumps(payload)), io.StringIO())


def test_banner_from_notification_and_cleared_by_later_event(project, cfg, conn, client) -> None:  # type: ignore[no-untyped-def]
    sid = "orch-session-1"
    base = {"session_id": sid, "cwd": str(project)}
    _hook("record", {**base, "hook_event_name": "SessionStart", "source": "startup", "agent_type": "orchestrator"})
    note = {**load_payload("notification"), **base}
    _hook("record", note)
    banner = queries.terminal_banner(conn)
    assert banner and banner["type"] == "permission_prompt" and "permission" in banner["message"]
    pid = pid_of(project)
    assert "waiting for you in the terminal" in client.get(f"/projects/{pid}/p/overview").text
    assert "Waiting for you in the terminal" in client.get("/p/projects").text
    _hook("record", {**base, "hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "ls"}})
    assert queries.terminal_banner(conn) is None
    assert "waiting for you in the terminal" not in client.get(f"/projects/{pid}/p/overview").text


def test_idle_prompt_and_other_sessions_raise_no_banner(project, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    base = {"session_id": "orch", "cwd": str(project)}
    _hook("record", {**base, "hook_event_name": "SessionStart", "source": "startup", "agent_type": "orchestrator"})
    _hook("record", {**load_payload("notification"), **base, "notification_type": "idle_prompt",
                     "message": "Claude is waiting for your input"})
    assert queries.terminal_banner(conn) is None
    other = {"session_id": "plain", "cwd": str(project)}
    _hook("record", {**other, "hook_event_name": "SessionStart", "source": "startup"})
    _hook("record", {**load_payload("notification"), **other})
    assert queries.terminal_banner(conn) is None  # not the orchestrator session


# ---------------------------------------------------------------- launcher, doctor, config, schema, templates


def test_up_command_sets_channel_env_for_that_process_only(cfg) -> None:  # type: ignore[no-untyped-def]
    before = dict(os.environ)
    args, env = launcher.claude_command("claude.exe", cfg, {"PATH": "x"})
    assert args == ["claude.exe", "--agent", "orchestrator", "--dangerously-load-development-channels",
                    "server:harness"]
    limits = {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "150000", "ENABLE_CLAUDEAI_MCP_SERVERS": "false"}  # [session]
    assert env == {"PATH": "x", "HARNESS_CHANNEL": "1", **limits}
    assert dict(os.environ) == before and os.environ.get("HARNESS_CHANNEL") is None
    off = {**cfg, "channel": {**cfg["channel"], "enabled": False}}
    assert launcher.claude_command("claude.exe", off, {}) == (["claude.exe", "--agent", "orchestrator"], limits)
    mine = {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "300000", "ENABLE_CLAUDEAI_MCP_SERVERS": "true"}
    assert launcher.claude_command("claude.exe", off, mine)[1] == mine  # set in the shell by the owner: kept
    plain = {**off, "session": {"auto_compact_window": 0, "claudeai_connectors": True}}
    assert launcher.claude_command("claude.exe", plain, {"PATH": "x"})[1] == {"PATH": "x"}


def _settings(project: Path) -> dict[str, Any]:
    return json.loads((project / ".claude" / "settings.json").read_text(encoding="utf-8"))


def test_doctor_check_14(project, cfg) -> None:  # type: ignore[no-untyped-def]
    settings = _settings(project)
    r = doctor.Report()
    doctor.check_channel(r, cfg, settings, env_value=lambda name: None)
    assert [lv for lv, _, _ in r.items] == ["OK", "INFO"]
    assert "harness up" in r.items[-1][2]

    r = doctor.Report()
    doctor.check_channel(r, cfg, settings, env_value=lambda name: "1")
    assert ("WARN", "owner channel") in [(lv, n) for lv, n, _ in r.items]

    broken = json.loads(json.dumps(settings))
    broken["env"].pop("MCP_PROTOCOL_NEGOTIATION")
    broken["hooks"].pop("Notification")
    r = doctor.Report()
    doctor.check_channel(r, cfg, broken, env_value=lambda name: None)
    fail = [m for lv, _, m in r.items if lv == "FAIL"]
    assert len(fail) == 1 and "MCP_PROTOCOL_NEGOTIATION=legacy" in fail[0] and "Notification" in fail[0]

    r = doctor.Report()
    doctor.check_channel(r, {**cfg, "channel": {**cfg["channel"], "enabled": False}}, broken, env_value=lambda n: "1")
    assert [lv for lv, _, _ in r.items] == ["OK"]


def test_doctor_run_includes_check_14(project) -> None:  # type: ignore[no-untyped-def]
    rep = doctor.run(project, offline=True)
    assert any(name == "owner channel" for _, name, _ in rep.items)


def test_channel_config_defaults_and_validation(cfg) -> None:  # type: ignore[no-untyped-def]
    d = config.defaults()["channel"]
    assert d == {"enabled": True, "poll_ms": 1000, "ack_timeout_s": 120, "max_message_chars": 4000,
                 "ask_owner_tool": False}
    assert config.validate(config.defaults()) == []
    for key, bad in (("poll_ms", 0), ("ack_timeout_s", -1), ("max_message_chars", "4000"), ("enabled", "yes")):
        c = config.defaults()
        c["channel"][key] = bad
        assert any(f"channel.{key}" in p for p in config.validate(c)), key


def test_owner_notes_in_plan_schema(project, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    ok = make_plan(card("T-001"))
    ok["owner_notes"] = "check the migration"
    assert planmod.submit(conn, project, cfg, ok)["status"] == "proposed"
    bad = make_plan(card("T-001"))
    bad["owner_notes"] = "x" * 2001
    out = planmod.submit(conn, project, cfg, bad)
    assert out["error"]["code"] == "invalid_plan"


def test_submit_plan_next_text(project, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    out = planmod.submit(conn, project, cfg, make_plan(card("T-001")))
    assert out["next"] == (f"tell the owner the plan is ready for review on the dashboard (or harness plan approve "
                           f"{out['plan_id']}), then end your turn")


def test_templates_follow_protocol() -> None:
    orch = config.template_text("agents/orchestrator.md")
    assert "owner_messages" in orch  # step 0
    assert "write them in the terminal as one numbered list" in orch and "Never poll for approval" in orch  # step 2
    assert "Ask in the terminal" in orch and "ask_owner" not in orch  # step 5: no MCP call for a question
    assert '<channel source="harness"' in orch and "ack: [message_id]" in orch  # step 8
    assert orch.count("end your turn") >= 3
    planner = config.template_text("agents/planner.md")
    assert "owner_notes" in planner
    settings = json.loads(config.template_text("settings.json"))
    assert settings["env"]["MCP_PROTOCOL_NEGOTIATION"] == "legacy" and "Notification" in settings["hooks"]
