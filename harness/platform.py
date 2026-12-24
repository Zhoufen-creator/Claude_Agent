"""Windows/POSIX differences: path normalisation, protected-path matching, transcripts, executables."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import Any

from . import compat

IS_WINDOWS = os.name == "nt"


def to_posix_rel(path: str | os.PathLike[str], root: Path | None = None) -> str:
    """Relative POSIX form used for every comparison (NFR-8)."""
    p = str(path).replace("\\", "/")
    if root is not None:
        r = str(root.resolve()).replace("\\", "/").rstrip("/")
        if _norm_case(p).startswith(_norm_case(r) + "/"):
            p = p[len(r) + 1 :]
    while p.startswith("./"):
        p = p[2:]
    p = p.lstrip("/")
    return str(PurePosixPath(p)) if p else ""


def _norm_case(s: str) -> str:
    return s.lower() if IS_WINDOWS else s


@lru_cache(maxsize=256)
def _glob_regex(pattern: str) -> re.Pattern[str]:
    pat = pattern.replace("\\", "/").lstrip("/")
    out: list[str] = []
    i = 0
    while i < len(pat):
        if pat.startswith("**/", i):
            out.append("(?:.*/)?")  # zero or more directories
            i += 3
        elif pat.startswith("**", i):
            if out and out[-1] == "/":
                out[-1] = "(?:/.*)?"  # "dir/**" also matches "dir" itself
            else:
                out.append(".*")
            i += 2
        elif pat[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pat[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append("/" if pat[i] == "/" else re.escape(pat[i]))
            i += 1
    flags = re.IGNORECASE if IS_WINDOWS else 0
    return re.compile("^" + "".join(out) + "$", flags)


def glob_match(path: str, pattern: str) -> bool:
    return bool(_glob_regex(pattern).match(to_posix_rel(path)))


def matches_any(path: str, patterns: Iterable[str]) -> bool:
    rel = to_posix_rel(path)
    if not rel:
        return False
    for pat in patterns:
        if _glob_regex(pat).match(rel):
            return True
        # a directory entry like "docs/" or "docs" covers everything below it
        if pat.endswith("/") and _glob_regex(pat.rstrip("/") + "/**").match(rel):
            return True
    return False


SKIP_DIRS = {".git", ".venv", "node_modules", "__pycache__"}


def _may_hold(folder: str, patterns: list[str]) -> bool:
    """A file below `folder` could match one of the patterns. Without this, a pattern such as `.harness/harness.db*`
    makes every snapshot read through the task worktrees in `.harness/wt`."""
    parts = folder.split("/")
    for pat in patterns:
        segs = (pat + "**" if pat.endswith("/") else pat).replace("\\", "/").lstrip("/").split("/")
        for i, part in enumerate(parts):
            if i >= len(segs) - 1 and segs[-1] != "**":
                break  # the pattern names files above this depth
            if i < len(segs) and segs[i] == "**" or i >= len(segs):
                return True
            if not _glob_regex(segs[i]).match(part):
                break
        else:
            return True
    return False


def iter_protected_files(root: Path, patterns: list[str], exclude: list[str]) -> Iterable[str]:
    """Yield relative POSIX paths of existing files that match protected patterns (minus exclusions)."""
    tops: set[str] = set()
    for pat in patterns:
        head = pat.replace("\\", "/").lstrip("/").split("/")[0]
        tops.add(head)
    for top in sorted(tops):
        if any(ch in top for ch in "*?["):
            candidates: Iterable[Path] = root.glob(top)
        else:
            candidates = [root / top]
        for base in candidates:
            if base.is_file():
                rel = to_posix_rel(base, root)
                if matches_any(rel, patterns) and not matches_any(rel, exclude):
                    yield rel
            elif base.is_dir():
                for dirpath, dirnames, filenames in os.walk(base):
                    here = to_posix_rel(dirpath, root)
                    dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and _may_hold(f"{here}/{d}", patterns)]
                    for fn in filenames:
                        rel = to_posix_rel(Path(dirpath) / fn, root)
                        if matches_any(rel, patterns) and not matches_any(rel, exclude):
                            yield rel


def snapshot_protected(root: Path, patterns: list[str], exclude: list[str]) -> dict[str, str]:
    snap: dict[str, str] = {}
    for rel in iter_protected_files(root, patterns, [*exclude, *compat.CLAUDE_CODE_STATE_FILES]):
        try:
            snap[rel] = hashlib.sha256((root / rel).read_bytes()).hexdigest()
        except OSError:
            snap[rel] = "unreadable"
    return snap


def diff_snapshots(before: dict[str, str], after: dict[str, str]) -> list[str]:
    changes = []
    for k in sorted(set(before) | set(after)):
        if k not in after:
            changes.append(f"deleted {k}")
        elif k not in before:
            changes.append(f"added {k}")
        elif before[k] != after[k]:
            changes.append(f"modified {k}")
    return changes


def _try_lock(fd: int) -> bool:
    try:
        if sys.platform == "win32":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _unlock(fd: int) -> None:
    if sys.platform == "win32":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN)


@contextmanager
def file_lock(path: Path, wait_s: float, poll_s: float) -> Iterator[bool]:
    """A lock between processes. Yields True when it is held, False when `wait_s` passed without getting it: the
    caller decides whether to go on without it. The system releases it when the holder dies."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT)
    held = False
    try:
        end = time.monotonic() + max(0.0, wait_s)
        while not (held := _try_lock(fd)) and time.monotonic() < end:
            time.sleep(poll_s)
        yield held
    finally:
        try:
            if held:
                _unlock(fd)
        finally:
            os.close(fd)


def subagent_transcript(payload: dict[str, Any]) -> Path | None:
    """Subagent transcript path: the SubagentStop payload carries it (verified in spike S2); otherwise derive it
    as <dir of main transcript>/<session_id>/subagents/agent-<agent_id>.jsonl (INTEGRATION §1.4)."""
    direct = payload.get("agent_transcript_path")
    if direct:
        return Path(direct)
    tp, sid, aid = payload.get("transcript_path"), payload.get("session_id"), payload.get("agent_id")
    if tp and sid and aid:
        return Path(tp).parent / sid / "subagents" / f"agent-{aid}.jsonl"
    return None


def read_jsonl(path: Path) -> Iterable[dict[str, Any]]:
    try:
        with path.open(encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict):
                    yield obj
    except OSError:
        return


HANDBACK_TOOL = "SubagentHandback"


def _assistant_texts(transcript: Path) -> list[tuple[str, str]]:
    """(kind, text) per assistant record in order: kind "text" for text blocks, "handback" for the `message` of a
    SubagentHandback tool call (a subagent may deliver its report to the caller this way, not as a final reply)."""
    out: list[tuple[str, str]] = []
    for rec in read_jsonl(transcript):
        if rec.get("type") != "assistant":
            continue
        content = (rec.get("message") or {}).get("content")
        if isinstance(content, str):
            blocks: list[Any] = [{"type": "text", "text": content}]
        elif isinstance(content, list):
            blocks = content
        else:
            continue
        texts = [b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text"]
        joined = "\n".join(t for t in texts if t and t.strip())
        if joined.strip():
            out.append(("text", joined))
        for b in blocks:
            if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("name") == HANDBACK_TOOL:
                msg = (b.get("input") or {}).get("message")
                if isinstance(msg, str) and msg.strip():
                    out.append(("handback", msg))
    return out


def last_assistant_text(transcript: Path) -> str | None:
    """The newest assistant text or hand-back message. Fallback for the writer's report when the stop payload
    carries no `last_assistant_message` (the final turn was a tool call), so the report is not lost."""
    items = _assistant_texts(transcript)
    return items[-1][1] if items else None


def final_handback(transcript: Path) -> str | None:
    """The hand-back message when it is the subagent's newest output (no assistant text after it), else None."""
    items = _assistant_texts(transcript)
    return items[-1][1] if items and items[-1][0] == "handback" else None


def first_user_prompt(transcript: Path) -> str | None:
    """The delegation prompt is the first `type: user` record with string content (spike S2)."""
    for rec in read_jsonl(transcript):
        if rec.get("type") != "user":
            continue
        content = (rec.get("message") or {}).get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            texts = [c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text"]
            if texts:
                return "\n".join(texts)
    return None


def transcript_usage(transcript: Path) -> dict[str, int] | None:
    """Sum token usage over assistant messages; a message split over several records repeats the same
    `message.id` and usage, so each id is counted once (spike S3)."""
    per_msg: dict[str, dict[str, Any]] = {}
    anon = 0
    for rec in read_jsonl(transcript):
        if rec.get("type") != "assistant":
            continue
        msg = rec.get("message") or {}
        usage = msg.get("usage")
        if not isinstance(usage, dict):
            continue
        mid = msg.get("id")
        if not mid:
            anon += 1
            mid = f"anon-{anon}"
        per_msg[mid] = usage
    if not per_msg:
        return None
    tot = {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0}
    for u in per_msg.values():
        tot["input_tokens"] += int(u.get("input_tokens") or 0)
        tot["output_tokens"] += int(u.get("output_tokens") or 0)
        tot["cache_read_tokens"] += int(u.get("cache_read_input_tokens") or 0)
        tot["cache_write_tokens"] += int(u.get("cache_creation_input_tokens") or 0)
    return tot


def which(name: str) -> str | None:
    return shutil.which(name)


def user_env_value(name: str) -> str | None:
    """A variable from the persistent user/system environment (Windows registry), else from this process."""
    if sys.platform == "win32":
        import winreg

        for hive, key in ((winreg.HKEY_CURRENT_USER, "Environment"),
                          (winreg.HKEY_LOCAL_MACHINE,
                           r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment")):
            try:
                with winreg.OpenKey(hive, key) as k:
                    value, _ = winreg.QueryValueEx(k, name)
                    return str(value)
            except OSError:
                continue
        return None
    return os.environ.get(name)
