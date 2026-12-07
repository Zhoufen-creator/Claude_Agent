"""Load and validate harness.toml (ARCHITECTURE §11).

Defaults come from the packaged template `templates/harness.toml`, so the template is the single
source of default values; a project's harness.toml is deep-merged over it.
"""

from __future__ import annotations

import os
import tomllib
from importlib import resources
from pathlib import Path
from typing import Any

TIERS = ("haiku", "sonnet", "opus")
EFFORTS = ("low", "medium", "high", "xhigh", "max")
CONFIG_NAME = "harness.toml"
BROWSERS = ("edge", "default", "none")

Config = dict[str, Any]


class ConfigError(Exception):
    pass


def template_text(name: str) -> str:
    return resources.files("harness").joinpath("templates", *name.split("/")).read_text(encoding="utf-8")


def defaults() -> Config:
    return tomllib.loads(template_text(CONFIG_NAME))


def _merge(base: dict[str, Any], over: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def find_root(start: str | os.PathLike[str] | None = None) -> Path:
    """Project root: HARNESS_PROJECT env, else the nearest ancestor holding harness.toml, else .git, else start."""
    env = os.environ.get("HARNESS_PROJECT")
    if env:
        return Path(env).resolve()
    here = Path(start or os.getcwd()).resolve()
    for d in (here, *here.parents):
        if (d / CONFIG_NAME).is_file():
            return d
    for d in (here, *here.parents):
        if (d / ".git").exists():
            return d
    return here


def load(root: Path) -> Config:
    cfg = defaults()
    path = root / CONFIG_NAME
    if path.is_file():
        try:
            user = tomllib.loads(path.read_text(encoding="utf-8"))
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
    b = cfg.get("budget", {})
    if b.get("mode") not in ("subscription", "tokens"):
        p.append("budget.mode must be 'subscription' or 'tokens'")
    for k in ("five_hour_warn", "five_hour_stop", "weekly_warn", "weekly_stop", "plan_weekly_share"):
        v = b.get(k)
        if not isinstance(v, (int, float)) or not 0 <= v <= 100:
            p.append(f"budget.{k} must be a percentage 0-100")
    for key, value, minimum in (
        ("reports.max_words", cfg.get("reports", {}).get("max_words"), 1),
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
    ):
        if not _is_int(value) or value < minimum:
            p.append(f"{key} must be an integer >= {minimum}")
    pl = cfg.get("plan", {})
    if _is_int(pl.get("session_idle_s")) and _is_int(pl.get("session_max_s")) and pl["session_idle_s"] > pl["session_max_s"]:
        p.append("plan.session_idle_s must not exceed plan.session_max_s")
    if cfg.get("dashboard", {}).get("host") not in ("127.0.0.1", "localhost", "::1"):
        p.append("dashboard.host must be a loopback address (NFR-1)")
    if not isinstance(cfg.get("channel", {}).get("enabled"), bool):
        p.append("channel.enabled must be true or false")
    if cfg.get("dashboard", {}).get("browser") not in BROWSERS:
        p.append(f"dashboard.browser must be one of {', '.join(BROWSERS)}")
    return p
