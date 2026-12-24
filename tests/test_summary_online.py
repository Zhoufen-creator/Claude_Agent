"""Card summaries through an online service (Gemini or Groq), with the local model as fallback. Every request goes to a
mock transport: no test calls a real service."""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from harness import config, doctor
from harness.dashboard import summary
from tests.conftest import card

KEYS = {"gemini": "AQ." + "a" * 40, "groq": "gsk_" + "a" * 40}
HOSTS = {"gemini": "generativelanguage.googleapis.com", "groq": "api.groq.com"}
MODELS = {"gemini": "gemini-3.5-flash-lite", "groq": "openai/gpt-oss-120b"}
GOOD = {"main": "Làm trang đăng nhập.", "steps": ["Sửa `src/a.py`.", "Chạy `pytest`."]}
LOCAL = {"main": "Bản của máy.", "steps": ["Sửa `src/a.py`."]}


class Wire:
    """Answers the service's and Ollama's requests from one mock transport and records them."""

    def __init__(self) -> None:
        self.online: list[httpx.Request] = []
        self.ollama: list[httpx.Request] = []
        self.replies: list[Callable[[], httpx.Response]] = []
        self.client = httpx.Client(transport=httpx.MockTransport(self.handle))

    def handle(self, req: httpx.Request) -> httpx.Response:
        if req.url.host in HOSTS.values():
            self.online.append(req)
            return self.replies.pop(0)() if self.replies else answer(GOOD)
        self.ollama.append(req)
        return httpx.Response(200, json={"message": {"content": json.dumps(LOCAL)}})


def answer(obj: Any) -> httpx.Response:
    return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": json.dumps(obj)}}]})


def limited(provider: str, retry_after: str | None) -> httpx.Response:
    """Groq names the delay in a header, Gemini in the body."""
    if retry_after is None:
        return httpx.Response(429, json={"error": {}})
    if provider == "groq":
        return httpx.Response(429, headers={"retry-after": retry_after}, json={"error": {}})
    return httpx.Response(429, json=[{"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "details": [
        {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": f"{retry_after}s"}]}}])


@pytest.fixture(params=["gemini", "groq"])
def provider(request: pytest.FixtureRequest) -> str:
    return str(request.param)


@pytest.fixture
def scfg(provider: str) -> dict[str, Any]:
    cfg = config.defaults()
    cfg["summary"]["provider"] = provider
    return cfg


@pytest.fixture
def wire(monkeypatch: pytest.MonkeyPatch) -> Wire:
    monkeypatch.setattr(summary, "online_key", lambda _cfg, name: KEYS[name])
    monkeypatch.setattr(summary, "_blocked_until", {})
    return Wire()


@pytest.fixture
def naps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    out: list[float] = []
    monkeypatch.setattr(summary.time, "sleep", out.append)
    return out


def test_the_local_model_is_the_default() -> None:
    """D-138: no card text leaves the machine unless the project names an online service."""
    cfg = config.defaults()
    assert cfg["summary"]["provider"] == "ollama"
    assert [m for m, _ in summary.backends(cfg)] == [cfg["summary"]["model"]]


def test_the_service_writes_the_summary_once_and_it_is_cached(wire: Wire, provider: str, scfg: dict[str, Any]) -> None:
    out = summary.get(scfg, card("T-001"), wire.client)
    assert out == {**GOOD, "model": MODELS[provider]}
    assert summary.get(scfg, card("T-001"), wire.client) == out  # second view: no request
    assert len(wire.online) == 1 and wire.ollama == []
    req = wire.online[0]
    assert req.url.host == HOSTS[provider] and req.url.path.endswith("/openai/chat/completions" if provider == "gemini"
                                                                     else "/openai/v1/chat/completions")
    assert req.headers["authorization"] == f"Bearer {KEYS[provider]}" and KEYS[provider] not in str(req.url)
    body = json.loads(req.content)
    assert body["model"] == MODELS[provider] and body["reasoning_effort"] == "low"
    assert body["response_format"]["json_schema"]["strict"] is True
    assert "in Vietnamese" in body["messages"][0]["content"]
    if provider == "gemini":  # its newer models refuse or ignore sampling parameters, and it knows no include_reasoning
        assert set(body) == {"model", "reasoning_effort", "response_format", "messages", "max_tokens"}
    else:
        assert body["include_reasoning"] is False and body["temperature"] == 0 and "max_completion_tokens" in body


def test_only_card_fields_are_sent_and_secrets_are_redacted(wire: Wire, provider: str, scfg: dict[str, Any]) -> None:
    key = KEYS[provider]
    c = card("T-001", description=f"Call the service with {key} set, or AIza{'b' * 35}.", context=["docs/SPEC.md#Spec"])
    summary.get(scfg, c, wire.client)
    sent = json.loads(json.loads(wire.online[0].content)["messages"][1]["content"])
    assert set(sent) <= set(summary.CARD_FIELDS)
    text = wire.online[0].content.decode("utf-8")
    assert key not in text and "AIza" not in text and "[REDACTED]" in sent["description"]


def test_a_summary_the_local_model_already_wrote_costs_no_quota(wire: Wire) -> None:
    cfg = config.defaults()
    summary._store(summary.cache_key(cfg, card("T-001")), cfg["summary"]["model"], LOCAL)
    out = summary.get(cfg, card("T-001"), wire.client)
    assert out == {**LOCAL, "model": cfg["summary"]["model"]} and wire.online == []


def test_short_rate_limit_is_waited_out(wire: Wire, naps: list[float], provider: str, scfg: dict[str, Any]) -> None:
    wire.replies = [lambda: limited(provider, "3")]
    out = summary.get(scfg, card("T-001"), wire.client)
    assert out and out["model"] == MODELS[provider]
    assert naps == [3.0] and len(wire.online) == 2 and wire.ollama == []


def test_a_used_up_quota_that_names_a_short_delay_is_not_asked_for_every_card(
        wire: Wire, naps: list[float], provider: str, scfg: dict[str, Any]) -> None:
    wire.replies = [lambda: limited(provider, "1")] * 2
    for tid in ("T-001", "T-002", "T-003"):
        out = summary.get(scfg, card(tid), wire.client)
        assert out and out["model"] == scfg["summary"]["model"]
    assert len(wire.online) == 2 and len(wire.ollama) == 3


@pytest.mark.parametrize("retry_after", ["3600", None])
def test_long_rate_limit_switches_to_the_local_model_until_it_clears(
        wire: Wire, naps: list[float], monkeypatch: pytest.MonkeyPatch, retry_after: str | None, provider: str,
        scfg: dict[str, Any]) -> None:
    cfg = scfg
    clock = [1000.0]
    monkeypatch.setattr(summary.time, "monotonic", lambda: clock[0])
    wire.replies = [lambda: limited(provider, retry_after)]
    first = summary.get(cfg, card("T-001"), wire.client)
    second = summary.get(cfg, card("T-002"), wire.client)
    assert first and second and first["model"] == second["model"] == cfg["summary"]["model"]
    assert len(wire.online) == 1 and len(wire.ollama) == 2 and naps == []  # the second card did not ask it again
    clock[0] += 3601
    third = summary.get(cfg, card("T-003"), wire.client)
    assert third and third["model"] == MODELS[provider]


def boom() -> httpx.Response:
    raise httpx.ConnectError("no network")


@pytest.mark.parametrize("reply", [
    lambda: httpx.Response(401, json={"error": {"message": "bad key"}}),
    lambda: httpx.Response(500, text="oops"),
    lambda: httpx.Response(200, json={"choices": []}),
    lambda: httpx.Response(200, json={"choices": [{"message": {"content": None}}]}),
    lambda: httpx.Response(200, json={"choices": [{"message": {"content": "not json"}}]}),
    lambda: answer({"main": "x", "steps": []}),
    lambda: answer([]),
    boom,
], ids=["bad-key", "http500", "no-choices", "null", "not-json", "bad-shape", "not-an-object", "offline"])
def test_any_failure_falls_back_to_the_local_model(wire: Wire, capsys: pytest.CaptureFixture[str], provider: str,
                                                   scfg: dict[str, Any], reply: Callable[[], httpx.Response]) -> None:
    cfg = scfg
    wire.replies = [reply]
    out = summary.get(cfg, card("T-001"), wire.client)
    assert out == {**LOCAL, "model": cfg["summary"]["model"]}
    err = capsys.readouterr().err
    assert summary.SERVICES[provider] in err and KEYS[provider] not in err  # the dashboard log says why, without the key


def test_without_a_key_or_with_the_ollama_provider_no_service_is_asked(wire: Wire,
                                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = config.defaults()
    cfg["summary"]["provider"] = "ollama"
    assert summary.get(cfg, card("T-001"), wire.client)
    monkeypatch.setattr(summary, "online_key", lambda _cfg, _provider: None)
    assert summary.get(config.defaults(), card("T-002"), wire.client)
    assert wire.online == [] and len(wire.ollama) == 2


@pytest.mark.parametrize(("key", "value", "problem"), [
    ("endpoint", "http://example.com/openai/v1", "https"), ("model", " ", "model"), ("api_key_env", "", "api_key_env"),
    ("reasoning_effort", "none", "reasoning_effort"), ("max_output_tokens", 0, "max_output_tokens"),
    ("timeout_s", 0, "timeout_s"), ("max_wait_s", -1, "max_wait_s"),
])
def test_config_checks_the_service_sections(provider: str, key: str, value: Any, problem: str) -> None:
    cfg = copy.deepcopy(config.defaults())
    assert config.validate(cfg) == []
    cfg["summary"][provider][key] = value
    [msg] = config.validate(cfg)
    assert msg.startswith(f"summary.{provider}.{key}") and problem in msg


def test_config_checks_the_provider() -> None:
    cfg = config.defaults()
    cfg["summary"]["provider"] = "openai"
    assert config.validate(cfg) == ["summary.provider must be one of gemini, groq, ollama"]


def test_doctor_reports_the_key_without_calling_anyone(monkeypatch: pytest.MonkeyPatch, provider: str,
                                                       scfg: dict[str, Any]) -> None:
    monkeypatch.setattr(summary, "online_key", lambda _cfg, name: KEYS[name])
    r = doctor.Report()
    doctor.check_summary(r, scfg, models=lambda _c: pytest.fail("Ollama is only the fallback"))  # type: ignore[arg-type,return-value]
    [(level, _, msg)] = r.items
    assert level == "OK" and f"{summary.SERVICES[provider]} {MODELS[provider]}" in msg and KEYS[provider] not in msg


def test_doctor_says_how_to_turn_the_service_on() -> None:
    cfg = config.defaults()
    cfg["summary"]["provider"] = "gemini"
    r = doctor.Report()
    doctor.check_summary(r, cfg, models=lambda _c: [cfg["summary"]["model"]])
    [(level, _, msg)] = r.items
    assert level == "OK" and "setx GEMINI_API_KEY" in msg
