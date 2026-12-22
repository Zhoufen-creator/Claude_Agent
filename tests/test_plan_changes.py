"""Plan revisions sent as changes only, review of only what changed, and the dashboard counts that follow from it
(dropped tasks, open problems, badges the Inbox and Approval pages watch)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import urlencode

from fastapi.testclient import TestClient

from harness import db, owner, pin, service
from harness import plan as planmod
from harness.dashboard import approval, queries
from harness.dashboard.app import create_app
from tests.conftest import card, make_plan, submit_and_approve
from tests.test_approval import BASE, FORM, PIN, logged_in, pid_of


def latest_plan(conn) -> dict:  # type: ignore[no-untyped-def,type-arg]
    return json.loads(planmod.latest_revision(conn, planmod.current_plan_id(conn))["plan_json"])


def three(conn, project: Path, cfg) -> str:  # type: ignore[no-untyped-def]
    plan = make_plan(card("T-001"), card("T-002", ["T-001"]), card("T-003"))
    plan["owner_notes"] = "check T-002 first"
    return submit_and_approve(conn, project, cfg, plan)


# ---------------------------------------------------------------- submit_plan(changes=...)


def test_changes_remove_update_and_add(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    pid = three(conn, project, cfg)
    out = service.submit_plan(conn, project, cfg, changes={
        "remove": ["T-003"], "upsert": [card("T-002", ["T-001"], title="Changed title of two"), card("T-004")]})
    assert "error" not in out, out
    assert (out["plan_id"], out["revision"], out["based_on_revision"], out["task_count"]) == (pid, 2, 1, 3)
    new = latest_plan(conn)
    assert [t["id"] for t in new["tasks"]] == ["T-001", "T-002", "T-004"]  # order kept, new ids appended
    assert new["tasks"][1]["title"] == "Changed title of two"
    assert new["goal"] == "Build the sample project milestone" and "owner_notes" not in new  # notes are per revision
    assert planmod.task_changes(json.loads(planmod.approved_revision(conn, pid)["plan_json"]), new) == {
        "added": ["T-004"], "changed": ["T-002"], "unchanged": ["T-001"], "removed": ["T-003"]}
    planmod.approve(conn, project, pid)
    st = {r["task_id"]: r["status"] for r in db.rows(conn, "SELECT task_id, status FROM tasks")}
    assert st["T-003"] == "abandoned" and st["T-004"] == "pending"


def test_changes_build_on_a_rejected_revision(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    pid = three(conn, project, cfg)
    service.submit_plan(conn, project, cfg, changes={"remove": ["T-003"]})
    planmod.reject(conn, project, pid, "keep T-002 but rename it")
    out = service.submit_plan(conn, project, cfg, changes={"upsert": [card("T-002", ["T-001"], title="Renamed two")],
                                                           "owner_notes": "only a rename"})
    assert out["revision"] == 3 and out["based_on_revision"] == 2
    new = latest_plan(conn)
    assert [t["id"] for t in new["tasks"]] == ["T-001", "T-002"] and new["owner_notes"] == "only a rename"


def test_changes_problems(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    assert service.submit_plan(conn, project, cfg, changes={"remove": ["T-001"]})["error"]["code"] == "no_open_plan"
    three(conn, project, cfg)
    bad = service.submit_plan(conn, project, cfg, changes={
        "remove": ["T-009", "T-002"], "upsert": [card("T-002")], "extra": 1})
    text = json.dumps(bad["error"]["details"])
    assert bad["error"]["code"] == "invalid_changes"
    assert "T-009 is not in the current revision" in text and "both removed and upserted" in text and "extra" in text
    assert service.submit_plan(conn, project, cfg, changes={})["error"]["code"] == "invalid_changes"
    # the merged plan is validated like a full one: T-002 depends on T-001
    out = service.submit_plan(conn, project, cfg, changes={"remove": ["T-001"]})
    assert out["error"]["code"] == "invalid_plan" and "unknown dependency T-001" in json.dumps(out)
    for kw in ({}, {"plan_obj": make_plan(card("T-001")), "changes": {"remove": ["T-003"]}}):
        assert service.submit_plan(conn, project, cfg, **kw)["error"]["code"] == "invalid_request"
    assert service.submit_plan(conn, project, cfg, new_plan=True,
                               changes={"remove": ["T-003"]})["error"]["code"] == "invalid_request"


def test_changes_cannot_touch_done_tasks(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    three(conn, project, cfg)
    conn.execute("UPDATE tasks SET status='done' WHERE task_id='T-003'")
    assert "cannot be removed" in json.dumps(service.submit_plan(conn, project, cfg, changes={"remove": ["T-003"]}))
    out = service.submit_plan(conn, project, cfg, changes={"upsert": [card("T-003", title="Another title")]})
    assert "card cannot change" in json.dumps(out)


# ---------------------------------------------------------------- review of only what changed


def test_review_page_lists_only_new_and_changed_tasks(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    pid = three(conn, project, cfg)
    service.submit_plan(conn, project, cfg, changes={"remove": ["T-003"], "upsert": [card("T-004")]})
    prop = approval.proposal(conn)
    assert [t["id"] for t in prop["review_tasks"]] == ["T-004"] and prop["review_tasks"][0]["change"] == "new"
    assert [t["id"] for t in prop["unchanged"]] == ["T-001", "T-002"]
    assert prop["removed"] == [{"id": "T-003", "title": "Task T-003 title"}]
    pin.set_pin(PIN, cfg)
    client = logged_in(TestClient(create_app(cfg), base_url=BASE, follow_redirects=False))
    ppid = pid_of(project)
    html = client.get(f"/projects/{ppid}/approval").text
    assert 'name="ok:T-004"' in html and 'name="ok:T-001"' not in html and "2 unchanged tasks" in html
    assert "Removed in this revision" in html
    tok = re.search(r'name="token" value="([^"]+)"', html).group(1)  # type: ignore[union-attr]
    r = client.post(f"/projects/{ppid}/approval", content=urlencode({"token": tok, "ok:T-004": "1"}), headers=FORM)
    assert r.status_code == 200 and "approved" in r.text
    assert planmod.latest_revision(conn, pid)["status"] == "approved"


def test_review_of_a_removal_only_revision(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    pid = three(conn, project, cfg)
    service.submit_plan(conn, project, cfg, changes={"remove": ["T-003"]})
    assert approval.build_review(2, [], {}) == ("approve", "", None)
    ok, msg = approval.decide(project, cfg, plan_id=pid, revision=2, form={})
    assert ok, msg


# ---------------------------------------------------------------- dashboard counts


def test_dropped_tasks_leave_the_total(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    pid = three(conn, project, cfg)
    service.submit_plan(conn, project, cfg, changes={"remove": ["T-003"]})
    planmod.approve(conn, project, pid)
    conn.execute("UPDATE tasks SET status='done' WHERE task_id IN ('T-001','T-002')")
    s = queries.project_summary(conn, cfg)
    assert (s["done"], s["total"], s["abandoned"], s["state"]) == (2, 2, 1, "done")
    b = queries.board(conn, cfg)
    assert (b["counts"]["done"], b["total"], b["pct_done"]) == (2, 2, 100)


def test_only_open_problems_of_the_current_plan_count(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    old = submit_and_approve(conn, project, cfg, make_plan(card("T-001")))
    db.add_alert(conn, "error", "protected_path_violation", "T-001: modified harness.toml", "T-001")
    conn.execute("UPDATE tasks SET status='done' WHERE plan_id=?", (old,))
    conn.execute("UPDATE alerts SET ts = '2000-01-01T00:00:00.000+00:00'")  # recorded before the next plan
    submit_and_approve(conn, project, cfg, make_plan(card("T-001"), card("T-002"), goal="The next milestone of work"))
    s = queries.project_summary(conn, cfg)
    assert (s["error"], s["errors"]) == (0, [])
    db.add_alert(conn, "error", "protected_path_violation", "T-002: modified harness.toml", "T-002")
    db.add_alert(conn, "warn", "checks_failed", "T-001 failing", "T-001")
    s = queries.project_summary(conn, cfg)
    assert s["error"] == 1 and s["errors"][0]["message"] == "T-002: modified harness.toml"
    conn.execute("UPDATE tasks SET status='abandoned' WHERE task_id='T-002'")
    assert queries.project_summary(conn, cfg)["error"] == 0
    assert queries.board(conn, cfg)["alerts"] and all(a["task_id"] != "T-002" for a in queries.board(conn, cfg)["alerts"])


def test_badges_carry_what_inbox_and_approval_watch(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    pid = three(conn, project, cfg)
    b = queries.nav_badges(conn)
    assert (b["inbox"], b["inbox_ids"], b["proposal"]) == (0, [], None)
    service.submit_plan(conn, project, cfg, changes={"remove": ["T-003"]})
    owner.ask(conn, cfg, "other", "Which database should the cache use?")
    b = queries.nav_badges(conn)
    assert b["proposal"] == f"{pid}:2" and b["inbox"] == 1 and b["inbox_ids"] == owner.open_ids(conn)
    client = TestClient(create_app(cfg), base_url=BASE)
    assert client.get(f"/projects/{pid_of(project)}/p/badges").json()["inbox_ids"] == b["inbox_ids"]


def test_long_review_queues_summaries_and_offers_mark_all(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    """47 cards: the page must not fire 47 summary requests at load (they held every browser connection and the
    Send waited behind them); summaries are queued, a Mark-all button ticks every task, and Send approves."""
    cards = [card(f"T-{i:03d}") for i in range(1, 48)]
    out = planmod.submit(conn, project, cfg, make_plan(*cards))
    cfg2 = {**cfg, "summary": {**cfg["summary"], "enabled": True}}
    pin.set_pin(PIN, cfg)
    import harness.dashboard.app as appmod

    orig = appmod.config.load
    appmod.config.load = lambda root: cfg2  # type: ignore[assignment]
    try:
        client = logged_in(TestClient(create_app(cfg), base_url=BASE, follow_redirects=False))
        ppid = pid_of(project)
        html = client.get(f"/projects/{ppid}/approval").text
    finally:
        appmod.config.load = orig  # type: ignore[assignment]
    assert html.count("data-summary-src=") == 47 and 'hx-trigger="load"' not in html
    assert 'id="all-ok"' in html and "Mark all 47 tasks OK" in html
    tok = re.search(r'name="token" value="([^"]+)"', html).group(1)  # type: ignore[union-attr]
    form = {"token": tok, **{f"ok:{c['id']}": "1" for c in cards}}
    r = client.post(f"/projects/{ppid}/approval", content=urlencode(form), headers=FORM)
    assert r.status_code == 200 and "approved" in r.text
    assert planmod.latest_revision(conn, out["plan_id"])["status"] == "approved"
