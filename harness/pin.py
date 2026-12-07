"""Owner PIN for plan approval on the dashboard (D-125, ARCHITECTURE §10.2, §10.4).

`owner_pin.json` in the app directory holds a salted scrypt hash with its parameters, never the PIN, plus the
wrong-PIN counter and lock time so a restarted server keeps the lock.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from pathlib import Path
from typing import Any

from . import registry

FILE_NAME = "owner_pin.json"
DKLEN = 32  # scrypt output length in bytes; part of the stored format, not a tuned value


def path() -> Path:
    return registry.app_dir() / FILE_NAME


def load() -> dict[str, Any] | None:
    p = path()
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("hash") and data.get("salt") else None


def exists() -> bool:
    return load() is not None


def _save(data: dict[str, Any]) -> None:
    p = path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, p)


def _hash(pin: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(pin.encode("utf-8"), salt=salt, n=n, r=r, p=p, maxmem=256 * n * r + (1 << 20), dklen=DKLEN)


def set_pin(pin: str, cfg: dict[str, Any]) -> None:
    """Store a new PIN hash; resets the failure counter and lock."""
    minimum = cfg["plan"]["pin_min_chars"]
    if len(pin) < minimum:
        raise ValueError(f"the PIN needs at least {minimum} characters")
    params = cfg["plan"]["pin_scrypt"]
    salt = secrets.token_bytes(params["salt_bytes"])
    digest = _hash(pin, salt, params["n"], params["r"], params["p"])
    _save({"algo": "scrypt", "n": params["n"], "r": params["r"], "p": params["p"],
           "salt": base64.b64encode(salt).decode(), "hash": base64.b64encode(digest).decode(),
           "failures": 0, "locked_until": 0, "set_at": int(time.time())})


def matches(pin: str, data: dict[str, Any] | None = None) -> bool:
    """Constant-time compare of `pin` against the stored hash (no counter update)."""
    data = data if data is not None else load()
    if data is None:
        return False
    digest = _hash(pin, base64.b64decode(data["salt"]), int(data["n"]), int(data["r"]), int(data["p"]))
    return hmac.compare_digest(digest, base64.b64decode(data["hash"]))


def locked_until(data: dict[str, Any] | None = None, now: float | None = None) -> float:
    """Epoch seconds until which approval is locked, or 0 when it is not locked."""
    data = data if data is not None else load()
    now = time.time() if now is None else now
    until = float((data or {}).get("locked_until") or 0)
    return until if until > now else 0


def check(pin: str, cfg: dict[str, Any], now: float | None = None) -> tuple[str, float]:
    """Verify a PIN typed on the dashboard and update the counter.

    Returns (result, locked_until): result is `ok`, `unset`, `locked` (no hash computed while locked), `wrong`,
    or `now_locked` (this wrong PIN reached `plan.pin_max_failures`).
    """
    now = time.time() if now is None else now
    data = load()
    if data is None:
        return "unset", 0
    until = locked_until(data, now)
    if until:
        return "locked", until
    if matches(pin, data):
        if data.get("failures") or data.get("locked_until"):
            data.update(failures=0, locked_until=0)
            _save(data)
        return "ok", 0
    failures = int(data.get("failures") or 0) + 1
    if failures >= cfg["plan"]["pin_max_failures"]:
        until = now + cfg["plan"]["pin_lockout_s"]
        data.update(failures=0, locked_until=until)
        _save(data)
        return "now_locked", until
    data.update(failures=failures, locked_until=0)
    _save(data)
    return "wrong", 0
