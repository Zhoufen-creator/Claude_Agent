"""Pages in the owner's words: titles instead of task ids, one plain sentence per task and event, cards to approve."""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from conftest import card, make_plan, submit_and_approve
from fastapi.testclient import TestClient
from test_approval import BASE, PIN, logged_in, pid_of

from harness import config, db, pin, registry
from harness import plan as planmod
from harness.dashboard import queries
from harness.dashboard.app import create_app


def _client(cfg) -> TestClient:  # type: ignore[no-untyped-def]
    return TestClient(create_app(cfg), base_url=BASE, follow_redirects=False)


def _two(conn, project: Path, cfg) -> str:  # type: ignore[no-untyped-def]
    registry.register(project, cfg)
    return submit_and_approve(conn, project, cfg, make_plan(card("T-001", title="Save the settings"),
                                                            card("T-002", ["T-001"], title="Show the settings")))


def test_tasks_are_grouped_and_say_what_they_wait_for(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    _two(conn, project, cfg)
    d = queries.tasks(conn, cfg)
    assert [(g["key"], [t["id"] for t in g["tasks"]]) for g in d["groups"]] == [("ready", ["T-001"]), ("waiting", ["T-002"])]
    assert d["tasks"][1]["story"] == "Waiting for: Save the settings"
    board = _client(cfg).get(f"/projects/{pid_of(project)}/p/overview").text
    assert "waiting for Save the settings" in board and "after T-001" not in board
    conn.execute("UPDATE tasks SET status='done' WHERE task_id='T-001'")
    d = queries.tasks(conn, cfg)
    assert [g["key"] for g in d["groups"]] == ["ready", "done"] and d["tasks"][1]["story"] == "Can start any time"


def test_timeline_names_tasks_and_filters(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    pid = _two(conn, project, cfg)
    db.add_alert(conn, "error", "protected_path_violation", "T-001: modified harness.toml", "T-001")
    conn.execute("INSERT INTO decisions (ts, plan_id, task_id, attempt, action, reason) VALUES (?,?,?,1,'accept','all good')",
                 (db.now(), pid, "T-001"))
    ev = queries.timeline(conn, cfg)
    err = next(e for e in ev if e["kind"] == "error")
    assert (err["title"], err["detail"], err["show"], err["day"]) == ("Save the settings", "modified harness.toml", "problem", "Today")
    done = next(e for e in ev if e["kind"] == "done")
    assert (done["text"], done["detail"], done["show"]) == ("Task done", "all good", "result")
    html = _client(cfg).get(f"/projects/{pid_of(project)}/p/activity").text
    assert ">Save the settings</a>" in html and "Plan approved" in html and 'data-filter="problem"' in html


@pytest.mark.parametrize(("outcome", "show"), [
    ("checks_passed", "result"), ("reviewed", "result"), ("completed", "result"),
    ("checks_failed", "problem"), ("interrupted", "problem"), ("not_started", "problem"), ("error", "problem"),
])
def test_finished_runs_are_results_and_the_rest_problems(project: Path, cfg, conn, outcome: str, show: str) -> None:  # type: ignore[no-untyped-def]
    pid = _two(conn, project, cfg)
    conn.execute("INSERT INTO runs (plan_id, session_id, task_id, role, attempt, agent_type, model, started_at, ended_at, outcome)"
                 " VALUES (?,'s','T-001','work',1,'implementer','sonnet',?,?,?)", (pid, db.now(), db.now(), outcome))
    e = next(e for e in queries.timeline(conn, cfg) if e["text"].startswith(("Coding finished", "Coding stopped early")))
    assert (e["show"], e["text"]) == (show, "Coding finished" if show == "result" else "Coding stopped early")
    assert e["detail"] == (None if show == "result" else outcome.replace("_", " "))


def test_timeline_never_links_a_task_of_an_older_plan(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    old = _two(conn, project, cfg)
    db.add_alert(conn, "warn", "checks_failed", "T-001: lint", "T-001")
    conn.execute("UPDATE tasks SET status='done' WHERE plan_id=?", (old,))
    submit_and_approve(conn, project, cfg, make_plan(card("T-001", title="Another job"), goal="The next milestone of work"))
    alert = db.one(conn, "SELECT ts FROM alerts WHERE kind='checks_failed'")
    assert alert is not None
    for created in (None, alert["ts"]):  # the next plan a moment later, then in the same millisecond as the alert
        if created:
            conn.execute("UPDATE plans SET created_at=? WHERE plan_id != ?", (created, old))
        e = next(e for e in queries.timeline(conn, cfg) if e["kind"] == "warn")
        assert e["title"] == "Save the settings" and not e["linked"], created


def test_quick_view(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    _two(conn, project, cfg)
    client, base = _client(cfg), f"/projects/{pid_of(project)}"
    html = client.get(f"{base}/p/peek/T-002").text
    assert "Show the settings" in html and "Waiting for: Save the settings" in html
    assert f'data-summary-src="{base}/p/summary/T-002"' in html and f'href="{base}/tasks/T-002"' in html
    assert client.get(f"{base}/p/peek/T-999").status_code == 404
    assert 'data-peek="T-002"' in client.get(f"{base}/p/tasks").text


def test_approval_is_one_card_and_dialog_per_task(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    pin.set_pin(PIN, cfg)
    registry.register(project, cfg)
    planmod.submit(conn, project, cfg, make_plan(card("T-001", title="Save the settings"),
                                                 card("T-002", ["T-001"], title="Show the settings")))
    html = logged_in(_client(cfg)).get(f"/projects/{pid_of(project)}/approval").text
    assert html.count('class="rcard"') == html.count("data-accept>") == 2
    assert "Starts after: Save the settings" in html and "2 tasks to review" in html


def test_inbox_page_still_answers_when_linked(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    _two(conn, project, cfg)
    base = f"/projects/{pid_of(project)}"
    page = _client(cfg).get(base).text
    assert f'href="{base}/inbox"' not in page  # not in the menu; the board links to it while a question is open
    assert _client(cfg).get(f"{base}/inbox").status_code == 200


def test_a_check_being_fixed_is_not_shown_as_failed(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    """The harness sends a failed check back and the subagent fixes it: the card must not say failed meanwhile."""
    pid = _two(conn, project, cfg)
    conn.execute("UPDATE tasks SET status='running' WHERE task_id='T-001'")
    conn.execute("INSERT INTO runs (plan_id, session_id, task_id, role, attempt, agent_type, model, started_at, outcome)"
                 " VALUES (?,'s','T-001','work',1,'implementer','sonnet',?,'running')", (pid, db.now()))
    rid = db.one(conn, "SELECT MAX(id) AS id FROM runs")["id"]
    conn.execute("INSERT INTO evals (run_id, kind, name, passed, ts) VALUES (?,'check','report_valid',0,?)", (rid, db.now()))
    url = f"/projects/{pid_of(project)}/p/overview"
    html = _client(cfg).get(url).text
    assert "fixing report format" in html and "1 failed" not in html
    assert queries.tasks(conn, cfg)["tasks"][0]["story"] == "Fixing before hand-in: report format"
    conn.execute("UPDATE runs SET ended_at=?, outcome='checks_failed' WHERE id=?", (db.now(), rid))
    conn.execute("UPDATE tasks SET status='checks_failed' WHERE task_id='T-001'")
    assert "1 failed" in _client(cfg).get(url).text  # fix rounds used up: a real failure


def test_usage_is_the_newest_reading_of_any_project(tmp_path: Path) -> None:
    from test_projects import make_project

    a, b = make_project(tmp_path, "alpha"), make_project(tmp_path, "beta")
    cfg = config.load(a)
    later = int(time.time()) + 3600
    for root, ts, five, week, reset in ((a, "2026-12-01T00:00:00.000+00:00", 11, 22, later), (b, "2026-12-02T00:00:00.000+00:00", 33, 44, later)):
        c = db.connect(root, cfg)
        c.execute("INSERT INTO usage_snapshots (ts, five_hour_pct, five_hour_resets_at, seven_day_pct, seven_day_resets_at)"
                  " VALUES (?,?,?,?,?)", (ts, five, reset, week, reset))
        c.close()
    client = _client(cfg)
    for url in ("/p/projects", f"/projects/{pid_of(a)}/p/overview", f"/projects/{pid_of(b)}/p/overview"):
        html = client.get(url).text
        assert "33%" in html and "44%" in html and "11%" not in html
    c = db.connect(b, cfg)
    c.execute("UPDATE usage_snapshots SET five_hour_resets_at=?", (int(time.time()) - 60,))
    c.close()
    html = client.get("/p/projects").text
    assert "33%" not in html and "reset since the last reading" in html and "44%" in html
