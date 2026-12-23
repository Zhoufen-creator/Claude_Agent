"""Commit an accepted task's files (`[git]`). Only the files its card names go in: other writers may have unfinished
files in the same working tree. Never raises: a commit that cannot be made is reported, the acceptance stands."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

from . import platform as plat

LOCK_REL = ".harness/git.lock"
STATE_PATTERN = ".harness/**"


class GitError(Exception):
    pass


def _git(root: Path, timeout_s: float, *args: str, stdin: bytes = b"") -> str:
    # literal pathspecs: `src/[id].tsx` is a file name here, not a pattern
    env = {**os.environ, "GIT_LITERAL_PATHSPECS": "1", "GIT_TERMINAL_PROMPT": "0"}
    try:
        p = subprocess.run(["git", *args], cwd=root, input=stdin, capture_output=True, timeout=timeout_s, env=env)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise GitError(f"git {args[0]}: {e}") from e
    if p.returncode != 0:
        msg = (p.stderr + p.stdout).decode("utf-8", errors="replace").strip()
        raise GitError(f"git {args[0]} failed: {msg}")
    return p.stdout.decode("utf-8", errors="replace")


def changed_files(root: Path, timeout_s: float) -> list[str]:
    """Uncommitted files (new, changed, deleted, both sides of a rename), relative to the project root."""
    prefix = _git(root, timeout_s, "rev-parse", "--show-prefix").strip()
    parts = _git(root, timeout_s, "status", "--porcelain=v1", "-z", "--untracked-files=all").split("\0")
    out: list[str] = []
    i = 0
    while i < len(parts):
        entry = parts[i]
        i += 1
        if len(entry) < 4:
            continue
        names = [entry[3:]]
        if "R" in entry[:2] or "C" in entry[:2]:
            names.append(parts[i])  # -z: the old name follows as its own field
            i += 1
        out += [n[len(prefix):] for n in names if n.startswith(prefix)]
    return sorted(set(out))


def _named(path: str, patterns: list[str]) -> bool:
    """`path` is one of the names, or matches one as a glob (a name may hold glob characters: `src/[id].tsx`)."""
    return path in {plat.to_posix_rel(p) for p in patterns} or plat.matches_any(path, patterns)


def commit_task(root: Path, cfg: dict[str, Any], message: str, files: list[str],
                others: list[str] | None = None) -> dict[str, Any]:
    """Commit the changed files that match `files` (the card's paths or globs). `others`: patterns of tasks still
    running; their files are left out of `left_uncommitted`, which names changes no task card explains."""
    g = cfg["git"]
    barred = [*cfg["protect"]["paths"], *g["exclude"], STATE_PATTERN]
    try:
        with plat.file_lock(root / LOCK_REL, g["timeout_s"], cfg["checks"]["lock_poll_s"]):
            changed = [f for f in changed_files(root, g["timeout_s"]) if not plat.matches_any(f, barred)]
            mine = [f for f in changed if _named(f, files)]
            rest = [f for f in changed if f not in mine and not _named(f, others or [])]
            out: dict[str, Any] = {"committed": False}
            if mine:
                from_stdin = ("--pathspec-from-file=-", "--pathspec-file-nul")
                # `add` is for new files. It refuses a path that `git rm` already took out of the index, and an empty
                # list would mean every file, so deleted ones are left to `commit`, which records them by itself
                there = [f for f in mine if os.path.lexists(root / f)]
                if there:
                    _git(root, g["timeout_s"], "add", *from_stdin, stdin="\0".join(there).encode("utf-8"))
                # only these paths, whatever else is staged
                _git(root, g["timeout_s"], "commit", "-q", "-m", message, *from_stdin,
                     stdin="\0".join(mine).encode("utf-8"))
                out = {"committed": True, "sha": _git(root, g["timeout_s"], "rev-parse", "--short", "HEAD").strip(),
                       "files": len(mine)}
            else:
                out["reason"] = "none of the card's files has uncommitted changes"
            if rest:
                out["left_uncommitted"] = rest[: g["list_max"]]
                out["left_uncommitted_count"] = len(rest)
            return out
    except (GitError, OSError) as e:
        return {"committed": False, "error": str(e), "next": "commit the task's files yourself"}
