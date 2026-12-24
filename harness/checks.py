"""Check commands: allowlist matching, execution without a shell, built-in checks (ARCHITECTURE §7.4, §13)."""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import shutil
import sqlite3
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import db
from . import platform as plat

SHELL_OPERATORS = (";", "&&", "||", "|", ">", "<", "`", "$(", "&")


def has_shell_ops(cmd: str) -> bool:
    return any(op in cmd for op in SHELL_OPERATORS)


def split(cmd: str) -> list[str]:
    return shlex.split(cmd, posix=True)


def is_allowed(cmd: str, allowlist: list[str]) -> bool:
    """A command is allowed when its leading tokens equal one allowlist entry's tokens."""
    try:
        toks = split(cmd)
    except ValueError:
        return False
    if not toks:
        return False
    for entry in allowlist:
        e = split(entry)
        if e and toks[: len(e)] == e:
            return True
    return False


def check_problem(cmd: str, allowlist: list[str]) -> str | None:
    if has_shell_ops(cmd):
        return "contains a shell operator (; && || | > < ` $( &); checks run without a shell"
    if not is_allowed(cmd, allowlist):
        return f"does not start with an allowlisted prefix ({', '.join(allowlist)})"
    return None


@dataclass
class CheckResult:
    name: str
    passed: bool
    status: str  # passed | failed | timeout | error | rejected
    output: str = ""
    duration_s: float = 0.0
    details: dict[str, Any] = field(default_factory=dict)

    def to_json(self) -> str:
        return json.dumps(
            {"status": self.status, "output": self.output, "duration_s": round(self.duration_s, 2), **self.details}
        )


def tail(text: str, lines: int) -> str:
    parts = text.splitlines()
    return "\n".join(parts[-lines:])


def import_env(work: Path) -> dict[str, str]:
    """The environment for checks in a task's worktree: Python finds the code of that folder first. Without it, an
    editable install in the project folder is what the tests import (D-144)."""
    paths = [str(p) for p in (work, work / "src") if p.is_dir()]
    old = os.environ.get("PYTHONPATH")
    return {**os.environ, "PYTHONPATH": os.pathsep.join([*paths, *([old] if old else [])])}


def run_command(cmd: str, root: Path, timeout_s: float, allowlist: list[str], keep_lines: int,
                env: dict[str, str] | None = None) -> CheckResult:
    problem = check_problem(cmd, allowlist)
    if problem:
        return CheckResult(cmd, False, "rejected", f"check rejected: {problem}")
    args = split(cmd)
    exe = shutil.which(args[0]) or args[0]
    start = time.monotonic()
    try:
        proc = subprocess.run(
            [exe, *args[1:]],
            cwd=root,
            shell=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            env=env,
        )
    except subprocess.TimeoutExpired as e:
        out = (e.stdout or "") if isinstance(e.stdout, str) else ""
        return CheckResult(cmd, False, "timeout", tail(out + f"\n[timed out after {timeout_s}s]", keep_lines),
                           time.monotonic() - start)
    except OSError as e:
        return CheckResult(cmd, False, "error", f"could not run: {e}", time.monotonic() - start)
    out = (proc.stdout or "") + (proc.stderr or "")
    ok = proc.returncode == 0
    return CheckResult(cmd, ok, "passed" if ok else "failed", tail(out, keep_lines), time.monotonic() - start,
                       {"exit_code": proc.returncode})


def docs_unchanged(root: Path, snapshot_json: str | None, cfg: dict[str, Any]) -> CheckResult:
    """Protected files must be byte-identical to the snapshot taken when the run was dispatched.

    Deviation from ARCHITECTURE §7.4 (which uses `git status --porcelain`): a snapshot also works when the
    owner has uncommitted doc edits or untracked files, and needs no git. Reported in reports/M4-report.md.
    """
    patterns = cfg["protect"]["paths"]
    exclude = cfg["protect"].get("snapshot_exclude", [])
    if not snapshot_json:
        return CheckResult("docs_unchanged", True, "passed", "no snapshot recorded for this run; skipped")
    before = json.loads(snapshot_json)
    after = plat.snapshot_protected(root, patterns, exclude)
    changes = plat.diff_snapshots(before, after)
    if changes:
        return CheckResult("docs_unchanged", False, "failed",
                           "protected paths changed during this run: " + "; ".join(changes),
                           details={"changes": changes})
    return CheckResult("docs_unchanged", True, "passed", "")


def report_path(root: Path, task_id: str, attempt: int, role: str = "work") -> Path:
    """A merge fix reports beside the writer: a reviewer judges the writer's report."""
    return root / ".harness" / "runs" / task_id / f"a{attempt}" / ("merge.md" if role == "merge" else "report.md")


# Report format fixed by ARCHITECTURE §8.3 / D-011 (a format contract like the TASK_ID header, not a threshold).
REPORT_SECTIONS = ("Result", "Changes", "Acceptance criteria", "Open issues")
REPORT_FORMAT = ("## Result: done | partial | blocked\n## Changes        (file: what changed)\n"
                 "## Acceptance criteria   (one line each: met / not met + evidence)\n## Open issues")


def _report_body(text: str) -> str:
    """The saved report minus the harness's own `<!-- ... -->` header line."""
    lines = text.splitlines()
    if lines and lines[0].startswith("<!--") and lines[0].rstrip().endswith("-->"):
        lines = lines[1:]
    return "\n".join(lines).strip()


def missing_sections(body: str) -> list[str]:
    heads = [ln.strip().lower() for ln in body.splitlines() if ln.strip().startswith("##")]
    missing = []
    for s in REPORT_SECTIONS:
        key = "## " + s.lower()
        if not any(h == key or h.startswith(key + ":") or h.startswith(key + " ") for h in heads):
            missing.append(s)
    return missing


def report_valid(root: Path, cfg: dict[str, Any], task_id: str, attempt: int, role: str = "work") -> CheckResult:
    """Saved report is non-empty and has the four sections (ARCHITECTURE §7.4). A report over reports.max_words is
    accepted with a note; only one over reports.hard_max_words is sent back: a fix round for a few words too many
    costs more than reading them."""
    p = report_path(root, task_id, attempt, role)
    rel = plat.to_posix_rel(p, root)
    max_words = int(cfg["reports"]["max_words"])
    hard_max = max(max_words, int(cfg["reports"]["hard_max_words"]))
    body = _report_body(p.read_text(encoding="utf-8", errors="replace")) if p.is_file() else ""
    problems = []
    note = ""
    if not body:
        problems.append("your final reply was empty")
    else:
        missing = missing_sections(body)
        if missing:
            problems.append("missing section(s): " + ", ".join(f"## {s}" for s in missing))
        words = len(body.split())
        if words > hard_max:
            problems.append(f"{words} words, limit {hard_max} (no test logs or diffs)")
        elif words > max_words:
            note = f"{words} words, over reports.max_words = {max_words}: accepted"
    if not problems:
        return CheckResult("report_valid", True, "passed", note)
    return CheckResult("report_valid", False, "failed",
                       f"report invalid ({'; '.join(problems)}). Finish with a corrected final reply: it is your "
                       f"report, saved as {rel}. Use exactly these sections, at most {max_words} words:\n"
                       + REPORT_FORMAT)


STATE_DIR = ".harness/"
LOCK_REL = ".harness/checks.lock"
LOCKS_DIR = ".harness/locks"


def tree_fingerprint(root: Path) -> str | None:
    """The state of the project's files: path, size and modification time of every file git tracks or would track.
    None without git: then no result is ever reused. Ignored files (dependencies, build output) do not count."""
    try:
        out = subprocess.run(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"], cwd=root,
                             capture_output=True, stdin=subprocess.DEVNULL, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return None
    h = hashlib.sha256()
    for rel in sorted({f for f in out.decode("utf-8", errors="replace").split("\0") if f}):
        if rel.startswith(STATE_DIR):
            continue
        try:
            st = (root / rel).stat()
            state = f"{st.st_size}:{st.st_mtime_ns}"
        except OSError:
            state = "missing"
        h.update(f"{rel}\0{state}\0".encode())
    return h.hexdigest()


def _reused(conn: sqlite3.Connection, cfg: dict[str, Any], work: Path, cmd: str, fingerprint: str) -> CheckResult | None:
    """A pass of the same command on the same files of the same folder, not older than checks.reuse_max_age_s."""
    row = db.one(conn, "SELECT * FROM check_results WHERE tree=? AND command=? AND fingerprint=?",
                 (work.as_posix(), cmd, fingerprint))
    age = db.age_s(row["ts"]) if row else None
    if row is None or age is None or age > cfg["checks"]["reuse_max_age_s"]:
        return None
    return CheckResult(cmd, True, "passed", "no file changed since this check passed: result reused", 0.0,
                       {"reused": True, "passed_at": row["ts"]})


def _run_one(work: Path, cfg: dict[str, Any], cmd: str, deadline: float, conn: sqlite3.Connection | None,
             fresh: bool, env: dict[str, str] | None) -> CheckResult:
    c = cfg["checks"]
    before = tree_fingerprint(work) if conn is not None and c["reuse_max_age_s"] > 0 else None
    if conn is not None and before and not fresh and is_allowed(cmd, c["allowlist"]):
        hit = _reused(conn, cfg, work, cmd, before)
        if hit is not None:
            return hit
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return CheckResult(cmd, False, "timeout", "not started: checks.total_timeout_s exhausted")
    r = run_command(cmd, work, min(c["timeout_s"], remaining), c["allowlist"], c["feedback_lines"], env)
    # stored only when no file changed while it ran (another writer, or the check itself): else the pass is not
    # about one known state
    if conn is not None and r.passed and before and tree_fingerprint(work) == before:
        with db.tx(conn):
            conn.execute("INSERT OR REPLACE INTO check_results(tree, command, fingerprint, duration_s, ts)"
                         " VALUES (?,?,?,?,?)", (work.as_posix(), cmd, before, round(r.duration_s, 2), db.now()))
    return r


def _lock(root: Path, work: Path, cfg: dict[str, Any]) -> Path:
    """One set of checks runs at a time per work folder: two test runs in one folder collide on coverage and build
    directories. Worktrees do not wait for each other unless `worktree.parallel_checks` is off. The lock is in the
    project folder: a worktree never gets a state folder of its own."""
    if work == root or not cfg["worktree"]["parallel_checks"]:
        return root / LOCK_REL
    return root / LOCKS_DIR / f"checks-{hashlib.sha256(work.as_posix().encode()).hexdigest()[:12]}.lock"


def forget(conn: sqlite3.Connection, root: Path, work: Path) -> None:
    """Drop the stored results and the lock of a removed worktree."""
    conn.execute("DELETE FROM check_results WHERE tree=?", (work.as_posix(),))
    lock = root / LOCKS_DIR / f"checks-{hashlib.sha256(work.as_posix().encode()).hexdigest()[:12]}.lock"
    try:
        lock.unlink(missing_ok=True)
    except OSError:  # still held; a few bytes stay
        pass


def run_task_checks(root: Path, cfg: dict[str, Any], commands: list[str], conn: sqlite3.Connection | None = None,
                    fresh: bool = False, work: Path | None = None) -> list[CheckResult]:
    """Checks of a task in its work folder (`work`, default the project folder), each with checks.timeout_s, all
    (waiting included) within checks.total_timeout_s.

    With `conn`, a check that already passed on exactly these files is not run again (`fresh=True` runs it anyway): the
    worker runs its checks before it hands in, and the stop hook would repeat them."""
    if not commands:
        return []
    c = cfg["checks"]
    work = work or root
    # with worktrees on, also in the project folder: a check must not pass in one and fail in the other because of this
    env = import_env(work) if cfg["worktree"]["enabled"] else None
    deadline = time.monotonic() + c["total_timeout_s"]
    with plat.file_lock(_lock(root, work, cfg), c["lock_wait_s"], c["lock_poll_s"]):  # not held in time: run anyway
        return [_run_one(work, cfg, cmd, deadline, conn, fresh, env) for cmd in commands]
