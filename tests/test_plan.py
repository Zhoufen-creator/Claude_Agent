"""Plan validation, revisions, approval and the owner-only CLI (FR-PLAN-*, M2 acceptance)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from harness import cli
from harness import plan as planmod
from harness import platform as plat
from tests.conftest import card, make_plan, submit_and_approve


def problems(project, cfg, plan):  # type: ignore[no-untyped-def]
    return planmod.validate(plan, cfg, project)


def test_valid_plan(project: Path, cfg) -> None:  # type: ignore[no-untyped-def]
    assert problems(project, cfg, make_plan(card("T-001"), card("T-002", ["T-001"], checks=["pytest -q tests"]))) == []


def test_invalid_plan_one_error_per_problem(project: Path, cfg) -> None:  # type: ignore[no-untyped-def]
    """M2: cycle, unknown agent, non-allowlisted check, task touching docs/ -> one actionable error each."""
    bad = make_plan(
        card("T-001", ["T-002"]),
        card("T-002", ["T-001"]),
        card("T-003", agent="designer"),
        card("T-004", checks=["rm -rf build"]),
        card("T-005", files=["docs/SPEC.md"]),
    )
    p = problems(project, cfg, bad)
    text = json.dumps(p)
    assert any("cycle" in x["problem"] for x in p)
    assert any(x["path"] == "plan.tasks[2].agent" for x in p)  # schema enum
    assert any(x["path"] == "plan.tasks[3].checks[0]" and "allowlisted" in x["problem"] for x in p)
    assert any(x["path"] == "plan.tasks[4].files[0]" and "protected" in x["problem"] for x in p)
    assert all(x["fix"] for x in p), text


@pytest.mark.parametrize("check", ["pytest && rm -rf /", "pytest; echo hi", "pytest | tee out", "pytest > x",
                                   "ruff check $(whoami)", "python -c 'print(1)'"])
def test_checks_rejected(project: Path, cfg, check: str) -> None:  # type: ignore[no-untyped-def]
    p = problems(project, cfg, make_plan(card("T-001", checks=[check])))
    assert p and p[0]["path"] == "plan.tasks[0].checks[0]"


def test_schema_and_semantic_errors(project: Path, cfg) -> None:  # type: ignore[no-untyped-def]
    p = problems(project, cfg, make_plan(card("T-001"), card("T-001"), card("T-002", ["T-009"]),
                                         card("T-003", ["T-003"]), card("X-1")))
    kinds = " | ".join(x["problem"] for x in p)
    assert "duplicate task id T-001" in kinds
    assert "unknown dependency T-009" in kinds
    assert "depends on itself" in kinds
    assert "does not match" in kinds  # bad id pattern


def test_agent_definition_must_exist(project: Path, cfg) -> None:  # type: ignore[no-untyped-def]
    (project / ".claude" / "agents" / "tester.md").unlink()
    p = problems(project, cfg, make_plan(card("T-001", agent="tester")))
    assert p and "no definition" in p[0]["problem"]


@pytest.mark.parametrize("path,protected", [
    ("docs/SPEC.md", True), ("docs", True), ("./docs/a/b.md", True), ("README.md", True), ("readme.md", None),
    (".claude/settings.json", True), (".harness/harness.db-wal", True), ("src/docs.py", False),
    ("documents/x.md", False), ("harness.toml", True), ("sub/README.md", False),
])
def test_protected_matching(path: str, protected: bool | None) -> None:
    pats = ["README.md", "docs/**", "harness.toml", ".mcp.json", ".claude/**", ".harness/harness.db*", ".harness/plan.json"]
    expected = protected if protected is not None else plat.IS_WINDOWS  # case-insensitive on Windows
    assert plat.matches_any(path, pats) is expected


def test_revisions_and_approval(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    out = planmod.submit(conn, project, cfg, make_plan(card("T-001"), card("T-002", ["T-001"])))
    pid = out["plan_id"]
    assert out["status"] == "proposed" and out["revision"] == 1 and "harness plan approve" in out["next"]
    assert (project / ".harness" / "plan.json").exists()
    planmod.approve(conn, project, pid)
    assert planmod.approved_revision(conn, pid)["revision"] == 1
    # second revision of the same open plan
    out2 = planmod.submit(conn, project, cfg, make_plan(card("T-001"), card("T-002", ["T-001"], title="Changed title here"),
                                                       card("T-003")))
    assert out2["plan_id"] == pid and out2["revision"] == 2
    old = json.loads(planmod.approved_revision(conn, pid)["plan_json"])
    new = json.loads(planmod.latest_revision(conn, pid)["plan_json"])
    d = planmod.diff(old, new)
    assert any(x.startswith("+ T-003") for x in d) and any("T-002.title" in x for x in d)
    planmod.approve(conn, project, pid)
    assert planmod.get_revision(conn, pid, 1)["status"] == "superseded"
    ids = [r["task_id"] for r in conn.execute("SELECT task_id FROM tasks WHERE plan_id=?", (pid,))]
    assert sorted(ids) == ["T-001", "T-002", "T-003"]


def test_reject(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    pid = planmod.submit(conn, project, cfg, make_plan(card("T-001")))["plan_id"]
    planmod.reject(conn, project, pid, "split T-001 in two")
    assert planmod.latest_revision(conn, pid)["reject_reason"] == "split T-001 in two"
    with pytest.raises(ValueError):
        planmod.approve(conn, project, pid)


def test_done_task_frozen(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    pid = submit_and_approve(conn, project, cfg, make_plan(card("T-001"), card("T-002")))
    conn.execute("UPDATE tasks SET status='done' WHERE task_id='T-001'")
    out = planmod.submit(conn, project, cfg, make_plan(card("T-001", title="Renamed task title"), card("T-002")))
    assert out["error"]["code"] == "invalid_plan"
    out = planmod.submit(conn, project, cfg, make_plan(card("T-002")))
    assert "cannot be removed" in json.dumps(out)
    assert pid


def test_new_plan_refused_while_open(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    pid = submit_and_approve(conn, project, cfg, make_plan(card("T-001")))
    out = planmod.submit(conn, project, cfg, make_plan(card("T-001")), new_plan=True)
    assert out["error"]["code"] == "plan_open" and "decide_task" in json.dumps(out)
    conn.execute("UPDATE tasks SET status='abandoned' WHERE task_id='T-001'")
    out = planmod.submit(conn, project, cfg, make_plan(card("T-001")), new_plan=True)
    assert out["plan_id"] != pid and out["revision"] == 1


def test_find_cycle() -> None:
    assert planmod.find_cycle({"a": ["b"], "b": ["c"], "c": ["a"]}) is not None
    assert planmod.find_cycle({"a": ["b"], "b": [], "c": ["a"]}) is None


def test_cli_approve_refused_without_tty(project: Path, cfg, conn, capsys, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """M2: approve run from a non-interactive shell (as an agent would) is refused."""
    pid = planmod.submit(conn, project, cfg, make_plan(card("T-001")))["plan_id"]
    monkeypatch.setattr(cli, "_interactive", lambda: False)
    rc = cli.main(["--project", str(project), "plan", "approve", pid])
    assert rc == 2
    assert "interactive terminal" in capsys.readouterr().err
    assert planmod.latest_revision(conn, pid)["status"] == "proposed"


def test_cli_approve_with_typed_confirmation(project: Path, cfg, conn, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    pid = planmod.submit(conn, project, cfg, make_plan(card("T-001")))["plan_id"]
    monkeypatch.setattr(cli, "_interactive", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt="": "wrong")
    assert cli.main(["--project", str(project), "plan", "approve", pid]) == 2
    monkeypatch.setattr("builtins.input", lambda prompt="": pid)
    assert cli.main(["--project", str(project), "plan", "approve", pid]) == 0
    assert planmod.latest_revision(conn, pid)["status"] == "approved"


def test_cli_plan_show(project: Path, cfg, conn, capsys) -> None:  # type: ignore[no-untyped-def]
    pid = submit_and_approve(conn, project, cfg, make_plan(card("T-001")))
    planmod.submit(conn, project, cfg, make_plan(card("T-001"), card("T-002")))
    assert cli.main(["--project", str(project), "plan", "show"]) == 0
    out = capsys.readouterr().out
    assert f"Plan {pid} revision 2" in out and "Diff against approved revision 1" in out and "+ T-002" in out
