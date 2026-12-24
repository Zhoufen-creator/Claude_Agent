"""`harness up`: one command to start work in a project.

Steps: install harness files if missing, `doctor --offline` (stops on FAIL; offline so no Jev quota is spent),
register the project, start the all-projects dashboard in the background unless it already answers and print its
URL (no browser, D-121 revised), then run `claude --agent orchestrator` in this terminal (with the owner channel flag
and `HARNESS_CHANNEL=1` when `channel.enabled`, D-126).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
import webbrowser
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from . import channel, compat, config, registry
from .dashboard.app import APP_ID, PID_NAME, url
from .platform import which

LOG_NAME = "dashboard.log"


def dashboard_state(cfg: dict[str, Any]) -> str:
    """'ours' if a harness dashboard answers on the port, 'other' if something else does, 'none' otherwise."""
    timeout = cfg["dashboard"]["start_poll_s"] * 4
    try:
        with urllib.request.urlopen(url(cfg).rstrip("/") + "/healthz", timeout=timeout) as r:  # noqa: S310 (loopback)
            return "ours" if json.loads(r.read().decode("utf-8")).get("app") == APP_ID else "other"
    except urllib.error.HTTPError:
        return "other"
    except (OSError, ValueError):
        return "none"


def _server_python() -> str:
    """On Windows use pythonw.exe: a uv/venv python.exe is a launcher whose real interpreter would open its own
    console window when started without one, and closing that window would stop the server."""
    exe = Path(sys.executable)
    if os.name == "nt":
        w = exe.with_name("pythonw.exe")
        if w.is_file():
            return str(w)
    return str(exe)


def start_dashboard(root: Path, port: int) -> subprocess.Popen[bytes]:
    """Background server with no window; it outlives the terminal that started it. Output goes to the log file."""
    log = registry.app_dir() / LOG_NAME
    log.parent.mkdir(parents=True, exist_ok=True)
    argv = [_server_python(), "-m", "harness.cli", "--project", str(root), "dashboard", "--foreground", "--port", str(port)]
    with log.open("ab") as fh:
        kw: dict[str, Any] = {"stdin": subprocess.DEVNULL, "stdout": fh, "stderr": fh, "close_fds": True}
        if os.name != "nt":
            return subprocess.Popen(argv, start_new_session=True, **kw)
        flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        try:  # leave the terminal's job object too, so closing the terminal cannot take the server with it
            return subprocess.Popen(argv, creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB, **kw)
        except OSError:  # the job does not allow breakaway
            return subprocess.Popen(argv, creationflags=flags, **kw)


def ensure_dashboard(root: Path, cfg: dict[str, Any], state: Callable[[dict[str, Any]], str] = dashboard_state,
                     start: Callable[[Path, int], Any] = start_dashboard) -> tuple[bool, str]:
    """(ok, message). Starts the server only if nothing answers on the port."""
    d = cfg["dashboard"]
    s = state(cfg)
    if s == "ours":
        return True, f"dashboard already running at {url(cfg)}"
    if s == "other":
        return False, f"port {d['port']} is used by another program; set [dashboard].port in harness.toml"
    start(root, d["port"])
    deadline = time.monotonic() + d["start_timeout_s"]
    while time.monotonic() < deadline:
        if state(cfg) == "ours":
            return True, f"dashboard started at {url(cfg)} (log: {registry.app_dir() / LOG_NAME})"
        time.sleep(d["start_poll_s"])
    return False, f"dashboard did not answer within {d['start_timeout_s']} s; see {registry.app_dir() / LOG_NAME}"


def open_browser(target: str, browser: str) -> str:
    if browser == "none":
        return f"open {target} in your browser"
    if browser == "edge" and os.name == "nt":
        try:
            os.startfile(f"microsoft-edge:{target}")  # Windows-only API
            return f"opened {target} in Edge"
        except OSError:
            pass
    webbrowser.open(target)
    return f"opened {target} in the default browser"


def up(root: Path, *, init: Callable[[Path], list[str]], claude: bool = True,
       out: Callable[[str], None] = print) -> int:
    """`harness up` (ARCHITECTURE §10.3). Never opens a browser (D-121 revised): it prints the dashboard URL."""
    from . import doctor

    if not (root / ".git").exists():
        out(f"{root} is not a git repository root. The harness needs the project folder to be the git root (D-119):"
            " run `git init` here, or run `harness up` from the project root.")
        return 1
    if not (root / config.CONFIG_NAME).is_file():
        out("harness not installed here; running harness init:")
        for m in init(root):
            out(f"  {m}")
    cfg = config.load(root)

    rep = doctor.run(root, offline=True)
    out(rep.render())
    if rep.failed:
        out("\nharness doctor reported FAIL; fix the items above and run `harness up` again.")
        return 1

    pid = registry.register(root, cfg)
    ok, msg = ensure_dashboard(root, cfg)
    out(msg)
    if ok:
        out(f"dashboard: {url(cfg, pid)}  (open it with `harness dashboard`)")

    if not claude:
        return 0
    exe = which("claude")
    if not exe:
        out("claude not found on PATH; install Claude Code, then run: claude --agent orchestrator")
        return 1
    args, env = claude_command(exe, cfg)
    if cfg["channel"]["enabled"]:
        out('owner channel on: Claude Code asks once to confirm development channels; choose '
            '"I am using this for local development" (D-126)')
    out(f"\nstarting the orchestrator in {root} (exit Claude Code to return here)\n")
    return subprocess.call(args, cwd=root, env=env)


def claude_command(exe: str, cfg: dict[str, Any], base_env: Mapping[str, str] | None = None
                   ) -> tuple[list[str], dict[str, str]]:
    """The orchestrator command line and its environment: `[session]`, and `HARNESS_CHANNEL=1` with `channel.enabled`.
    `--model` names the exact ID of `[models].opus`: a subagent asked for with the alias of its parent's family runs on
    the parent's exact version, not on the ANTHROPIC_DEFAULT_*_MODEL pin, so the orchestrator's own version decides
    what every `opus` run gets (reports/M9-report.md). It wins over `model:` in orchestrator.md.
    The environment settings hold for that process only (and the MCP servers it spawns), never in the user environment (ARCHITECTURE §10.3,
    §10.6). A `[session]` variable the owner already set in the shell wins."""
    args = [exe, "--agent", "orchestrator", "--model", cfg["models"]["opus"]]
    env = dict(os.environ if base_env is None else base_env)
    s = cfg["session"]
    if s["auto_compact_window"]:
        env.setdefault(compat.ENV_COMPACT_WINDOW, str(s["auto_compact_window"]))
    if not s["claudeai_connectors"]:
        env.setdefault(compat.ENV_CLAUDEAI_CONNECTORS, "false")
    if cfg["channel"]["enabled"]:
        env[channel.ENV] = "1"
        args += ["--dangerously-load-development-channels", "server:harness"]
    return args, env


def open_terminals(cfg: dict[str, Any]) -> int:
    """How many shells the running dashboard holds (0 when it does not answer)."""
    try:
        with urllib.request.urlopen(url(cfg).rstrip("/") + "/terminals",  # noqa: S310 (loopback)
                                    timeout=cfg["dashboard"]["start_poll_s"] * 4) as r:
            return int(json.loads(r.read().decode("utf-8"))["open"])
    except (OSError, ValueError, KeyError, TypeError):
        return 0


def stop_dashboard(cfg: dict[str, Any], out: Callable[[str], None] = print, force: bool = False) -> int:
    """`harness dashboard --down`: stop the background dashboard through its PID file (replaces `harness down`).
    Its terminals end with it, so with open ones it asks for `--force`."""
    import signal

    n = 0 if force else open_terminals(cfg)
    if n:
        out(f"{n} dashboard terminal{'s are' if n > 1 else ' is'} still open; stopping the dashboard ends the Claude Code "
            "session in it. Exit it on the Terminal page first, or run `harness dashboard --down --force`.")
        return 1
    pid_file = registry.app_dir() / PID_NAME
    if not pid_file.exists():
        out("no dashboard pid file; " + ("but one answers on the port: stop it where it runs"
                                         if dashboard_state(cfg) == "ours" else "nothing to stop"))
        return 0
    pid = int(pid_file.read_text(encoding="utf-8").strip())
    try:
        os.kill(pid, signal.SIGTERM)  # TerminateProcess on Windows
        out(f"stopped dashboard (pid {pid})")
    except OSError:
        out(f"dashboard pid {pid} was not running")
    pid_file.unlink(missing_ok=True)
    return 0


def open_dashboard(root: Path, cfg: dict[str, Any], browser: bool = True, out: Callable[[str], None] = print,
                   ensure: Callable[..., tuple[bool, str]] | None = None) -> int:
    """`harness dashboard`: background server (started only if needed), then the browser."""
    pid = registry.try_register(root, cfg) if (root / config.CONFIG_NAME).is_file() else None
    ok, msg = (ensure or ensure_dashboard)(root, cfg)
    out(msg)
    if not ok:
        return 1
    if browser:  # inside a project: open its board; elsewhere: the all-projects page
        out(open_browser(url(cfg, pid), cfg["dashboard"]["browser"]))
    return 0
