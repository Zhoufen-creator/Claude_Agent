"""`harness` command line (FR-CLI-1..4)."""

from __future__ import annotations

import argparse
import json
import sys
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import config
from .hooks import HOOKS


def _root(args: argparse.Namespace) -> Path:
    return Path(args.project).resolve() if getattr(args, "project", None) else config.find_root()


def _interactive() -> bool:
    try:
        return sys.stdin.isatty() and sys.stdout.isatty()
    except (AttributeError, ValueError):
        return False


# ---------------------------------------------------------------- plan


def cmd_plan_show(args: argparse.Namespace) -> int:
    from . import db
    from . import plan as planmod

    root = _root(args)
    conn = db.connect(root, config.load(root))
    pid = args.plan_id or planmod.current_plan_id(conn)
    if not pid:
        print("no plan yet")
        return 1
    rev = planmod.get_revision(conn, pid, args.revision)
    if rev is None:
        print(f"unknown plan/revision {pid} {args.revision or ''}")
        return 1
    p = json.loads(rev["plan_json"])
    print(f"Plan {pid} revision {rev['revision']} — {rev['status']}")
    if rev["reject_reason"]:
        print(f"Rejected: {rev['reject_reason']}")
    print(f"Goal: {p['goal']}")
    if p.get("milestone"):
        print(f"Milestone: {p['milestone']}")
    print(f"Source docs: {', '.join(p['source_docs'])}\n")
    for t in p["tasks"]:
        print(f"{t['id']}  {t['title']}  [{t['agent']}, review={t.get('review', 'auto')}]"
              + (f"  depends on {', '.join(t['depends_on'])}" if t["depends_on"] else ""))
        for c in t["acceptance_criteria"]:
            print(f"    - {c}")
        if t["checks"]:
            print(f"    checks: {'; '.join(t['checks'])}")
        if t["files"]:
            print(f"    files: {', '.join(t['files'])}")
    appr = planmod.approved_revision(conn, pid)
    base = None
    if appr and appr["revision"] != rev["revision"]:
        base = json.loads(appr["plan_json"])
        print(f"\nDiff against approved revision {appr['revision']}:")
    elif not appr:
        print("\nDiff:")
    if base is not None or not appr:
        for line in planmod.diff(base, p):
            print(f"  {line}")
    if rev["status"] == planmod.PROPOSED:
        print(f"\nTo approve: harness plan approve {pid}\nTo reject:  harness plan reject {pid} --reason \"...\"")
    return 0


def _confirm(plan_id: str, verb: str) -> bool:
    if not _interactive():
        print(f"refused: `harness plan {verb}` needs an interactive terminal (the owner types the confirmation). "
              "Agents cannot decide about plans.", file=sys.stderr)
        return False
    typed = input(f"Type the plan id ({plan_id}) to {verb}: ").strip()
    if typed != plan_id:
        print("confirmation did not match; nothing changed", file=sys.stderr)
        return False
    return True


def cmd_plan_approve(args: argparse.Namespace) -> int:
    from . import db
    from . import plan as planmod

    if not _confirm(args.plan_id, "approve"):
        return 2
    root = _root(args)
    conn = db.connect(root, config.load(root))
    try:
        out = planmod.approve(conn, root, args.plan_id)
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(f"approved {out['plan_id']} revision {out['revision']}; the orchestrator is told through owner message "
          f"{out['message_id']} (D-127)")
    return 0


def cmd_plan_reject(args: argparse.Namespace) -> int:
    from . import db
    from . import plan as planmod

    if not _confirm(args.plan_id, "reject"):
        return 2
    root = _root(args)
    conn = db.connect(root, config.load(root))
    try:
        out = planmod.reject(conn, root, args.plan_id, args.reason)
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(f"rejected {out['plan_id']} revision {out['revision']}: {out['reason']}")
    print(f"the orchestrator is told through owner message {out['message_id']} (D-127)")
    return 0


def cmd_plan_merge(args: argparse.Namespace) -> int:
    return _end_plan(args, "merge")


def cmd_plan_leave(args: argparse.Namespace) -> int:
    return _end_plan(args, "leave")


def _end_plan(args: argparse.Namespace, verb: str) -> int:
    """Owner only: merge a finished plan into its base branch, or go back to the base branch without merging."""
    from . import db, finish

    if not _confirm(args.plan_id, verb):
        return 2
    root = _root(args)
    cfg = config.load(root)
    conn = db.connect(root, cfg)
    try:
        ok, msg = (finish.merge(conn, root, cfg, args.plan_id, progress=print) if verb == "merge"
                   else finish.leave(conn, root, cfg, args.plan_id))
    finally:
        conn.close()
    print(msg if ok else f"error: {msg}", file=sys.stdout if ok else sys.stderr)
    return 0 if ok else 1


def cmd_usage_allow(args: argparse.Namespace) -> int:
    """Owner only: let dispatches go on past the usage stops reached now, until each window resets."""
    from . import db, status

    if not _interactive():
        print("refused: `harness usage allow` needs an interactive terminal (the owner types the confirmation). "
              "Agents cannot lift usage limits.", file=sys.stderr)
        return 2
    root = _root(args)
    cfg = config.load(root)
    conn = db.connect(root, cfg)
    try:
        over = status.windows_over(conn, cfg)
        if not over:
            print("no usage limit is reached right now; nothing to allow")
            return 0
        names = " and ".join(status.WINDOW_LABELS[w] for w in over)
        if input(f"Type 'continue' to go on past the {names} limit until it resets: ").strip() != "continue":
            print("confirmation did not match; nothing changed", file=sys.stderr)
            return 2
        with db.tx(conn):
            allowed = status.allow_over_limits(conn, cfg)
    finally:
        conn.close()
    if not allowed:
        print("the usage data has no reset time for that window, so it cannot be allowed", file=sys.stderr)
        return 1
    print(f"allowed past the {' and '.join(status.WINDOW_LABELS[w] for w in allowed)} limit until it resets; tell the orchestrator to continue")
    return 0


# ---------------------------------------------------------------- status / route


def cmd_status(args: argparse.Namespace) -> int:
    from . import db, status

    root = _root(args)
    cfg = config.load(root)
    conn = db.connect(root, cfg)
    s = status.get_status(conn, cfg, verbose=False)
    if args.json:
        print(json.dumps(s, indent=2, default=str))
        return 0
    if not s.get("plan"):
        print(s.get("message"))
    else:
        p = s["plan"]
        total = sum(s["counts"].values())
        print(f"Plan {p['plan_id']} r{p['revision']} ({p['status']}) — {p['goal']}")
        print(f"Progress: {s['counts'].get('done', 0)}/{total} done · " +
              ", ".join(f"{k} {v}" for k, v in sorted(s["counts"].items())))
        if s["finished_plan"]:
            print(s["finished_plan"])
        for t in s["tasks"]:
            d = t["last_decision"] or {}
            print(f"  {t['id']} {t['status']:<17} a{t['attempt']} {t['agent']:<11} "
                  f"{d.get('model', '-')}/{d.get('effort', '-')} ({d.get('source', '-')})  {t['title']}")
    b = s["budget"]
    print(f"Budget: 5h {b['five_hour_pct']}% · weekly {b['weekly_pct']}% · plan share {b['plan_weekly_share']} · "
          f"tokens {b['used_tokens']:,}/{b['cap']:,}" + (" · stale usage data" if b["stale"] else ""))
    if b["stop"]:
        print(f"STOP: {b['stop']}")
    for a in s.get("alerts", [])[:5]:
        print(f"Alert [{a['level']}] {a['kind']}: {a['message']}")
    return 0


def cmd_route(args: argparse.Namespace) -> int:
    from . import service
    from .router import policy

    if not args.dry_run:
        print("only --dry-run is supported from the CLI; the orchestrator routes with the route_task MCP tool",
              file=sys.stderr)
        return 2
    root = _root(args)
    cfg = config.load(root)
    data = json.loads(Path(args.card).read_text(encoding="utf-8"))
    cards = data if isinstance(data, list) else [data]
    for card in cards:
        ov = None
        if args.override:
            m, e, reason = args.override.split(":", 2)
            ov = policy.Override(m, e, reason)
        d, source, answers, latency, usage, jev_err = service.compute_work_decision(
            cfg, card, args.attempt, None, ov)
        print(json.dumps({"task": card.get("id") or card.get("title"), "source": source, "jev_latency_ms": latency,
                          "jev": answers, "decision": d.as_dict(), "jev_usage": usage}, indent=2, default=str))
    return 0


# ---------------------------------------------------------------- init


INIT_FILES = {
    ".claude/settings.json": "settings.json",
    ".mcp.json": "mcp.json",
    "harness.toml": "harness.toml",
    ".claude/agents/orchestrator.md": "agents/orchestrator.md",
    ".claude/agents/planner.md": "agents/planner.md",
    ".claude/agents/implementer.md": "agents/implementer.md",
    ".claude/agents/tester.md": "agents/tester.md",
    ".claude/agents/reviewer.md": "agents/reviewer.md",
    ".claude/skills/task-card/SKILL.md": "skills/task-card/SKILL.md",  # D-123
}


def _force_write(p: Path, dest: str, text: str, old: str) -> list[str]:
    """Overwrite with the template, saving the old file as `<name>.bak`; harness.toml keeps its own values."""
    msgs = []
    if dest == config.CONFIG_NAME:
        from . import toml_sync

        try:
            text, kept, dropped, moved = toml_sync.rebase(old, text)
        except (ValueError, KeyError, TypeError, tomllib.TOMLDecodeError) as e:
            msgs.append(f"could not carry over harness.toml values ({e}); set them again from {dest}.bak")
            kept, dropped, moved = [], [], []
        if kept:
            msgs.append(f"  kept project values: {', '.join(kept)}")
        if moved:
            new = tomllib.loads(text)
            msgs.append("  old defaults replaced by the new ones: " + ", ".join(
                f"{n} = {new[n.rpartition('.')[0]][n.rpartition('.')[2]]}" for n in moved))
        if dropped:
            msgs.append(f"  dropped keys the template no longer has: {', '.join(dropped)}")
        if text == old:
            return [f"unchanged {dest}"]
    p.with_name(p.name + ".bak").write_text(old, encoding="utf-8")
    p.write_text(text, encoding="utf-8")
    return [f"updated {dest} (old copy in {dest}.bak)", *msgs]


def init_project(target: Path, force: bool = False) -> list[str]:
    """Install templates. Without force an existing different file is kept and the template goes to
    `<name>.harness-suggested`; with force it is overwritten (old copy in `<name>.bak`)."""
    from . import db

    msgs = []
    for dest, tpl in INIT_FILES.items():
        text = config.template_text(tpl)
        p = target / dest
        p.parent.mkdir(parents=True, exist_ok=True)
        if not p.exists():
            p.write_text(text, encoding="utf-8")
            msgs.append(f"created {dest}")
        elif (old := p.read_text(encoding="utf-8")) == text:
            msgs.append(f"unchanged {dest}")
        elif force:
            msgs.extend(_force_write(p, dest, text, old))
            stale = p.with_name(p.name + ".harness-suggested")
            if stale.exists():
                stale.unlink()
        else:
            s = p.with_name(p.name + ".harness-suggested")
            s.write_text(text, encoding="utf-8")
            msgs.append(f"kept {dest}; wrote {dest}.harness-suggested to compare")
    gi = target / ".gitignore"
    lines = gi.read_text(encoding="utf-8").splitlines() if gi.exists() else []
    if not any(ln.strip() in (".harness/", ".harness", "/.harness/") for ln in lines):
        with gi.open("a", encoding="utf-8") as fh:
            if lines and lines[-1].strip():
                fh.write("\n")
            fh.write(".harness/\n")
        msgs.append("added .harness/ to .gitignore")
    (target / "reports").mkdir(exist_ok=True)
    cfg = config.load(target)
    db.connect(target, cfg).close()
    msgs.append("initialised .harness/harness.db")
    from . import registry

    if registry.try_register(target, cfg) is not None:
        msgs.append("registered in the all-projects dashboard")
    return msgs


def cmd_init(args: argparse.Namespace) -> int:
    target = Path(args.path).resolve()
    if not target.is_dir():
        print(f"not a directory: {target}", file=sys.stderr)
        return 1
    for m in init_project(target, force=args.force):
        print(m)
    print("\nNext: harness doctor   (then start the orchestrator with: claude --agent orchestrator)")
    return 0


# ---------------------------------------------------------------- misc


def cmd_doctor(args: argparse.Namespace) -> int:
    from . import doctor

    rep = doctor.run(_root(args), offline=args.offline)
    print(rep.render())
    return 1 if rep.failed else 0


def cmd_hook(args: argparse.Namespace) -> int:
    from .hooks import run

    return run(args.name)


def cmd_trim(args: argparse.Namespace) -> int:
    """Run a command without a shell; print only the last `-n` lines of its combined output; keep its exit code
    (D-129, ARCHITECTURE §8.5). The `trim-check` hook writes these calls for writer subagents."""
    import shutil
    import subprocess

    from . import checks

    command = list(args.command)
    if command and command[0] == "--":  # Windows PowerShell may drop or keep the separator
        command = command[1:]
    if not command:
        print("usage: harness trim -n N -- <command> [args...]", file=sys.stderr)
        return 2
    exe = shutil.which(command[0]) or command[0]
    # in a task's worktree the worker's own test runs must import that folder's code, as the harness's runs do
    root = config.find_root()
    work = config.work_folder(Path.cwd(), root)
    try:
        proc = subprocess.run([exe, *command[1:]], shell=False, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              stdin=subprocess.DEVNULL, env=checks.import_env(work) if work != root else None)
    except OSError as e:
        print(f"harness trim: could not run {command[0]}: {e}", file=sys.stderr)
        return 127
    out = proc.stdout.decode("utf-8", errors="replace")
    text = checks.tail(out, args.lines) if args.lines > 0 else ""
    if text:
        print(text)
    return proc.returncode


def cmd_check(args: argparse.Namespace) -> int:
    """Run a task card's checks as the subagent-stop hook will. A pass is kept, so the hook (and a reviewer) does not
    run the check again while no file changes."""
    from . import checks, db, landing, status, worktree
    from . import plan as planmod

    root = _root(args)
    cfg = config.load(root)
    conn = db.connect(root, cfg)
    try:
        pid = planmod.current_plan_id(conn)
        t = status.task(conn, pid, args.task_id) if pid else None
        if t is None:
            print(f"{args.task_id} is not a task of the current plan", file=sys.stderr)
            return 2
        assert pid
        card = json.loads(t["card_json"])
        run = db.one(conn, "SELECT * FROM runs WHERE plan_id=? AND task_id=? AND role='merge' AND ended_at IS NULL"
                           " ORDER BY id DESC LIMIT 1", (pid, args.task_id))
        cmds = landing.commands(conn, root, cfg, run, card) if run else list(card.get("checks") or [])
        if not cmds:
            print(f"{args.task_id} has no checks on its card")
            return 0
        # the task's own worktree, also when the command was typed in another folder
        work = worktree.folder(conn, root, pid, args.task_id) or config.work_folder(Path.cwd(), root)
        results = checks.run_task_checks(root, cfg, cmds, conn, fresh=args.fresh, work=work)
    finally:
        conn.close()
    for r in results:
        how = "no file changed since it passed" if r.details.get("reused") else f"{r.duration_s:.0f} s"
        print(f"{'PASS' if r.passed else 'FAIL'} {r.name} ({how})")
        if not r.passed:
            print(checks.tail(r.output, cfg["checks"]["worker_output_lines"]))
    return 0 if all(r.passed for r in results) else 1


def cmd_statusline(args: argparse.Namespace) -> int:
    from .statusline import main

    return main()


def cmd_mcp(args: argparse.Namespace) -> int:
    from .mcp_server import main

    return main(args.project)


def cmd_dashboard(args: argparse.Namespace) -> int:
    from . import registry
    from .dashboard.app import serve

    root = _root(args)
    if args.down or args.set_pin:
        others = [f for f, on in (("--down", args.down), ("--set-pin", args.set_pin), ("--port", args.port is not None),
                                  ("--no-browser", args.no_browser), ("--foreground", args.foreground)) if on]
        if len(others) > 1:
            print(f"error: {' and '.join(others)} cannot be combined; --down and --set-pin run alone", file=sys.stderr)
            return 2
    cfg = config.load(root)
    if args.down:
        from .launcher import stop_dashboard

        return stop_dashboard(cfg, force=args.force)
    if args.set_pin:
        return set_pin(cfg)
    if args.port:
        cfg["dashboard"]["port"] = args.port
    if not args.foreground:
        from .launcher import open_dashboard

        return open_dashboard(root, cfg, browser=not args.no_browser)
    if (root / config.CONFIG_NAME).is_file():
        registry.try_register(root, cfg)
    serve(cfg)
    return 0


def set_pin(cfg: dict[str, Any], ask: Callable[[str], str] | None = None) -> int:
    """`harness dashboard --set-pin` (D-125): interactive terminal only; current PIN first, then the new one twice."""
    from . import pin

    if not _interactive():
        print("refused: `harness dashboard --set-pin` needs an interactive terminal (the owner types the PIN). "
              "Agents cannot set the owner PIN.", file=sys.stderr)
        return 2
    if ask is None:
        import getpass

        ask = getpass.getpass
    if pin.exists() and not pin.matches(ask("Current owner PIN: ")):
        print("the current PIN did not match; nothing changed", file=sys.stderr)
        return 1
    new = ask(f"New owner PIN (at least {cfg['plan']['pin_min_chars']} characters): ")
    if new != ask("Repeat the new PIN: "):
        print("the two PINs differ; nothing changed", file=sys.stderr)
        return 1
    try:
        pin.set_pin(new, cfg)
    except ValueError as e:
        print(f"error: {e}; nothing changed", file=sys.stderr)
        return 1
    print(f"owner PIN saved as a salted hash in {pin.path()}")
    return 0


def cmd_up(args: argparse.Namespace) -> int:
    from .launcher import up

    return up(_root(args), init=init_project, claude=not args.no_claude)


def cmd_projects(args: argparse.Namespace) -> int:
    from . import registry

    cfg = config.load(_root(args))
    action = args.action or "list"
    if action == "add":
        target = Path(args.ref or ".").resolve()
        if not (target / config.CONFIG_NAME).is_file():
            print(f"{target} has no harness.toml; run harness init there first", file=sys.stderr)
            return 1
        print(f"registered #{registry.register(target, cfg)} {target}")
        return 0
    if action == "remove":
        if not args.ref:
            print("usage: harness projects remove <id|path>", file=sys.stderr)
            return 1
        hit = registry.find(args.ref, cfg)
        if hit is None:
            print(f"no registered project matches {args.ref}", file=sys.stderr)
            return 1
        registry.remove(hit["id"], cfg)
        print(f"removed #{hit['id']} {hit['root']} from the list (its files are untouched)")
        return 0
    items = registry.projects(cfg)
    if not items:
        print(f"no projects registered ({registry.path()})")
    for it in items:
        missing = "" if Path(it["root"]).is_dir() else "  [folder not found]"
        print(f"#{it['id']:<3} {it['name']:<24} {it['root']}{missing}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="harness", description="Claude Code Harness")
    p.add_argument("--project", help="project root (default: nearest directory with harness.toml)")
    sub = p.add_subparsers(dest="cmd", required=True)

    d = sub.add_parser("doctor", help="check prerequisites")
    d.add_argument("--offline", action="store_true", help="skip the live Jev call")
    d.set_defaults(fn=cmd_doctor)

    h = sub.add_parser("hook", help="hook entrypoint (used by .claude/settings.json)")
    h.add_argument("name", choices=HOOKS)
    h.set_defaults(fn=cmd_hook)

    tr = sub.add_parser("trim", help="run a check command and print only the last lines of its output (D-129)")
    tr.add_argument("-n", "--lines", type=int, required=True, help="lines to keep (checks.worker_output_lines)")
    tr.add_argument("command", nargs=argparse.REMAINDER, help="-- <command> [args...]")
    tr.set_defaults(fn=cmd_trim)

    ck = sub.add_parser("check", help="run a task card's checks; a pass counts for the harness until a file changes")
    ck.add_argument("task_id")
    ck.add_argument("--fresh", action="store_true", help="run them even if they passed on the same files")
    ck.set_defaults(fn=cmd_check)

    sub.add_parser("statusline", help="status line command").set_defaults(fn=cmd_statusline)
    sub.add_parser("mcp", help="run the MCP server on stdio").set_defaults(fn=cmd_mcp)

    u = sub.add_parser("up", help="init if needed, doctor, background dashboard (no browser), then the orchestrator")
    u.add_argument("--no-claude", action="store_true", help="stop after starting the dashboard")
    u.set_defaults(fn=cmd_up)


    pj = sub.add_parser("projects", help="list, add or remove projects shown on the all-projects dashboard")
    pj.add_argument("action", nargs="?", choices=["list", "add", "remove"])
    pj.add_argument("ref", nargs="?", help="add: project path (default .); remove: id or path")
    pj.set_defaults(fn=cmd_projects)

    db_ = sub.add_parser("dashboard", help="open the all-projects dashboard (starts it in the background if needed)")
    db_.add_argument("--port", type=int)
    db_.add_argument("--no-browser", action="store_true", help="start it but do not open a browser")
    db_.add_argument("--foreground", action="store_true", help="serve in this terminal instead (Ctrl+C stops)")
    db_.add_argument("--down", action="store_true", help="stop the background dashboard")
    db_.add_argument("--force", action="store_true", help="with --down: stop it even while its terminals are open")
    db_.add_argument("--set-pin", action="store_true", help="set or change the owner PIN for dashboard approval")
    db_.set_defaults(fn=cmd_dashboard)

    s = sub.add_parser("status", help="plan progress")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_status)

    pl = sub.add_parser("plan", help="show, approve, reject, merge or leave plans (owner only)")
    psub = pl.add_subparsers(dest="plan_cmd", required=True)
    ps = psub.add_parser("show")
    ps.add_argument("plan_id", nargs="?")
    ps.add_argument("--revision", type=int)
    ps.set_defaults(fn=cmd_plan_show)
    pa = psub.add_parser("approve")
    pa.add_argument("plan_id")
    pa.set_defaults(fn=cmd_plan_approve)
    pr = psub.add_parser("reject")
    pr.add_argument("plan_id")
    pr.add_argument("--reason", required=True)
    pr.set_defaults(fn=cmd_plan_reject)

    pm = psub.add_parser("merge", help="merge a finished plan into its base branch (nothing is pushed)")
    pm.add_argument("plan_id")
    pm.set_defaults(fn=cmd_plan_merge)
    pl_ = psub.add_parser("leave", help="go back to the base branch without merging; the plan branch stays")
    pl_.add_argument("plan_id")
    pl_.set_defaults(fn=cmd_plan_leave)

    us = sub.add_parser("usage", help="usage limits (owner only)")
    usub = us.add_subparsers(dest="usage_cmd", required=True)
    usub.add_parser("allow", help="go on past the usage limits reached now, until each window resets").set_defaults(
        fn=cmd_usage_allow)

    r = sub.add_parser("route", help="show the routing decision for a task card")
    r.add_argument("--dry-run", action="store_true")
    r.add_argument("card", help="JSON file with one task card or a list of cards")
    r.add_argument("--attempt", type=int, default=1)
    r.add_argument("--override", help="model:effort:reason")
    r.set_defaults(fn=cmd_route)

    i = sub.add_parser("init", help="install harness files into a repo")
    i.add_argument("path", nargs="?", default=".")
    i.add_argument("--force", action="store_true",
                   help="overwrite harness files with the current templates (old copies in *.bak); "
                        "harness.toml keeps the project's own values")
    i.set_defaults(fn=cmd_init)
    return p


def _utf8_stdio() -> None:
    """Windows consoles default to a legacy code page; the status line and reports use · and →."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
        except (AttributeError, ValueError):
            pass


def main(argv: list[str] | None = None) -> int:
    _utf8_stdio()
    args = build_parser().parse_args(argv)
    try:
        return int(args.fn(args) or 0)
    except config.ConfigError as e:
        print(f"harness.toml error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
