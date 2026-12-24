from __future__ import annotations

import copy
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from harness import cli, config, db, toml_sync
from harness import plan as planmod

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"


def load_payload(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / "hook-payloads" / f"{name}.json").read_text(encoding="utf-8"))


def card(tid: str, deps: list[str] | None = None, **kw: Any) -> dict[str, Any]:
    c = {
        "id": tid,
        "title": f"Task {tid} title",
        "agent": "implementer",
        "description": "Implement the thing described for this task in detail.",
        "context": ["docs/SPEC.md#Spec"],
        "acceptance_criteria": ["first criterion holds", "second criterion holds"],
        "checks": [],
        "files": [f"src/{tid.lower()}.py"],
        "depends_on": deps or [],
    }
    c.update(kw)
    return c


def make_plan(*cards: dict[str, Any], goal: str = "Build the sample project milestone") -> dict[str, Any]:
    return {"goal": goal, "source_docs": ["README.md", "docs/"], "tasks": list(cards)}


def set_config(project: Path, values: dict[str, Any]) -> dict[str, Any]:
    """Change keys of the project's harness.toml ("table.key") and return the loaded config."""
    p = project / config.CONFIG_NAME
    text = p.read_text(encoding="utf-8")
    for key, value in values.items():
        text = toml_sync.set_value(text, key, value)
    p.write_text(text, encoding="utf-8")
    return config.load(project)


@pytest.fixture(autouse=True)
def isolated_registry(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Never touch the owner's real registry in %LOCALAPPDATA%."""
    p = tmp_path_factory.mktemp("registry") / "registry.db"
    monkeypatch.setenv("HARNESS_REGISTRY", str(p))
    return p


@pytest.fixture(autouse=True)
def no_paid_api_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests never call a paid or quota-limited API: drop the Jev key even when the owner's shell has one set, and
    hide the summary services' keys, which are also looked up in the persistent user environment."""
    monkeypatch.delenv(config.defaults()["jev"]["api_key_env"], raising=False)
    monkeypatch.setattr("harness.dashboard.summary.online_key", lambda _cfg, _provider: None)


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("HARNESS_PROJECT", raising=False)
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "SPEC.md").write_text("# Spec\n", encoding="utf-8")
    (tmp_path / "README.md").write_text("# Project\n", encoding="utf-8")
    cli.init_project(tmp_path)
    # the mode from before M10, which these tests are about; tests/test_worktree.py and later ones turn it on
    set_config(tmp_path, {"worktree.enabled": False, "git.plan_branch": False})
    return tmp_path


@pytest.fixture
def repo(project: Path) -> Path:
    """A project as `harness init` leaves it now (worktrees on), with everything committed."""
    set_config(project, {"worktree.enabled": True, "git.plan_branch": True})
    (project / "src").mkdir()
    (project / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    for args in (["config", "user.name", "t"], ["config", "user.email", "t@example.invalid"], ["add", "-A"],
                 ["commit", "-q", "-m", "start"]):
        subprocess.run(["git", *args], cwd=project, check=True)
    return project


@pytest.fixture
def env(repo: Path):  # type: ignore[no-untyped-def]
    from tests.m10 import Env

    cfg = config.load(repo)
    c = db.connect(repo, cfg)
    yield Env(repo, c, cfg)
    c.close()


@pytest.fixture
def cfg(project: Path) -> dict[str, Any]:
    return config.load(project)


@pytest.fixture
def conn(project: Path):  # type: ignore[no-untyped-def]
    c = db.connect(project, config.load(project))
    yield c
    c.close()


def submit_and_approve(conn, project: Path, cfg: dict[str, Any], plan: dict[str, Any]) -> str:  # type: ignore[no-untyped-def]
    out = planmod.submit(conn, project, cfg, copy.deepcopy(plan))
    assert "error" not in out, out
    planmod.approve(conn, project, out["plan_id"])
    return str(out["plan_id"])


def agent_payload(prompt: str, subagent_type: str = "implementer", model: str | None = "sonnet",
                  effort: str | None = "medium", **extra: Any) -> dict[str, Any]:
    p = load_payload("pre_agent")
    p["tool_input"] = {"description": "x", "prompt": prompt, "subagent_type": subagent_type,
                       "model": model, "effort": effort, "run_in_background": False}
    p["tool_use_id"] = extra.pop("tool_use_id", "toolu_test")
    p.update(extra)
    return p


def write_transcript(path: Path, prompt: str, usages: list[tuple[str, dict[str, int]]]) -> Path:
    """Minimal subagent transcript in the shape recorded by spike S2/S3."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [{"type": "user", "message": {"role": "user", "content": prompt}}, {"type": "attachment"}]
    for mid, u in usages:
        rec = {"type": "assistant", "message": {"id": mid, "model": "claude-sonnet-5-6", "usage": u,
                                                 "content": [{"type": "text", "text": "x"}]}}
        lines.append(rec)
    path.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
    return path


def assert_allowed(out: Any) -> None:
    """A guard answer that lets the dispatch through: nothing (free agent) or `updatedInput` without a deny (D-129)."""
    if out is None:
        return
    hso = out["hookSpecificOutput"]
    assert hso.get("permissionDecision") != "deny", hso.get("permissionDecisionReason")
    assert "updatedInput" in hso
