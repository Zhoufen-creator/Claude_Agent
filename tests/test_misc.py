"""Status line, checks, Jev client, concurrency, dashboard, init/doctor, MCP server."""

from __future__ import annotations

import copy
import io
import json
import multiprocessing as mp
from pathlib import Path

import httpx
import pytest

from harness import checks, cli, config, db, doctor, statusline
from harness import platform as plat
from harness.router.jev_client import JevClient, JevError, build_state, parse_answers, redact
from tests.conftest import card, make_plan, submit_and_approve, write_transcript

SL = {"session_id": "s1", "model": {"display_name": "Opus"}, "context_window": {"used_percentage": 34},
      "rate_limits": {"five_hour": {"used_percentage": 42, "resets_at": 2000000000},
                      "seven_day": {"used_percentage": 18, "resets_at": 2000400000}},
      "cost": {"total_cost_usd": 1.25}}


# ---------------------------------------------------------------- status line


def test_statusline_records_and_prints(project: Path, conn) -> None:  # type: ignore[no-untyped-def]
    data = {**copy.deepcopy(SL), "cwd": str(project)}
    out = io.StringIO()
    assert statusline.main(io.StringIO(json.dumps(data)), out) == 0
    line = out.getvalue().strip()
    assert line.startswith("Opus · ctx 34% · 5h 42% (→") and "7d 18%" in line
    statusline.main(io.StringIO(json.dumps(data)), io.StringIO())  # unchanged -> no new row
    assert db.one(conn, "SELECT COUNT(*) AS n FROM usage_snapshots")["n"] == 1
    data["rate_limits"]["five_hour"]["used_percentage"] = 50
    statusline.main(io.StringIO(json.dumps(data)), io.StringIO())
    assert db.one(conn, "SELECT COUNT(*) AS n FROM usage_snapshots")["n"] == 2


@pytest.mark.parametrize("raw", ["", "not json", json.dumps({"rate_limits": "weird"}), json.dumps({"model": None})])
def test_statusline_never_fails(raw: str, project: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.chdir(project)
    out = io.StringIO()
    assert statusline.main(io.StringIO(raw), out) == 0
    assert out.getvalue().strip()


def test_statusline_plan_progress(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    submit_and_approve(conn, project, cfg, make_plan(card("T-001"), card("T-002")))
    conn.execute("UPDATE tasks SET status='done' WHERE task_id='T-001'")
    out = io.StringIO()
    statusline.main(io.StringIO(json.dumps({**SL, "cwd": str(project)})), out)
    assert out.getvalue().strip().endswith("plan 1/2")


# ---------------------------------------------------------------- checks


def test_check_allowlist() -> None:
    al = ["pytest", "uv run pytest", "ruff check"]
    assert checks.is_allowed("pytest -q tests/x.py", al)
    assert checks.is_allowed("uv run pytest", al)
    assert not checks.is_allowed("uv run python evil.py", al)
    assert not checks.is_allowed("pytestx", al)
    assert checks.check_problem("pytest; rm x", al)


def test_run_command_timeout_and_rejection(tmp_path: Path) -> None:
    r = checks.run_command("python -c \"__import__('time').sleep(5)\"", tmp_path, 0.5, ["python -c"], 10)
    assert r.status == "timeout" and not r.passed
    r = checks.run_command("ls", tmp_path, 5, ["pytest"], 10)
    assert r.status == "rejected"


def test_total_timeout(tmp_path: Path) -> None:
    cfg = config.defaults()
    cfg["checks"].update(allowlist=["python -c"], total_timeout_s=0.6, timeout_s=5)
    res = checks.run_task_checks(tmp_path, cfg, ["python -c \"__import__('time').sleep(1)\"", "python -c \"print(1)\""])
    assert [r.status for r in res] == ["timeout", "timeout"]


# ---------------------------------------------------------------- transcript usage


def test_transcript_usage_dedupes_message_ids(tmp_path: Path) -> None:
    u = {"input_tokens": 2, "output_tokens": 10, "cache_read_input_tokens": 100, "cache_creation_input_tokens": 5}
    t = write_transcript(tmp_path / "a.jsonl", "TASK_ID: T-001\nROLE: work", [("m1", u), ("m1", u), ("m2", u)])
    assert plat.transcript_usage(t) == {"input_tokens": 4, "output_tokens": 20, "cache_read_tokens": 200,
                                        "cache_write_tokens": 10}
    assert plat.first_user_prompt(t).startswith("TASK_ID: T-001")


# ---------------------------------------------------------------- Jev client


def test_redact_and_truncate() -> None:
    assert "[REDACTED]" in redact("use sk-abcdefghijklmnopqrstuvwxyz and API_KEY=secret123")
    assert "secret123" not in redact("API_KEY=secret123")
    big = card("T-001", description="d" * 50000)
    st = build_state(big, 1, None, 12000, 200)
    assert len(json.dumps(st["task"])) <= 12000 and st["task"]["file_count"] == 1


@pytest.mark.parametrize("status,kind", [(401, "auth"), (403, "auth"), (500, "http"), (429, "http"), (400, "http")])
def test_jev_http_errors(status: int, kind: str, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    cfg = config.defaults()
    cfg["jev"]["retry_delay_s"] = 0
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(status, text="nope")

    with pytest.raises(JevError) as e:
        JevClient(cfg, httpx.MockTransport(handler)).ask({"task": {}})
    assert e.value.kind == kind
    assert len(calls) == (2 if status in (429, 500) else 1)  # one retry on 429/5xx


def test_jev_invalid_and_missing_key(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(JevError):
        parse_answers({"answers": {"complexity": {"score": "x"}}})
    with pytest.raises(JevError):
        parse_answers({"answers": {"complexity": {"score": 9, "confidence": 1}, "risk": {"score": 0},
                                   "well_specified": {"noul": 0.5}}})
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    with pytest.raises(JevError) as e:
        JevClient(config.defaults()).ask({})
    assert e.value.kind == "auth"


# ---------------------------------------------------------------- concurrency (M1)


def _writer(root: str, n: int, q) -> None:  # type: ignore[no-untyped-def]
    from harness import config as c
    from harness.hooks.record import record

    root_p = Path(root)
    cfg = c.load(root_p)
    errors = 0
    for i in range(n):
        conn = db.connect(root_p, cfg)
        try:
            record(conn, cfg, {"hook_event_name": "PostToolUse", "session_id": f"s{i}", "tool_name": "Read"})
        except Exception:  # noqa: BLE001
            errors += 1
        finally:
            conn.close()
    q.put(errors)


def test_parallel_hook_writers_no_lock_errors(project: Path) -> None:
    db.connect(project, config.load(project)).close()
    q: mp.Queue = mp.Queue()
    procs = [mp.Process(target=_writer, args=(str(project), 40, q)) for _ in range(3)]
    for p in procs:
        p.start()
    for p in procs:
        p.join(60)
    assert sum(q.get() for _ in procs) == 0
    conn = db.connect(project, config.load(project))
    assert db.one(conn, "SELECT COUNT(*) AS n FROM events")["n"] == 120
    conn.close()


# ---------------------------------------------------------------- dashboard


def test_dashboard_pages(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    from fastapi.testclient import TestClient

    from harness import registry, service
    from harness.dashboard.app import create_app

    pid = registry.register(project, cfg)
    client = TestClient(create_app(cfg))
    base = f"/projects/{pid}"
    assert "No harness database" not in client.get(f"{base}/p/overview").text
    submit_and_approve(conn, project, cfg, make_plan(card("T-001")))
    service.route_task(conn, project, cfg, "T-001", "work")
    statusline.record_snapshot(conn, SL)
    for url in ("/", base, f"{base}/tasks", f"{base}/tasks/T-001", f"{base}/activity", f"{base}/analytics"):
        r = client.get(url)
        assert r.status_code == 200 and "hx-get" in r.text
    ov = client.get(f"{base}/p/overview").text
    assert "42%" in ov and "18%" in ov
    assert "plan-bar" not in ov  # the board starts with the tiles: no plan header (owner request)
    assert f'href="{base}/tasks/T-001"' in ov and "model chosen" in ov and "sonnet · medium" in ov
    assert str(project) not in ov  # no internal paths on the board
    tasks = client.get(f"{base}/p/tasks").text
    assert "T-001" in tasks and "(default rule)" in tasks and f'href="{base}/tasks/T-001"' in tasks
    detail = client.get(f"{base}/p/tasks/T-001").text
    assert "sonnet · medium effort" in detail and "first criterion holds" in detail
    assert client.get(f"{base}/p/tasks/T-999").status_code == 404
    assert "sonnet" in client.get(f"{base}/p/analytics").text
    assert "assigned to sonnet" in client.get(f"{base}/p/activity").text
    assert client.get("/projects/999").status_code == 404
    assert client.get("/static/htmx.min.js").status_code == 200
    assert client.get("/healthz").json() == {"app": "cc-harness"}


def test_dashboard_without_db(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from harness import registry
    from harness.dashboard.app import create_app

    cfg = config.defaults()
    pid = registry.register(tmp_path, cfg)
    client = TestClient(create_app(cfg))
    assert "No harness database" in client.get(f"/projects/{pid}/p/overview").text
    assert "Nothing recorded yet" in client.get("/p/projects").text


# ---------------------------------------------------------------- init / doctor / config


def test_init_never_overwrites(tmp_path: Path) -> None:
    (tmp_path / "harness.toml").write_text("# mine\n", encoding="utf-8")
    msgs = cli.init_project(tmp_path)
    assert (tmp_path / "harness.toml").read_text() == "# mine\n"
    assert (tmp_path / "harness.toml.harness-suggested").exists()
    assert (tmp_path / ".claude" / "agents" / "reviewer.md").exists()
    assert ".harness/" in (tmp_path / ".gitignore").read_text()
    assert any("kept harness.toml" in m for m in msgs)
    msgs2 = cli.init_project(tmp_path)
    assert all("created" not in m for m in msgs2)


def test_init_force_overwrites_and_keeps_toml_values(tmp_path: Path) -> None:
    tpl = config.template_text("harness.toml")
    old = (tpl.replace("max_parallel_writers = 3", "max_parallel_writers = 1")
           .replace('implementer = { model = "sonnet", effort = "medium" }',
                    'implementer = { model = "opus", effort = "medium" }')
           .replace("[budget]", "[budget]\nplan_weekly_share = 50")
           .replace('paths = ["README.md", "docs/"]', 'paths = ["README.md", "docs/", "spec/"]'))
    (tmp_path / "harness.toml").write_text(old, encoding="utf-8")
    reviewer = tmp_path / ".claude" / "agents" / "reviewer.md"
    reviewer.parent.mkdir(parents=True)
    reviewer.write_text("# old\n", encoding="utf-8")
    cli.init_project(tmp_path)
    assert (tmp_path / "harness.toml.harness-suggested").exists()

    msgs = cli.init_project(tmp_path, force=True)
    assert reviewer.read_text(encoding="utf-8") == config.template_text("agents/reviewer.md")
    assert (reviewer.parent / "reviewer.md.bak").read_text(encoding="utf-8") == "# old\n"
    assert not (tmp_path / "harness.toml.harness-suggested").exists()
    cfg = config.load(tmp_path)
    assert cfg["limits"]["max_parallel_writers"] == 1
    assert cfg["routing"]["fallback"]["implementer"] == {"model": "opus", "effort": "medium"}
    assert cfg["docs"]["paths"] == ["README.md", "docs/", "spec/"]
    assert "plan_weekly_share" not in cfg["budget"]
    text = (tmp_path / "harness.toml").read_text(encoding="utf-8")
    assert "max_parallel_writers = 1              # D-131" in text
    assert any("dropped keys" in m and "budget.plan_weekly_share" in m for m in msgs)
    assert all(not m.startswith("updated") for m in cli.init_project(tmp_path, force=True))


def test_doctor_on_initialised_repo(project: Path) -> None:
    rep = doctor.run(project, offline=True)
    by = {name: (lv, msg) for lv, name, msg in rep.items}
    assert by["settings"][0] == "OK", by["settings"]
    assert by["agents"][0] == "OK", by["agents"]
    assert by["harness files"][0] == "OK", by["harness files"]
    assert by["mcp"][0] == "OK"
    assert by["model pins"][0] == "OK"
    assert by["jev"] == ("WARN", "TYPESAFE_API_KEY is not set: fallback routing; tasks do not reach Haiku")  # D-142
    assert by["state"][0] == "OK", by["state"]


def test_doctor_warns_about_files_older_than_the_template(project: Path) -> None:
    """D-142: an agent, the skill and the settings file; silent again right after `harness init --force`."""
    assert doctor.outdated_files(project) == []
    c = project / ".claude"
    settings = json.loads((c / "settings.json").read_text(encoding="utf-8"))
    (c / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
    assert doctor.outdated_files(project) == []  # the same settings in another layout
    settings["env"]["ANTHROPIC_DEFAULT_OPUS_MODEL"] = "claude-opus-5-5"
    (c / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
    for p in (c / "agents" / "orchestrator.md", c / "skills" / "task-card" / "SKILL.md"):
        p.write_text(p.read_text(encoding="utf-8") + "\nan older line\n", encoding="utf-8")
    level, msg = next((lv, m) for lv, name, m in doctor.run(project, offline=True).items if name == "harness files")
    assert level == "WARN" and "harness init --force" in msg
    for name in (".claude/settings.json", ".claude/agents/orchestrator.md", ".claude/skills/task-card/SKILL.md"):
        assert name in msg
    assert "planner.md" not in msg
    cli.init_project(project, force=True)
    assert doctor.outdated_files(project) == []


def test_doctor_with_jev_off(project: Path) -> None:
    f = project / "harness.toml"
    f.write_text(f.read_text(encoding="utf-8").replace("[jev]\nenabled = true", "[jev]\nenabled = false"), encoding="utf-8")
    by = {name: (lv, msg) for lv, name, msg in doctor.run(project, offline=True).items}
    assert by["jev"] == ("OK", "disabled: fallback-only routing")


def test_doctor_detects_problems(project: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setenv("CLAUDE_CODE_EFFORT_LEVEL", "high")
    s = json.loads((project / ".claude" / "settings.json").read_text())
    s["hooks"]["PreToolUse"][0]["hooks"][0].pop("onFailure")
    (project / ".claude" / "settings.json").write_text(json.dumps(s))
    (project / ".claude" / "agents" / "implementer.md").write_text("---\nname: implementer\ntools: Read, Agent\nmodle: x\n---\n")
    rep = doctor.run(project, offline=True)
    text = rep.render()
    assert rep.failed and "CLAUDE_CODE_EFFORT_LEVEL" in text and "onFailure=block" in text
    assert "lists Agent" in text and "unknown keys" in text


def test_config_validation(tmp_path: Path) -> None:
    (tmp_path / "harness.toml").write_text('[routing]\nallowed_tiers = ["haiku", "fable"]\n[dashboard]\nhost = "0.0.0.0"\n')
    with pytest.raises(config.ConfigError) as e:
        config.load(tmp_path)
    assert "fable" in str(e.value) and "loopback" in str(e.value)


def test_reports_max_words_config(tmp_path: Path) -> None:
    assert config.defaults()["reports"]["max_words"] == 450  # the agent prompts say 300
    assert "provider" not in config.defaults()["jev"] and "summary_max_words" not in config.defaults()["limits"]
    (tmp_path / "harness.toml").write_text("[reports]\nmax_words = 0\n")
    with pytest.raises(config.ConfigError) as e:
        config.load(tmp_path)
    assert "reports.max_words" in str(e.value)


def test_moved_constants_have_unchanged_defaults() -> None:
    d = config.defaults()
    assert d["jev"]["retries"] == 1 and d["jev"]["min_text_chars"] == 200
    assert d["recording"]["db_busy_timeout_ms"] == 5000


def test_installed_toml_without_new_keys_gets_defaults(tmp_path: Path) -> None:
    """An older harness.toml that predates the new keys still loads: missing keys come from the template."""
    (tmp_path / "harness.toml").write_text('[jev]\ntimeout_s = 5\nretry_delay_s = 1\n[recording]\ndb_retries = 3\n')
    cfg = config.load(tmp_path)
    assert cfg["jev"]["retries"] == 1 and cfg["jev"]["min_text_chars"] == 200
    assert cfg["recording"]["db_busy_timeout_ms"] == 5000


@pytest.mark.parametrize("toml,key", [
    ("[jev]\nretries = -1\n", "jev.retries"),
    ("[jev]\nretries = 1.5\n", "jev.retries"),
    ("[jev]\nmin_text_chars = 0\n", "jev.min_text_chars"),
    ("[recording]\ndb_busy_timeout_ms = true\n", "recording.db_busy_timeout_ms"),
])
def test_moved_constants_are_validated(tmp_path: Path, toml: str, key: str) -> None:
    (tmp_path / "harness.toml").write_text(toml)
    with pytest.raises(config.ConfigError) as e:
        config.load(tmp_path)
    assert key in str(e.value)


@pytest.mark.parametrize("retries", [0, 1, 2])
def test_jev_retries_from_config(project: Path, retries: int, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = copy.deepcopy(config.load(project))
    monkeypatch.setenv(cfg["jev"]["api_key_env"], "test-key")
    cfg["jev"].update(retries=retries, retry_delay_s=0)
    calls = []

    def busy(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(503, text="busy")

    with pytest.raises(JevError):
        JevClient(cfg, httpx.MockTransport(busy)).ask({"task": {}})
    assert len(calls) == 1 + retries


def test_min_text_chars_from_argument() -> None:
    big = {"title": "t", "description": "d" * 5000, "acceptance_criteria": ["a"], "files": []}
    st = build_state(big, 1, None, 300, 400)  # cannot fit: text stops at min_chars
    assert len(st["task"]["description"]) == 401  # min_chars plus the ellipsis


def test_busy_timeout_from_config(project: Path) -> None:
    cfg = copy.deepcopy(config.load(project))
    cfg["recording"]["db_busy_timeout_ms"] = 1234
    conn = db.connect(project, cfg)
    try:
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 1234
    finally:
        conn.close()
    ro = db.connect_ro(project, cfg)
    assert ro is not None
    try:
        assert ro.execute("PRAGMA busy_timeout").fetchone()[0] == 1234
    finally:
        ro.close()


def test_doctor_reads_min_version_from_compat(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from harness import compat

    assert compat.MIN_CLAUDE_CODE_VERSION == (2, 1, 354)
    monkeypatch.setattr(doctor, "MIN_CLAUDE_CODE_VERSION", (999, 0, 0))
    rep = doctor.run(project, offline=True)
    assert any(lv == "FAIL" and n == "claude" and "999.0.0" in m for lv, n, m in rep.items)


def _report(tmp_path: Path, text: str) -> None:
    p = checks.report_path(tmp_path, "T-001", 1)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


GOOD_REPORT = ("<!-- T-001 attempt 1 · implementer · sonnet/medium -->\n## Result: partial\n## Changes\na.py: x\n"
               "## Acceptance Criteria\n0: met (test_a)\n## Open issues\nnone\n")


@pytest.mark.parametrize("text,passed,needle", [
    (GOOD_REPORT, True, ""),
    (None, False, "empty"),
    ("<!-- header -->\n   \n", False, "empty"),
    ("## Result: done\n## Changes\nx\n## Open issues\n", False, "missing section(s): ## Acceptance criteria"),
    ("## Results\n## Changes\n## Acceptance criteria\n## Open issues\n", False, "missing section(s): ## Result"),
    (GOOD_REPORT + "word " * 350, True, ""),  # a little over the 300 the agents are told: accepted
    (GOOD_REPORT + "word " * 450, True, "over reports.max_words = 450: accepted"),  # noted, no fix round for it
    (GOOD_REPORT + "word " * 900, False, "words, limit 900"),
])
def test_report_valid(tmp_path: Path, text: str | None, passed: bool, needle: str) -> None:
    if text is not None:
        _report(tmp_path, text)
    r = checks.report_valid(tmp_path, config.defaults(), "T-001", 1)
    assert r.passed is passed and needle in r.output
    if not passed:
        assert "corrected final reply" in r.output and "## Open issues" in r.output


# ---------------------------------------------------------------- MCP server


def test_mcp_tools_registered(project: Path) -> None:
    import asyncio

    from harness.mcp_server import build_server

    server = build_server(project)
    tools = asyncio.run(server.list_tools())
    names = {t.name for t in tools}
    assert names == {"submit_plan", "get_status", "get_ready_batch", "route_task", "decide_task", "submit_review",
                     "get_task_context"}
    assert not any("approve" in n for n in names)
    with_ask = asyncio.run(build_server(project, ask_owner_tool=True).list_tools())  # channel.ask_owner_tool = true
    assert {t.name for t in with_ask} == names | {"ask_owner"}


def test_mcp_submit_and_status(project: Path) -> None:
    import asyncio

    from harness.mcp_server import build_server

    server = build_server(project)

    async def go() -> tuple[str, str]:
        a = await server.call_tool("submit_plan", {"plan": make_plan(card("T-001"))})
        b = await server.call_tool("get_status", {})
        return str(a), str(b)

    a, b = asyncio.run(go())
    assert "proposed" in a and "harness plan approve" in a
    assert "T-001" in b


def test_build_state_terminates_with_long_text() -> None:
    """Regression: a long previous_failure stuck at the minimum length used to loop forever."""
    import threading

    big = {"title": "t", "description": "d" * 20000, "acceptance_criteria": ["a"] * 50, "files": ["f.py"] * 50}
    out: dict[str, object] = {}
    th = threading.Thread(target=lambda: out.update(s=build_state(big, 2, "f" * 1000, 12000, 200)), daemon=True)
    th.start()
    th.join(5)
    assert not th.is_alive(), "build_state did not terminate"
    assert len(json.dumps(out["s"]["task"])) <= 12000  # type: ignore[index]


def test_redact_typesafe_key_and_setx() -> None:
    key = "apikey_" + "a1B2c3D4e5F6g7H8i9J0"
    assert key not in redact(f"key is {key}")
    assert "secretvalue" not in redact('setx TYPESAFE_API_KEY "secretvalue"')
    assert "secretvalue" not in redact('$env:TYPESAFE_API_KEY = "secretvalue"')


def test_recorded_payload_is_redacted() -> None:
    from harness.hooks.record import redact_payload

    key = "apikey_" + "a1B2c3D4e5F6g7H8i9J0"
    stored = redact_payload({"tool_name": "Bash", "tool_input": {"command": f'setx TYPESAFE_API_KEY "{key}"'},
                             "tool_response": {"stdout": f"Bearer {key}"}}, 10000)
    assert key not in stored
    json.loads(stored)  # still valid JSON


def test_config_is_parsed_once_but_never_shared(project: Path) -> None:
    first = config.load(project)
    first["dashboard"]["poll_ms"] = -1
    first["routing"]["allowed_tiers"].clear()
    assert config.load(project)["dashboard"]["poll_ms"] > 0 and config.defaults()["routing"]["allowed_tiers"]
    f = project / "harness.toml"
    f.write_text("[dashboard]\npoll_ms = 4321\n", encoding="utf-8")
    assert config.load(project)["dashboard"]["poll_ms"] == 4321  # an edit counts at once
