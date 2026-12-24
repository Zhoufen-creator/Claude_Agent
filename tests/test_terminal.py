"""The dashboard terminal: who may open it, replay and live output, and one run with a real PowerShell."""

from __future__ import annotations

import os
import queue
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from harness import channel, config, db, owner, status
from harness.dashboard import approval, queries, terminal
from harness.dashboard.app import create_app
from tests.conftest import card, make_plan, submit_and_approve
from tests.test_approval import BASE, PIN, logged_in, pid_of

ORIGIN = {"Origin": BASE}
JSON = {**ORIGIN, "Content-Type": "application/json"}


class FakePty:
    """Echoes input; `kill` or typing `exit` ends it."""

    def __init__(self, argv: list[str], cwd: Path, env: dict[str, str], cols: int, rows: int) -> None:
        self.argv, self.cwd, self.env = argv, cwd, env
        self.sizes = [(cols, rows)]
        self.typed: list[str] = []
        self.out: queue.Queue[str | None] = queue.Queue()
        self.out.put("PS> ")

    def read(self) -> str:
        data = self.out.get(timeout=10)
        if data is None:
            raise EOFError
        return data

    def write(self, data: str) -> None:
        self.typed.append(data)
        self.out.put(None if data == "exit\r" else data)

    def resize(self, cols: int, rows: int) -> None:
        self.sizes.append((cols, rows))

    def kill(self) -> None:
        self.out.put(None)

    def exit_code(self) -> int | None:
        return 0


class Shells(terminal.Terminals):
    def __init__(self) -> None:
        self.ptys: list[FakePty] = []

        def spawn(*args: Any) -> FakePty:
            self.ptys.append(FakePty(*args))
            return self.ptys[-1]

        super().__init__(spawn)


@pytest.fixture
def shells(monkeypatch: pytest.MonkeyPatch) -> Iterator[Shells]:
    monkeypatch.setattr(terminal, "unavailable", lambda: None)
    s = Shells()
    yield s
    s.kill_all()


@pytest.fixture
def client(project: Path, cfg, shells: Shells) -> TestClient:  # type: ignore[no-untyped-def]
    from harness import pin

    pin.set_pin(PIN, cfg)
    return logged_in(TestClient(create_app(cfg, shells), base_url=BASE, follow_redirects=False))


def ws_url(project: Path) -> str:
    return f"{BASE.replace('http', 'ws', 1)}/projects/{pid_of(project)}/terminal/ws"


def until(ws: Any, text: str) -> str:
    """Output frames up to and including `text`."""
    got = ""
    while text not in got:
        m = ws.receive_json()
        assert m["t"] in ("out", "replay"), m
        got += m["d"]
    return got


def start(ws: Any, run: bool = False) -> None:
    assert ws.receive_json() == {"t": "off"}
    ws.send_json({"t": "start", "cols": 100, "rows": 30, "run": run})
    assert ws.receive_json() == {"t": "replay", "d": ""}


# ---------------------------------------------------------------- who may use it


def test_page_needs_the_owner_login(project: Path, cfg, shells: Shells, client: TestClient) -> None:  # type: ignore[no-untyped-def]
    path = f"/projects/{pid_of(project)}/terminal"
    assert "/static/terminal.js" in client.get(path).text
    stranger = TestClient(create_app(cfg, shells), base_url=BASE, follow_redirects=False)
    page = stranger.get(path).text
    assert "Owner login" in page and f'value="{path}"' in page and "terminal.js" not in page


def test_socket_without_a_session_gets_nothing(project: Path, cfg, shells: Shells) -> None:  # type: ignore[no-untyped-def]
    stranger = TestClient(create_app(cfg, shells), base_url=BASE)
    with stranger.websocket_connect(ws_url(project), headers=ORIGIN) as ws:
        with pytest.raises(WebSocketDisconnect) as e:
            ws.receive_json()
    assert e.value.code == terminal.CLOSE_LOGIN and shells.ptys == []


@pytest.mark.parametrize("headers", [{}, {"Origin": "http://evil.example"}, {"Origin": "http://127.0.0.1:9999"},
                                     {**ORIGIN, "Host": "evil.example:8765"}])
def test_socket_from_another_page_is_refused_before_the_handshake(project: Path, client: TestClient, shells: Shells,
                                                                  headers: dict[str, str]) -> None:
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect(ws_url(project), headers=headers):
            pass
    assert shells.ptys == []


def test_logout_cuts_the_socket_and_keeps_the_shell(project: Path, client: TestClient, shells: Shells) -> None:
    with client.websocket_connect(ws_url(project), headers=ORIGIN) as ws:
        start(ws)
        until(ws, "PS> ")
        client.get("/logout")
        ws.send_json({"t": "in", "d": "secret\r"})
        with pytest.raises(WebSocketDisconnect) as e:
            ws.receive_json()
    assert e.value.code == terminal.CLOSE_LOGIN
    assert shells.ptys[0].typed == [] and shells.count() == 1


def test_output_stops_when_the_session_ends_even_without_typing(project: Path, client: TestClient, shells: Shells) -> None:
    with client.websocket_connect(ws_url(project), headers=ORIGIN) as ws:
        start(ws)
        until(ws, "PS> ")
        client.get("/logout")
        shells.ptys[0].out.put("later output")
        with pytest.raises(WebSocketDisconnect) as e:
            ws.receive_json()
    assert e.value.code == terminal.CLOSE_LOGIN


def test_watching_does_not_keep_a_session_alive() -> None:
    s = approval.Sessions(idle_s=10, max_s=100)
    token = s.create(now=0)
    assert s.valid(token, now=9) and not s.valid(token, now=11) and not s.valid(None)
    token = s.create(now=0)
    assert s.touch(token, now=9) and s.valid(token, now=18)


def test_switched_off_in_the_project(project: Path, client: TestClient, shells: Shells) -> None:
    p = project / "harness.toml"
    text = p.read_text(encoding="utf-8")
    i = text.index("[terminal]")
    p.write_text(text[:i] + text[i:].replace("enabled = true", "enabled = false", 1), encoding="utf-8")
    assert "terminal.enabled = false" in client.get(f"/projects/{pid_of(project)}/terminal").text
    with client.websocket_connect(ws_url(project), headers=ORIGIN) as ws:
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()
    assert shells.ptys == []


# ---------------------------------------------------------------- the shell


def test_start_harness_types_the_command_in_the_project_folder(project: Path, client: TestClient, shells: Shells,
                                                               monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "cli")
    monkeypatch.setenv("HARNESS_PROJECT", "C:/other")
    monkeypatch.setenv(channel.ENV, "1")
    with client.websocket_connect(ws_url(project), headers=ORIGIN) as ws:
        start(ws, run=True)
        until(ws, "harness up\r")
    pty = shells.ptys[0]
    assert pty.argv == ["powershell.exe", "-NoLogo"] and pty.cwd == project and pty.sizes == [(100, 30)]
    assert pty.typed == ["harness up\r"]
    assert not {"CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "HARNESS_PROJECT", channel.ENV} & set(pty.env)


def test_claude_settings_of_the_owner_are_kept() -> None:
    assert terminal.shell_env({"CLAUDE_CODE_USE_X": "1", "PATH": "p"}) == {"CLAUDE_CODE_USE_X": "1", "PATH": "p"}


def test_a_reopened_page_sees_the_same_shell(project: Path, client: TestClient, shells: Shells) -> None:
    with client.websocket_connect(ws_url(project), headers=ORIGIN) as ws:
        start(ws)
        ws.send_json({"t": "in", "d": "xin chào ✓"})
        until(ws, "xin chào ✓")
    shells.ptys[0].out.put(" while away")
    for _ in range(100):
        t = shells.get(pid_of(project))
        if t and "while away" in "".join(t._chunks):
            break
        time.sleep(0.02)
    with client.websocket_connect(ws_url(project), headers=ORIGIN) as ws:
        assert ws.receive_json() == {"t": "replay", "d": "PS> xin chào ✓ while away"}
        ws.send_json({"t": "start", "cols": 80, "rows": 20, "run": True})  # already running: nothing starts or is typed
        ws.send_json({"t": "in", "d": "abc"})
        assert until(ws, "abc") == "abc"
    assert len(shells.ptys) == 1 and "harness up\r" not in shells.ptys[0].typed


def test_exit_kill_and_a_new_shell(project: Path, client: TestClient, shells: Shells) -> None:
    with client.websocket_connect(ws_url(project), headers=ORIGIN) as ws:
        start(ws)
        until(ws, "PS> ")
        assert client.get("/terminals").json() == {"open": 1}
        ws.send_json({"t": "in", "d": "exit\r"})
        assert ws.receive_json() == {"t": "exit", "code": 0}
        assert client.get("/terminals").json() == {"open": 0}
        ws.send_json({"t": "start", "cols": 100, "rows": 30, "run": False})
        assert ws.receive_json() == {"t": "replay", "d": ""}
        until(ws, "PS> ")
        ws.send_json({"t": "kill"})
        assert ws.receive_json()["t"] == "exit"
    assert len(shells.ptys) == 2


def test_bad_messages_and_sizes_do_no_harm(project: Path, client: TestClient, shells: Shells, cfg) -> None:  # type: ignore[no-untyped-def]
    with client.websocket_connect(ws_url(project), headers=ORIGIN) as ws:
        start(ws)
        for bad in ([], {}, {"t": "size"}, {"t": "size", "cols": "x", "rows": 1}, {"t": "nope"}, {"t": "in"}):
            ws.send_json(bad)
        ws.send_json({"t": "size", "cols": 10**9, "rows": -5})
        ws.send_json({"t": "in", "d": "still here"})
        until(ws, "still here")
    assert shells.ptys[0].sizes == [(100, 30), (cfg["terminal"]["max_cols"], 1)]


def test_a_shell_that_cannot_start_is_reported(project: Path, client: TestClient, shells: Shells,
                                               monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*_a: Any) -> Any:
        raise FileNotFoundError("powershell.exe was not found")

    monkeypatch.setattr(shells, "_spawn", fail)
    with client.websocket_connect(ws_url(project), headers=ORIGIN) as ws:
        assert ws.receive_json() == {"t": "off"}
        ws.send_json({"t": "start", "cols": 80, "rows": 20, "run": False})
        m = ws.receive_json()
    assert m["t"] == "error" and "was not found" in m["d"] and shells.count() == 0


def test_replay_is_bounded_and_begins_at_a_line() -> None:
    import asyncio

    async def run() -> str:
        pty = FakePty([], Path(), {}, 1, 1)
        for i in range(50):
            pty.out.put(f"line {i}\r\n")
        pty.out.put(None)
        t = terminal.Terminal(pty, 100)
        t._read()
        c = terminal.Client(asyncio.get_running_loop(), 100)
        t.attach(c)
        return str((await c.get())["d"])

    text = asyncio.run(run())
    assert len(text) <= 100 and text.startswith("line ") and text.endswith("line 49\r\n")


def test_a_page_that_falls_behind_is_dropped() -> None:
    import asyncio

    async def run() -> tuple[bool, bool]:
        c = terminal.Client(asyncio.get_running_loop(), 10)
        c.push({"t": "replay", "d": "x" * 50})  # a long replay alone is fine
        await asyncio.sleep(0)
        first = c.slow
        await c.get()
        c.push({"t": "out", "d": "y" * 11})
        await asyncio.sleep(0)
        return first, c.slow

    assert asyncio.run(run()) == (False, True)


def test_project_with_an_open_terminal_stays_on_the_list(project: Path, client: TestClient, shells: Shells) -> None:
    pid = pid_of(project)
    with client.websocket_connect(ws_url(project), headers=ORIGIN) as ws:
        start(ws)
        r = client.post(f"/projects/{pid}/remove", json={}, headers=JSON)
        assert r.status_code == 409 and "terminal is still open" in r.json()["message"]
        ws.send_json({"t": "in", "d": "exit\r"})
        while ws.receive_json()["t"] != "exit":
            pass
    assert client.post(f"/projects/{pid}/remove", json={}, headers=JSON).status_code == 200


@pytest.mark.parametrize(("key", "value"), [("shell", []), ("shell", "powershell"), ("start_command", " "),
                                            ("enabled", "yes"), ("scrollback_chars", 0), ("max_cols", 0)])
def test_config_checks_the_terminal_section(key: str, value: Any) -> None:
    cfg = config.defaults()
    assert config.validate(cfg) == []
    cfg["terminal"][key] = value
    [msg] = config.validate(cfg)
    assert msg.startswith(f"terminal.{key}")


# ---------------------------------------------------------------- questions in the terminal, limits on the board


def _event(conn: Any, name: str, payload: str = "{}") -> int:
    with db.tx(conn):
        cur = conn.execute("INSERT INTO events(ts, session_id, hook_event, payload_json) VALUES (?,?,?,?)",
                           (db.now(), "orch", name, payload))
    return int(cur.lastrowid)


def test_badge_when_the_orchestrator_waits(project: Path, cfg, conn, client: TestClient) -> None:  # type: ignore[no-untyped-def]
    assert queries.terminal_waiting(conn) == 0
    with db.tx(conn):
        conn.execute("INSERT INTO sessions(session_id, agent_type, started_at) VALUES ('orch', 'orchestrator', ?)",
                     (db.now(),))
    _event(conn, "PostToolUse")
    assert queries.terminal_waiting(conn) == 0
    stop = _event(conn, "Stop")
    assert queries.terminal_waiting(conn) == stop
    _event(conn, "Notification", '{"notification_type": "idle_prompt"}')
    assert queries.terminal_waiting(conn) == stop  # still the same wait: the badge does not come back once seen
    assert client.get(f"/projects/{pid_of(project)}/p/badges").json()["terminal_id"] == stop
    prompt = _event(conn, "Notification", '{"notification_type": "permission_prompt"}')
    assert queries.terminal_waiting(conn) == prompt
    _event(conn, "SessionEnd")
    assert queries.terminal_waiting(conn) == 0


def test_board_button_lifts_the_limit_and_tells_the_orchestrator(project: Path, cfg, conn, client: TestClient,  # type: ignore[no-untyped-def]
                                                                 shells: Shells) -> None:
    submit_and_approve(conn, project, cfg, make_plan(card("T-001")))
    url = f"/projects/{pid_of(project)}"
    before = [m["id"] for m in owner.unseen(conn)]
    r = client.post(f"{url}/usage/allow", json={}, headers=JSON)
    assert r.status_code == 409 and "nothing changed" in r.json()["message"]
    assert "data-allow-usage" not in client.get(f"{url}/p/overview").text
    with db.tx(conn):
        conn.execute("INSERT INTO usage_snapshots(ts, session_id, five_hour_pct, five_hour_resets_at, seven_day_pct,"
                     " seven_day_resets_at) VALUES (?, 's', 90, 2000000000, 10, 2000000000)", (db.now(),))
    assert status.budget(conn, cfg, None)["stop"]
    assert "data-allow-usage" in client.get(f"{url}/p/overview").text
    stranger = TestClient(create_app(cfg, shells), base_url=BASE)
    assert stranger.post(f"{url}/usage/allow", json={}, headers=JSON).status_code == 401
    assert client.post(f"{url}/usage/allow", json={}, headers={**JSON, "Origin": "http://evil.example"}).status_code == 403
    assert status.budget(conn, cfg, None)["stop"]  # nobody else lifted it
    r = client.post(f"{url}/usage/allow", json={}, headers=JSON)
    assert r.status_code == 200 and "5-hour" in r.json()["message"]
    assert status.budget(conn, cfg, None)["stop"] is None
    [m] = [m for m in owner.unseen(conn) if m["id"] not in before]
    assert m["kind"] == "answer" and "continue" in m["body"]


@pytest.mark.parametrize("steps", range(8))
def test_a_socket_cancelled_while_it_closes_ends_cleanly(cfg, steps: int) -> None:  # type: ignore[no-untyped-def]
    """The page leaves and the server task is cancelled `steps` turns of the event loop later (a server going down)."""
    import asyncio

    import anyio

    class Pty:
        def exit_code(self) -> int:
            return 0

    shell = terminal.Terminal(Pty(), 1000)  # type: ignore[arg-type]
    shells = terminal.Terminals()
    shells.get = lambda pid: shell  # type: ignore[method-assign,assignment]

    async def scenario() -> bool:
        left = asyncio.Event()

        class Page:
            async def receive_json(self) -> dict[str, str]:
                await left.wait()
                raise WebSocketDisconnect(1000)

            async def send_json(self, msg: dict[str, str]) -> None:
                pass

        async def stop(scope: anyio.CancelScope) -> None:
            while not shell._clients:
                await asyncio.sleep(0)
            left.set()
            for _ in range(steps):
                await asyncio.sleep(0)
            scope.cancel()

        with anyio.CancelScope() as scope:
            stopper = asyncio.create_task(stop(scope))
            await terminal.serve(Page(), shells, 1, Path("."), cfg, lambda used: True)  # type: ignore[arg-type]
            await anyio.sleep_forever()
        await stopper
        return scope.cancelled_caught

    assert asyncio.run(scenario())  # CancelledError must not get out of the scope
    assert not shell._clients  # the page is no longer attached to the shell


# ---------------------------------------------------------------- real PowerShell


@pytest.mark.skipif(sys.platform != "win32", reason="ConPTY is Windows only")
def test_ctrl_c_stops_a_command_although_the_server_ignores_it(project: Path, cfg) -> None:  # type: ignore[no-untyped-def]
    import ctypes

    ctypes.windll.kernel32.SetConsoleCtrlHandler(None, True)  # as in a server started in its own process group
    pty = terminal.WinPty(cfg["terminal"]["shell"] + ["-NoProfile"], project, terminal.shell_env(dict(os.environ)), 100, 30)
    out: queue.Queue[str] = queue.Queue()

    def read() -> None:
        try:
            while True:
                out.put(pty.read())
        except EOFError:
            pass

    def wait_for(text: str) -> None:
        got = ""
        while text not in got:
            got += out.get(timeout=15)

    threading.Thread(target=read, daemon=True).start()
    try:
        wait_for("PS ")
        pty.write("echo ('sl' + 'eeping'); Start-Sleep 60\r")
        wait_for("sleeping")
        time.sleep(0.5)
        pty.write("\x03")
        wait_for("PS ")  # the prompt is back long before the 60 seconds
    finally:
        pty.kill()


@pytest.mark.skipif(sys.platform != "win32", reason="ConPTY is Windows only")
def test_real_powershell(project: Path, cfg) -> None:  # type: ignore[no-untyped-def]
    from harness import pin

    assert terminal.unavailable() is None
    pin.set_pin(PIN, cfg)
    real = terminal.Terminals()
    c = logged_in(TestClient(create_app(cfg, real), base_url=BASE, follow_redirects=False))
    try:
        with c.websocket_connect(ws_url(project), headers=ORIGIN) as ws:
            start(ws)
            ws.send_json({"t": "in", "d": "echo ('Tiếng ' + 'Việt ✓'); (Get-Location).Path.Length; exit 7\r"})
            got = until(ws, "Tiếng Việt ✓")
            while (m := ws.receive_json())["t"] == "out":
                got += m["d"]
        assert m == {"t": "exit", "code": 7}
        assert str(len(str(project))) in got
        assert real.count() == 0
    finally:
        real.kill_all()
