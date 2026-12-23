"""The stage of the Bloom look: the owner's scene pictures and the line on how work is going."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
from conftest import card, make_plan, submit_and_approve
from fastapi.testclient import TestClient

from harness import config, db, registry
from harness import plan as planmod
from harness.dashboard import stage
from harness.dashboard.app import create_app


@pytest.fixture
def client(project: Path, cfg: dict[str, Any]) -> TestClient:
    registry.register(project, cfg)
    return TestClient(create_app(cfg))


def _put(name: str) -> None:
    stage.folder().mkdir(parents=True, exist_ok=True)
    (stage.folder() / name).write_bytes(b"RIFFxxxxWEBP")


def _scene(client: TestClient, project: Path, cfg: dict[str, Any]) -> dict[str, Any]:
    hit = registry.find(str(project), cfg)
    assert hit
    r = client.get(f"/projects/{hit['id']}/p/scene")
    assert r.status_code == 200
    return dict(r.json())


def _run(conn: Any, plan: str, task: str) -> None:
    conn.execute("INSERT INTO runs (plan_id, session_id, task_id, role, attempt, started_at, outcome)"
                 " VALUES (?,'s',?,'work',1,?,'running')", (plan, task, db.now()))
    conn.execute("UPDATE tasks SET status='running' WHERE task_id=?", (task,))


def test_pictures_come_from_their_names() -> None:
    for name in ("left-Rose, Queen of Crystal.webp", "right-Wave.png", "working.webp", "Plan-Done.gif", "holiday.png", "notes.txt"):
        _put(name)
    got = stage.pictures()
    assert (got["left"]["name"], got["left"]["title"]) == ("Rose", "Queen of Crystal")
    assert (got["right"]["name"], got["right"]["title"]) == ("Wave", "")
    assert sorted(got["moods"]) == ["plan-done", "working"]


def test_pages_work_with_and_without_pictures(client: TestClient) -> None:
    html = client.get("/").text
    assert 'data-stage="tall"' in html and "/scene/" not in html and 'class="fig' not in html and "m-shard" in html
    _put("left-Rose.webp")
    _put("working.webp")
    html = client.get("/").text  # no restart needed
    assert 'alt="Rose"' in html and '"working": "/scene/working.webp?v=' in html and 'data-pics="working"' in html


def test_nothing_moves_at_rest(client: TestClient) -> None:
    """An endless animation makes the browser draw every frame of the screen: it kept two CPU cores busy."""
    css = re.sub(r"/\*.*?\*/", "", client.get("/static/theme.css").text, flags=re.S)
    rest = " ".join(re.findall(r"\[data-rest\][^{]*", css))
    endless = [sel.strip() for sel, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css) if "infinite" in body]
    # these are parts of what the rest rule names (#sky i, .mascot *), or gone after a few seconds (.finale)
    known = (":is(.petal, .ice):is(i)", ".m-", ".finale")
    assert endless and [s for s in endless if s not in rest and not s.startswith(known)] == []
    assert "backdrop-filter" not in css and "background-attachment: fixed" not in css  # both redraw with every frame
    assert "[!document.hidden]" in client.get("/").text  # a hidden page is not polled


def test_only_pictures_from_the_folder_are_served(client: TestClient) -> None:
    _put("working.webp")
    _put("notes.txt")
    (stage.folder().parent / "secret.png").write_bytes(b"x")
    r = client.get("/scene/working.webp")
    assert r.status_code == 200 and r.headers["content-type"] == "image/webp"
    for bad in ("notes.txt", "missing.png", "..%2Fsecret.png", "..%5Csecret.png"):
        assert client.get(f"/scene/{bad}").status_code == 404


def test_each_page_has_its_figure(client: TestClient, project: Path, cfg: dict[str, Any]) -> None:
    hit = registry.find(str(project), cfg)
    assert hit
    base = f"/projects/{hit['id']}"
    for path, host, size in (("", "both", "tall"), ("/approval", "left", "slim"), ("/tasks", "right", "slim"), ("/activity", "right", "slim")):
        assert f'data-host="{host}" data-stage="{size}"' in client.get(base + path).text


def test_scene_follows_the_plan(project: Path, cfg, conn, client: TestClient) -> None:  # type: ignore[no-untyped-def]
    s = _scene(client, project, cfg)
    assert s["mood"] == "hello" and s["href"].endswith("/terminal") and s["total"] == 0
    planmod.submit(conn, project, cfg, make_plan(card("T-001")))
    s = _scene(client, project, cfg)
    assert s["mood"] == "waiting" and s["href"].endswith("/approval")


def test_scene_follows_the_tasks(project: Path, cfg, conn, client: TestClient) -> None:  # type: ignore[no-untyped-def]
    plan = submit_and_approve(conn, project, cfg, make_plan(card("T-001", title="Save settings"), card("T-002")))
    assert _scene(client, project, cfg)["mood"] == "hello"
    conn.execute("UPDATE tasks SET status='checks_failed' WHERE task_id='T-002'")
    assert _scene(client, project, cfg)["mood"] == "failed"
    _run(conn, plan, "T-001")
    s = _scene(client, project, cfg)
    assert s["mood"] == "working" and "Save settings" in s["line"] and s["counts"]["progress"] == 1 and s["done"] == []
    conn.execute("UPDATE runs SET ended_at=?, outcome='checks_passed'", (db.now(),))
    conn.execute("UPDATE tasks SET status='done'")
    s = _scene(client, project, cfg)
    assert s["mood"] == "plan-done" and s["counts"]["done"] == s["total"] == 2
    assert [t["id"] for t in s["done"]] == ["T-001", "T-002"] and s["plan"] == plan


def test_usage_limit_comes_before_work(project: Path, cfg, conn, client: TestClient) -> None:  # type: ignore[no-untyped-def]
    plan = submit_and_approve(conn, project, cfg, make_plan(card("T-001"), card("T-002")))
    snap = "INSERT INTO usage_snapshots (ts, five_hour_pct, five_hour_resets_at, seven_day_pct, seven_day_resets_at) VALUES (?,?,2000000000,1,2000400000)"
    conn.execute(snap, (db.now(), cfg["budget"]["five_hour_warn"]))
    assert _scene(client, project, cfg)["mood"] == "usage"  # near the limit, nothing running
    _run(conn, plan, "T-001")
    assert _scene(client, project, cfg)["mood"] == "working"
    conn.execute(snap, (db.now(), cfg["budget"]["five_hour_stop"]))
    assert _scene(client, project, cfg)["mood"] == "usage"


def test_all_projects_scene(project: Path, cfg, conn, client: TestClient) -> None:  # type: ignore[no-untyped-def]
    assert client.get("/p/scene").json()["mood"] == "hello"
    plan = submit_and_approve(conn, project, cfg, make_plan(card("T-001"), card("T-002")))
    _run(conn, plan, "T-001")
    s = client.get("/p/scene").json()
    assert s["mood"] == "working" and project.name in s["line"] and s["total"] == 2 and s["done"] == []
    assert stage.of_all([])["mood"] == "hello"
    broken = {"id": 9, "name": "x", "summary": None}
    assert stage.of_all([broken])["total"] == 0


def test_no_project_registered() -> None:
    assert TestClient(create_app(config.defaults())).get("/p/scene").json()["total"] == 0
