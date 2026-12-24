"""Load and validate harness.toml (ARCHITECTURE §11).

Defaults come from the packaged template `templates/harness.toml`, so the template is the single
source of default values; a project's harness.toml is deep-merged over it.
"""

from __future__ import annotations

import copy
import os
import tomllib
from functools import lru_cache
from importlib import resources
from pathlib import Path
from typing import Any

from . import compat

TIERS = ("haiku", "sonnet", "opus")
EFFORTS = ("low", "medium", "high", "xhigh", "max")
CONFIG_NAME = "harness.toml"
BROWSERS = ("edge", "default", "none")
SUMMARY_PROVIDERS = ("gemini", "groq", "ollama")
# online summary service -> the reasoning efforts it accepts
REASONING_EFFORTS = {"gemini": ("minimal", "low", "medium", "high"), "groq": ("low", "medium", "high")}

Config = dict[str, Any]


class ConfigError(Exception):
    pass


def template_text(name: str) -> str:
    return resources.files("harness").joinpath("templates", *name.split("/")).read_text(encoding="utf-8")


@lru_cache(maxsize=32)
def _parsed(text: str) -> Config:
    return tomllib.loads(text)


def _parse(text: str) -> Config:
    """Parsing takes most of a dashboard request, and every request reads the same few files: parse each text once."""
    return copy.deepcopy(_parsed(text))


def defaults() -> Config:
    return _parse(template_text(CONFIG_NAME))


def _merge(base: dict[str, Any], over: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def linked_worktree(start: str | os.PathLike[str]) -> tuple[Path, Path] | None:
    """(top of the linked git worktree that holds `start`, top of the main checkout), None outside such a worktree.

    This is what `git rev-parse --git-common-dir` answers, read from the files git keeps for it: every hook call asks,
    and starting git each time would cost more than the rest of the hook."""
    here = Path(start).resolve()
    for d in (here, *here.parents):
        dot = d / ".git"
        if dot.is_dir():
            return None
        if not dot.is_file():
            continue
        try:
            text = dot.read_text(encoding="utf-8").strip()
            if not text.startswith("gitdir:"):
                return None
            gitdir = (d / text.removeprefix("gitdir:").strip()).resolve()
            common = (gitdir / (gitdir / "commondir").read_text(encoding="utf-8").strip()).resolve()
        except OSError:  # a submodule also has a `.git` file, but no `commondir`
            return None
        return (d, common.parent) if common.name == ".git" else None  # a bare repository has no main checkout
    return None


def find_root(start: str | os.PathLike[str] | None = None) -> Path:
    """The project folder: HARNESS_PROJECT env, else the nearest ancestor holding harness.toml, else .git, else start.
    Inside a git worktree it is the folder of the main checkout, never the worktree with its own copy of harness.toml
    (D-144): the database, the config and the docs are there."""
    env = os.environ.get("HARNESS_PROJECT")
    if env:
        return Path(env).resolve()
    here = Path(start or os.getcwd()).resolve()
    linked = linked_worktree(here)
    if linked:
        top, main = linked
        for d in (here, *here.parents):
            project = main / d.relative_to(top)
            if (project / CONFIG_NAME).is_file():
                return project
            if d == top:
                break
    for d in (here, *here.parents):
        if (d / CONFIG_NAME).is_file():
            return d
    for d in (here, *here.parents):
        if (d / ".git").exists():
            return d
    return here


def work_folder(start: str | os.PathLike[str], root: Path) -> Path:
    """Where the files around `start` belong: the matching folder of its git worktree, else the project folder."""
    linked = linked_worktree(start)
    if linked is None:
        return root
    top, main = linked
    try:
        return top / root.resolve().relative_to(main)
    except ValueError:  # the worktree of another repository
        return root


def load(root: Path) -> Config:
    cfg = defaults()
    path = root / CONFIG_NAME
    if path.is_file():
        try:
            user = _parse(path.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError as e:
            raise ConfigError(f"{path}: {e}") from e
        cfg = _merge(cfg, user)
    problems = validate(cfg)
    if problems:
        raise ConfigError("; ".join(problems))
    return cfg


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def validate(cfg: Config) -> list[str]:
    p: list[str] = []
    r = cfg.get("routing", {})
    tiers = r.get("allowed_tiers", [])
    if not tiers:
        p.append("routing.allowed_tiers is empty")
    for t in tiers:
        if t not in TIERS:
            p.append(f"routing.allowed_tiers: unknown tier {t!r} (allowed: {', '.join(TIERS)}; fable is never allowed)")
    if r.get("max_effort") not in EFFORTS:
        p.append(f"routing.max_effort must be one of {EFFORTS}")
    for t, levels in r.get("supported_effort", {}).items():
        for lv in levels:
            if lv not in EFFORTS:
                p.append(f"routing.supported_effort.{t}: unknown effort {lv!r}")
    if not r.get("haiku_below", 0) <= r.get("opus_at_or_above", 0):
        p.append("routing.haiku_below must be <= routing.opus_at_or_above")
    if r.get("review_min_tier") not in TIERS:
        p.append("routing.review_min_tier must be a tier")
    if r.get("review_effort") not in EFFORTS:
        p.append("routing.review_effort must be an effort level")
    for agent, d in {**r.get("fallback", {}), **cfg.get("agents", {}).get("free", {})}.items():
        if d.get("model") not in TIERS or d.get("effort") not in EFFORTS:
            p.append(f"{agent}: model/effort must be a tier and an effort level")
    c = cfg.get("checks", {})
    if c.get("total_timeout_s", 0) >= 900:
        p.append("checks.total_timeout_s must stay below the subagent-stop hook timeout (900 s)")
    setup_s = cfg.get("worktree", {}).get("setup_timeout_s")
    if _is_int(setup_s) and setup_s >= compat.BIND_HOOK_TIMEOUT_S:
        p.append(f"worktree.setup_timeout_s must stay below the bind-worktree hook timeout ({compat.BIND_HOOK_TIMEOUT_S} s)")
    b = cfg.get("budget", {})
    if b.get("mode") not in ("subscription", "tokens"):
        p.append("budget.mode must be 'subscription' or 'tokens'")
    for k in ("five_hour_warn", "five_hour_stop", "weekly_warn", "weekly_stop"):
        v = b.get(k)
        if not isinstance(v, (int, float)) or not 0 <= v <= 100:
            p.append(f"budget.{k} must be a percentage 0-100")
    for key, value, minimum in (
        ("reports.max_words", cfg.get("reports", {}).get("max_words"), 1),
        ("reports.hard_max_words", cfg.get("reports", {}).get("hard_max_words"), 1),
        ("checks.reuse_max_age_s", cfg.get("checks", {}).get("reuse_max_age_s"), 0),
        ("checks.lock_wait_s", cfg.get("checks", {}).get("lock_wait_s"), 0),
        ("plan.shared_warn_tasks", cfg.get("plan", {}).get("shared_warn_tasks"), 1),
        ("plan.advice_max_items", cfg.get("plan", {}).get("advice_max_items"), 1),
        ("git.timeout_s", cfg.get("git", {}).get("timeout_s"), 1),
        ("git.list_max", cfg.get("git", {}).get("list_max"), 0),
        ("git.max_merge_fixes", cfg.get("git", {}).get("max_merge_fixes"), 0),
        ("worktree.setup_timeout_s", cfg.get("worktree", {}).get("setup_timeout_s"), 1),
        ("worktree.tidy_timeout_s", cfg.get("worktree", {}).get("tidy_timeout_s"), 0),
        ("limits.writers_over_warn", cfg.get("limits", {}).get("writers_over_warn"), 1),
        ("jev.retries", cfg.get("jev", {}).get("retries"), 0),
        ("jev.min_text_chars", cfg.get("jev", {}).get("min_text_chars"), 1),
        ("recording.db_busy_timeout_ms", cfg.get("recording", {}).get("db_busy_timeout_ms"), 1),
        ("dashboard.active_window_s", cfg.get("dashboard", {}).get("active_window_s"), 1),
        ("dashboard.start_timeout_s", cfg.get("dashboard", {}).get("start_timeout_s"), 1),
        ("plan.pin_min_chars", cfg.get("plan", {}).get("pin_min_chars"), 1),
        ("plan.pin_max_failures", cfg.get("plan", {}).get("pin_max_failures"), 1),
        ("plan.pin_lockout_s", cfg.get("plan", {}).get("pin_lockout_s"), 0),
        ("plan.session_idle_s", cfg.get("plan", {}).get("session_idle_s"), 1),
        ("plan.session_max_s", cfg.get("plan", {}).get("session_max_s"), 1),
        ("dashboard.owner_rows", cfg.get("dashboard", {}).get("owner_rows"), 1),
        ("channel.poll_ms", cfg.get("channel", {}).get("poll_ms"), 1),
        ("channel.ack_timeout_s", cfg.get("channel", {}).get("ack_timeout_s"), 1),
        ("channel.max_message_chars", cfg.get("channel", {}).get("max_message_chars"), 1),
        ("limits.max_parallel_writers", cfg.get("limits", {}).get("max_parallel_writers"), 1),
        ("jev.max_pair_calls", cfg.get("jev", {}).get("max_pair_calls"), 0),
        ("checks.worker_output_lines", cfg.get("checks", {}).get("worker_output_lines"), 1),
        ("dispatch.context_max_entries", cfg.get("dispatch", {}).get("context_max_entries"), 1),
        ("dispatch.context_max_chars", cfg.get("dispatch", {}).get("context_max_chars"), 1),
        ("dispatch.repomap_max_lines", cfg.get("dispatch", {}).get("repomap_max_lines"), 1),
        ("terminal.scrollback_chars", cfg.get("terminal", {}).get("scrollback_chars"), 1),
        ("terminal.max_cols", cfg.get("terminal", {}).get("max_cols"), 1),
        ("terminal.max_rows", cfg.get("terminal", {}).get("max_rows"), 1),
    ):
        if not _is_int(value) or value < minimum:
            p.append(f"{key} must be an integer >= {minimum}")
    pl = cfg.get("plan", {})
    if _is_int(pl.get("session_idle_s")) and _is_int(pl.get("session_max_s")) and pl["session_idle_s"] > pl["session_max_s"]:
        p.append("plan.session_idle_s must not exceed plan.session_max_s")
    if cfg.get("dashboard", {}).get("host") not in ("127.0.0.1", "localhost", "::1"):
        p.append("dashboard.host must be a loopback address (NFR-1)")
    pr = cfg.get("jev", {}).get("pair_related_min")
    if not isinstance(pr, (int, float)) or isinstance(pr, bool) or not 0 <= pr <= 1:
        p.append("jev.pair_related_min must be a number from 0 to 1")
    share = pl.get("chain_warn_share")
    if not isinstance(share, (int, float)) or isinstance(share, bool) or not 0 <= share <= 1:
        p.append("plan.chain_warn_share must be a number from 0 to 1")
    poll = c.get("lock_poll_s")
    if not isinstance(poll, (int, float)) or isinstance(poll, bool) or poll <= 0:
        p.append("checks.lock_poll_s must be a number > 0")
    ex = cfg.get("git", {}).get("exclude")
    if not isinstance(ex, list) or not all(isinstance(x, str) for x in ex):
        p.append("git.exclude must be a list of paths")
    window = cfg.get("session", {}).get("auto_compact_window")
    if not _is_int(window) or (window != 0 and window < compat.MIN_COMPACT_WINDOW):
        p.append(f"session.auto_compact_window must be 0 or an integer >= {compat.MIN_COMPACT_WINDOW}")
    if not isinstance(cfg.get("dispatch", {}).get("inject_context", True), bool):
        p.append("dispatch.inject_context must be true or false")
    for key, on in (("session.claudeai_connectors", cfg.get("session", {}).get("claudeai_connectors")),
                    ("git.commit_on_accept", cfg.get("git", {}).get("commit_on_accept")),
                    ("git.plan_branch", cfg.get("git", {}).get("plan_branch")),
                    ("worktree.enabled", cfg.get("worktree", {}).get("enabled")),
                    ("worktree.parallel_checks", cfg.get("worktree", {}).get("parallel_checks")),
                    ("channel.enabled", cfg.get("channel", {}).get("enabled")),
                    ("channel.ask_owner_tool", cfg.get("channel", {}).get("ask_owner_tool")),
                    ("terminal.enabled", cfg.get("terminal", {}).get("enabled"))):
        if not isinstance(on, bool):
            p.append(f"{key} must be true or false")
    tm = cfg.get("terminal", {})
    shell = tm.get("shell")
    if not isinstance(shell, list) or not shell or not all(isinstance(x, str) and x.strip() for x in shell):
        p.append("terminal.shell must be a list: the program, then its arguments")
    if not isinstance(tm.get("start_command"), str) or not tm.get("start_command", "").strip():
        p.append("terminal.start_command must be a non-empty string")
    if cfg.get("dashboard", {}).get("browser") not in BROWSERS:
        p.append(f"dashboard.browser must be one of {', '.join(BROWSERS)}")
    p += _validate_worktree(cfg)
    p += _validate_summary(cfg.get("summary", {}))
    return p


def _validate_worktree(cfg: Config) -> list[str]:
    """[worktree], and [git].final_checks (D-143, D-144)."""
    from . import checks
    from . import platform as plat

    p: list[str] = []
    g, w = cfg.get("git", {}), cfg.get("worktree", {})
    for key, value in (("git.final_checks", g.get("final_checks")), ("worktree.link", w.get("link")),
                       ("worktree.copy", w.get("copy")), ("worktree.setup", w.get("setup")),
                       ("worktree.exclusive_files", w.get("exclusive_files"))):
        if not isinstance(value, list) or not all(isinstance(x, str) and x.strip() for x in value):
            p.append(f"{key} must be a list of non-empty strings")
    if p:
        return p
    for cmd in g["final_checks"]:
        why = checks.check_problem(cmd, cfg["checks"]["allowlist"])
        if why:
            p.append(f"git.final_checks: {cmd!r} {why}")
    for key in ("link", "copy"):
        for x in w[key]:
            if not inside(x):
                p.append(f"worktree.{key}: {x!r} must be a path inside the project")
    where = w.get("dir")
    if not isinstance(where, str) or not inside(where):
        p.append("worktree.dir must be a folder inside the project")
    elif plat.matches_any(f"{plat.to_posix_rel(where)}/x", cfg["protect"]["paths"]):
        p.append(f"worktree.dir {where!r} lies under a protected path: every change in a worktree would count as a violation")
    if w.get("enabled") is True:
        for key in ("plan_branch", "commit_on_accept"):
            if g.get(key) is not True:
                p.append(f"worktree.enabled = true needs git.{key} = true: a task reaches the project as a commit on "
                         "the plan branch. Set worktree.enabled = false to work without worktrees")
    return p


def inside(path: str) -> bool:
    parts = [x for x in path.replace("\\", "/").split("/") if x not in ("", ".")]
    return bool(parts) and ".." not in parts and not Path(path).is_absolute() and not path.startswith(("/", "\\"))


def is_loopback_url(url: Any) -> bool:
    """True for an http(s) URL whose host is a loopback address (D-128: card text stays on the owner's machine)."""
    import ipaddress
    from urllib.parse import urlsplit

    if not isinstance(url, str):
        return False
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or not host:
        return False
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _validate_summary(s: dict[str, Any]) -> list[str]:
    p: list[str] = []
    for name in REASONING_EFFORTS:
        p += _validate_service(name, s.get(name, {}))
    if s.get("provider") not in SUMMARY_PROVIDERS:
        p.append(f"summary.provider must be one of {', '.join(SUMMARY_PROVIDERS)}")
    for key in ("enabled", "disable_thinking"):
        if not isinstance(s.get(key), bool):
            p.append(f"summary.{key} must be true or false")
    if not is_loopback_url(s.get("endpoint")):
        p.append("summary.endpoint must be an http URL on a loopback address (localhost, 127.0.0.1 or ::1): "
                 "it is the local model (D-128); an online service goes in [summary.gemini] or [summary.groq]")
    for key in ("model", "language"):
        if not isinstance(s.get(key), str) or not s.get(key, "").strip():
            p.append(f"summary.{key} must be a non-empty string")
    for key in ("timeout_s", "probe_timeout_s"):
        t = s.get(key)
        if not isinstance(t, (int, float)) or isinstance(t, bool) or t <= 0:
            p.append(f"summary.{key} must be a number > 0")
    return p


def _validate_service(name: str, g: dict[str, Any]) -> list[str]:
    p: list[str] = []
    endpoint = g.get("endpoint")
    if not isinstance(endpoint, str) or not (endpoint.startswith("https://") or is_loopback_url(endpoint)):
        p.append(f"summary.{name}.endpoint must be an https URL: the API key and card text are sent to it")
    for key in ("model", "api_key_env"):
        if not isinstance(g.get(key), str) or not g.get(key, "").strip():
            p.append(f"summary.{name}.{key} must be a non-empty string")
    if g.get("reasoning_effort") not in REASONING_EFFORTS[name]:
        p.append(f"summary.{name}.reasoning_effort must be one of {', '.join(REASONING_EFFORTS[name])}")
    if not _is_int(g.get("max_output_tokens")) or g["max_output_tokens"] < 1:
        p.append(f"summary.{name}.max_output_tokens must be an integer >= 1")
    for key, minimum in (("timeout_s", 0.001), ("max_wait_s", 0)):
        t = g.get(key)
        if not isinstance(t, (int, float)) or isinstance(t, bool) or t < minimum:
            p.append(f"summary.{name}.{key} must be a number {'> 0' if minimum else '>= 0'}")
    return p
