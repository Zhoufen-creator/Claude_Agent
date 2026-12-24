"""Harness MCP server over stdio (INTEGRATION §3). Tools appear in Claude Code as mcp__harness__<tool>.

The project root is the server's working directory (spike S5: Claude Code starts project MCP servers in the
project directory), overridable with `harness mcp --project <path>`. Plan approval is deliberately not a tool.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from . import channel, config, db, service

BASE_INSTRUCTIONS = ("Claude Code Harness: plan state, routing and evaluation live here. Use get_status to read "
                     "state, get_ready_batch for the work to dispatch, decide_task after results. Plans need owner "
                     "approval (dashboard review page or harness plan approve), which no tool can do.")


def build_server(root: Path, channel_on: bool = False, ask_owner_tool: bool = False) -> Any:
    """`ask_owner_tool` (`channel.ask_owner_tool`): offer `ask_owner`. Off by default: the orchestrator asks in the
    terminal, and a tool that is not offered costs no tokens."""
    from mcp.server.mcpserver import MCPServer

    server = MCPServer(
        "harness",
        instructions=BASE_INSTRUCTIONS + (" " + channel.INSTRUCTIONS if channel_on else ""),
    )

    def _run(fn: Any, *args: Any, **kwargs: Any) -> str:
        cfg = config.load(root)
        conn = db.connect(root, cfg)
        try:
            # compact, and Vietnamese text as it is: \uXXXX escapes cost several tokens per letter
            return json.dumps(fn(conn, *args, cfg=cfg, **kwargs), default=str, ensure_ascii=False, separators=(",", ":"))
        finally:
            conn.close()

    @server.tool()
    def submit_plan(plan: dict[str, Any] | None = None, new_plan: bool = False,
                    changes: dict[str, Any] | None = None, draft: int | None = None) -> str:
        """Submit a plan (object matching schemas/plan.schema.json) or, to revise the open plan, only `changes`:
        {upsert: [full cards of new or changed tasks], remove: [task ids], goal?, source_docs?, milestone?,
        owner_notes?}, applied to its latest revision. Send one of plan or changes. Returns plan_id/revision with
        status 'proposed', or an error (invalid_plan, invalid_changes) with one detail (path, problem, fix) per
        problem. The error names a draft: the refused submission is kept, so resend only the fixed cards, as
        changes with that draft. A full plan while the current plan still has open tasks becomes a new revision of it; new_plan=true
        starts a separate plan and is refused (error plan_open) while the current plan still has open tasks."""
        return _run(lambda conn, cfg: service.submit_plan(conn, root, cfg, plan, new_plan=new_plan, changes=changes,
                                                             draft=draft))

    @server.tool()
    def get_status(verbose: bool = False, ack: list[int] | None = None, task_ids: list[str] | None = None) -> str:
        """Current plan, approval state, open tasks, budget, alerts, owner_messages (sent from the dashboard, not yet
        acknowledged) and open_questions; done and abandoned tasks as ids, waiting tasks with what they wait for.
        ack: ids of owner messages you received; pass them before acting on a harness channel event. task_ids: only
        these tasks, in full. verbose=true adds cards and routing signals: use it with task_ids."""
        return _run(lambda conn, cfg: service.get_status(conn, cfg, verbose, ack, task_ids))

    def ask_owner(kind: str, question: str, task_id: str | None = None, options: list[str] | None = None) -> str:
        """Put a question on the owner's dashboard inbox. kind: plan_questions | usage_limit | max_attempts |
        blocked | other. Several related questions go in one call as a numbered list; options: up to 6 answer
        choices. Then end your turn: the answer arrives as a harness channel event or in the terminal."""
        return _run(lambda conn, cfg: service.ask_owner(conn, cfg, kind, question, task_id, options))

    if ask_owner_tool:
        server.tool()(ask_owner)

    @server.tool()
    def route_task(task_id: str, role: str, override: dict[str, Any] | None = None) -> str:
        """Decide model and effort for the next dispatch of a task. role: 'review' for a finished attempt; 'work' only
        for an override or after a refused Agent call (get_ready_batch already routes ready tasks). Optional override
        {model, effort, reason} may only raise tier/effort and needs a concrete reason. Dispatch with the Agent tool
        using exactly dispatch.subagent_type, model, effort and prompt."""
        return _run(lambda conn, cfg: service.route_task(conn, root, cfg, task_id, role, override))

    @server.tool()
    def get_ready_batch() -> str:
        """Tasks that may start now, already routed: call Agent once per entry of `dispatch`, all in one message, with
        exactly the values under `agent` (merge_fix: true repairs a failed merge). Also `held` tasks with the reason (related to a running or chosen task, or
        no free slot), `running`, and `needs_refinement` with a hint. decide_task returns the same as `next_batch`.
        plan_finished: every task is done; final_checks = the result on the plan's branch (can take minutes)."""
        return _run(lambda conn, cfg: service.dispatch_batch(conn, root, cfg))

    @server.tool()
    def decide_task(task_id: str, action: str, reason: str, notes: str | None = None, files: list[str] | None = None,
                    owner_confirmed: bool = False) -> str:
        """Record the decision for a task, with a reason: accept | retry | recheck | refine | abandon.
        accept: needs passing checks and, when required, a passing review; merges the task into the plan's branch, or
        commits the changed files on the card when it worked in the project folder (files: more paths the report says it
        changed). merge.landed=false: next_batch holds its merge fix; accept again after that. retry: a new writer; notes: what it must do differently.
        recheck: checks failed for a reason outside the work; runs them again without a new writer
        (owner_confirmed=true only after the owner said a protected-file change is theirs).
        The answer holds `next_batch`, the dispatches that may start now (see get_ready_batch)."""
        return _run(lambda conn, cfg: service.decide_and_continue(conn, root, cfg, task_id, action, reason, notes, files,
                                                                  owner_confirmed))

    @server.tool()
    def get_task_context(task_id: str) -> str:
        """Your task: the card, the doc sections it names (inlined), the files to read first and notes from earlier
        attempts; for a reviewer also the check results and the writer's report. Call it once, first."""
        cfg = config.load(root)
        conn = db.connect(root, cfg)
        try:
            out = service.get_task_context(conn, root, cfg, task_id)
        finally:
            conn.close()
        return json.dumps(out) if "error" in out else str(out["context"])  # plain text: no escaped line breaks

    @server.tool()
    def submit_review(task_id: str, attempt: int, verdict: str, criteria: list[dict[str, Any]],
                      notes: str | None = None) -> str:
        """Reviewer verdict for one task attempt: verdict 'pass' | 'fail'; criteria has one entry per acceptance
        criterion: {index, met, evidence}, index counted from 0 in the card's order, with evidence such as file:line,
        test name or command output. On an error, fix the call and submit again before you finish."""
        return _run(lambda conn, cfg: service.submit_review(conn, cfg, task_id, attempt, verdict, criteria, notes))

    return server


async def serve_stdio(root: Path, channel_on: bool, ask_owner_tool: bool = False) -> None:
    """stdio server; with the channel on, also declare the capability and run the delivery pump (D-126)."""
    import anyio
    from mcp.server.stdio import stdio_server
    from mcp.types import NotificationParams

    server = build_server(root, channel_on, ask_owner_tool)
    low = server._lowlevel_server  # the high-level API has no hook for experimental capabilities
    ready = anyio.Event()

    async def on_initialized(ctx: Any, params: Any) -> None:
        ready.set()

    low.add_notification_handler("notifications/initialized", NotificationParams, on_initialized)
    opts = low.create_initialization_options(experimental_capabilities=channel.capabilities(channel_on))
    async with stdio_server() as (read_stream, write_stream):
        async with anyio.create_task_group() as tg:
            if channel_on:
                tg.start_soon(channel.pump, root, write_stream, ready)
            await low.run(read_stream, write_stream, opts)
            tg.cancel_scope.cancel()


def main(project: str | None = None) -> int:
    import anyio

    root = Path(project).resolve() if project else config.find_root()
    try:
        cfg = config.load(root)
    except config.ConfigError:
        cfg = config.defaults()
    anyio.run(serve_stdio, root, channel.active(cfg), cfg["channel"]["ask_owner_tool"])
    return 0
