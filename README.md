# Claude Code Harness

Run Claude Code from your project docs. The harness plans the work, sends each task to the cheapest Claude model that can handle it, checks and reviews the result, and shows progress for all your projects on a local dashboard.

```
docs ─▶ planner (Opus) ─▶ plan ─▶ you approve ─▶ orchestrator ─▶ subagents (Haiku / Sonnet / Opus)
                                                                     │
                                                        checks + reviewer ─▶ accept / retry / refine
                                                                     │
                                              every step recorded in SQLite ─▶ dashboard (127.0.0.1)
```

## Features

- **Plans from docs.** An Opus planner reads your docs and proposes a task list with acceptance criteria. Nothing runs until you approve it.
- **Per-task model routing.** Each task gets a model and effort level from its complexity and risk: Haiku, Sonnet or Opus, never Fable. Retries step up to a stronger model.
- **Enforced by hooks.** Claude Code hooks block dispatches that skip routing, ignore task dependencies, exceed the budget or touch protected files.
- **Checks and review.** Each task's checks run when its subagent finishes, and failures go back for a fix round. A reviewer judges every acceptance criterion.
- **Budget aware.** It reads the Claude Pro 5-hour and weekly usage from the status line and pauses new work before you hit the limits.
- **One dashboard for every project.** Shows a task board per project, task details with attempts and review results, an activity history, and per-model stats.

## Requirements

- Windows 11 (primary platform) with [Git for Windows](https://git-scm.com/download/win)
- [Claude Code](https://docs.claude.com/en/docs/claude-code) 2.1.292 or newer, signed in with a Claude subscription
- [uv](https://docs.astral.sh/uv/) (it installs Python 3.11+ for you)
- Optional: a TypeSafe API key for Jev-based routing. Without it, routing uses a built-in default table.

## Installation

```powershell
git clone https://github.com/Zhoufen-creator/Claude_Agent.git
cd Claude_Agent
uv tool install --editable .        # puts `harness` on PATH
harness --help
```

To enable Jev routing, set the key, then open a new terminal and set `[jev] enabled = true` in the project's `harness.toml`:

```powershell
setx TYPESAFE_API_KEY "<your key>"
```

## Quick start

From the root of the project you want to build (a git repository with a `README.md` and `docs/`):

```powershell
harness up
```

This one command:

1. installs the harness files if they are missing (`.claude/` agents and hooks, `.mcp.json`, `harness.toml`);
2. runs `harness doctor` and stops if anything fails;
3. starts the dashboard in the background (it prints the URL; `harness dashboard` opens it in Edge);
4. starts Claude Code as the orchestrator in this terminal.

Ask the orchestrator to plan from the docs. Review and approve the plan on the dashboard's **Approval** page: log in once with your owner PIN (set it with `harness dashboard --set-pin`), and the login lasts until you log out, it times out, or the dashboard restarts. Or approve in another terminal:

```powershell
harness plan show
harness plan approve <plan_id>
```

If the terminal closes or the machine shuts down mid-task, run `harness up` again: the orchestrator resets the interrupted task and continues the plan.

The orchestrator then works through the tasks. Follow along on the dashboard at <http://127.0.0.1:8765>.

## Commands

| Command | What it does |
|---|---|
| `harness up` | Init if needed, doctor, start the dashboard in the background (no browser), start the orchestrator. `--no-claude` |
| `harness dashboard` | Open the dashboard from any folder; starts it in the background if needed. `--no-browser`, `--foreground`, `--port` |
| `harness dashboard --down` | Stop the background dashboard |
| `harness dashboard --set-pin` | Set or change the owner PIN for approving plans on the dashboard |
| `harness projects [add <path> \| remove <id>]` | List the projects shown on the dashboard, or add or remove one (removing never deletes files) |
| `harness init [path]` | Install the harness files into a repository (never overwrites your files) |
| `harness doctor [--offline]` | Check Claude Code, hooks, agents, MCP server, config and Jev access |
| `harness plan show \| approve <id> \| reject <id> --reason "…"` | Review the proposed plan from the terminal (owner only) |
| `harness status [--json]` | Plan progress in the terminal |
| `harness route --dry-run <card.json>` | Show which model and effort a task card would get, and why |

`harness hook`, `harness statusline` and `harness mcp` are called by Claude Code itself; you do not run them.

## Configuration

Each project has its own `harness.toml`. Missing keys fall back to the defaults in [`harness/templates/harness.toml`](harness/templates/harness.toml), which documents every key. The most useful ones:

| Key | Default | Meaning |
|---|---|---|
| `jev.enabled` | `false` | Use Jev for routing; otherwise use the default table |
| `budget.five_hour_stop` / `budget.weekly_stop` | `85` / `80` | Pause new work at this Pro usage percentage |
| `routing.max_attempts` | `3` | Attempts per task before it needs refinement |
| `dashboard.port` | `8765` | Dashboard port (it only listens on 127.0.0.1) |
| `dashboard.browser` | `"edge"` | Browser `harness dashboard` opens: `edge`, `default` or `none` |
| `plan.dashboard_approval` | `true` | Allow approving plans on the dashboard after an owner PIN login |
| `plan.session_idle_s` / `plan.session_max_s` | `14400` / `43200` | Dashboard login ends after 4 h unused or 12 h in total |

Runtime state lives in `.harness/` inside each project, which `harness init` adds to `.gitignore`. The list of projects shown on the dashboard and the owner PIN (as a salted hash) are kept in `%LOCALAPPDATA%\cc-harness\`.

## Development

```powershell
uv venv .venv
uv pip install -e ".[dev]"
.venv\Scripts\python -m pytest -q
.venv\Scripts\ruff check harness tests
.venv\Scripts\mypy harness
```

Layout:

```
harness/            the Python package
  cli.py            `harness` command
  hooks/            Claude Code hook handlers (guard, recorder, correlation, checks)
  router/           routing policy, default table, Jev client
  dashboard/        FastAPI + Jinja2 + HTMX dashboard
  templates/        files installed by `harness init`
schemas/            plan JSON schema
fixtures/           sample project and recorded hook payloads for tests
tests/
```
