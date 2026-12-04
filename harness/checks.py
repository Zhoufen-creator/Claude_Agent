"""Check commands: allowlist matching, execution without a shell, built-in checks (ARCHITECTURE §7.4, §13)."""

from __future__ import annotations

import json
import shlex
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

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


def run_command(cmd: str, root: Path, timeout_s: float, allowlist: list[str], keep_lines: int) -> CheckResult:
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


def report_path(root: Path, task_id: str, attempt: int) -> Path:
    return root / ".harness" / "runs" / task_id / f"a{attempt}" / "report.md"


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


def report_valid(root: Path, cfg: dict[str, Any], task_id: str, attempt: int) -> CheckResult:
    """Saved report is non-empty, has the four sections and at most reports.max_words words (ARCHITECTURE §7.4)."""
    p = report_path(root, task_id, attempt)
    rel = plat.to_posix_rel(p, root)
    max_words = int(cfg["reports"]["max_words"])
    body = _report_body(p.read_text(encoding="utf-8", errors="replace")) if p.is_file() else ""
    problems = []
    if not body:
        problems.append("your final reply was empty")
    else:
        missing = missing_sections(body)
        if missing:
            problems.append("missing section(s): " + ", ".join(f"## {s}" for s in missing))
        words = len(body.split())
        if words > max_words:
            problems.append(f"{words} words, limit {max_words} (no test logs or diffs)")
    if not problems:
        return CheckResult("report_valid", True, "passed", "")
    return CheckResult("report_valid", False, "failed",
                       f"report invalid ({'; '.join(problems)}). Finish with a corrected final reply: it is your "
                       f"report, saved as {rel}. Use exactly these sections, at most {max_words} words:\n"
                       + REPORT_FORMAT)


def run_task_checks(root: Path, cfg: dict[str, Any], commands: list[str]) -> list[CheckResult]:
    """Task checks, each with checks.timeout_s, all within checks.total_timeout_s."""
    c = cfg["checks"]
    deadline = time.monotonic() + c["total_timeout_s"]
    results = []
    for cmd in commands:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            results.append(CheckResult(cmd, False, "timeout", "not started: checks.total_timeout_s exhausted"))
            continue
        results.append(run_command(cmd, root, min(c["timeout_s"], remaining), c["allowlist"], c["feedback_lines"]))
    return results
