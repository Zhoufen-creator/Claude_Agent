"""Running git, and the commit of a task that worked in the project folder (`[git]`). Of that commit only the files its
card names are part: other writers may have unfinished files in the same working tree. `commit_task` never raises: a
commit that cannot be made is reported, the acceptance stands. Worktrees: `worktree.py`."""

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


# git exports these to its hooks: a harness command started from a hook must not act on that repository's index
_REPO_ENV = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX", "GIT_COMMON_DIR")


def run(root: Path, timeout_s: float, *args: str, stdin: bytes = b"", conf: dict[str, str] | None = None
        ) -> tuple[int, str, str]:
    """(exit code, stdout, stderr) of one git command. Raises GitError only when git could not run or did not end."""
    env = {k: v for k, v in os.environ.items() if k not in _REPO_ENV}
    # no optional locks: a `status` for the dashboard must never get in the way of the owner's own git command
    env.update(GIT_TERMINAL_PROMPT="0", GIT_EDITOR="true", GIT_OPTIONAL_LOCKS="0")
    if args[0] != "check-ignore":  # it takes file names only, and fails when told so
        env["GIT_LITERAL_PATHSPECS"] = "1"  # `src/[id].tsx` is a file name here, not a pattern
    try:
        p = subprocess.run(["git", *(x for k, v in (conf or {}).items() for x in ("-c", f"{k}={v}")), *args], cwd=root,
                           input=stdin, capture_output=True, timeout=timeout_s, env=env)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise GitError(f"git {args[0]}: {e}") from e
    return p.returncode, p.stdout.decode("utf-8", errors="replace"), p.stderr.decode("utf-8", errors="replace")


def git(root: Path, timeout_s: float, *args: str, stdin: bytes = b"", conf: dict[str, str] | None = None) -> str:
    """The command's stdout; raises GitError with git's own message when it fails."""
    code, out, err = run(root, timeout_s, *args, stdin=stdin, conf=conf)
    if code != 0:
        raise GitError(f"git {args[0]} failed: {(err + out).strip()}")
    return out


def names(text: str) -> list[str]:
    """The paths of a `-z` listing."""
    return [x for x in text.split("\0") if x]


def ignored(root: Path, timeout_s: float, paths: list[str]) -> set[str]:
    """Those of `paths` that git ignores."""
    if not paths:
        return set()
    code, out, err = run(root, timeout_s, "check-ignore", "-z", "--stdin", stdin="\0".join(paths).encode("utf-8"))
    if code not in (0, 1):  # 1: none of them
        raise GitError(f"git check-ignore failed: {err.strip()}")
    return set(names(out))


def changed_files(root: Path, timeout_s: float) -> list[str]:
    """Uncommitted files (new, changed, deleted, both sides of a rename), relative to the project root."""
    prefix = git(root, timeout_s, "rev-parse", "--show-prefix").strip()
    return [f[len(prefix):] for f in repo_changes(root, timeout_s) if f.startswith(prefix)]


def repo_changes(root: Path, timeout_s: float, untracked: bool = True) -> list[str]:
    """Uncommitted files of the whole repository, relative to its top folder."""
    parts = git(root, timeout_s, "status", "--porcelain=v1", "-z", f"--untracked-files={'all' if untracked else 'no'}").split("\0")
    out: list[str] = []
    i = 0
    while i < len(parts):
        entry = parts[i]
        i += 1
        if len(entry) < 4:
            continue
        out.append(entry[3:])
        if "R" in entry[:2] or "C" in entry[:2]:
            out.append(parts[i])  # -z: the old name follows as its own field
            i += 1
    return sorted(set(out))


def named(path: str, patterns: list[str]) -> bool:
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
            mine = [f for f in changed if named(f, files)]
            rest = [f for f in changed if f not in mine and not named(f, others or [])]
            out: dict[str, Any] = {"committed": False}
            if mine:
                from_stdin = ("--pathspec-from-file=-", "--pathspec-file-nul")
                # `add` is for new files. It refuses a path that `git rm` already took out of the index, and an empty
                # list would mean every file, so deleted ones are left to `commit`, which records them by itself
                there = [f for f in mine if os.path.lexists(root / f)]
                if there:
                    git(root, g["timeout_s"], "add", *from_stdin, stdin="\0".join(there).encode("utf-8"))
                # only these paths, whatever else is staged
                git(root, g["timeout_s"], "commit", "-q", "-m", message, *from_stdin,
                     stdin="\0".join(mine).encode("utf-8"))
                out = {"committed": True, "sha": git(root, g["timeout_s"], "rev-parse", "--short", "HEAD").strip(),
                       "files": len(mine)}
            else:
                out["reason"] = "none of the card's files has uncommitted changes"
            if rest:
                out["left_uncommitted"] = rest[: g["list_max"]]
                out["left_uncommitted_count"] = len(rest)
            return out
    except (GitError, OSError) as e:
        return {"committed": False, "error": str(e), "next": "commit the task's files yourself"}
