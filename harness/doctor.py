"""`harness doctor`: verify prerequisites (INTEGRATION §1.6)."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import brief, config, db
from . import platform as plat
from .compat import MIN_CLAUDE_CODE_VERSION, MIN_CLAUDE_CODE_VERSION_CHANNEL, MIN_GIT_VERSION
from .platform import user_env_value

KNOWN_FRONTMATTER = {"name", "description", "tools", "disallowedTools", "model", "effort", "maxTurns", "skills",
                     "permissionMode", "color", "mcpServers", "hooks", "memory", "background", "isolation"}
WORKERS = ("implementer", "tester", "reviewer")
AGENTS = ("orchestrator", "planner", "implementer", "tester", "reviewer")
PLAN_END_RULES = tuple(f"{tool}(harness plan {verb} *)" for tool in ("Bash", "PowerShell") for verb in ("merge", "leave"))
SKILL = "task-card"  # D-123: preloaded by the planner, invoked by the orchestrator
SKILL_USERS = ("planner",)  # agents that must list it under `skills`


class Report:
    def __init__(self) -> None:
        self.items: list[tuple[str, str, str]] = []

    def add(self, level: str, name: str, msg: str) -> None:
        self.items.append((level, name, msg))

    @property
    def failed(self) -> bool:
        return any(lv == "FAIL" for lv, _, _ in self.items)

    def render(self) -> str:
        return "\n".join(f"[{lv:4}] {name}: {msg}" for lv, name, msg in self.items)


def parse_frontmatter(text: str) -> dict[str, str] | None:
    m = re.match(r"^---\r?\n(.*?)\r?\n---\r?\n", text, re.S)
    if not m:
        return None
    out = {}
    for line in m.group(1).splitlines():
        if not line.strip() or line.startswith((" ", "\t", "-", "#")):
            continue
        if ":" in line:
            k, v = line.split(":", 1)
            out[k.strip()] = v.strip()
    return out


def frontmatter_list(text: str, key: str) -> list[str]:
    """A list-valued frontmatter key in any of the YAML forms Claude Code accepts:
    `key: [a, b]`, `key: a, b` or a block list (`key:` followed by `  - a` lines)."""
    m = re.match(r"^---\r?\n(.*?)\r?\n---\r?\n", text, re.S)
    if not m:
        return []
    lines = m.group(1).splitlines()
    for i, line in enumerate(lines):
        if line.split(":", 1)[0].strip() != key or ":" not in line or line.startswith((" ", "\t")):
            continue
        value = line.split(":", 1)[1].strip()
        if value:
            return [v.strip().strip("'\"") for v in value.strip("[]").split(",") if v.strip()]
        items = []
        for nxt in lines[i + 1:]:
            s = nxt.strip()
            if not s.startswith("-"):
                break
            items.append(s[1:].strip().strip("'\""))
        return items
    return []


def check_skill(root: Path) -> list[str]:
    """INTEGRATION §1.6 item 4: the task-card skill exists and parses, and the planner preloads it (D-123)."""
    probs = []
    p = root / ".claude" / "skills" / SKILL / "SKILL.md"
    if not p.exists():
        probs.append(f".claude/skills/{SKILL}/SKILL.md missing (run harness init)")
    else:
        fm = parse_frontmatter(p.read_text(encoding="utf-8"))
        if fm is None:
            probs.append(f"{SKILL} SKILL.md has no frontmatter")
        elif fm.get("name") != SKILL or not fm.get("description"):
            probs.append(f"{SKILL} SKILL.md frontmatter needs name: {SKILL} and a description")
    for agent in SKILL_USERS:
        ap = root / ".claude" / "agents" / f"{agent}.md"
        if ap.exists() and SKILL not in frontmatter_list(ap.read_text(encoding="utf-8"), "skills"):
            probs.append(f"{agent}.md does not list {SKILL} under skills")
    return probs


def outdated_files(root: Path) -> list[str]:
    """Installed agent, skill and settings files that differ from the current template (INTEGRATION §1.6 item 4, D-142).
    JSON is compared by content, so a file another tool only reformatted is not outdated. Missing files are not listed:
    other checks FAIL on them."""
    from .cli import INIT_FILES

    out = []
    for dest, tpl in INIT_FILES.items():
        p = root / dest
        if not dest.startswith(".claude/") or not p.exists():
            continue
        have, want = p.read_text(encoding="utf-8"), config.template_text(tpl)
        if dest.endswith(".json"):
            try:
                same = json.loads(have) == json.loads(want)
            except json.JSONDecodeError:
                continue  # reported by the settings check
        else:
            same = have == want
        if not same:
            out.append(dest)
    return out


def _hook_cmds(settings: dict[str, Any], event: str) -> list[dict[str, Any]]:
    out = []
    for group in settings.get("hooks", {}).get(event, []) or []:
        for h in group.get("hooks", []) or []:
            out.append({**h, "matcher": group.get("matcher", "")})
    return out


def _has_hook(settings: dict[str, Any], event: str, name: str, matcher: str | None = None) -> dict[str, Any] | None:
    for h in _hook_cmds(settings, event):
        args = h.get("args") or []
        cmd = " ".join([str(h.get("command", "")), *map(str, args)])
        if f"hook {name}" in cmd and (matcher is None or h["matcher"] == matcher):
            return h
    return None


def run(root: Path, offline: bool = False) -> Report:
    r = Report()
    # 1. Claude Code version
    v: tuple[int, ...] | None = None
    try:
        exe = plat.which("claude")
        out = subprocess.run([exe or "claude", "--version"], capture_output=True, text=True, timeout=20).stdout
        m = re.search(r"(\d+)\.(\d+)\.(\d+)", out)
        v = tuple(int(x) for x in m.groups()) if m else None
        if v and v >= MIN_CLAUDE_CODE_VERSION:
            r.add("OK", "claude", f"Claude Code {'.'.join(map(str, v))}")
        else:
            r.add("FAIL", "claude", f"need Claude Code >= {'.'.join(map(str, MIN_CLAUDE_CODE_VERSION))}, "
                                    f"found {out.strip() or 'none'}")
    except (OSError, subprocess.SubprocessError) as e:
        r.add("FAIL", "claude", f"claude not runnable: {e}")

    # 2. environment overrides
    for var in ("CLAUDE_CODE_EFFORT_LEVEL", "CLAUDE_CODE_SUBAGENT_MODEL_FORCE", "CLAUDE_CODE_SUBAGENT_MODEL"):
        if os.environ.get(var):
            r.add("FAIL", "env", f"{var} is set; unset it (it overrides per-task routing)")
    if not any(lv == "FAIL" and n == "env" for lv, n, _ in r.items):
        r.add("OK", "env", "no routing overrides in the environment")

    # 6. config (needed by later checks)
    try:
        cfg = config.load(root)
        r.add("OK", "harness.toml", "parses and validates" if (root / "harness.toml").exists()
              else "not found; using built-in defaults (run harness init)")
        if not (root / "harness.toml").exists():
            r.items[-1] = ("WARN", "harness.toml", r.items[-1][2])
    except config.ConfigError as e:
        r.add("FAIL", "harness.toml", str(e))
        cfg = config.defaults()

    # 3 + 10 + 11. settings
    sp = root / ".claude" / "settings.json"
    settings: dict[str, Any] = {}
    if not sp.exists():
        r.add("FAIL", "settings", ".claude/settings.json missing (run harness init)")
    else:
        try:
            settings = json.loads(sp.read_text(encoding="utf-8"))
        except json.JSONDecodeError as e:
            r.add("FAIL", "settings", f".claude/settings.json is not valid JSON: {e}")
    if settings:
        missing = []
        g = _has_hook(settings, "PreToolUse", "guard-agent", "Agent")
        if not g:
            missing.append("PreToolUse(Agent) guard-agent")
        elif g.get("onFailure") != "block":
            missing.append("guard-agent onFailure=block")
        if not _has_hook(settings, "PreToolUse", "trim-check", "Bash|PowerShell"):
            missing.append("PreToolUse(Bash|PowerShell) trim-check")
        for ev, name in (("SessionStart", "session-start"), ("SubagentStart", "subagent-start"),
                         ("SubagentStop", "subagent-stop"), ("PostToolUse", "record"), ("PreToolUse", "record")):
            if not _has_hook(settings, ev, name):
                missing.append(f"{ev} {name}")
        deny = set(settings.get("permissions", {}).get("deny", []))
        for rule in ("Edit(/README.md)", "Edit(/docs/**)", "Edit(/harness.toml)", "Edit(/.mcp.json)", "Edit(/.claude/**)",
                     "Bash(harness plan approve *)", "PowerShell(harness plan approve *)"):
            if rule not in deny:
                missing.append(f"deny {rule}")
        r.add("FAIL" if missing else "OK", "settings", "missing: " + ", ".join(missing) if missing else "hooks and deny rules present")
        env = settings.get("env", {})
        if env.get("CLAUDE_CODE_MAX_SUBAGENT_SPAWN_DEPTH") != "1":
            r.add("FAIL", "spawn depth", "settings env CLAUDE_CODE_MAX_SUBAGENT_SPAWN_DEPTH must be \"1\"")
        pins_bad = [t for t in ("opus", "sonnet", "haiku")
                    if env.get(f"ANTHROPIC_DEFAULT_{t.upper()}_MODEL") != cfg["models"][t]]
        if pins_bad:
            r.add("FAIL", "model pins", "ANTHROPIC_DEFAULT_*_MODEL missing or differs from [models] for: " + ", ".join(pins_bad))
        elif "Agent(model:fable)" not in deny:
            r.add("FAIL", "model pins", "deny rule Agent(model:fable) missing")
        else:
            r.add("OK", "model pins", ", ".join(cfg["models"][t] for t in ("opus", "sonnet", "haiku")) + "; fable denied")
        sl = settings.get("statusLine", {})
        if "harness statusline" not in str(sl.get("command", "")):
            r.add("FAIL", "status line", "statusLine.command must be `harness statusline`")

    # 4. agents
    ad = root / ".claude" / "agents"
    probs = []
    for name in AGENTS:
        p = ad / f"{name}.md"
        if not p.exists():
            probs.append(f"{name}.md missing")
            continue
        fm = parse_frontmatter(p.read_text(encoding="utf-8"))
        if fm is None:
            probs.append(f"{name}.md has no frontmatter")
            continue
        unknown = set(fm) - KNOWN_FRONTMATTER
        if unknown:
            probs.append(f"{name}.md unknown keys {sorted(unknown)}")
        if name in WORKERS and re.search(r"\bAgent\b", fm.get("tools", "")):
            probs.append(f"{name}.md lists Agent in tools (workers must not dispatch)")
        if name in WORKERS and fm.get("model"):
            probs.append(f"{name}.md sets model (routing passes it per invocation)")
    probs += check_skill(root)
    cannot = [n for n in WORKERS if (ad / f"{n}.md").exists() and not brief.can_fetch(root, n)]
    if cannot:
        r.add("WARN", "agents", f"{', '.join(n + '.md' for n in cannot)}: no {brief.TOOL} in tools, so every dispatch "
                                "carries the whole task card; run `harness init --force` to update the agents")
    r.add("FAIL" if probs else "OK", "agents", "; ".join(probs) if probs else
          f"5 agent definitions valid; {SKILL} skill installed and preloaded by the planner")

    old = outdated_files(root)
    r.add("WARN" if old else "OK", "harness files", f"{', '.join(old)}: not the current template; run `harness init --force` "
          "(old copies are kept as *.bak: put your own additions back from there)" if old else
          "agents, skill and settings match the current templates")

    # 5. MCP
    mp = root / ".mcp.json"
    try:
        mcp = json.loads(mp.read_text(encoding="utf-8")) if mp.exists() else {}
        h = mcp.get("mcpServers", {}).get("harness")
        r.add("OK" if h else "FAIL", "mcp", "harness server registered" if h else ".mcp.json does not register `harness`")
    except json.JSONDecodeError as e:
        r.add("FAIL", "mcp", f".mcp.json invalid: {e}")

    # 7. state dir + DB
    try:
        conn = db.connect(root, cfg)
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        ignored = subprocess.run(["git", "check-ignore", "-q", ".harness/harness.db"], cwd=root,
                                 capture_output=True).returncode == 0
        msg = f"database ok (journal_mode={mode})"
        level = "OK" if mode.lower() == "wal" else "FAIL"
        if not ignored:
            level, msg = ("WARN" if level == "OK" else level), msg + "; .harness/ is not gitignored"
        r.add(level, "state", msg)
        # 9. last event
        last_ev = db.one(conn, "SELECT ts FROM events ORDER BY id DESC LIMIT 1")
        r.add("OK" if last_ev else "WARN", "recorder",
              f"last event {last_ev['ts']}" if last_ev else "no events recorded yet")
        snap = db.one(conn, "SELECT ts FROM usage_snapshots ORDER BY id DESC LIMIT 1")
        if snap:
            age = db.age_s(snap["ts"]) or 0
            r.add("OK" if age <= cfg["budget"]["stale_after_s"] else "WARN", "usage",
                  f"latest usage snapshot {age:.0f}s old")
        else:
            r.add("WARN", "usage", "no usage snapshot yet (status line has not reported rate_limits)")
        conn.close()
    except Exception as e:  # noqa: BLE001
        r.add("FAIL", "state", f"database: {e}")

    # 8. Jev
    if not cfg["jev"]["enabled"]:
        r.add("OK", "jev", "disabled: fallback-only routing")
    elif not os.environ.get(cfg["jev"]["api_key_env"]):
        r.add("WARN", "jev", f"{cfg['jev']['api_key_env']} is not set: fallback routing; tasks do not reach Haiku")
    elif offline:
        r.add("WARN", "jev", "key present; live call skipped (--offline)")
    else:
        from .router.jev_client import JevClient, JevError, build_state

        card = {"title": "Rename a constant", "agent": "implementer",
                "description": "Rename MAX_ITEMS to MAX_ENTRIES in app/config.py and its two usages.",
                "acceptance_criteria": ["No reference to MAX_ITEMS remains", "pytest passes"],
                "files": ["app/config.py"], "depends_on": []}
        try:
            res = JevClient(cfg).ask(build_state(card, 1, None, cfg["jev"]["max_state_chars"],
                                                 cfg["jev"]["min_text_chars"]))
            r.add("OK", "jev", f"answered in {res.latency_ms} ms (complexity {res.signals.complexity:.2f})")
        except JevError as e:
            r.add("FAIL", "jev", f"{e.kind}: {e}")

    # 12. platform
    git = plat.which("git")
    r.add("OK" if git else "FAIL", "git", git or "git not found (install Git for Windows)")
    hx = plat.which("harness")
    r.add("OK" if hx else "FAIL", "harness on PATH", hx or "harness not on PATH (run: uv tool install .)")
    py = sys.version_info
    r.add("OK" if py >= (3, 11) else "FAIL", "python", f"{py.major}.{py.minor}.{py.micro}")

    # 13. owner PIN for dashboard approval (D-125)
    check_owner_pin(r, cfg)
    # 14. owner channel (D-126)
    check_channel(r, cfg, settings, version=v, disabled=mcp_disabled_sources(root))
    # 15. owner card summaries through Ollama (D-128)
    check_summary(r, cfg)
    # 16. task worktrees and plan branches (D-143, D-144)
    check_worktrees(r, root, cfg, settings)
    return r


def check_worktrees(r: Report, root: Path, cfg: dict[str, Any], settings: dict[str, Any]) -> None:
    """INTEGRATION §1.6 item 16."""
    from . import gitops, worktree

    if not worktree.active(cfg):
        r.add("OK", "worktrees", "off (worktree.enabled = false): one writer at a time works in the project folder")
        return
    bad = [f"hook {name}" for ev, name, matcher in (("WorktreeCreate", "worktree-create", None),
                                                    ("PreToolUse", "bind-worktree", brief.TOOL))
           if not _has_hook(settings, ev, name, matcher)]
    deny = set(settings.get("permissions", {}).get("deny", []))
    bad += [f"deny {rule}" for rule in PLAN_END_RULES if rule not in deny]
    if bad:
        r.add("FAIL", "worktrees", f"missing in .claude/settings.json: {', '.join(bad)}; run `harness init --force`, then start "
                                   "Claude Code again")
    t, where = cfg["git"]["timeout_s"], plat.to_posix_rel(cfg["worktree"]["dir"])
    try:
        text = gitops.git(root, t, "--version")
        m = re.search(r"(\d+)\.(\d+)", text)
        if not m or tuple(int(x) for x in m.groups()) < MIN_GIT_VERSION:
            r.add("FAIL", "worktrees", f"need git >= {'.'.join(map(str, MIN_GIT_VERSION))}, found {text.strip()}")
            return
        if gitops.run(root, t, "rev-parse", "--git-dir")[0] != 0:
            r.add("WARN", "worktrees", "this folder is not a git repository yet: a plan can start only from a first commit")
            return
        if not gitops.ignored(root, t, [f"{where}/x"]):  # where it lies is checked with harness.toml
            r.add("FAIL", "worktrees", f"worktree.dir ({where}) is not ignored by git: add `{where.split('/')[0]}/` to .gitignore")
            return
        left = _left_over(root, cfg)
    except gitops.GitError as e:
        r.add("FAIL", "worktrees", str(e))
        return
    if left:
        r.add("WARN", "worktrees", f"these belong to no open plan: {', '.join(left)}. Remove what you do not need with "
                                   "`git worktree remove <folder>` and `git branch -D <branch>`")
    elif not bad:
        r.add("OK", "worktrees", f"git {m.group(0)}; each writer works in its own folder under {where}")


def _left_over(root: Path, cfg: dict[str, Any]) -> list[str]:
    """Task branches of plans that are not open, and worktrees of no task of an open plan."""
    from . import gitops, worktree

    t = cfg["git"]["timeout_s"]
    conn = db.connect(root, cfg)
    try:
        # a plan without a row has not started: it has no branches either
        plans = {x["plan_id"] for x in db.rows(conn, "SELECT plan_id FROM plan_branches WHERE closed_at IS NULL")}
        known = {Path(x["worktree"]) for x in db.rows(
            conn, "SELECT plan_id, worktree FROM task_branches WHERE worktree IS NOT NULL") if x["plan_id"] in plans}
    finally:
        conn.close()
    branches = gitops.git(root, t, "for-each-ref", "--format=%(refname:short)", "refs/heads/task/").split()
    out = [b for b in branches if b.split("/")[1] not in plans]
    return out + [w.as_posix() for w in worktree.folders(root, cfg) if w not in known]


def check_summary(r: Report, cfg: dict[str, Any], models: Callable[[dict[str, Any]], list[str] | None] | None = None
                  ) -> None:
    """INTEGRATION §1.6 item 15. `models` is the `/api/tags` lookup (tests pass a fake)."""
    s = cfg.get("summary", {})
    if not s.get("enabled"):
        r.add("OK", "card summaries", "off (summary.enabled = false): the dashboard shows the English cards")
        return
    if not config.is_loopback_url(s.get("endpoint")):
        r.add("FAIL", "card summaries", f"summary.endpoint {s.get('endpoint')!r} is not a loopback address: card "
                                        "text must stay on this machine (D-128)")
        return
    from .dashboard import summary

    if s.get("provider") in summary.SERVICES:
        g, name = s[s["provider"]], summary.SERVICES[s["provider"]]
        if summary.online_key(cfg, s["provider"]):
            r.add("OK", "card summaries", f"{name} {g['model']} ({g['api_key_env']} is set; not called here, to save quota); "
                                          f"{s['model']} in Ollama takes over when {name} cannot answer")
            return
        no_key = f" ({g['api_key_env']} is not set, so {name} is not used: setx {g['api_key_env']} <key>)"
    else:
        no_key = ""
    names = (models or summary.ollama_models)(cfg)
    fix = ("start Ollama, or fix `summary.model` with the name from `ollama list`; the dashboard shows English "
           "cards meanwhile")
    if names is None:
        r.add("WARN", "card summaries", f"Ollama does not answer at {s['endpoint']}: {fix}{no_key}")
    elif not summary.model_present(s["model"], names):
        r.add("WARN", "card summaries", f"model {s['model']!r} is not in Ollama ({', '.join(names) or 'no models'}): "
                                        f"{fix}{no_key}")
    else:
        r.add("OK", "card summaries", f"Ollama answers at {s['endpoint']} with {s['model']}{no_key}")



SERVER = "harness"  # the name of the harness server in .mcp.json


def _vstr(v: tuple[int, ...]) -> str:
    return ".".join(map(str, v))


def claude_config_files(root: Path) -> list[tuple[str, Path]]:
    """Files where Claude Code may store the project's `.mcp.json` server choices, with a label for messages.

    Verified on 2.1.337 (M7.1): the "New MCP server found" dialog writes `enabledMcpjsonServers` or
    `disabledMcpjsonServers` to the project's `.claude/settings.local.json`; `claude mcp reset-project-choices` empties
    it. The same keys exist in the user settings and per project in `~/.claude.json` (older releases)."""
    cfg_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    user_dir = Path(cfg_dir) if cfg_dir else Path.home() / ".claude"
    global_file = Path(cfg_dir) / ".claude.json" if cfg_dir else Path.home() / ".claude.json"
    return [(".claude/settings.local.json", root / ".claude" / "settings.local.json"),
            (".claude/settings.json", root / ".claude" / "settings.json"),
            ("user settings", user_dir / "settings.json"),
            ("~/.claude.json (this project)", global_file)]


def _project_entry(data: dict[str, Any], root: Path) -> dict[str, Any]:
    """This project's entry in ~/.claude.json `projects` (keys are absolute paths with either slash)."""
    want = str(root.resolve()).replace("\\", "/").rstrip("/").lower()
    for key, entry in (data.get("projects") or {}).items():
        if str(key).replace("\\", "/").rstrip("/").lower() == want and isinstance(entry, dict):
            return entry
    return {}


def mcp_disabled_sources(root: Path, files: list[tuple[str, Path]] | None = None) -> list[str]:
    """Labels of the Claude Code config files that disable the harness server for this project (D-127).

    Only the two server-choice keys are read; nothing else from these files is kept or printed."""
    out = []
    for label, path in files if files is not None else claude_config_files(root):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        if label.startswith("~/.claude.json"):
            data = _project_entry(data, root)
        if SERVER in (data.get("disabledMcpjsonServers") or []):
            out.append(label)
    return out


def check_channel(r: Report, cfg: dict[str, Any], settings: dict[str, Any],
                  env_value: Callable[[str], str | None] = user_env_value, *,
                  version: tuple[int, ...] | None = None, disabled: list[str] | None = None) -> None:
    """INTEGRATION §1.6 item 14: settings for the owner channel, the harness server not disabled for the project,
    the Claude Code version the channel was verified on, and no HARNESS_CHANNEL in the user environment."""
    from . import channel

    if not cfg.get("channel", {}).get("enabled"):
        r.add("OK", "owner channel", "off (channel.enabled = false): owner decisions reach Claude Code through "
                                     "get_status and the terminal")
        return
    missing = []
    if (settings.get("env") or {}).get("MCP_PROTOCOL_NEGOTIATION") != "legacy":
        missing.append("env MCP_PROTOCOL_NEGOTIATION=legacy")
    if not _has_hook(settings, "Notification", "record"):
        missing.append("Notification hook (harness hook record)")
    if missing:
        r.add("FAIL", "owner channel", ".claude/settings.json lacks " + ", ".join(missing) + " (run harness init "
                                       "in a fresh copy, or add them as in the template)")
    else:
        r.add("OK", "owner channel", "settings ready (legacy MCP negotiation, Notification hook)")
    if disabled:
        r.add("FAIL", "owner channel", f"the {SERVER} MCP server is disabled for this project (\"Continue without "
                                       f"using this MCP server\", stored in {', '.join(disabled)}): no harness tools "
                                       "and no channel. Fix: run `claude mcp reset-project-choices` in the project "
                                       "folder (or remove harness from disabledMcpjsonServers there)")
    if version and version < MIN_CLAUDE_CODE_VERSION_CHANNEL:
        r.add("WARN", "owner channel", f"Claude Code {_vstr(version)} is older than "
                                       f"{_vstr(MIN_CLAUDE_CODE_VERSION_CHANNEL)}, the version the channel was last "
                                       "verified on: dashboard decisions may not wake the orchestrator; they still "
                                       "arrive through get_status (update Claude Code, or set channel.enabled = false)")
    if env_value(channel.ENV):
        r.add("WARN", "owner channel", f"{channel.ENV} is set in the user environment: every Claude Code session in "
                                       "this project would receive owner messages; remove it (harness up sets it "
                                       "for its own session)")
    r.add("INFO", "owner channel", "owner messages reach Claude Code only in sessions started with `harness up`")


def check_owner_pin(r: Report, cfg: dict[str, Any]) -> None:
    from . import pin

    if not cfg.get("plan", {}).get("dashboard_approval"):
        r.add("OK", "owner PIN", "dashboard approval off (plan.dashboard_approval = false); approve with the CLI")
    elif pin.exists():
        r.add("OK", "owner PIN", f"set ({pin.path()})")
    else:
        r.add("WARN", "owner PIN", "no owner PIN: set one with `harness dashboard --set-pin`; "
                                   "approval works from the CLI meanwhile")
