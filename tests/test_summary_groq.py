"""Card summaries through Groq, with the local model as fallback. Every request goes to a mock transport: no test
calls the real service."""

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

KEY = "gsk_" + "a" * 40
GOOD = {"main": "Làm trang đăng nhập.", "steps": ["Sửa `src/a.py`.", "Chạy `pytest`."]}
LOCAL = {"main": "Bản của máy.", "steps": ["Sửa `src/a.py`."]}


class Wire:
    """Answers Groq and Ollama requests from one mock transport and records them."""

    def __init__(self) -> None:
        self.groq: list[httpx.Request] = []
        self.ollama: list[httpx.Request] = []
        self.replies: list[Callable[[], httpx.Response]] = []
        self.client = httpx.Client(transport=httpx.MockTransport(self.handle))

    def handle(self, req: httpx.Request) -> httpx.Response:
        if req.url.host == "api.groq.com":
            self.groq.append(req)
            return self.replies.pop(0)() if self.replies else answer(GOOD)
        self.ollama.append(req)
        return httpx.Response(200, json={"message": {"content": json.dumps(LOCAL)}})


def answer(obj: Any) -> httpx.Response:
    return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": json.dumps(obj)}}]})


def limited(retry_after: str | None) -> httpx.Response:
    return httpx.Response(429, headers={"retry-after": retry_after} if retry_after else {}, json={"error": {}})


@pytest.fixture
def wire(monkeypatch: pytest.MonkeyPatch) -> Wire:
    monkeypatch.setattr(summary, "groq_key", lambda _cfg: KEY)
    monkeypatch.setattr(summary, "_groq_blocked_until", 0.0)
    return Wire()


@pytest.fixture
def naps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    out: list[float] = []
    monkeypatch.setattr(summary.time, "sleep", out.append)
    return out


def test_groq_writes_the_summary_once_and_it_is_cached(wire: Wire) -> None:
    cfg = config.defaults()
    out = summary.get(cfg, card("T-001"), wire.client)
    assert out == {**GOOD, "model": "openai/gpt-oss-120b"}
    assert summary.get(cfg, card("T-001"), wire.client) == out  # second view: no request
    assert len(wire.groq) == 1 and wire.ollama == []
    req = wire.groq[0]
    assert str(req.url) == "https://api.groq.com/openai/v1/chat/completions"
    assert req.headers["authorization"] == f"Bearer {KEY}"
    body = json.loads(req.content)
    assert body["model"] == "openai/gpt-oss-120b" and body["reasoning_effort"] == "low"
    assert body["include_reasoning"] is False
    assert body["response_format"]["json_schema"]["strict"] is True
    assert "in Vietnamese" in body["messages"][0]["content"]


def test_only_card_fields_are_sent_and_secrets_are_redacted(wire: Wire) -> None:
    c = card("T-001", description="Call the service with GROQ_API_KEY=" + KEY + " set.", context=["docs/SPEC.md#Spec"])
    summary.get(config.defaults(), c, wire.client)
    sent = json.loads(json.loads(wire.groq[0].content)["messages"][1]["content"])
    assert set(sent) <= set(summary.CARD_FIELDS)
    assert KEY not in wire.groq[0].content.decode("utf-8") and "[REDACTED]" in sent["description"]


def test_a_summary_the_local_model_already_wrote_costs_no_quota(wire: Wire) -> None:
    cfg = config.defaults()
    summary._store(summary.cache_key(cfg, card("T-001")), cfg["summary"]["model"], LOCAL)
    out = summary.get(cfg, card("T-001"), wire.client)
    assert out == {**LOCAL, "model": cfg["summary"]["model"]} and wire.groq == []


def test_short_rate_limit_is_waited_out(wire: Wire, naps: list[float]) -> None:
    wire.replies = [lambda: limited("3")]
    out = summary.get(config.defaults(), card("T-001"), wire.client)
    assert out and out["model"] == "openai/gpt-oss-120b"
    assert naps == [3.0] and len(wire.groq) == 2 and wire.ollama == []


@pytest.mark.parametrize("retry_after", ["3600", None])
def test_long_rate_limit_switches_to_the_local_model_until_it_clears(
        wire: Wire, naps: list[float], monkeypatch: pytest.MonkeyPatch, retry_after: str | None) -> None:
    cfg = config.defaults()
    clock = [1000.0]
    monkeypatch.setattr(summary.time, "monotonic", lambda: clock[0])
    wire.replies = [lambda: limited(retry_after)]
    first = summary.get(cfg, card("T-001"), wire.client)
    second = summary.get(cfg, card("T-002"), wire.client)
    assert first and second and first["model"] == second["model"] == cfg["summary"]["model"]
    assert len(wire.groq) == 1 and len(wire.ollama) == 2 and naps == []  # the second card did not ask Groq again
    clock[0] += 3601
    third = summary.get(cfg, card("T-003"), wire.client)
    assert third and third["model"] == "openai/gpt-oss-120b"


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
def test_any_groq_failure_falls_back_to_the_local_model(wire: Wire, capsys: pytest.CaptureFixture[str],
                                                        reply: Callable[[], httpx.Response]) -> None:
    cfg = config.defaults()
    wire.replies = [reply]
    out = summary.get(cfg, card("T-001"), wire.client)
    assert out == {**LOCAL, "model": cfg["summary"]["model"]}
    err = capsys.readouterr().err
    assert "Groq" in err and KEY not in err  # the dashboard log says why, without the key


def test_without_a_key_or_with_the_ollama_provider_groq_is_never_asked(wire: Wire,
                                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = config.defaults()
    cfg["summary"]["provider"] = "ollama"
    assert summary.get(cfg, card("T-001"), wire.client)
    monkeypatch.setattr(summary, "groq_key", lambda _cfg: None)
    assert summary.get(config.defaults(), card("T-002"), wire.client)
    assert wire.groq == [] and len(wire.ollama) == 2


@pytest.mark.parametrize(("key", "value", "problem"), [
    ("endpoint", "http://api.groq.com/openai/v1", "https"), ("model", " ", "model"), ("api_key_env", "", "api_key_env"),
    ("reasoning_effort", "none", "reasoning_effort"), ("max_output_tokens", 0, "max_output_tokens"),
    ("timeout_s", 0, "timeout_s"), ("max_wait_s", -1, "max_wait_s"),
])
def test_config_checks_the_groq_section(key: str, value: Any, problem: str) -> None:
    cfg = copy.deepcopy(config.defaults())
    assert config.validate(cfg) == []
    cfg["summary"]["groq"][key] = value
    [msg] = config.validate(cfg)
    assert msg.startswith(f"summary.groq.{key}") and problem in msg


def test_config_checks_the_provider() -> None:
    cfg = config.defaults()
    cfg["summary"]["provider"] = "openai"
    assert config.validate(cfg) == ["summary.provider must be one of groq, ollama"]


def test_doctor_reports_the_groq_key_without_calling_anyone(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(summary, "groq_key", lambda _cfg: KEY)
    r = doctor.Report()
    doctor.check_summary(r, config.defaults(), models=lambda _c: pytest.fail("Ollama is only the fallback"))  # type: ignore[arg-type,return-value]
    [(level, _, msg)] = r.items
    assert level == "OK" and "Groq openai/gpt-oss-120b" in msg and KEY not in msg


def test_doctor_says_how_to_turn_groq_on() -> None:
    cfg = config.defaults()
    r = doctor.Report()
    doctor.check_summary(r, cfg, models=lambda _c: [cfg["summary"]["model"]])
    [(level, _, msg)] = r.items
    assert level == "OK" and "setx GROQ_API_KEY" in msg
