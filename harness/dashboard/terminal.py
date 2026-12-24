"""PowerShell inside the dashboard: one pseudo-terminal per project, shown with xterm.js over a WebSocket.

The shell belongs to the dashboard server, not to the page: leaving the page, reloading it or opening it in a second
tab keeps the shell and what runs in it (usually `harness up`, so the orchestrator). The last
`terminal.scrollback_chars` of output stay in server memory and are replayed to a page that connects. Nothing is
written to disk. Stopping the dashboard server ends its shells and everything started in them.

A shell can do anything the owner can, plan approval included, so a socket is served only to the dashboard's own page
(`Host` and `Origin`) with an owner PIN session. Typing keeps that session alive; once it ends (idle, maximum age or
logout) the socket is closed before the next byte goes either way, and the shell keeps running.

Messages are JSON objects with a type `t`. Page to server: `start` (cols, rows, run), `in` (d), `size` (cols, rows),
`kill`. Server to page: `off` (no shell), `replay` (d: what was shown so far), `out` (d), `exit` (code), `error` (d).
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import signal
import sys
import threading
from collections import deque
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Protocol

from fastapi import WebSocket, WebSocketDisconnect

from ..channel import ENV as CHANNEL_ENV

CLOSE_LOGIN = 4401  # WebSocket close code: the owner session ended, log in again
CLOSE_SLOW = 4408  # the page fell too far behind the output; it reconnects and gets a replay
REINSTALL = "uv tool install --editable . --force"

Message = dict[str, Any]


class Pty(Protocol):
    def read(self) -> str: ...  # blocks; raises EOFError when the shell has ended
    def write(self, data: str) -> None: ...
    def resize(self, cols: int, rows: int) -> None: ...
    def kill(self) -> None: ...
    def exit_code(self) -> int | None: ...


Spawn = Callable[[list[str], Path, dict[str, str], int, int], Pty]


def unavailable() -> str | None:
    """Why this server cannot open terminals, or None."""
    if sys.platform != "win32":
        return "The dashboard terminal works on Windows only."
    missing = [name for module, name in (("winpty", "pywinpty"), ("websockets", "websockets"))
               if importlib.util.find_spec(module) is None]
    if missing:
        return (f"The dashboard terminal needs {' and '.join(missing)}. Stop the dashboard, run `{REINSTALL}` in the "
                "harness folder, then start it again.")
    return None


def shell_env(base: Mapping[str, str]) -> dict[str, str]:
    """The server's environment without what belongs to the session that happened to start the server."""
    drop = {"HARNESS_PROJECT", CHANNEL_ENV, "WT_SESSION", "WT_PROFILE_ID"}
    nested = "CLAUDECODE" in base  # started from inside Claude Code: its session variables would confuse a new one
    return {k: v for k, v in base.items()
            if k not in drop and not (nested and (k == "CLAUDECODE" or k.startswith("CLAUDE_CODE_")))}


class WinPty:
    """ConPTY through pywinpty."""

    def __init__(self, argv: list[str], cwd: Path, env: dict[str, str], cols: int, rows: int) -> None:
        import ctypes
        import shutil
        import subprocess

        from winpty import PTY

        exe = shutil.which(argv[0], path=env.get("PATH") or env.get("Path"))
        if exe is None:
            raise FileNotFoundError(f"{argv[0]} was not found (terminal.shell in harness.toml)")
        if sys.platform == "win32":
            # the background server is started in its own process group, which makes it ignore Ctrl+C; programs it
            # starts inherit that, and Ctrl+C would not stop a running command
            ctypes.windll.kernel32.SetConsoleCtrlHandler(None, False)
        self._pty = PTY(cols, rows)
        args = {"cmdline": " " + subprocess.list2cmdline(argv[1:])} if len(argv) > 1 else {}
        self._pty.spawn(exe, cwd=str(cwd), env="\0".join(f"{k}={v}" for k, v in env.items()) + "\0", **args)

    def read(self) -> str:
        while True:
            data = str(self._pty.read(blocking=True) or "")
            if data:
                return data
            if not self._pty.isalive():
                raise EOFError

    def write(self, data: str) -> None:
        self._pty.write(data)

    def resize(self, cols: int, rows: int) -> None:
        self._pty.set_size(cols, rows)

    def kill(self) -> None:
        """End the shell; Windows then closes its console, which ends the programs started in it."""
        if self._pty.isalive() and self._pty.pid:
            os.kill(self._pty.pid, signal.SIGTERM)  # TerminateProcess

    def exit_code(self) -> int | None:
        code = self._pty.get_exitstatus()
        return None if code is None else int(code)


class Client:
    """One connected page. The reader thread hands messages over with `push`; the socket task takes them with `get`."""

    def __init__(self, loop: asyncio.AbstractEventLoop, limit: int) -> None:
        self._loop = loop
        self._limit = limit
        self._queue: asyncio.Queue[Message] = asyncio.Queue()
        self._waiting = 0  # characters queued; touched on the event loop only
        self.slow = False

    def push(self, msg: Message) -> None:
        try:
            self._loop.call_soon_threadsafe(self._put, msg)
        except RuntimeError:  # the event loop is closed: the server is stopping
            pass

    def _put(self, msg: Message) -> None:
        self._waiting += len(msg.get("d") or "")
        self.slow = self.slow or (msg["t"] == "out" and self._waiting > self._limit)
        self._queue.put_nowait(msg)

    async def get(self) -> Message:
        msg = await self._queue.get()
        self._waiting -= len(msg.get("d") or "")
        return msg


class Terminal:
    """One shell, the output kept for replay, and the pages that watch it."""

    def __init__(self, pty: Pty, scrollback: int) -> None:
        self.pty = pty
        self.alive = True
        self._limit = scrollback
        self._chunks: deque[str] = deque()
        self._size = 0
        self._cut = False
        self._clients: set[Client] = set()
        self._lock = threading.Lock()

    def start(self) -> None:
        threading.Thread(target=self._read, name="dashboard-terminal", daemon=True).start()

    def _read(self) -> None:
        while True:
            try:
                data = self.pty.read()
            except Exception:  # noqa: BLE001 — EOFError, or pywinpty's own error once the console is gone
                break
            with self._lock:
                self._chunks.append(data)
                self._size += len(data)
                while self._size > self._limit and len(self._chunks) > 1:
                    self._size -= len(self._chunks.popleft())
                    self._cut = True
                for c in self._clients:
                    c.push({"t": "out", "d": data})
        code = self.pty.exit_code()
        with self._lock:
            self.alive = False
            for c in self._clients:
                c.push({"t": "exit", "code": code})

    def attach(self, client: Client) -> None:
        """Replay, then live output, with nothing lost or doubled in between."""
        with self._lock:
            text = "".join(self._chunks)
            if self._cut:  # the oldest chunk may start inside an escape sequence: begin at a line
                text = text[text.find("\n") + 1:]
            client.push({"t": "replay", "d": text})
            self._clients.add(client)

    def detach(self, client: Client) -> None:
        with self._lock:
            self._clients.discard(client)


class Terminals:
    """The shells of this server, by project id."""

    def __init__(self, spawn: Spawn | None = None) -> None:
        self._spawn: Spawn = spawn or WinPty
        self._items: dict[int, Terminal] = {}
        self._lock = threading.Lock()

    def get(self, pid: int) -> Terminal | None:
        t = self._items.get(pid)
        return t if t is not None and t.alive else None

    def count(self) -> int:
        return sum(1 for t in list(self._items.values()) if t.alive)

    def open(self, pid: int, root: Path, cfg: dict[str, Any], cols: int, rows: int, client: Client,
             run: bool) -> Terminal:
        """The project's shell, started if there is none, with `client` watching it. `run`: type
        `terminal.start_command` into a shell started here (never into one that is already in use)."""
        t = cfg["terminal"]
        with self._lock:
            term = self.get(pid)
            if term is None:
                term = Terminal(self._spawn(list(t["shell"]), root, shell_env(os.environ), cols, rows),
                                t["scrollback_chars"])
                self._items[pid] = term
                # watch before the first output: the console asks the terminal about itself and waits for the answer,
                # which a page gives to live output only
                term.attach(client)
                term.start()
                if run:
                    term.pty.write(t["start_command"] + "\r")
            else:
                term.attach(client)
            return term

    def kill(self, pid: int) -> None:
        t = self.get(pid)
        if t is not None:
            t.pty.kill()

    def kill_all(self) -> None:
        for pid in list(self._items):
            self.kill(pid)


def _size(msg: Message, cfg: dict[str, Any]) -> tuple[int, int]:
    t = cfg["terminal"]
    return (max(1, min(int(msg["cols"]), t["max_cols"])), max(1, min(int(msg["rows"]), t["max_rows"])))


async def serve(ws: WebSocket, terminals: Terminals, pid: int, root: Path, cfg: dict[str, Any],
                session_ok: Callable[[bool], bool]) -> None:
    """Run one accepted socket until the page leaves or its session ends. `session_ok(used)` tells whether the owner
    session is still valid; `used=True` also counts as activity."""
    client = Client(asyncio.get_running_loop(), cfg["terminal"]["scrollback_chars"])
    watching = terminals.get(pid)
    if watching is not None:
        watching.attach(client)
    else:
        client.push({"t": "off"})

    async def to_page() -> int:
        while True:
            msg = await client.get()
            if not session_ok(False):
                return CLOSE_LOGIN
            if client.slow:
                return CLOSE_SLOW
            await ws.send_json(msg)

    async def from_page() -> int | None:
        nonlocal watching
        while True:
            try:
                msg = await ws.receive_json()
                kind = msg["t"]
                if not session_ok(kind != "size"):
                    return CLOSE_LOGIN
                if kind == "start":
                    if watching is None or not watching.alive:
                        if watching is not None:
                            watching.detach(client)
                        cols, rows = _size(msg, cfg)
                        try:
                            watching = await asyncio.to_thread(terminals.open, pid, root, cfg, cols, rows, client,
                                                               bool(msg.get("run")))
                        except Exception as e:  # noqa: BLE001 — shown on the page; pywinpty has its own error type
                            client.push({"t": "error", "d": f"The shell did not start: {e}"})
                elif watching is None or not watching.alive:
                    continue
                elif kind == "in":
                    await asyncio.to_thread(watching.pty.write, str(msg["d"]))
                elif kind == "size":
                    await asyncio.to_thread(watching.pty.resize, *_size(msg, cfg))
                elif kind == "kill":
                    await asyncio.to_thread(terminals.kill, pid)
            except WebSocketDisconnect:
                return None
            except (KeyError, TypeError, ValueError):
                continue  # not a message this page sends
            except Exception as e:  # noqa: BLE001 — the shell ended between the check and the write
                if watching is not None and watching.alive:
                    client.push({"t": "error", "d": f"The shell did not take the input: {e}"})

    tasks = [asyncio.create_task(to_page()), asyncio.create_task(from_page())]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        code = next((t.result() for t in done if t.exception() is None and t.result() is not None), None)
    finally:
        for t in tasks:
            t.cancel()
        if watching is not None:  # before the wait, which a cancelled server task does not get past
            watching.detach(client)
        # not `gather`: cancelled here, it raises a new CancelledError without the message anyio knows its own by
        await asyncio.wait(tasks)
        for t in tasks:
            if not t.cancelled():
                t.exception()  # read it, or asyncio logs it as never retrieved
    if code is not None:
        try:
            await ws.close(code)
        except RuntimeError:  # the page closed it first
            pass
