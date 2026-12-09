"""Owner-facing card summaries written by a local model through Ollama (D-128, ARCHITECTURE §10.7, INTEGRATION §2a).

Only the card fields `title`, `description`, `acceptance_criteria`, `files` and `checks` are sent, only to a
loopback address (`config.validate` refuses others). Results are cached in `summaries.db` in the app directory,
keyed by the card text, the model, the prompt version and the language; nothing is written to the project. Any
failure returns None and the page shows the English card.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from pathlib import Path
from typing import Any

import httpx

from .. import registry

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

_lock = threading.Lock()  # one request to Ollama at a time (ARCHITECTURE §10.7)


def language_name(code: str) -> str:
    return LANGUAGES.get(code.lower(), code)


def prompt(cfg: dict[str, Any]) -> str:
    return PROMPT_S2.format(language=language_name(cfg["summary"]["language"]))


def card_input(card: dict[str, Any]) -> dict[str, Any]:
    return {k: card.get(k) for k in CARD_FIELDS if card.get(k) is not None}


def cache_key(cfg: dict[str, Any], card: dict[str, Any]) -> str:
    s = cfg["summary"]
    blob = json.dumps({"card": card_input(card), "model": s["model"], "prompt": PROMPT_VERSION,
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


def get(cfg: dict[str, Any], card: dict[str, Any], client: httpx.Client | None = None) -> dict[str, Any] | None:
    """The cached summary, else a new one (stored on success). None when disabled or unavailable."""
    if not cfg["summary"]["enabled"]:
        return None
    key = cache_key(cfg, card)
    hit = cached(key)
    if hit is not None:
        return hit
    with _lock:
        hit = cached(key)  # another request may have filled it while we waited
        if hit is not None:
            return hit
        out = ask(cfg, card, client)
        if out is not None:
            _store(key, cfg["summary"]["model"], out)
        return out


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
