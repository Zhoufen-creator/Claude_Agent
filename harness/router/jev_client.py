"""Jev (TypeSafe) client: request/response, timeout, error mapping (INTEGRATION §2).

Only the task card text is sent (NFR-2): it is redacted and truncated to `[jev].max_state_chars`.
Transport is plain REST over httpx following INTEGRATION §2.2, so the same client works for every
provider whose endpoint speaks that format (`[jev].endpoint`).
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from typing import Any

from ..redact import redact
from .policy import Signals

__all__ = ["JevClient", "JevError", "JevNoKey", "JevResult", "build_state", "parse_answers", "redact"]

QUESTIONS_Q1: dict[str, Any] = {
    "complexity": {
        "type": "score",
        "instructions": "How much reasoning and design work does this software task need for a coding agent to complete it correctly?",
        "criteria": [
            "Trivial: a mechanical edit in one place, such as a rename, a constant, a config value or copied boilerplate",
            "Small: a well-specified change in one to three files that follows an existing pattern",
            "Moderate: a new module or a multi-file change that needs local design decisions within the spec",
            "Hard: a cross-cutting change, an unclear root cause, concurrency, security-sensitive logic or non-trivial algorithm design",
        ],
    },
    "risk": {
        "type": "score",
        "instructions": "If this task is done wrong, how costly and how hard to detect would the mistake be?",
        "criteria": [
            "Low: isolated code; tests catch failures and the change is cheap to revert",
            "Medium: touches shared code or interfaces that other tasks depend on",
            "High: touches authentication, security, data persistence or migrations, or anything hard to revert",
        ],
    },
    "well_specified": {
        "type": "noul",
        "instructions": "Is this task specified clearly enough that a coding agent can complete it without making product or architecture decisions?",
        "criteria": {
            "true": "Concrete scope, named files or components, and testable acceptance criteria",
            "false": "Vague scope, missing acceptance criteria, or a choice between designs is still open",
        },
    },
}
QUESTION_SETS = {"q1": QUESTIONS_Q1}

# D-128: asked only for pairs of ready tasks that the rules cannot decide. State: {"task": A, "other_task": B}.
PAIR_QUESTIONS: dict[str, Any] = {
    "related": {
        "type": "noul",
        "instructions": "Would two coding tasks, done at the same time in the same working tree, conflict? Answer "
                        "true if one task changes code, data, configuration or an interface that the other task "
                        "reads or changes, or if they would edit the same files, even when the file lists differ.",
        "criteria": {
            "true": "The tasks share a module, interface, data model, configuration key or test fixture",
            "false": "The tasks touch separate parts of the codebase and do not depend on each other's changes",
        },
    },
}

def _shorten(text: str, over: int, min_chars: int) -> str:
    """Cut `over` characters (plus room for the ellipsis) but keep at least `min_chars`."""
    return text[: max(min_chars, len(text) - over - 20)] + "…"


def build_state(card: dict[str, Any], attempt: int, previous_failure: str | None, max_chars: int,
                min_chars: int) -> dict[str, Any]:
    """state.task per INTEGRATION §2.3, redacted; free text (down to `[jev].min_text_chars`), then list items, are
    shortened until the JSON fits `[jev].max_state_chars`. Each step must shrink the payload, so the loop ends."""
    task: dict[str, Any] = {
        "title": redact(str(card.get("title", ""))),
        "agent": card.get("agent"),
        "description": redact(str(card.get("description", ""))),
        "acceptance_criteria": [redact(str(c)) for c in card.get("acceptance_criteria", [])],
        "files": [str(f) for f in card.get("files", [])],
        "file_count": len(card.get("files", [])),
        "depends_on_count": len(card.get("depends_on", [])),
        "attempt": attempt,
        "previous_failure": redact(previous_failure) if previous_failure else None,
    }
    while len(json.dumps(task)) > max_chars:
        over = len(json.dumps(task)) - max_chars
        pf = task["previous_failure"]
        if pf and len(_shorten(pf, over, min_chars)) < len(pf):
            task["previous_failure"] = _shorten(pf, over, min_chars)
        elif len(_shorten(task["description"], over, min_chars)) < len(task["description"]):
            task["description"] = _shorten(task["description"], over, min_chars)
        elif len(task["acceptance_criteria"]) > 1:
            task["acceptance_criteria"] = task["acceptance_criteria"][:-1]
        elif len(task["files"]) > 1:
            task["files"] = task["files"][:-1]
        else:
            break
    return {"task": task}


class JevError(Exception):
    def __init__(self, kind: str, message: str, raw: str | None = None):
        super().__init__(message)
        self.kind = kind  # timeout | auth | http | invalid | config
        self.raw = raw


class JevNoKey(JevError):
    """No key is set: not a failure (Jev is optional, D-142), and the same for every call until the owner sets one."""

    def __init__(self, env_name: str):
        super().__init__("auth", f"{env_name} is not set")


@dataclass
class JevResult:
    signals: Signals
    answers: dict[str, Any]
    latency_ms: int
    usage: dict[str, Any] | None
    model: str | None


def parse_answers(body: dict[str, Any]) -> Signals:
    a = body.get("answers")
    if not isinstance(a, dict):
        raise JevError("invalid", "response has no answers object")
    try:
        c, r, w = a["complexity"], a["risk"], a["well_specified"]
        sig = Signals(
            complexity=float(c["score"]),
            complexity_confidence=float(c["confidence"]),
            risk=float(r["score"]),
            risk_confidence=float(r.get("confidence", 1.0)),
            well_specified=float(w["noul"]),
        )
    except (KeyError, TypeError, ValueError) as e:
        raise JevError("invalid", f"missing answer or wrong type: {e}") from e
    if not (0 <= sig.complexity <= 3 and 0 <= sig.risk <= 2 and 0 <= sig.well_specified <= 1
            and 0 <= sig.complexity_confidence <= 1):
        raise JevError("invalid", f"answer out of range: {sig}")
    return sig


class JevClient:
    def __init__(self, cfg: dict[str, Any], transport: Any = None):
        self.cfg = cfg["jev"]
        self.transport = transport  # httpx transport, injectable for tests

    def api_key(self) -> str | None:
        return os.environ.get(self.cfg["api_key_env"])

    def ask(self, state: dict[str, Any]) -> JevResult:
        questions = QUESTION_SETS.get(self.cfg["question_set"])
        if questions is None:
            raise JevError("config", f"unknown question set {self.cfg['question_set']!r}")
        data, latency, raw = self._send(state, questions)
        try:
            sig = parse_answers(data)
        except JevError as e:
            e.raw = raw
            raise
        return JevResult(sig, data.get("answers", {}), latency, data.get("usage"), data.get("model"))

    def ask_pair(self, state: dict[str, Any]) -> tuple[float, int]:
        """Yes/no question on two tasks (D-128): (score of "related" in 0..1, latency in ms)."""
        data, latency, raw = self._send(state, PAIR_QUESTIONS)
        try:
            score = float(data["answers"]["related"]["noul"])
        except (KeyError, TypeError, ValueError) as e:
            raise JevError("invalid", f"pair answer missing or wrong type: {e}", raw) from e
        if not 0 <= score <= 1:
            raise JevError("invalid", f"pair answer out of range: {score}", raw)
        return score, latency

    def _send(self, state: dict[str, Any], questions: dict[str, Any]) -> tuple[dict[str, Any], int, str]:
        """POST one request; returns (JSON body, latency ms, raw text for error reports)."""
        import httpx

        key = self.api_key()
        if not key:
            raise JevNoKey(self.cfg["api_key_env"])
        body = {"model": self.cfg["model"], "state": state, "questions": questions}
        headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
        timeout = float(self.cfg["timeout_s"])
        start = time.monotonic()
        attempts = 1 + int(self.cfg["retries"])  # retries on 429/5xx (INTEGRATION §2.4)
        with httpx.Client(timeout=timeout, transport=self.transport) as client:
            for i in range(attempts):
                try:
                    resp = client.post(self.cfg["endpoint"], json=body, headers=headers)
                except httpx.TimeoutException as e:
                    raise JevError("timeout", f"Jev did not answer within {timeout}s") from e
                except httpx.HTTPError as e:
                    raise JevError("http", f"Jev request failed: {e}") from e
                if resp.status_code in (401, 403):
                    raise JevError("auth", f"Jev rejected the key (HTTP {resp.status_code})", resp.text[:2000])
                if resp.status_code == 429 or resp.status_code >= 500:
                    if i + 1 < attempts:
                        time.sleep(float(self.cfg["retry_delay_s"]))
                        continue
                    raise JevError("http", f"Jev HTTP {resp.status_code} after retry", resp.text[:2000])
                if resp.status_code >= 400:
                    raise JevError("http", f"Jev HTTP {resp.status_code}", resp.text[:2000])
                try:
                    data = resp.json()
                except ValueError as e:
                    raise JevError("invalid", "response is not JSON", resp.text[:2000]) from e
                if not isinstance(data, dict):
                    raise JevError("invalid", "response is not a JSON object", resp.text[:2000])
                return data, int((time.monotonic() - start) * 1000), resp.text[:2000]
        raise JevError("http", "unreachable")
