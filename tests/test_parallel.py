"""D-131: unrelated ready tasks run in parallel, related ones one after another; Jev judges only unclear pairs.

Rules (router/conflicts.py), the batch and its Jev cache (batch.py), the guard's pair check, the MCP tool, the
config keys and the orchestrator template.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from harness import batch, config, db, service
from harness.hooks.guard_agent import evaluate
from harness.router import conflicts
from harness.router.jev_client import PAIR_QUESTIONS, JevClient, JevError
from tests.conftest import agent_payload, card, make_plan, submit_and_approve
from tests.test_guard import header, reason


def _pair_answer(score: float, seen: list[Any] | None = None) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert set(body["questions"]) == {"related"}, "pair checks use the pair question only"
        assert set(body["state"]) == {"task", "other_task"}
        if seen is not None:
            seen.append(body)
        return httpx.Response(200, json={"model": "jev-1", "answers": {"related": {"type": "noul", "noul": score}}})

    return httpx.MockTransport(handler)


def _down(cfg: dict[str, Any]) -> JevClient:
    """Routing Jev (route_task) answers HTTP 500: routing falls back, and no pair is asked."""
    return JevClient(cfg, httpx.MockTransport(lambda r: httpx.Response(500, text="down")))


def _jev_on(cfg: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    cfg["jev"]["enabled"] = True
    cfg["jev"]["retries"] = 0
    monkeypatch.setenv("TYPESAFE_API_KEY", "test-key")


def _plan(conn, project: Path, cfg: dict[str, Any], *cards: dict[str, Any]) -> str:  # type: ignore[no-untyped-def]
    return submit_and_approve(conn, project, cfg, make_plan(*cards))


# ---------------------------------------------------------------- rules (pure)


def test_dependency_chain_is_related() -> None:
    deps = {"T-001": [], "T-002": ["T-001"], "T-003": ["T-002"]}
    cards = {t: {"files": [f"src/{t}.py"]} for t in deps}
    assert conflicts.ancestors("T-003", deps) == {"T-001", "T-002"}
    assert conflicts.rule_relation("T-003", "T-001", cards, deps) == conflicts.DEPENDENCY
    assert conflicts.rule_relation("T-001", "T-003", cards, deps) == conflicts.DEPENDENCY  # symmetric


def test_shared_files_and_globs_are_related() -> None:
    deps: dict[str, list[str]] = {"T-001": [], "T-002": []}
    same = {"T-001": {"files": ["src/a.py"]}, "T-002": {"files": ["src/a.py", "x.py"]}}
    assert conflicts.rule_relation("T-001", "T-002", same, deps) == conflicts.FILES
    glob = {"T-001": {"files": ["src/*.py"]}, "T-002": {"files": ["src/b.py"]}}
    assert conflicts.rule_relation("T-001", "T-002", glob, deps) == conflicts.FILES
    backslash = {"T-001": {"files": ["src\\a.py"]}, "T-002": {"files": ["src/a.py"]}}
    assert conflicts.rule_relation("T-001", "T-002", backslash, deps) == conflicts.FILES


def test_disjoint_files_without_dependency_are_unclear() -> None:
    deps: dict[str, list[str]] = {"T-001": [], "T-002": []}
    disjoint = {"T-001": {"files": ["src/a.py"]}, "T-002": {"files": ["src/b.py"]}}
    assert conflicts.rule_relation("T-001", "T-002", disjoint, deps) == conflicts.UNCLEAR
    no_files = {"T-001": {"files": []}, "T-002": {"files": ["src/b.py"]}}
    assert conflicts.rule_relation("T-001", "T-002", no_files, deps) == conflicts.UNCLEAR


def test_select_takes_unrelated_up_to_slots_and_holds_the_rest() -> None:
    always_free = lambda a, b: (False, "")  # noqa: E731
    chosen, held = conflicts.select(["T-001", "T-002", "T-003", "T-004"], [], 3, always_free)
    assert chosen == ["T-001", "T-002", "T-003"]
    assert [h.task_id for h in held] == ["T-004"] and "no free writer slot" in held[0].reason


def test_select_holds_a_task_related_to_a_running_or_chosen_one() -> None:
    rel = {frozenset({"T-002", "T-001"}), frozenset({"T-003", "T-002"})}
    related = lambda a, b: (frozenset({a, b}) in rel, "test pair")  # noqa: E731
    chosen, held = conflicts.select(["T-002", "T-003", "T-004"], ["T-001"], 3, related)
    # T-002 is related to the running T-001: held. T-003 is related only to the held T-002, which is not running,
    # so T-003 may start; when T-002 gets its turn it is checked against the running T-003.
    assert chosen == ["T-003", "T-004"]
    assert [h.task_id for h in held] == ["T-002"]
    assert "related to T-001" in held[0].reason


def test_select_with_no_slots_chooses_nothing() -> None:
    chosen, held = conflicts.select(["T-001"], ["T-009"], 0, lambda a, b: (False, ""))
    assert chosen == [] and held[0].task_id == "T-001"


# ---------------------------------------------------------------- batch, Jev, cache


def test_jev_off_serialises_unclear_pairs(project, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    cfg["jev"]["enabled"] = False
    _plan(conn, project, cfg, card("T-001"), card("T-002"))  # disjoint files, no dependency: unclear
    out = service.get_ready_batch(conn, project, cfg)
    assert out["batch"] == ["T-001"]  # T-002 is unclear with Jev off, so it counts as related
    assert out["held"] == [{"task_id": "T-002", "reason": out["held"][0]["reason"]}]
    assert "Jev is off" in out["held"][0]["reason"]
    assert db.rows(conn, "SELECT * FROM pair_relations") == []  # nothing cached without a Jev answer


def test_independent_tasks_run_together_when_jev_says_unrelated(project, cfg, conn, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    _jev_on(cfg, monkeypatch)
    _plan(conn, project, cfg, card("T-001"), card("T-002"), card("T-003"))
    out = service.get_ready_batch(conn, project, cfg, jev=JevClient(cfg, _pair_answer(0.1)))
    assert out["batch"] == ["T-001", "T-002", "T-003"] and out["held"] == []
    rows = db.rows(conn, "SELECT task_a, task_b, related, source FROM pair_relations ORDER BY task_a, task_b")
    assert [(r["task_a"], r["task_b"], r["related"], r["source"]) for r in rows] == [
        ("T-001", "T-002", 0, "jev"), ("T-001", "T-003", 0, "jev"), ("T-002", "T-003", 0, "jev")]


def test_jev_related_score_holds_the_second_task(project, cfg, conn, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    _jev_on(cfg, monkeypatch)
    _plan(conn, project, cfg, card("T-001"), card("T-002"))
    out = service.get_ready_batch(conn, project, cfg, jev=JevClient(cfg, _pair_answer(0.9)))
    assert out["batch"] == ["T-001"]
    assert out["held"][0]["task_id"] == "T-002" and "Jev score 0.90" in out["held"][0]["reason"]


def test_jev_answers_are_cached_per_plan_and_asked_again_when_a_card_changes(project, cfg, conn, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    _jev_on(cfg, monkeypatch)
    seen: list[Any] = []
    client = JevClient(cfg, _pair_answer(0.1, seen))
    _plan(conn, project, cfg, card("T-001"), card("T-002"))
    service.get_ready_batch(conn, project, cfg, jev=client)
    service.get_ready_batch(conn, project, cfg, jev=client)
    assert len(seen) == 1  # second call reads the cache
    # a changed card changes the cache key: the pair is asked again
    batch.relation(conn, cfg, db.one(conn, "SELECT plan_id FROM tasks LIMIT 1")["plan_id"], "T-001", "T-002",
                   {"T-001": {"files": ["src/x.py"]}, "T-002": {"files": ["src/t-002.py"]}}, {"T-001": [], "T-002": []},
                   allow_ask=True, jev=client)
    assert len(seen) == 2


def test_max_pair_calls_caps_jev_and_counts_the_rest_as_related(project, cfg, conn, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    _jev_on(cfg, monkeypatch)
    cfg["jev"]["max_pair_calls"] = 1
    _plan(conn, project, cfg, card("T-001"), card("T-002"), card("T-003"))
    out = service.get_ready_batch(conn, project, cfg, jev=JevClient(cfg, _pair_answer(0.1)))
    assert db.one(conn, "SELECT COUNT(*) AS n FROM pair_relations")["n"] == 1
    assert out["batch"] == ["T-001", "T-002"]  # T-002 vs T-001 was asked (independent); T-003 hits the cap
    assert out["held"][0]["task_id"] == "T-003" and "max_pair_calls" in out["held"][0]["reason"]


def test_jev_failure_counts_as_related_and_raises_an_alert(project, cfg, conn, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    _jev_on(cfg, monkeypatch)
    _plan(conn, project, cfg, card("T-001"), card("T-002"))
    broken = JevClient(cfg, httpx.MockTransport(lambda r: httpx.Response(500, text="down")))
    out = service.get_ready_batch(conn, project, cfg, jev=broken)
    assert out["batch"] == ["T-001"] and "Jev failed" in out["held"][0]["reason"]
    assert db.one(conn, "SELECT source FROM pair_relations")["source"] == "fallback"
    assert db.one(conn, "SELECT kind FROM alerts WHERE kind='jev_http'") is not None


def test_a_missing_key_raises_one_alert_per_plan(project, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    """D-142: Jev is optional. Ten routed tasks and their pair checks say it once, and the next plan says it again."""
    def auth() -> list[dict[str, Any]]:
        return db.rows(conn, "SELECT task_id, message FROM alerts WHERE kind='jev_auth'")

    assert cfg["jev"]["enabled"] is True
    ids = [f"T-{n:03}" for n in range(1, 11)]
    pid = _plan(conn, project, cfg, *[card(i) for i in ids])
    out = service.get_ready_batch(conn, project, cfg)
    assert out["batch"] == ["T-001"] and "TYPESAFE_API_KEY is not set" in out["held"][0]["reason"]
    assert db.rows(conn, "SELECT * FROM pair_relations") == []  # nothing was asked: asked once a key is there
    for i in ids:
        r = service.route_task(conn, project, cfg, i, "work")
        assert (r["source"], r["model"]) == ("fallback", "sonnet")
    assert [a["task_id"] for a in auth()] == [None] and "do not reach Haiku" in auth()[0]["message"]
    conn.execute("UPDATE tasks SET status='done' WHERE plan_id=?", (pid,))
    time.sleep(0.005)  # plans and alerts are compared by their millisecond timestamps
    submit_and_approve(conn, project, cfg, make_plan(card("T-001"), card("T-002"), goal="The next milestone of the work"))
    for i in ids[:2]:
        service.route_task(conn, project, cfg, i, "work")
    assert len(auth()) == 2


def test_a_rejected_key_is_reported_per_call(project, cfg, conn, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    _jev_on(cfg, monkeypatch)
    _plan(conn, project, cfg, card("T-001"), card("T-002"))
    refused = JevClient(cfg, httpx.MockTransport(lambda r: httpx.Response(401, text="bad key")))
    for i in ("T-001", "T-002"):
        service.route_task(conn, project, cfg, i, "work", jev=refused)
    assert [a["task_id"] for a in db.rows(conn, "SELECT task_id FROM alerts WHERE kind='jev_auth'")] == ["T-001", "T-002"]


def test_running_writer_is_respected_by_the_batch(project, cfg, conn, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    _jev_on(cfg, monkeypatch)
    _plan(conn, project, cfg, card("T-001"), card("T-002", files=["src/t-001.py"]), card("T-003"))
    service.route_task(conn, project, cfg, "T-001", "work", jev=_down(cfg))
    assert evaluate(conn, project, cfg, agent_payload(header())) is None  # T-001 is running now
    out = service.get_ready_batch(conn, project, cfg, jev=JevClient(cfg, _pair_answer(0.1)))
    assert out["running"] == ["T-001"] and out["max_parallel_writers"] == 3
    assert out["batch"] == ["T-003"]  # T-002 shares a file with T-001
    assert out["held"][0]["task_id"] == "T-002" and "they share files" in out["held"][0]["reason"]


def test_no_approved_plan_is_an_error(project, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    assert service.get_ready_batch(conn, project, cfg)["error"]["code"] == "no_plan"


# ---------------------------------------------------------------- guard


def test_guard_allows_a_checked_unrelated_writer_and_denies_a_related_one(project, cfg, conn, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    _jev_on(cfg, monkeypatch)
    _plan(conn, project, cfg, card("T-001"), card("T-002"), card("T-003", files=["src/t-001.py"]))
    service.route_task(conn, project, cfg, "T-001", "work", jev=_down(cfg))
    assert evaluate(conn, project, cfg, agent_payload(header())) is None
    # T-002 was never checked against T-001: the guard does not call Jev, so the pair counts as related
    service.route_task(conn, project, cfg, "T-002", "work", jev=_down(cfg))
    assert "not checked yet" in reason(evaluate(conn, project, cfg, agent_payload(header("T-002"))))
    # after the orchestrator checked the pair (batch call), the guard lets it start
    assert service.get_ready_batch(conn, project, cfg, jev=JevClient(cfg, _pair_answer(0.1)))["batch"] == ["T-002"]
    assert evaluate(conn, project, cfg, agent_payload(header("T-002"))) is None
    # shared files: always related
    service.route_task(conn, project, cfg, "T-003", "work", jev=_down(cfg))
    assert "they share files" in reason(evaluate(conn, project, cfg, agent_payload(header("T-003"))))


def test_guard_never_calls_jev(project, cfg, conn, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    _jev_on(cfg, monkeypatch)
    _plan(conn, project, cfg, card("T-001"), card("T-002"))
    service.route_task(conn, project, cfg, "T-001", "work", jev=_down(cfg))
    assert evaluate(conn, project, cfg, agent_payload(header())) is None

    def boom(self: JevClient, state: dict[str, Any]) -> tuple[float, int]:
        raise AssertionError("the guard must not call Jev")

    monkeypatch.setattr(JevClient, "ask_pair", boom)
    service.route_task(conn, project, cfg, "T-002", "work", jev=_down(cfg))
    assert "not checked yet" in reason(evaluate(conn, project, cfg, agent_payload(header("T-002"))))


def test_guard_writer_cap_is_configurable(project, cfg, conn, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    _jev_on(cfg, monkeypatch)
    cfg["limits"]["max_parallel_writers"] = 2
    _plan(conn, project, cfg, card("T-001"), card("T-002"), card("T-003"))
    yes = JevClient(cfg, _pair_answer(0.1))
    service.route_task(conn, project, cfg, "T-001", "work", jev=_down(cfg))
    assert evaluate(conn, project, cfg, agent_payload(header("T-001"))) is None
    assert service.get_ready_batch(conn, project, cfg, jev=yes)["batch"] == ["T-002"]  # T-003 has no slot yet
    service.route_task(conn, project, cfg, "T-002", "work", jev=_down(cfg))
    assert evaluate(conn, project, cfg, agent_payload(header("T-002"))) is None
    assert service.get_ready_batch(conn, project, cfg, jev=yes)["batch"] == []  # two writers run, cap is 2
    service.route_task(conn, project, cfg, "T-003", "work", jev=_down(cfg))
    assert "max_parallel_writers=2" in reason(evaluate(conn, project, cfg, agent_payload(header("T-003"))))


# ---------------------------------------------------------------- Jev pair answer parsing


@pytest.mark.parametrize("answer", [{"related": {"noul": 1.5}}, {"related": {}}, {"other": {}}])
def test_pair_answer_out_of_shape_is_an_invalid_jev_error(cfg, answer, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    _jev_on(cfg, monkeypatch)
    client = JevClient(cfg, httpx.MockTransport(lambda r: httpx.Response(200, json={"answers": answer})))
    with pytest.raises(JevError) as e:
        client.ask_pair({"task": {}, "other_task": {}})
    assert e.value.kind == "invalid"


def test_pair_question_is_a_yes_no_question() -> None:
    assert PAIR_QUESTIONS["related"]["type"] == "noul"
    assert set(PAIR_QUESTIONS["related"]["criteria"]) == {"true", "false"}


# ---------------------------------------------------------------- config, schema, MCP tool, templates


def test_parallel_config_defaults_and_validation(cfg) -> None:  # type: ignore[no-untyped-def]
    d = config.defaults()
    assert d["limits"]["max_parallel_writers"] == 3
    assert d["jev"]["pair_related_min"] == 0.5 and d["jev"]["max_pair_calls"] == 30
    assert config.validate(d) == []
    for section, key, bad in (("limits", "max_parallel_writers", 0), ("limits", "max_parallel_writers", "3"),
                              ("jev", "max_pair_calls", -1), ("jev", "pair_related_min", 1.5),
                              ("jev", "pair_related_min", True)):
        c = config.defaults()
        c[section][key] = bad
        assert any(key in p for p in config.validate(c)), (key, bad)


def test_pair_relations_table_exists_in_a_new_database(project, cfg) -> None:  # type: ignore[no-untyped-def]
    c = db.connect(project, cfg)
    try:
        cols = {r[1] for r in c.execute("PRAGMA table_info(pair_relations)").fetchall()}
        assert {"plan_id", "task_a", "task_b", "card_key", "related", "source", "score"} <= cols
        assert db.SCHEMA_VERSION == "7"
    finally:
        c.close()


def test_get_ready_batch_tool_is_registered(project) -> None:  # type: ignore[no-untyped-def]
    import asyncio

    from harness.mcp_server import build_server

    names = {t.name for t in asyncio.run(build_server(project).list_tools())}
    assert "get_ready_batch" in names


def test_orchestrator_template_batches_and_stages_per_task() -> None:
    orch = config.template_text("agents/orchestrator.md")
    assert "get_ready_batch" in orch and "`held`" in orch
    assert "git add -- <its files>" in orch
    assert "never `git add -A` or `git commit -a`" in orch
    assert "one writer at a time" not in orch
