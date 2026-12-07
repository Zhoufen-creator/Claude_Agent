"""task-card skill (D-123): template, installation by harness init, doctor check (INTEGRATION §1.6 item 4)."""

from __future__ import annotations

from pathlib import Path

import pytest

from harness import cli, config, doctor

SKILL_PATH = Path(".claude") / "skills" / "task-card" / "SKILL.md"


def agents_line(rep: doctor.Report) -> tuple[str, str]:
    return next((lv, msg) for lv, name, msg in rep.items if name == "agents")


def test_skill_template_frontmatter_and_sections() -> None:
    text = config.template_text("skills/task-card/SKILL.md")
    fm = doctor.parse_frontmatter(text)
    assert fm and fm["name"] == "task-card" and fm["description"].startswith("How to write a harness task card")
    for heading in ("# Writing harness task cards", "## Fields", "## Size", "## What the router reads",
                    "## Fixing a card after needs_refinement", "## Before you submit"):
        assert f"\n{heading}" in text
    assert not text.startswith("````") and "````" not in text  # the outer fence from the docs is not copied


def test_init_installs_skill(project: Path) -> None:
    installed = (project / SKILL_PATH).read_text(encoding="utf-8")
    assert installed == config.template_text("skills/task-card/SKILL.md")
    assert any("unchanged .claude/skills/task-card/SKILL.md" in m for m in cli.init_project(project))


def test_planner_template_preloads_skill_and_orchestrator_uses_it() -> None:
    planner = config.template_text("agents/planner.md")
    assert doctor.frontmatter_list(planner, "skills") == ["task-card"]
    assert "following the preloaded `task-card` skill" in planner and "Run its checklist" in planner
    orch = config.template_text("agents/orchestrator.md")
    assert "use the\n      `task-card` skill" in orch and "returned `hint`" in orch
    for worker in ("implementer", "tester", "reviewer"):  # workers and the reviewer do not get it
        assert "task-card" not in config.template_text(f"agents/{worker}.md")


def test_doctor_ok_with_skill(project: Path) -> None:
    lv, msg = agents_line(doctor.run(project, offline=True))
    assert lv == "OK" and "task-card skill installed" in msg


def test_doctor_fails_without_skill(project: Path) -> None:
    (project / SKILL_PATH).unlink()
    lv, msg = agents_line(doctor.run(project, offline=True))
    assert lv == "FAIL" and "task-card/SKILL.md missing" in msg


@pytest.mark.parametrize("content,expect", [
    ("no frontmatter here\n", "has no frontmatter"),
    ("---\nname: other\ndescription: x\n---\nbody\n", "needs name: task-card"),
    ("---\nname: task-card\n---\nbody\n", "needs name: task-card and a description"),
])
def test_doctor_fails_on_bad_skill(project: Path, content: str, expect: str) -> None:
    (project / SKILL_PATH).write_text(content, encoding="utf-8")
    lv, msg = agents_line(doctor.run(project, offline=True))
    assert lv == "FAIL" and expect in msg


def test_doctor_fails_when_planner_does_not_preload(project: Path) -> None:
    p = project / ".claude" / "agents" / "planner.md"
    p.write_text(p.read_text(encoding="utf-8").replace("skills: [task-card]\n", ""), encoding="utf-8")
    lv, msg = agents_line(doctor.run(project, offline=True))
    assert lv == "FAIL" and "planner.md does not list task-card under skills" in msg


@pytest.mark.parametrize("line,expected", [
    ("skills: [task-card]", ["task-card"]),
    ("skills: [task-card, other]", ["task-card", "other"]),
    ("skills: task-card", ["task-card"]),
    ("skills: ['task-card']", ["task-card"]),
    ("skills:\n  - task-card\n  - other", ["task-card", "other"]),
    ("tools: Read", []),
])
def test_frontmatter_list_forms(line: str, expected: list[str]) -> None:
    assert doctor.frontmatter_list(f"---\nname: planner\n{line}\nmaxTurns: 40\n---\nbody\n", "skills") == expected
