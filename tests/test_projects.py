"""Machine-wide project registry, the all-projects dashboard page, `harness projects` and `harness up`."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest
from conftest import card, load_payload, make_plan, submit_and_approve
from fastapi.testclient import TestClient
from test_misc import SL

from harness import cli, config, db, launcher, registry, service, statusline
from harness.dashboard.app import create_app
from harness.hooks import run


def make_project(base: Path, name: str) -> Path:
    p = base / name
    p.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=p, check=True)
    cli.init_project(p)
    return p


def test_register_is_idempotent_and_case_insensitive_on_windows(tmp_path: Path) -> None:
    cfg = config.defaults()
    a = registry.register(tmp_path, cfg)
    assert registry.register(tmp_path, cfg) == a
    assert len(registry.projects(cfg)) == 1
    assert registry.find(str(a), cfg)["root"] == str(tmp_path.resolve())
    assert registry.find(str(tmp_path), cfg)["id"] == a
    assert registry.remove(a, cfg) and registry.projects(cfg) == []
    assert not registry.remove(a, cfg)


def test_registry_location_env(isolated_registry: Path) -> None:
    assert registry.path() == isolated_registry


def test_init_and_session_start_register(project: Path, tmp_path: Path) -> None:
    cfg = config.load(project)
    assert [p["root"] for p in registry.projects(cfg)] == [str(project.resolve())]
    registry.remove(registry.projects(cfg)[0]["id"], cfg)
    p = load_payload("session_start")
    p["cwd"] = str(project)
    p.pop("agent_id", None)
    run("session-start", _Stdin(p), _Out())
    assert [x["root"] for x in registry.projects(cfg)] == [str(project.resolve())]


class _Stdin:
    def __init__(self, payload: dict[str, Any]) -> None:
        import json

        self.text = json.dumps(payload)

    def read(self) -> str:
        return self.text


class _Out:
    def __init__(self) -> None:
        self.text = ""

    def write(self, s: str) -> None:
        self.text += s


def test_all_projects_page(tmp_path: Path) -> None:
    a = make_project(tmp_path, "alpha")
    (a / "README.md").write_text("# Project\n", encoding="utf-8")
    make_project(tmp_path, "beta")
    gone = make_project(tmp_path, "gone")
    cfg = config.load(a)
    conn = db.connect(a, cfg)
    try:
        submit_and_approve(conn, a, cfg, make_plan(card("T-001", context=["README.md#Project"]),
                                                    card("T-002", ["T-001"], context=["README.md#Project"])))
        service.route_task(conn, a, cfg, "T-001", "work")
        statusline.record_snapshot(conn, SL)
        db.add_alert(conn, "warn", "x", "something")
    finally:
        conn.close()
    import shutil

    shutil.rmtree(gone)
    html = TestClient(create_app(cfg)).get("/p/projects").text
    assert "alpha" in html and "beta" in html and "Folder was moved or deleted" in html
    assert "0/2" in html and str(a) not in html.replace(f'title="{a}"', "")
    assert "42%" in html and "18%" in html  # account usage taken from whichever project reported it
    assert "No plan yet" in html  # beta


def test_project_summary_states(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    from harness import plan as planmod
    from harness.dashboard import queries

    assert queries.project_summary(conn, cfg)["state"] == "idle"
    planmod.submit(conn, project, cfg, make_plan(card("T-001")))
    assert queries.project_summary(conn, cfg)["state"] == "awaiting approval"


def test_projects_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    a = make_project(tmp_path, "alpha")
    assert cli.main(["--project", str(a), "projects"]) == 0
    assert "alpha" in capsys.readouterr().out
    assert cli.main(["--project", str(a), "projects", "remove", str(a)]) == 0
    assert cli.main(["--project", str(a), "projects", "remove", str(a)]) == 1
    assert cli.main(["--project", str(a), "projects", "add", str(a)]) == 0
    assert cli.main(["--project", str(a), "projects", "add", str(tmp_path)]) == 1


def test_ensure_dashboard_starts_once() -> None:
    cfg = config.defaults()
    cfg["dashboard"]["start_poll_s"] = 0
    states = iter(["none", "none", "ours"])
    started: list[Path] = []
    ok, msg = launcher.ensure_dashboard(Path("."), cfg, state=lambda c: next(states), start=lambda r, port: started.append(r))
    assert ok and "started" in msg and len(started) == 1
    ok, msg = launcher.ensure_dashboard(Path("."), cfg, state=lambda c: "ours", start=lambda r, port: started.append(r))
    assert ok and "already running" in msg and len(started) == 1
    ok, msg = launcher.ensure_dashboard(Path("."), cfg, state=lambda c: "other", start=lambda r, port: started.append(r))
    assert not ok and "another program" in msg


def test_up_runs_everything(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    p = tmp_path / "proj"
    p.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=p, check=True)
    calls: dict[str, Any] = {}

    class Rep:
        failed = False

        def render(self) -> str:
            return "doctor ok"

    def fake_doctor(root: Path, offline: bool = False) -> Rep:
        calls["doctor"] = offline
        return Rep()

    monkeypatch.setattr("harness.doctor.run", fake_doctor)
    monkeypatch.setattr(launcher, "ensure_dashboard", lambda root, cfg: (True, "dashboard ok"))
    monkeypatch.setattr(launcher, "open_browser", lambda target, browser: pytest.fail("harness up opens no browser"))
    monkeypatch.setattr(launcher, "which", lambda name: "claude.exe")
    monkeypatch.setattr(launcher.subprocess, "call",
                        lambda argv, cwd, env=None: calls.setdefault("claude", (argv, cwd)) and 0)
    lines: list[str] = []
    assert launcher.up(p, init=cli.init_project, out=lines.append) == 0
    assert (p / "harness.toml").exists() and calls["doctor"] is True
    pid = registry.find(str(p), config.load(p))["id"]
    assert any(line.startswith(f"dashboard: http://127.0.0.1:8765/projects/{pid}") for line in lines)  # URL printed
    assert calls["claude"] == (["claude.exe", "--agent", "orchestrator", "--model", "claude-opus-5-6",
                                "--dangerously-load-development-channels", "server:harness"], p)  # channel on (D-126)


def test_up_starts_the_orchestrator_on_the_project_s_opus_id(tmp_path: Path) -> None:
    """The exact ID of [models].opus, not the alias: `opus` subagents run on their parent's exact version."""
    p = make_project(tmp_path, "proj")
    f = p / "harness.toml"
    f.write_text(f.read_text(encoding="utf-8").replace('opus = "claude-opus-5-6"', 'opus = "claude-opus-9-9"'), encoding="utf-8")
    args, _env = launcher.claude_command("claude.exe", config.load(p), {})
    assert args[args.index("--model") + 1] == "claude-opus-9-9"


def test_up_stops_on_doctor_fail_and_non_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lines: list[str] = []
    assert launcher.up(tmp_path, init=cli.init_project, out=lines.append) == 1
    assert "git" in lines[0] and not (tmp_path / "harness.toml").exists()

    p = make_project(tmp_path, "proj")

    class Rep:
        failed = True

        def render(self) -> str:
            return "[FAIL] claude"

    monkeypatch.setattr("harness.doctor.run", lambda root, offline=False: Rep())
    monkeypatch.setattr(launcher, "ensure_dashboard", lambda root, cfg: pytest.fail("must not start"))
    assert launcher.up(p, init=cli.init_project, out=lines.append) == 1


def test_browser_config_validated(tmp_path: Path) -> None:
    (tmp_path / "harness.toml").write_text('[dashboard]\nbrowser = "firefox"\n', encoding="utf-8")
    with pytest.raises(config.ConfigError, match="dashboard.browser"):
        config.load(tmp_path)


def test_open_browser_none() -> None:
    assert "open http://x" in launcher.open_browser("http://x", "none")


def test_up_has_no_browser_flag(tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        cli.main(["--project", str(tmp_path), "up", "--no-browser"])


def test_down_without_dashboard(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(launcher, "dashboard_state", lambda cfg: "none")
    monkeypatch.setattr(launcher, "open_terminals", lambda cfg: 0)  # not the owner's real dashboard
    lines: list[str] = []
    assert launcher.stop_dashboard(config.defaults(), out=lines.append) == 0
    assert "nothing to stop" in lines[0]


def test_down_stale_pid(monkeypatch: pytest.MonkeyPatch) -> None:
    from harness.dashboard.app import PID_NAME

    pid_file = registry.app_dir() / PID_NAME
    pid_file.parent.mkdir(parents=True, exist_ok=True)
    pid_file.write_text("123456", encoding="utf-8")
    killed: list[int] = []
    monkeypatch.setattr(launcher.os, "kill", lambda pid, sig: killed.append(pid))
    monkeypatch.setattr(launcher, "open_terminals", lambda cfg: 0)  # not the owner's real dashboard
    assert cli.main(["dashboard", "--down"]) == 0  # `harness dashboard --down` replaces `harness down`
    assert killed == [123456] and not pid_file.exists()


def test_down_keeps_a_dashboard_with_open_terminals_unless_forced(monkeypatch: pytest.MonkeyPatch,
                                                                  capsys: pytest.CaptureFixture[str]) -> None:
    from harness.dashboard.app import PID_NAME

    pid_file = registry.app_dir() / PID_NAME
    pid_file.parent.mkdir(parents=True, exist_ok=True)
    pid_file.write_text("123456", encoding="utf-8")
    killed: list[int] = []
    monkeypatch.setattr(launcher.os, "kill", lambda pid, sig: killed.append(pid))
    monkeypatch.setattr(launcher, "open_terminals", lambda cfg: 1)
    assert cli.main(["dashboard", "--down"]) == 1
    assert killed == [] and pid_file.exists() and "--force" in capsys.readouterr().out
    assert cli.main(["dashboard", "--down", "--force"]) == 0
    assert killed == [123456] and not pid_file.exists()


def test_harness_down_removed(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        cli.main(["down"])
    assert "invalid choice" in capsys.readouterr().err


@pytest.mark.parametrize("argv", [
    ["dashboard", "--down", "--set-pin"],
    ["dashboard", "--down", "--no-browser"],
    ["dashboard", "--down", "--port", "9000"],
    ["dashboard", "--set-pin", "--foreground"],
])
def test_down_and_set_pin_run_alone(argv: list[str], monkeypatch: pytest.MonkeyPatch,
                                    capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(launcher, "stop_dashboard", lambda cfg, out=print, force=False: pytest.fail("must not stop"))
    monkeypatch.setattr(cli, "set_pin", lambda cfg, ask=None: pytest.fail("must not set a PIN"))
    assert cli.main(argv) == 2
    assert "cannot be combined" in capsys.readouterr().err


def test_dashboard_command_opens_browser(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    p = make_project(tmp_path, "proj")
    opened: list[tuple[str, str]] = []
    monkeypatch.setattr(launcher, "ensure_dashboard", lambda root, cfg: (True, "dashboard ok"))
    monkeypatch.setattr(launcher, "open_browser", lambda target, browser: opened.append((target, browser)) or "")
    assert cli.main(["--project", str(p), "dashboard"]) == 0
    pid = registry.find(str(p), config.load(p))["id"]
    assert opened == [(f"http://127.0.0.1:8765/projects/{pid}", "edge")]
    assert cli.main(["--project", str(tmp_path), "dashboard"]) == 0  # outside a project: all-projects page
    assert opened[-1] == ("http://127.0.0.1:8765/", "edge")
    opened.pop()
    assert cli.main(["--project", str(p), "dashboard", "--no-browser", "--port", "9000"]) == 0
    assert len(opened) == 1
    monkeypatch.setattr(launcher, "ensure_dashboard", lambda root, cfg: (False, "port busy"))
    assert cli.main(["--project", str(p), "dashboard"]) == 1 and len(opened) == 1


def test_nav_tabs_disabled_on_all_projects(tmp_path: Path) -> None:
    a = make_project(tmp_path, "alpha")
    cfg = config.load(a)
    client = TestClient(create_app(cfg))
    home = client.get("/").text
    assert "<select" not in home and 'aria-disabled="true"' in home and 'href="/projects/1/tasks"' not in home
    board = client.get("/projects/1").text
    assert 'href="/projects/1/tasks"' in board and "aria-disabled" not in board
