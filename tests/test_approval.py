"""M6: plan approval on the dashboard behind an owner PIN login session (D-125 revised, ARCHITECTURE §10.4),
`--set-pin`, doctor item 13."""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import pytest
from fastapi.testclient import TestClient

from harness import cli, config, db, doctor, pin, registry, service
from harness import plan as planmod
from harness.dashboard import approval
from harness.dashboard.app import create_app
from tests.conftest import card, make_plan

PIN = "246810"
BASE = "http://127.0.0.1:8765"
FORM = {"Origin": BASE, "Content-Type": "application/x-www-form-urlencoded"}


@pytest.fixture
def proposed(project: Path, cfg, conn) -> dict[str, Any]:  # type: ignore[no-untyped-def]
    out = planmod.submit(conn, project, cfg, make_plan(card("T-001"), card("T-002", ["T-001"])))
    assert out["status"] == "proposed"
    return out


@pytest.fixture
def client(project: Path, cfg) -> TestClient:  # type: ignore[no-untyped-def]
    return TestClient(create_app(cfg), base_url=BASE, follow_redirects=False)  # Host: 127.0.0.1:8765


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Controllable time for session expiry and lockout: append seconds to `clock[0]`."""
    import time as _time

    real = _time.time
    offset = [0.0]
    monkeypatch.setattr(approval.time, "time", lambda: real() + offset[0])
    return offset


def pid_of(project: Path) -> int:
    hit = registry.find(str(project), config.load(project))
    assert hit
    return int(hit["id"])


def login(client: TestClient, pin_text: str = PIN, next_path: str = "/", headers: dict[str, str] | None = None) -> Any:
    return client.post("/login", content=urlencode({"pin": pin_text, "next": next_path}), headers={**FORM, **(headers or {})})


def logged_in(client: TestClient) -> TestClient:
    r = login(client)
    assert r.status_code == 303, r.text
    return client


def token(client: TestClient, pid: int) -> str:
    html = client.get(f"/projects/{pid}/approval").text
    m = re.search(r'name="token" value="([^"]+)"', html)
    assert m, html
    return m.group(1)


TASK_IDS = ("T-001", "T-002", "T-003")


def review_form(action: str, reason: str) -> dict[str, str]:
    """The review page's Send (D-126): approve = every task OK; reject = every task OK plus a general comment.
    A reject without a reason sends no marks at all, so the review is incomplete and refused."""
    marks = {f"ok:{t}": "1" for t in TASK_IDS}
    if action == "approve":
        return marks
    return {**marks, "general": reason} if reason else {}


def post(client: TestClient, pid: int, tok: str | None, *, action: str = "approve", reason: str = "",
         headers: dict[str, str] | None = None) -> Any:
    form = review_form(action, reason)
    if tok is not None:
        form["token"] = tok
    return client.post(f"/projects/{pid}/approval", content=urlencode(form), headers={**FORM, **(headers or {})})


def latest(conn) -> dict[str, Any]:  # type: ignore[no-untyped-def]
    return db.one(conn, "SELECT plan_id, revision, status, decided_via, reject_reason FROM plans"
                        " ORDER BY created_at DESC, revision DESC LIMIT 1")


def assert_unchanged(conn) -> None:  # type: ignore[no-untyped-def]
    row = latest(conn)
    assert row["status"] == "proposed" and row["decided_via"] is None


def is_login_page(html: str) -> bool:
    return 'action="/login"' in html and 'name="pin"' in html and 'name="token"' not in html


# ---------------------------------------------------------------- login, approve, reject


def test_login_then_approve_unblocks_dispatch(project, cfg, conn, proposed, client) -> None:  # type: ignore[no-untyped-def]
    pin.set_pin(PIN, cfg)
    pid = pid_of(project)
    assert is_login_page(client.get(f"/projects/{pid}/approval").text)  # no session: login form
    r = login(client, next_path=f"/projects/{pid}/approval")
    assert r.status_code == 303 and r.headers["location"] == f"/projects/{pid}/approval"
    page = client.get(f"/projects/{pid}/approval").text
    assert "T-001" in page and "T-002" in page and "everything is new" in page  # tasks + diff
    assert 'name="pin"' not in page and "Log out" in page  # no PIN field on the approve/reject form
    assert service.route_task(conn, project, cfg, "T-001", "work")["error"]["code"] == "plan_not_approved"
    r = post(client, pid, token(client, pid))
    assert r.status_code == 200 and "approved" in r.text
    row = latest(conn)
    assert (row["status"], row["decided_via"]) == ("approved", "dashboard")
    assert "error" not in service.route_task(conn, project, cfg, "T-001", "work")


def test_two_plans_in_one_session(project, cfg, conn, proposed, client) -> None:  # type: ignore[no-untyped-def]
    pin.set_pin(PIN, cfg)
    pid = pid_of(project)
    logged_in(client)
    assert post(client, pid, token(client, pid)).status_code == 200
    planmod.submit(conn, project, cfg, make_plan(card("T-001"), card("T-002", ["T-001"]), card("T-003")))
    assert latest(conn)["status"] == "proposed"
    assert post(client, pid, token(client, pid)).status_code == 200  # no second login
    row = latest(conn)
    assert (row["revision"], row["status"], row["decided_via"]) == (2, "approved", "dashboard")


def test_reject_stores_reason(project, cfg, conn, proposed, client) -> None:  # type: ignore[no-untyped-def]
    pin.set_pin(PIN, cfg)
    pid = pid_of(project)
    logged_in(client)
    assert post(client, pid, token(client, pid), action="reject", reason="").status_code == 403  # reason required
    assert_unchanged(conn)
    r = post(client, pid, token(client, pid), action="reject", reason="split T-002 into two tasks")
    assert r.status_code == 200
    row = latest(conn)
    reason = "Owner review of revision 1:\n- General: split T-002 into two tasks"
    assert (row["status"], row["reject_reason"], row["decided_via"]) == ("rejected", reason, "dashboard")
    assert service.get_status(conn, cfg)["plan"]["reject_reason"] == reason


def test_cli_records_decided_via_cli(project, cfg, conn, proposed) -> None:  # type: ignore[no-untyped-def]
    planmod.approve(conn, project, proposed["plan_id"])
    assert latest(conn)["decided_via"] == "cli"


def test_second_revision_shows_diff(project, cfg, conn, proposed, client) -> None:  # type: ignore[no-untyped-def]
    pin.set_pin(PIN, cfg)
    planmod.approve(conn, project, proposed["plan_id"])
    planmod.submit(conn, project, cfg, make_plan(card("T-001"), card("T-002", ["T-001"]), card("T-003")))
    logged_in(client)
    html = client.get(f"/projects/{pid_of(project)}/approval").text
    assert "against approved revision 1" in html and "+ T-003" in html


# ---------------------------------------------------------------- cookie and token secrecy


def test_cookie_flags(project, cfg, proposed, client) -> None:  # type: ignore[no-untyped-def]
    pin.set_pin(PIN, cfg)
    r = login(client)
    cookie = r.headers["set-cookie"]
    assert cookie.startswith(f"{approval.COOKIE}=")
    parts = [p.strip() for p in cookie.split(";")]
    assert "HttpOnly" in parts and "SameSite=Strict" in parts and "Path=/" in parts
    value = parts[0].split("=", 1)[1]
    assert len(value) >= 43  # 32 random bytes, url-safe base64


def test_session_token_in_no_file_and_no_log(project, cfg, conn, proposed, client, caplog, capsys) -> None:  # type: ignore[no-untyped-def]
    pin.set_pin(PIN, cfg)
    caplog.set_level(logging.DEBUG)
    pid = pid_of(project)
    logged_in(client)
    value = client.cookies.get(approval.COOKIE)
    assert value
    post(client, pid, token(client, pid))
    client.get("/logout")
    out = capsys.readouterr()
    assert value not in caplog.text and value not in out.out and value not in out.err
    needle = value.encode()
    for folder in (registry.app_dir(), project):
        for f in folder.rglob("*"):
            if f.is_file():
                assert needle not in f.read_bytes(), f


# ---------------------------------------------------------------- refusals leave the plan unchanged


def test_refused_without_session(project, cfg, conn, proposed, client) -> None:  # type: ignore[no-untyped-def]
    pin.set_pin(PIN, cfg)
    pid = pid_of(project)
    # a token issued in a session is useless without that session's cookie
    other = logged_in(TestClient(create_app(cfg), base_url=BASE, follow_redirects=False))
    tok = token(other, pid)
    r = post(client, pid, tok)
    assert r.status_code == 403 and is_login_page(r.text)
    client.cookies.set(approval.COOKIE, "made-up-session")
    r = post(client, pid, tok)
    assert r.status_code == 403 and is_login_page(r.text)
    assert_unchanged(conn)
    assert post(other, pid, tok).status_code == 200  # the refused requests did not consume the token


def test_session_idle_expiry(project, cfg, conn, proposed, client, clock) -> None:  # type: ignore[no-untyped-def]
    pin.set_pin(PIN, cfg)
    pid = pid_of(project)
    logged_in(client)
    tok = token(client, pid)
    clock[0] += cfg["plan"]["session_idle_s"] - 5
    tok = token(client, pid)  # use within the idle window restarts the idle timer
    clock[0] += cfg["plan"]["session_idle_s"] - 5
    assert is_login_page(client.get(f"/projects/{pid}/approval").text) is False
    tok = token(client, pid)
    clock[0] += cfg["plan"]["session_idle_s"] + 1
    r = post(client, pid, tok)
    assert r.status_code == 403 and is_login_page(r.text)  # next approve shows the login form
    assert_unchanged(conn)


def test_session_max_expiry(project, cfg, conn, proposed, client, clock) -> None:  # type: ignore[no-untyped-def]
    pin.set_pin(PIN, cfg)
    pid = pid_of(project)
    logged_in(client)
    step = cfg["plan"]["session_idle_s"] // 2
    used = 0
    while used + step < cfg["plan"]["session_max_s"]:
        clock[0] += step
        used += step
        assert not is_login_page(client.get(f"/projects/{pid}/approval").text)  # kept alive by use
    tok = token(client, pid)
    clock[0] += cfg["plan"]["session_max_s"] - used
    r = post(client, pid, tok)
    assert r.status_code == 403 and is_login_page(r.text)
    assert_unchanged(conn)


def test_logout_ends_session(project, cfg, conn, proposed, client) -> None:  # type: ignore[no-untyped-def]
    pin.set_pin(PIN, cfg)
    pid = pid_of(project)
    logged_in(client)
    tok = token(client, pid)
    old = client.cookies.get(approval.COOKIE)
    r = client.get("/logout")
    assert r.status_code == 303 and "Max-Age=0" in r.headers["set-cookie"]
    client.cookies.set(approval.COOKIE, old)  # even if the browser kept the cookie, the server forgot it
    r = post(client, pid, tok)
    assert r.status_code == 403 and is_login_page(r.text)
    assert_unchanged(conn)


def test_server_restart_ends_session(project, cfg, conn, proposed, client) -> None:  # type: ignore[no-untyped-def]
    pin.set_pin(PIN, cfg)
    pid = pid_of(project)
    logged_in(client)
    old = client.cookies.get(approval.COOKIE)
    restarted = TestClient(create_app(cfg), base_url=BASE, follow_redirects=False)
    restarted.cookies.set(approval.COOKIE, old)
    assert is_login_page(restarted.get(f"/projects/{pid}/approval").text)
    r = post(restarted, pid, "any-token")
    assert r.status_code == 403 and is_login_page(r.text)
    assert_unchanged(conn)


def test_refused_for_missing_or_reused_token(project, cfg, conn, proposed, client) -> None:  # type: ignore[no-untyped-def]
    pin.set_pin(PIN, cfg)
    pid = pid_of(project)
    logged_in(client)
    assert post(client, pid, None).status_code == 403
    assert post(client, pid, "made-up").status_code == 403
    tok = token(client, pid)
    assert post(client, pid, tok, action="reject", reason="").status_code == 403  # used once (refused: no reason)
    assert post(client, pid, tok).status_code == 403  # reuse refused
    assert_unchanged(conn)


@pytest.mark.parametrize("headers", [
    {"Host": "evil.example:8765"},          # DNS rebinding
    {"Host": "127.0.0.1:9999"},             # wrong port
    {"Origin": "http://evil.example"},      # another website in the browser
    {"Origin": ""},                         # no Origin at all (scripted)
])
def test_approve_refused_for_wrong_host_or_origin(project, cfg, conn, proposed, client, headers) -> None:  # type: ignore[no-untyped-def]
    pin.set_pin(PIN, cfg)
    pid = pid_of(project)
    logged_in(client)
    tok = token(client, pid)
    r = post(client, pid, tok, headers=headers)
    assert r.status_code == 403 and "refused" in r.text
    assert_unchanged(conn)
    assert post(client, pid, tok).status_code == 200  # the refused request did not consume the token


@pytest.mark.parametrize("headers", [
    {"Host": "evil.example:8765"}, {"Host": "127.0.0.1:9999"}, {"Origin": "http://evil.example"}, {"Origin": ""},
])
def test_login_refused_for_wrong_host_or_origin(project, cfg, conn, proposed, client, headers) -> None:  # type: ignore[no-untyped-def]
    pin.set_pin(PIN, cfg)
    r = login(client, headers=headers)
    assert r.status_code == 403 and "refused" in r.text and "set-cookie" not in r.headers
    assert db.one(conn, "SELECT id FROM alerts WHERE kind='pin_failed'") is None  # refused before the PIN check


def test_login_refused_without_pin_set(project, cfg, conn, proposed, client) -> None:  # type: ignore[no-untyped-def]
    pid = pid_of(project)
    html = client.get(f"/projects/{pid}/approval").text
    assert "harness dashboard --set-pin" in html and 'name="token"' not in html
    r = login(client)
    assert r.status_code == 403 and "no owner PIN" in r.text and "set-cookie" not in r.headers
    assert_unchanged(conn)


def test_login_refused_with_wrong_pin(project, cfg, conn, proposed, client) -> None:  # type: ignore[no-untyped-def]
    pin.set_pin(PIN, cfg)
    pid = pid_of(project)
    r = login(client, "000000", f"/projects/{pid}/approval")
    assert r.status_code == 403 and "wrong PIN" in r.text and "set-cookie" not in r.headers
    assert is_login_page(client.get(f"/projects/{pid}/approval").text)
    assert db.one(conn, "SELECT id FROM alerts WHERE kind='pin_failed'")
    assert_unchanged(conn)


def test_login_lockout(project, cfg, conn, proposed, client, clock) -> None:  # type: ignore[no-untyped-def]
    pin.set_pin(PIN, cfg)
    pid = pid_of(project)
    early = logged_in(TestClient(create_app(cfg), base_url=BASE, follow_redirects=False))  # session from before
    for _ in range(cfg["plan"]["pin_max_failures"]):
        assert login(client, "000000", f"/projects/{pid}/approval").status_code == 403
    assert db.one(conn, "SELECT id FROM alerts WHERE kind='pin_locked'")
    assert db.one(conn, "SELECT COUNT(*) AS n FROM alerts WHERE kind='pin_failed'")["n"] == cfg["plan"]["pin_max_failures"]
    r = login(client)  # correct PIN, but locked
    assert r.status_code == 403 and "locked" in r.text and "set-cookie" not in r.headers
    assert_unchanged(conn)
    # an active session is not affected by a later lockout (§10.4)
    assert post(early, pid, token(early, pid)).status_code == 200
    planmod.submit(conn, project, cfg, make_plan(card("T-001")))
    # after pin_lockout_s the correct PIN logs in again
    clock[0] += cfg["plan"]["pin_lockout_s"] + 1
    logged_in(client)
    assert post(client, pid, token(client, pid)).status_code == 200


def test_login_alert_goes_to_all_projects_without_next(project, cfg, conn, proposed, client) -> None:  # type: ignore[no-untyped-def]
    pin.set_pin(PIN, cfg)
    assert login(client, "000000", "/").status_code == 403
    assert db.one(conn, "SELECT id FROM alerts WHERE kind='pin_failed'")


def test_get_is_not_a_write(project, cfg, conn, proposed, client) -> None:  # type: ignore[no-untyped-def]
    pin.set_pin(PIN, cfg)
    pid = pid_of(project)
    logged_in(client)
    tok = token(client, pid)
    r = client.get(f"/projects/{pid}/approval", params={"token": tok, "action": "approve"})
    assert r.status_code == 200
    assert_unchanged(conn)


def test_login_redirect_stays_on_site(project, cfg, client) -> None:  # type: ignore[no-untyped-def]
    pin.set_pin(PIN, cfg)
    assert login(client, next_path="https://evil.example/").headers["location"] == "/"
    client.cookies.clear()
    assert login(client, next_path="//evil.example/x").headers["location"] == "/"


def test_tokens_bound_to_session_project_and_expiry() -> None:
    t = approval.Tokens(ttl_s=10)
    tok = t.issue("s1", 1, "P-1", 1, now=100)
    assert t.take(tok, "s1", 2, now=101) is None  # other project
    tok = t.issue("s1", 1, "P-1", 1, now=100)
    assert t.take(tok, "s2", 1, now=101) is None  # other session
    tok = t.issue("s1", 1, "P-1", 1, now=100)
    assert t.take(tok, "s1", 1, now=111) is None  # expired
    tok = t.issue("s1", 1, "P-1", 1, now=100)
    assert t.take(tok, "s1", 1, now=101) == ("P-1", 1) and t.take(tok, "s1", 1, now=101) is None


def test_sessions_unit() -> None:
    s = approval.Sessions(idle_s=10, max_s=25)
    a = s.create(now=0)
    assert s.touch(a, now=9) and s.touch(a, now=18) and not s.touch(a, now=29)  # idle
    b = s.create(now=0)
    assert s.touch(b, now=9) and s.touch(b, now=18) and not s.touch(b, now=25)  # total
    c = s.create(now=0)
    s.end(c)
    assert not s.touch(c, now=1) and not s.touch(None) and not s.touch("")


def test_dashboard_approval_off(project, cfg, conn, proposed) -> None:  # type: ignore[no-untyped-def]
    toml = project / "harness.toml"
    text = toml.read_text(encoding="utf-8")
    assert "dashboard_approval = true" in text  # installed by harness init from the template
    toml.write_text(text.replace("dashboard_approval = true", "dashboard_approval = false"), encoding="utf-8")
    pcfg = config.load(project)
    assert pcfg["plan"]["dashboard_approval"] is False
    pin.set_pin(PIN, pcfg)
    c = logged_in(TestClient(create_app(pcfg), base_url=BASE, follow_redirects=False))
    html = c.get(f"/projects/{pid_of(project)}/approval").text
    assert "turned off" in html and 'name="token"' not in html
    ok, msg = approval.decide(project, pcfg, plan_id=proposed["plan_id"], revision=1, form=review_form("approve", ""))
    assert not ok and "turned off" in msg
    assert_unchanged(conn)


def test_stale_revision_refused(project, cfg, conn, proposed, client) -> None:  # type: ignore[no-untyped-def]
    pin.set_pin(PIN, cfg)
    pid = pid_of(project)
    logged_in(client)
    tok = token(client, pid)  # issued for revision 1
    planmod.reject(conn, project, proposed["plan_id"], "redo")
    planmod.submit(conn, project, cfg, make_plan(card("T-001")))  # revision 2
    r = post(client, pid, tok)
    assert r.status_code == 403 and "changed since" in r.text
    assert latest(conn)["status"] == "proposed"


def test_overview_and_all_projects_link_to_approval(project, cfg, conn, proposed, client) -> None:  # type: ignore[no-untyped-def]
    pid = pid_of(project)
    assert f'href="/projects/{pid}/approval"' in client.get("/p/projects").text
    assert f'href="/projects/{pid}/approval"' in client.get(f"/projects/{pid}/p/overview").text


def test_session_config_validated(tmp_path: Path) -> None:
    (tmp_path / "harness.toml").write_text("[plan]\nsession_idle_s = 0\n", encoding="utf-8")
    with pytest.raises(config.ConfigError, match="session_idle_s"):
        config.load(tmp_path)
    (tmp_path / "harness.toml").write_text("[plan]\nsession_idle_s = 50000\nsession_max_s = 40000\n", encoding="utf-8")
    with pytest.raises(config.ConfigError, match="must not exceed"):
        config.load(tmp_path)
    d = config.defaults()["plan"]
    assert (d["session_idle_s"], d["session_max_s"]) == (14400, 43200)


# ---------------------------------------------------------------- PIN storage and --set-pin


def test_pin_file_holds_no_plaintext(cfg) -> None:  # type: ignore[no-untyped-def]
    pin.set_pin(PIN, cfg)
    raw = pin.path().read_text(encoding="utf-8")
    data = json.loads(raw)
    assert PIN not in raw and data["algo"] == "scrypt" and data["salt"] and data["hash"]
    assert pin.matches(PIN) and not pin.matches(PIN + "x")
    with pytest.raises(ValueError, match="at least"):
        pin.set_pin("123", cfg)


def test_set_pin_refuses_non_interactive(cfg, monkeypatch, capsys) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(cli, "_interactive", lambda: False)
    assert cli.set_pin(cfg, ask=lambda prompt: pytest.fail("must not prompt")) == 2
    assert "interactive terminal" in capsys.readouterr().err and not pin.exists()
    assert cli.main(["dashboard", "--set-pin"]) == 2  # pytest's stdin is not a terminal


def test_set_pin_interactive_flow(cfg, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(cli, "_interactive", lambda: True)
    answers = iter([PIN, PIN])
    assert cli.set_pin(cfg, ask=lambda prompt: next(answers)) == 0 and pin.matches(PIN)
    # change: current PIN first
    answers = iter(["wrong-one", "135791", "135791"])
    assert cli.set_pin(cfg, ask=lambda prompt: next(answers)) == 1 and pin.matches(PIN)
    answers = iter([PIN, "135791", "135792"])
    assert cli.set_pin(cfg, ask=lambda prompt: next(answers)) == 1 and pin.matches(PIN)
    answers = iter([PIN, "135791", "135791"])
    assert cli.set_pin(cfg, ask=lambda prompt: next(answers)) == 0 and pin.matches("135791")
    answers = iter(["135791", "12", "12"])
    assert cli.set_pin(cfg, ask=lambda prompt: next(answers)) == 1  # too short


# ---------------------------------------------------------------- doctor item 13


def _owner_pin_item(project: Path) -> tuple[str, str, str]:
    rep = doctor.Report()
    doctor.check_owner_pin(rep, config.load(project))
    return rep.items[-1]


def test_doctor_warns_without_pin(project: Path, cfg) -> None:  # type: ignore[no-untyped-def]
    level, name, msg = _owner_pin_item(project)
    assert (level, name) == ("WARN", "owner PIN") and "harness dashboard --set-pin" in msg
    pin.set_pin(PIN, cfg)
    assert _owner_pin_item(project)[0] == "OK"


def test_doctor_run_includes_item_13(project: Path) -> None:
    names = [n for _, n, _ in doctor.run(project, offline=True).items]
    assert "owner PIN" in names


def test_schema_migration_adds_decided_via(tmp_path: Path) -> None:
    import sqlite3

    (tmp_path / ".harness").mkdir()
    old = sqlite3.connect(tmp_path / ".harness" / "harness.db")
    old.executescript("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
                      "INSERT INTO meta VALUES ('schema_version', '1');"
                      "CREATE TABLE plans (plan_id TEXT NOT NULL, revision INTEGER NOT NULL, created_at TEXT NOT NULL,"
                      " goal TEXT NOT NULL, plan_json TEXT NOT NULL, status TEXT NOT NULL, decided_at TEXT,"
                      " reject_reason TEXT, PRIMARY KEY (plan_id, revision));")
    old.close()
    conn = db.connect(tmp_path, config.defaults())
    cols = {r[1] for r in conn.execute("PRAGMA table_info(plans)").fetchall()}
    conn.close()
    assert "decided_via" in cols
