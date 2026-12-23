"""Project settings on the dashboard: the owner edits `harness.toml` in the browser.

The file decides what agents may do (approval, allowed check commands, protected paths), so it stays closed to agents
(FR-ENF-3): the routes need the owner's PIN session like the terminal and the approval page. A save changes only the
lines it has to (comments stay), must pass the same validation as `config.load`, keeps the previous file in
`.harness/`, and is refused while a writer subagent runs: `docs_unchanged` compares protected files with the start of
the run and would fail its work.
"""

from __future__ import annotations

import hashlib
import os
import tomllib
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .. import config, db, status, toml_sync

BACKUP = "harness.toml.prev"  # in .harness/, which is not in git

# The settings worth a form field; every other key is edited in the file view. `min`/`max` hold for whole numbers.
GROUPS: list[dict[str, Any]] = [
    {"title": "Claude usage", "fields": [
        {"path": "budget.five_hour_warn", "label": "5-hour window: warn at (%)", "kind": "int", "min": 0, "max": 100},
        {"path": "budget.five_hour_stop", "label": "5-hour window: pause at (%)", "kind": "int", "min": 0, "max": 100,
         "help": "New tasks wait until the window resets or you let work go on from the Board."},
        {"path": "budget.weekly_warn", "label": "Week: warn at (%)", "kind": "int", "min": 0, "max": 100},
        {"path": "budget.weekly_stop", "label": "Week: pause at (%)", "kind": "int", "min": 0, "max": 100}]},
    {"title": "How tasks run", "fields": [
        {"path": "limits.max_parallel_writers", "label": "Tasks worked on at the same time", "kind": "int", "min": 1,
         "help": "More is faster but uses the 5-hour window up sooner."},
        {"path": "routing.max_attempts", "label": "Attempts per task", "kind": "int", "min": 1},
        {"path": "routing.max_effort", "label": "Highest effort", "kind": "choice", "options": list(config.EFFORTS)},
        {"path": "reports.max_words", "label": "Longest report (words)", "kind": "int", "min": 1,
         "help": "Agents are told 300. A longer report is accepted with a note; a much longer one is sent back."}]},
    {"title": "Checks", "fields": [
        {"path": "checks.max_fix_rounds", "label": "Times a failed check is sent back", "kind": "int", "min": 0},
        {"path": "checks.timeout_s", "label": "Time limit per check (seconds)", "kind": "int", "min": 1},
        {"path": "checks.allowlist", "label": "Commands checks may run", "kind": "lines",
         "help": "One per line. A check runs only if it starts with one of these."}]},
    {"title": "Card summaries", "fields": [
        {"path": "summary.enabled", "label": "Write a short summary of each task", "kind": "bool"},
        {"path": "summary.provider", "label": "Written by", "kind": "choice", "options": list(config.SUMMARY_PROVIDERS),
         "help": "gemini and groq send the card text, without secrets, to that service (Google may use free-tier text to "
                 "improve its products); ollama keeps it on this computer."}]},
]
FIELDS: dict[str, dict[str, Any]] = {f["path"]: f for g in GROUPS for f in g["fields"]}

# what a save does not switch over by itself, by the first part of the key
RESTART = {
    "dashboard": "restart the dashboard for the [dashboard] change",
    "channel": "start Claude Code again for the [channel] change",
    "models": "model names are also in .claude/settings.json: run harness doctor to compare them",
}


class Refused(Exception):
    """The save did not happen; the message is for the owner."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


def _read(path: Path) -> tuple[str, str]:
    """(text with \\n line ends, hash of the bytes on disk)."""
    raw = path.read_bytes()
    return raw.decode("utf-8", "replace").replace("\r\n", "\n"), hashlib.sha256(raw).hexdigest()


def _lookup(cfg: dict[str, Any], path: str) -> Any:
    v: Any = cfg
    for part in path.split("."):
        v = v.get(part) if isinstance(v, dict) else None
    return v


def problems(text: str) -> list[str]:
    """Why the harness could not use this file; empty when it can."""
    try:
        return config.validate(config._merge(config.defaults(), tomllib.loads(text)))
    except tomllib.TOMLDecodeError as e:
        return [f"the file is not valid TOML: {e}"]
    except (TypeError, AttributeError, KeyError) as e:  # e.g. text where a number belongs, a value instead of a table
        return [f"a value has the wrong type ({e})"]


def _unknown(user: dict[str, Any], known: dict[str, Any], prefix: str = "") -> list[str]:
    """Keys the template does not have (usually a typo). Tables it leaves open, such as agents.free, are not checked."""
    out = []
    for k, v in user.items():
        if k not in known:
            if prefix not in ("agents.free.", "routing.fallback."):
                out.append(prefix + k)
        elif isinstance(v, dict) and isinstance(known[k], dict):
            out += _unknown(v, known[k], f"{prefix}{k}.")
    return out


def _flat(d: dict[str, Any], prefix: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in d.items():
        out.update(_flat(v, f"{prefix}{k}.") if isinstance(v, dict) else {prefix + k: v})
    return out


def view(root: Path) -> dict[str, Any]:
    """What the settings page shows. A broken file still opens, with its problems, so it can be repaired here."""
    path = root / config.CONFIG_NAME
    if not path.is_file():
        raise Refused(f"{root} has no harness.toml: run harness init there first", 404)
    text, sha = _read(path)
    bad = problems(text)
    std = config.defaults()
    values: dict[str, Any] = {}
    if not bad:
        cfg = config._merge(std, tomllib.loads(text))
        values = {p: _lookup(cfg, p) for p in FIELDS}
    return {"text": text, "sha": sha, "problems": bad, "values": values, "defaults": {p: _lookup(std, p) for p in FIELDS}}


def parse(field: dict[str, Any], raw: Any) -> Any:
    """A form value as the setting's type; `Refused` with the field's label when it does not fit."""
    label, kind = field["label"], field["kind"]
    if kind == "bool":
        if isinstance(raw, bool):
            return raw
        raise Refused(f"{label}: choose on or off")
    if kind == "choice":
        if raw in field["options"]:
            return raw
        raise Refused(f"{label}: choose one of {', '.join(field['options'])}")
    if kind == "lines":
        lines = [ln.strip() for ln in str(raw).splitlines() if ln.strip()]
        if lines:
            return lines
        raise Refused(f"{label}: give at least one line")
    lo, hi = field["min"], field.get("max")
    try:
        n = int(str(raw).strip())
    except ValueError:
        n = None
    if n is None or n < lo or (hi is not None and n > hi):
        raise Refused(f"{label}: give a whole number " + (f"from {lo} to {hi}" if hi is not None else f"of at least {lo}"))
    return n


def with_values(text: str, values: dict[str, Any]) -> str:
    """The file with the changed form values written into their lines; everything else stays as it is."""
    std, user = config.defaults(), tomllib.loads(text)
    for path, raw in values.items():
        field = FIELDS.get(path)
        if field is None:
            raise Refused(f"unknown setting {path}")
        value = parse(field, raw)
        if value == _lookup(config._merge(std, user), path):
            continue
        try:
            text = toml_sync.set_value(text, path, value)
        except ValueError as e:
            raise Refused(f"{field['label']}: could not be written ({e}); change {path} in the file view") from e
        user = tomllib.loads(text)
    return text


@contextmanager
def _no_writer(root: Path, cfg: dict[str, Any]) -> Iterator[Any]:
    """Holds the project's write lock, so no dispatch can start in between, and refuses while a writer runs."""
    if not db.db_path(root).exists():
        yield None
        return
    conn = db.connect(root, cfg)
    try:
        with db.tx(conn):
            busy = [r["task_id"] for r in status.running_runs(conn, cfg) if r["role"] == "work"]
            if busy:
                raise Refused(f"A subagent is working ({', '.join(busy)}). Its work would be marked failed if this file "
                              "changed now: save again when it has finished.", 409)
            yield conn
    finally:
        conn.close()


def _write(root: Path, text: str) -> None:
    path = root / config.CONFIG_NAME
    old = path.read_bytes()
    data = text.replace("\n", "\r\n" if b"\r\n" in old else "\n").encode("utf-8")
    keep = root / ".harness" / BACKUP
    keep.parent.mkdir(exist_ok=True)
    keep.write_bytes(old)
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)  # never a half-written file: every hook reads it
    finally:
        tmp.unlink(missing_ok=True)


def save(root: Path, cfg: dict[str, Any], body: Any) -> dict[str, Any]:
    """`body`: `sha` of the file the page showed, plus `values` (changed form fields) or `text` (the whole file)."""
    if not isinstance(body, dict) or not isinstance(body.get("sha"), str) \
            or not (isinstance(body.get("values"), dict) or isinstance(body.get("text"), str)):
        raise Refused("give sha and either values or text")
    path = root / config.CONFIG_NAME
    if not path.is_file():
        raise Refused("this project has no harness.toml any more", 409)
    with _no_writer(root, cfg) as conn:
        old, sha = _read(path)
        if sha != body["sha"]:
            raise Refused("harness.toml changed since this page was opened: reload the page, then change it again", 409)
        if isinstance(body.get("text"), str):
            new = body["text"].replace("\r\n", "\n").rstrip("\n") + "\n"
        elif problems(old):
            raise Refused("the file has an error: repair it in the file view first")
        else:
            new = with_values(old, body["values"])
        bad = problems(new)
        if bad:
            raise Refused("Not saved: " + "; ".join(bad))
        after = tomllib.loads(new)
        try:
            before = _flat(tomllib.loads(old))
        except tomllib.TOMLDecodeError:
            before = {}
        now = _flat(after)
        changed = sorted(k for k in before.keys() | now.keys() if before.get(k) != now.get(k))
        if new == old:
            return {"message": "Nothing to save", **view(root)}
        try:
            _write(root, new)
        except OSError as e:
            raise Refused(f"harness.toml could not be written ({e.strerror or e}): is it open in another program?", 409) from e
        if conn is not None:
            db.add_alert(conn, "info", "settings_changed", "Owner changed on the dashboard: " + (", ".join(changed) or "comments"))
    notes = [RESTART[t] for t in RESTART if any(k.startswith(t + ".") for k in changed)]
    typos = _unknown(after, config.defaults())
    if typos:
        notes.append("the harness does not know " + ", ".join(typos) + " (a typo?)")
    return {"message": "Saved" + (". Note: " + "; ".join(notes) if notes else ""), **view(root)}
