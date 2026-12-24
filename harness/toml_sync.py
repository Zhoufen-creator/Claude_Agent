"""Rebase a project's harness.toml onto the current template (`harness init --force`).

The template text (with its comments and new keys) becomes the file; every value the project had set
differently is written back into the matching `key = value` line. Keys the template no longer has are
dropped and reported.
"""

from __future__ import annotations

import json
import re
import tomllib
from typing import Any

from . import config


def _dump(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int | float):
        return repr(v)
    if isinstance(v, str):
        return json.dumps(v, ensure_ascii=False)
    if isinstance(v, list):
        return "[" + ", ".join(_dump(x) for x in v) + "]"
    if isinstance(v, dict):
        return "{ " + ", ".join(f"{k} = {_dump(x)}" for k, x in v.items()) + " }"
    raise TypeError(f"cannot write {type(v).__name__} to harness.toml")


def _sections(lines: list[str]) -> dict[str, int]:
    """Table name -> index of its header line ('' = top of file)."""
    out = {"": -1}
    for i, ln in enumerate(lines):
        m = re.match(r"\s*\[([A-Za-z0-9_.\-]+)\]", ln)
        if m:
            out[m.group(1)] = i
    return out


def _value_span(lines: list[str], i: int, key: str) -> int:
    """Index after the last line of the value that starts on line i (values may span lines)."""
    for j in range(i + 1, min(len(lines), i + 200) + 1):
        try:
            tomllib.loads("\n".join(lines[i:j]))
            return j
        except tomllib.TOMLDecodeError:
            continue
    raise ValueError(f"cannot find the end of {key}")


def _set(lines: list[str], table: str, key: str, value: Any) -> None:
    secs = _sections(lines)
    start = secs[table] + 1
    later = [i for i in secs.values() if i >= start]
    end = min(later) if later else len(lines)
    for i in range(start, end):
        if re.match(rf"\s*{re.escape(key)}\s*=", lines[i]):
            stop = _value_span(lines, i, key)
            comment = ""
            if stop == i + 1:
                m = re.search(r"(\s+#.*)$", lines[i])
                # keep a trailing comment only when it is outside the value (the line still parses without it)
                if m:
                    try:
                        tomllib.loads(lines[i][: m.start()])
                        comment = m.group(1)
                    except tomllib.TOMLDecodeError:
                        comment = ""
            indent = re.match(r"\s*", lines[i]).group(0)  # type: ignore[union-attr]
            new = f"{indent}{key} = {_dump(value)}"
            if comment:  # keep the comment in its column when the new value fits
                hash_at = lines[i].index("#", len(lines[i]) - len(comment))
                new += " " * max(1, hash_at - len(new)) + comment.lstrip()
            lines[i:stop] = [new]
            return
    raise KeyError(f"{table}.{key}" if table else key)


def set_value(text: str, path: str, value: Any) -> str:
    """The TOML text with `table.key` set to `value`: its line is rewritten in place (comments stay), or added to its
    table when the file does not have it yet. Raises ValueError when the result would change anything else."""
    table, _, key = path.rpartition(".")
    lines = text.splitlines()
    try:
        _set(lines, table, key, value)
    except KeyError:
        secs = _sections(lines)
        if table in secs:
            lines.insert(secs[table] + 1, f"{key} = {_dump(value)}")
        else:
            lines += ["", f"[{table}]", f"{key} = {_dump(value)}"]
    new = "\n".join(lines) + "\n"
    want = tomllib.loads(text)
    at = want
    for part in table.split(".") if table else []:
        at = at.setdefault(part, {})
    at[key] = value
    if tomllib.loads(new) != want:  # TOMLDecodeError is a ValueError too
        raise ValueError(f"{path} is written in a form this cannot change safely")
    return new


# Defaults that changed, by a table that came with the change: a file without that table was written before it, so a
# value equal to the old default is taken as "not chosen" and moves to the new one. Once the table is there, the same
# value is the owner's choice and stays.
FORMER_DEFAULTS: dict[str, dict[str, Any]] = {
    "summary.gemini": {"summary.provider": "groq", "reports.max_words": 300, "routing.risk_review_at_or_above": 0.75,
                       "routing.complexity_review_at_or_above": 2.0},
}

# Model pins move every time: `harness init --force` writes the template's pins into .claude/settings.json in the same
# run, so an old one left in [models] would fail doctor's pin check (D-141).
FORMER_PINS: dict[str, Any] = {"models.opus": "claude-opus-5-5", "models.sonnet": "claude-sonnet-5-5"}


def _drop_former_defaults(user: dict[str, Any]) -> list[str]:
    """Remove them from `user`; returns the "table.key" names removed."""
    out = []
    for marker, former in [("", FORMER_PINS), *FORMER_DEFAULTS.items()]:
        table, _, key = marker.rpartition(".")
        if marker and key in user.get(table, {}):
            continue
        for name, old in former.items():
            t, _, k = name.rpartition(".")
            if user.get(t, {}).get(k) == old:
                del user[t][k]
                out.append(name)
    return out


def rebase(user_text: str, template_text: str | None = None) -> tuple[str, list[str], list[str], list[str]]:
    """Return (new text, kept "table.key" overrides, dropped "table.key" keys, "table.key" moved to a new default).

    Raises ValueError when the result would not load back to the same values; the caller then keeps
    the old file.
    """
    tpl_text = template_text if template_text is not None else config.template_text(config.CONFIG_NAME)
    tpl = tomllib.loads(tpl_text)
    user = tomllib.loads(user_text)
    moved = _drop_former_defaults(user)
    lines = tpl_text.splitlines()
    kept: list[str] = []
    dropped: list[str] = []
    secs = _sections(lines)

    def walk(u: dict[str, Any], d: dict[str, Any], path: list[str]) -> None:
        for k, v in u.items():
            name = ".".join([*path, k])
            if k not in d:
                dropped.append(name)
                continue
            if isinstance(v, dict) and isinstance(d[k], dict) and name in secs:
                walk(v, d[k], [*path, k])
                continue
            want = config._merge(d[k], v) if isinstance(v, dict) and isinstance(d[k], dict) else v
            if want != d[k]:
                _set(lines, ".".join(path), k, want)
                kept.append(name)

    walk(user, tpl, [])
    text = "\n".join(lines) + "\n"

    def prune(u: dict[str, Any], d: dict[str, Any]) -> dict[str, Any]:
        return {k: (prune(v, d[k]) if isinstance(v, dict) and isinstance(d[k], dict) else v)
                for k, v in u.items() if k in d}

    if tomllib.loads(text) != config._merge(tpl, prune(user, tpl)):
        raise ValueError("rebased harness.toml does not match the old values")
    return text, kept, dropped, moved
