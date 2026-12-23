"""Settings page: the owner edits harness.toml on the dashboard; every refusal leaves the file as it was."""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any

import pytest
from conftest import card, make_plan, submit_and_approve
from fastapi.testclient import TestClient
from test_approval import BASE, PIN, logged_in

from harness import config, db, pin, registry, toml_sync
from harness.dashboard import settings
from harness.dashboard.app import create_app

JSON = {"Origin": BASE}


def pid_of(project: Path) -> int:
    hit = registry.find(str(project), config.defaults())  # also while the project's own file is broken
    assert hit
    return int(hit["id"])


@pytest.fixture
def client(project: Path, cfg: dict[str, Any]) -> TestClient:
    pin.set_pin(PIN, cfg)
    return TestClient(create_app(cfg), base_url=BASE, follow_redirects=False)


def _save(client: TestClient, project: Path, sha: str | None = None, **body: Any) -> Any:
    return client.post(f"/projects/{pid_of(project)}/settings", json={"sha": sha or settings.view(project)["sha"], **body}, headers=JSON)


def test_needs_the_owner(project: Path, client: TestClient) -> None:
    before = (project / "harness.toml").read_bytes()
    url = f"/projects/{pid_of(project)}/settings"
    page = client.get(url).text
    assert 'name="pin"' in page and "allowlist" not in page
    assert _save(client, project, values={"reports.max_words": 500}).status_code == 401
    logged_in(client)
    evil = client.post(url, json={"sha": settings.view(project)["sha"], "values": {"reports.max_words": 500}},
                       headers={"Origin": "http://evil.example"})
    assert evil.status_code == 403
    assert (project / "harness.toml").read_bytes() == before
    page = client.get(url).text
    assert 'name="reports.max_words" value="450"' in page and "<option selected>high</option>" in page  # current values
    assert 'name="summary.enabled" checked' in page and "python -m pytest" in page


def test_a_field_changes_only_its_own_line(project: Path, client: TestClient) -> None:
    f = project / "harness.toml"
    f.write_bytes(f.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))  # Windows line ends stay
    old = f.read_bytes()
    logged_in(client)
    r = _save(client, project, values={"budget.weekly_stop": "90", "reports.max_words": 450})  # the second is no change
    assert r.status_code == 200 and r.json()["message"] == "Saved"
    a, b = old.decode().split("\r\n"), f.read_bytes().decode().split("\r\n")
    diff = [(x, y) for x, y in zip(a, b, strict=True) if x != y]
    assert len(diff) == 1 and diff[0][1].startswith("weekly_stop = 90") and "# at or above a stop" in diff[0][1]
    assert config.load(project)["budget"]["weekly_stop"] == 90
    assert (project / ".harness" / settings.BACKUP).read_bytes() == old


def test_a_key_the_file_lacks_is_added(project: Path) -> None:
    text = "[budget]\nweekly_warn = 50  # mine\n"
    new = settings.with_values(text, {"budget.weekly_stop": 70, "checks.allowlist": "pytest\n\n npm run check "})
    assert tomllib.loads(new) == {"budget": {"weekly_warn": 50, "weekly_stop": 70}, "checks": {"allowlist": ["pytest", "npm run check"]}}
    assert "# mine" in new
    with pytest.raises(ValueError):
        toml_sync.set_value("budget.weekly_stop = 60\n", "budget.weekly_stop", 70)  # dotted form: left to the owner


@pytest.mark.parametrize("body,needle", [
    ({"values": {"budget.weekly_stop": 140}}, "from 0 to 100"),
    ({"values": {"reports.max_words": "many"}}, "whole number"),
    ({"values": {"plan.require_owner_approval": False}}, "unknown setting"),
    ({"text": "[budget\n"}, "not valid TOML"),
    ({"text": "[budget]\nweekly_stop = 400\n"}, "budget.weekly_stop"),
    ({"text": "[routing]\nhaiku_below = 'x'\n"}, "wrong type"),
    ({}, "give sha"),
])
def test_bad_values_are_refused(project: Path, client: TestClient, body: dict[str, Any], needle: str) -> None:
    before = (project / "harness.toml").read_bytes()
    logged_in(client)
    r = _save(client, project, **body)
    assert r.status_code == 400 and needle in r.json()["message"], r.text
    assert (project / "harness.toml").read_bytes() == before


def test_refused_when_the_file_changed_meanwhile(project: Path, client: TestClient) -> None:
    logged_in(client)
    sha = settings.view(project)["sha"]
    with (project / "harness.toml").open("a", encoding="utf-8") as f:
        f.write("# edited elsewhere\n")
    r = _save(client, project, sha, values={"reports.max_words": 500})
    assert r.status_code == 409 and "changed since" in r.json()["message"]
    assert "# edited elsewhere" in (project / "harness.toml").read_text(encoding="utf-8")


def test_refused_while_a_subagent_works(project: Path, cfg, conn, client: TestClient) -> None:  # type: ignore[no-untyped-def]
    plan = submit_and_approve(conn, project, cfg, make_plan(card("T-001")))
    conn.execute("INSERT INTO runs (plan_id, session_id, task_id, role, attempt, started_at, outcome)"
                 " VALUES (?,'s','T-001','work',1,?,'running')", (plan, db.now()))
    logged_in(client)
    r = _save(client, project, values={"reports.max_words": 500})
    assert r.status_code == 409 and "T-001" in r.json()["message"] and config.load(project)["reports"]["max_words"] == 450
    conn.execute("UPDATE runs SET ended_at=?, outcome='checks_passed'", (db.now(),))
    assert _save(client, project, values={"reports.max_words": 500}).status_code == 200
    assert "reports.max_words" in db.one(conn, "SELECT message FROM alerts WHERE kind='settings_changed'")["message"]


def test_a_broken_file_can_be_repaired(project: Path, client: TestClient) -> None:
    f = project / "harness.toml"
    good = f.read_text(encoding="utf-8")
    f.write_text(good + "\n[oops\n", encoding="utf-8")
    logged_in(client)
    pid = pid_of(project)
    assert f'class="proj" href="/projects/{pid}/settings"' in client.get("/p/projects").text
    page = client.get(f"/projects/{pid}/settings")
    assert page.status_code == 200 and "This file has an error" in page.text and "[oops" in page.text
    assert _save(client, project, values={"reports.max_words": 500}).status_code == 400
    r = _save(client, project, text=good + "\n[dashbord]\nport = 1\n")
    assert r.status_code == 200 and "does not know dashbord" in r.json()["message"]
    assert config.load(project)["dashboard"]["port"] == 8765
