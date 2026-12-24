"""Board drag and drop (owner moves a card) and the navigation badges."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from harness import db, owner, pin, service, status
from harness.dashboard import moves
from harness.dashboard.app import create_app
from tests.conftest import agent_payload, assert_allowed, card, make_plan, submit_and_approve
from tests.test_approval import BASE, PIN, logged_in, pid_of

JSON = {"Origin": BASE, "Content-Type": "application/json"}


def st(conn, task_id: str) -> str:  # type: ignore[no-untyped-def]
    pid = db.one(conn, "SELECT plan_id FROM tasks LIMIT 1")["plan_id"]
    t = status.task(conn, pid, task_id)
    assert t
    return str(t["effective_status"])


@pytest.fixture
def plan2(project: Path, cfg, conn) -> str:  # type: ignore[no-untyped-def]
    return submit_and_approve(conn, project, cfg, make_plan(card("T-001"), card("T-002", ["T-001"])))


def test_no_move_between_waiting_and_ready(project: Path, cfg, conn, plan2: str) -> None:  # type: ignore[no-untyped-def]
    """D-142: a task cannot start before its dependencies, so the board neither offers nor accepts it."""
    assert moves.allowed_moves() == {"progress": ["ready"], "attention": ["ready"]}
    for task_id, before, to in (("T-002", "pending", "ready"), ("T-001", "ready", "waiting")):
        assert st(conn, task_id) == before
        ok, msg = moves.move(project, cfg, task_id, to)
        assert not ok and "cannot move from" in msg
        assert st(conn, task_id) == before
    assert db.rows(conn, "SELECT * FROM owner_messages WHERE kind='task_moved'") == []


def test_running_back_to_ready_closes_the_run(project: Path, cfg, conn, plan2: str) -> None:  # type: ignore[no-untyped-def]
    from harness.hooks.guard_agent import evaluate

    d = service.route_task(conn, project, cfg, "T-001", "work")
    prompt = "TASK_ID: T-001\nROLE: work\nATTEMPT: 1\n\n## Task card\nx\n"
    assert_allowed(evaluate(conn, project, cfg, agent_payload(prompt, model=d["model"], effort=d["effort"])))
    assert st(conn, "T-001") == "running"
    ok, msg = moves.move(project, cfg, "T-001", "ready")
    assert ok and "1 open run(s) closed as interrupted" in msg
    assert st(conn, "T-001") == "ready"
    run = db.one(conn, "SELECT outcome, ended_at FROM runs WHERE task_id='T-001'")
    assert run and run["outcome"] == "interrupted" and run["ended_at"]
    # the orchestrator hears about it and gets the interrupted-run note on the next dispatch
    msgs = db.rows(conn, "SELECT kind, task_id, body FROM owner_messages WHERE direction=?", (owner.TO_ORCHESTRATOR,))
    assert msgs and msgs[-1]["kind"] == "task_moved" and msgs[-1]["task_id"] == "T-001"
    d2 = service.route_task(conn, project, cfg, "T-001", "work")
    assert "error" not in d2 and d2["dispatch"].get("prompt_notes")


@pytest.mark.parametrize(("stored", "to", "allowed"), [
    ("checks_failed", "ready", True),
    ("needs_refinement", "ready", False),
    ("done", "ready", False),
    ("pending", "done", False),
    ("awaiting_decision", "ready", True),
    ("pending", "progress", False),
])
def test_move_rules(project: Path, cfg, conn, plan2: str, stored: str, to: str, allowed: bool) -> None:  # type: ignore[no-untyped-def]
    with db.tx(conn):
        conn.execute("UPDATE tasks SET status=? WHERE task_id='T-001'", (stored,))
    ok, _ = moves.move(project, cfg, "T-001", to)
    assert ok is allowed


def test_move_needs_login_and_same_origin(project: Path, cfg, conn, plan2: str) -> None:  # type: ignore[no-untyped-def]
    pin.set_pin(PIN, cfg)
    client = TestClient(create_app(cfg), base_url=BASE, follow_redirects=False)
    pid = pid_of(project)
    conn.execute("UPDATE tasks SET status='checks_failed' WHERE task_id='T-001'")
    body = {"task_id": "T-001", "to": "ready"}
    r = client.post(f"/projects/{pid}/board/move", json=body, headers=JSON)
    assert r.status_code == 401 and r.json()["login"].startswith("/login")
    logged_in(client)
    r = client.post(f"/projects/{pid}/board/move", json=body, headers={**JSON, "Origin": "http://evil.example"})
    assert r.status_code == 403
    assert st(conn, "T-001") == "checks_failed"
    r = client.post(f"/projects/{pid}/board/move", json=body, headers=JSON)
    assert r.status_code == 200 and r.json()["ok"], r.text
    assert st(conn, "T-001") == "ready"
    for task_id, to in (("T-001", "done"), ("T-002", "ready"), ("T-001", "waiting")):
        r = client.post(f"/projects/{pid}/board/move", json={"task_id": task_id, "to": to}, headers=JSON)
        assert r.status_code == 409 and not r.json()["ok"]


def test_board_cards_are_draggable_only_where_a_move_exists(project: Path, cfg, conn, plan2: str) -> None:  # type: ignore[no-untyped-def]
    client = TestClient(create_app(cfg), base_url=BASE, follow_redirects=False)
    url = f"/projects/{pid_of(project)}/p/overview"
    assert "data-task=" not in client.get(url).text  # T-001 is ready, T-002 waits: nothing to drag
    conn.execute("UPDATE tasks SET status='checks_failed' WHERE task_id='T-001'")
    html = client.get(url).text
    assert 'data-task="T-001"' in html and 'data-task="T-002"' not in html
    assert 'class="plan-bar"' not in html


def test_badges(project: Path, cfg, conn, plan2: str) -> None:  # type: ignore[no-untyped-def]
    client = TestClient(create_app(cfg), base_url=BASE, follow_redirects=False)
    pid = pid_of(project)
    b: dict[str, Any] = client.get(f"/projects/{pid}/p/badges").json()
    assert b["overview"] == 0 and b["inbox"] == 0 and b["approval"] == 0
    with db.tx(conn):
        conn.execute("UPDATE tasks SET status='checks_failed' WHERE task_id='T-001'")
    owner.ask(conn, cfg, "other", "Which port?")
    db.add_alert(conn, "warn", "x", "something broke")
    b = client.get(f"/projects/{pid}/p/badges").json()
    assert b["overview"] == 1 and b["inbox"] == 1 and len(b["alert_ids"]) >= 1
    page = client.get(f"/projects/{pid}").text
    assert 'data-badge="inbox"' not in page and 'data-badge="approval"' in page  # the Inbox left the menu
    assert "/static/dashboard.js" in page


def test_remove_project_needs_login_and_keeps_files(project: Path, cfg, conn, plan2: str) -> None:  # type: ignore[no-untyped-def]
    from harness import registry

    pin.set_pin(PIN, cfg)
    client = TestClient(create_app(cfg), base_url=BASE, follow_redirects=False)
    pid = pid_of(project)
    assert f'data-remove="{pid}"' in client.get("/p/projects").text
    r = client.post(f"/projects/{pid}/remove", json={}, headers=JSON)
    assert r.status_code == 401
    logged_in(client)
    r = client.post(f"/projects/{pid}/remove", json={}, headers={**JSON, "Origin": "http://evil.example"})
    assert r.status_code == 403 and registry.get(pid, cfg)
    r = client.post(f"/projects/{pid}/remove", json={}, headers=JSON)
    assert r.status_code == 200 and r.json()["ok"]
    assert registry.get(pid, cfg) is None
    assert db.db_path(project).exists()  # only the list entry went


def test_project_menu_and_rename(project: Path, cfg, conn, plan2: str) -> None:  # type: ignore[no-untyped-def]
    from harness import registry

    pin.set_pin(PIN, cfg)
    client = TestClient(create_app(cfg), base_url=BASE, follow_redirects=False)
    pid = pid_of(project)
    html = client.get("/p/projects").text
    assert "data-menu" in html and f'data-rename="{pid}"' in html and f'href="/projects/{pid}/settings"' in html and ">Delete</button>" in html
    assert client.post(f"/projects/{pid}/rename", json={"name": "New"}, headers=JSON).status_code == 401
    logged_in(client)
    r = client.post(f"/projects/{pid}/rename", json={"name": "x"}, headers={**JSON, "Origin": "http://evil.example"})
    assert r.status_code == 403
    assert client.post(f"/projects/{pid}/rename", json={"name": "   "}, headers=JSON).status_code == 400
    too_long = "a" * (cfg["dashboard"]["project_name_max_chars"] + 1)
    assert client.post(f"/projects/{pid}/rename", json={"name": too_long}, headers=JSON).status_code == 400
    r = client.post(f"/projects/{pid}/rename", json={"name": "  Đồ án   LTM "}, headers=JSON)
    assert r.status_code == 200 and r.json()["name"] == "Đồ án LTM"
    assert registry.get(pid, cfg)["name"] == "Đồ án LTM"  # type: ignore[index]
    registry.register(project, cfg)  # seeing the project again keeps the new name
    assert registry.get(pid, cfg)["name"] == "Đồ án LTM"  # type: ignore[index]
    assert client.post("/projects/99999/rename", json={"name": "n"}, headers=JSON).status_code == 404


def test_project_error_count_ignores_finished_tasks(project: Path, cfg, conn, plan2: str) -> None:  # type: ignore[no-untyped-def]
    from harness.dashboard import queries

    db.add_alert(conn, "error", "protected_path_violation", "old", "T-001")
    assert queries.project_summary(conn, cfg)["error"] == 1
    with db.tx(conn):
        conn.execute("UPDATE tasks SET status='done' WHERE task_id='T-001'")
    assert queries.project_summary(conn, cfg)["error"] == 0
