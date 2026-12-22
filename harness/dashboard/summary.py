"""Owner-facing card summaries (D-128, ARCHITECTURE §10.7, INTEGRATION §2a).

Two backends: Groq (`summary.provider = "groq"`, `[summary.groq]`, needs an API key) and the local model through
Ollama. Groq is asked first; the local model writes the summary when there is no key, when Groq's free quota is used
up, or when Groq fails. Only the card fields `title`, `description`, `acceptance_criteria`, `files` and `checks` are
sent: redacted to Groq, as they are to Ollama on a loopback address (`config.validate` refuses others). Results are
cached in `summaries.db` in the app directory, keyed by the card text, the model, the prompt version and the
language, so a card costs quota once; nothing is written to the project. When both fail, `get` returns None and the
page shows the English card.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from .. import registry
from ..platform import user_env_value
from ..redact import redact, redact_obj

DB_NAME = "summaries.db"
PROMPT_VERSION = "s2"  # D-130; part of the cache key
CARD_FIELDS = ("title", "description", "acceptance_criteria", "files", "checks")
LANGUAGES = {"vi": "Vietnamese", "en": "English"}  # summary.language code -> name used in the prompt
PROMPT_S2 = (  # INTEGRATION §2a: shortness comes from the prompt, not from the schema (D-130)
    "You summarise one software task card for the project owner, in {language}, in plain everyday words. Return "
    "JSON only. `main`: one short sentence saying what the task is for. `steps`: 1 to 5 bullets, each one concrete "
    "action in at most about 15 words, such as creating or changing a file or running a check command. Finish every "
    "sentence. Copy file paths and commands exactly, inside backticks. Do not add anything the card does not say. "
    "Avoid jargon; if a technical term is needed, keep it short."
)
# The limits are a safety net only (D-130): Ollama's grammar stops a string at its limit, mid-sentence.
SCHEMA: dict[str, Any] = {
    "type": "object", "required": ["main", "steps"], "additionalProperties": False,
    "properties": {"main": {"type": "string", "maxLength": 200},
                   "steps": {"type": "array", "minItems": 1, "maxItems": 5,
                             "items": {"type": "string", "maxLength": 200}}},
}

# What Groq gets: strict mode knows only part of JSON Schema, so the limits are left out here and `valid` checks them.
GROQ_SCHEMA: dict[str, Any] = {
    "type": "object", "required": ["main", "steps"], "additionalProperties": False,
    "properties": {"main": {"type": "string"}, "steps": {"type": "array", "items": {"type": "string"}}},
}

_lock = threading.Lock()  # one summary request at a time (ARCHITECTURE §10.7)
_groq_blocked_until = 0.0  # time.monotonic() until which Groq's rate limit holds; written under _lock


def language_name(code: str) -> str:
    return LANGUAGES.get(code.lower(), code)


def prompt(cfg: dict[str, Any]) -> str:
    return PROMPT_S2.format(language=language_name(cfg["summary"]["language"]))


def card_input(card: dict[str, Any]) -> dict[str, Any]:
    return {k: card.get(k) for k in CARD_FIELDS if card.get(k) is not None}


def cache_key(cfg: dict[str, Any], card: dict[str, Any], model: str | None = None) -> str:
    """`model`: the model that wrote the summary (default: the local one)."""
    s = cfg["summary"]
    blob = json.dumps({"card": card_input(card), "model": model or s["model"], "prompt": PROMPT_VERSION,
                       "language": s["language"]}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def db_path() -> Path:
    return registry.app_dir() / DB_NAME


def _connect() -> sqlite3.Connection:
    p = db_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(p, timeout=5)
    conn.execute("CREATE TABLE IF NOT EXISTS summaries (key TEXT PRIMARY KEY, model TEXT NOT NULL, "
                 "summary_json TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)")
    return conn


def cached(key: str) -> dict[str, Any] | None:
    try:
        conn = _connect()
        try:
            row = conn.execute("SELECT summary_json FROM summaries WHERE key = ?", (key,)).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    return json.loads(row[0]) if row else None


def _store(key: str, model: str, summary: dict[str, Any]) -> None:
    try:
        conn = _connect()
        try:
            with conn:
                conn.execute("INSERT OR REPLACE INTO summaries(key, model, summary_json) VALUES (?,?,?)",
                             (key, model, json.dumps(summary, ensure_ascii=False)))
        finally:
            conn.close()
    except sqlite3.Error:
        pass  # the cache is an optimisation; the page still shows this summary


def valid(obj: Any) -> bool:
    import jsonschema

    try:
        jsonschema.validate(obj, SCHEMA)
    except jsonschema.ValidationError:
        return False
    return all(isinstance(x, str) and x.strip() for x in [obj["main"], *obj["steps"]])


def request_body(cfg: dict[str, Any], card: dict[str, Any], think: bool) -> dict[str, Any]:
    s = cfg["summary"]
    body: dict[str, Any] = {
        "model": s["model"], "stream": False, "format": SCHEMA, "options": {"temperature": 0},
        "messages": [{"role": "system", "content": prompt(cfg)},
                     {"role": "user", "content": json.dumps(card_input(card), ensure_ascii=False)}],
    }
    if think:
        body["think"] = False
    return body


def _think_refused(resp: httpx.Response) -> bool:
    if resp.status_code < 400:
        return False
    try:
        msg = str(resp.json().get("error", ""))
    except ValueError:
        msg = resp.text
    return "think" in msg.lower()


def ask(cfg: dict[str, Any], card: dict[str, Any], client: httpx.Client | None = None) -> dict[str, Any] | None:
    """One Ollama call (plus one retry without `think` if the model refuses that field). None on any failure."""
    s = cfg["summary"]
    url = s["endpoint"].rstrip("/") + "/api/chat"
    own = client is None
    c = client or httpx.Client(timeout=s["timeout_s"])
    try:
        think = bool(s["disable_thinking"])
        resp = c.post(url, json=request_body(cfg, card, think))
        if think and _think_refused(resp):
            resp = c.post(url, json=request_body(cfg, card, False))
        if resp.status_code != 200:
            return None
        content = resp.json().get("message", {}).get("content", "")
        obj = json.loads(content)
    except (httpx.HTTPError, ValueError, AttributeError):
        return None
    finally:
        if own:
            c.close()
    if not valid(obj):
        return None
    return {"main": obj["main"].strip(), "steps": [x.strip() for x in obj["steps"]]}


def groq_key(cfg: dict[str, Any]) -> str | None:
    """The API key from this process, else from the persistent user environment: the dashboard runs for days, so a
    key set with `setx` after it started must still be found."""
    name = cfg["summary"]["groq"]["api_key_env"]
    return os.environ.get(name) or user_env_value(name) or None


def _groq_failed(why: str) -> None:
    """One line in the dashboard log; the page itself names the model that wrote each summary."""
    print(f"card summaries: Groq {redact(why)}; the local model is used instead", file=sys.stderr, flush=True)


def _retry_after(resp: httpx.Response) -> float | None:
    try:
        return max(0.0, float(resp.headers["retry-after"]))
    except (KeyError, ValueError):
        return None


def groq_body(cfg: dict[str, Any], card: dict[str, Any]) -> dict[str, Any]:
    g = cfg["summary"]["groq"]
    return {
        "model": g["model"], "temperature": 0, "reasoning_effort": g["reasoning_effort"], "include_reasoning": False,
        "max_completion_tokens": g["max_output_tokens"],
        "response_format": {"type": "json_schema",
                            "json_schema": {"name": "card_summary", "strict": True, "schema": GROQ_SCHEMA}},
        "messages": [{"role": "system", "content": prompt(cfg)},
                     {"role": "user", "content": json.dumps(redact_obj(card_input(card)), ensure_ascii=False)}],
    }


def ask_groq(cfg: dict[str, Any], card: dict[str, Any], client: httpx.Client | None = None) -> dict[str, Any] | None:
    """One Groq call, repeated once after a rate limit that clears within `summary.groq.max_wait_s`. A longer limit
    (the daily quota) switches Groq off until it clears. None on any failure. Call with `_lock` held."""
    global _groq_blocked_until
    g = cfg["summary"]["groq"]
    key = groq_key(cfg)
    if not key or time.monotonic() < _groq_blocked_until:
        return None
    own = client is None
    c = client or httpx.Client(timeout=g["timeout_s"])
    try:
        for last in (False, True):
            resp = c.post(g["endpoint"].rstrip("/") + "/chat/completions", json=groq_body(cfg, card),
                          headers={"Authorization": f"Bearer {key}"})
            if resp.status_code != 429:
                break
            wait = _retry_after(resp)
            if last or wait is None or wait > g["max_wait_s"]:
                pause = g["max_wait_s"] if wait is None else wait
                _groq_blocked_until = time.monotonic() + pause
                _groq_failed(f"rate limit reached, free again in {pause:.0f} s")
                return None
            time.sleep(wait)
        if resp.status_code != 200:
            _groq_failed(f"answered HTTP {resp.status_code}: {resp.text[:300]}")
            return None
        obj = json.loads(resp.json()["choices"][0]["message"]["content"])
    except httpx.HTTPError as e:
        _groq_failed(f"could not be reached ({type(e).__name__})")
        return None
    except (ValueError, KeyError, IndexError, TypeError):
        _groq_failed("answered without a readable summary")
        return None
    finally:
        if own:
            c.close()
    if not valid(obj):
        _groq_failed("wrote a summary of the wrong shape")
        return None
    return {"main": obj["main"].strip(), "steps": [x.strip() for x in obj["steps"]]}


def backends(cfg: dict[str, Any]) -> list[tuple[str, Callable[..., dict[str, Any] | None]]]:
    """(model name, function) in the order they are asked."""
    s = cfg["summary"]
    local = (s["model"], ask)
    return [(s["groq"]["model"], ask_groq), local] if s["provider"] == "groq" else [local]


def _hit(cfg: dict[str, Any], card: dict[str, Any], models: list[str]) -> dict[str, Any] | None:
    for model in models:
        found = cached(cache_key(cfg, card, model))
        if found is not None:
            return {**found, "model": model}
    return None


def get(cfg: dict[str, Any], card: dict[str, Any], client: httpx.Client | None = None) -> dict[str, Any] | None:
    """The cached summary, else a new one (stored on success), with the `model` that wrote it. None when disabled or
    unavailable."""
    if not cfg["summary"]["enabled"]:
        return None
    order = backends(cfg)
    models = [m for m, _ in order]
    hit = _hit(cfg, card, models)
    if hit is not None:
        return hit
    with _lock:
        hit = _hit(cfg, card, models)  # another request may have filled it while we waited
        if hit is not None:
            return hit
        for model, fn in order:
            out = fn(cfg, card, client)
            if out is not None:
                _store(cache_key(cfg, card, model), model, out)
                return {**out, "model": model}
        return None


def ollama_models(cfg: dict[str, Any], client: httpx.Client | None = None) -> list[str] | None:
    """Model names from `GET /api/tags` (doctor check 15); None when Ollama does not answer within
    `summary.probe_timeout_s` (D-130: `harness up` must not wait `summary.timeout_s` on a hung Ollama)."""
    s = cfg["summary"]
    own = client is None
    c = client or httpx.Client(timeout=s["probe_timeout_s"])
    try:
        resp = c.get(s["endpoint"].rstrip("/") + "/api/tags")
        if resp.status_code != 200:
            return None
        return [str(m.get("name")) for m in resp.json().get("models", []) if m.get("name")]
    except (httpx.HTTPError, ValueError, AttributeError):
        return None
    finally:
        if own:
            c.close()


def model_present(model: str, names: list[str]) -> bool:
    """Ollama names carry a tag; a model given without one means `:latest`."""
    want = model if ":" in model else model + ":latest"
    return model in names or want in names
