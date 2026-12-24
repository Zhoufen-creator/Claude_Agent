"""Compatibility requirements of the harness itself (not owner-tunable, so not in harness.toml)."""

from __future__ import annotations

# The Claude Code docs ask for this release with Opus 5.6 and Sonnet 5.6 (D-141). It also covers the hook, Agent-tool and
# status-line behaviour verified in the M0 spikes (2.1.292).
MIN_CLAUDE_CODE_VERSION: tuple[int, int, int] = (2, 1, 354)

# The Claude Code release the owner channel (D-126) was last verified on: 2.1.337 in spike S7, 2.1.358 in M9
# (reports/M9-report.md). Doctor check 14 WARNs below it when [channel].enabled; it does not raise
# MIN_CLAUDE_CODE_VERSION (D-127).
MIN_CLAUDE_CODE_VERSION_CHANNEL: tuple[int, int, int] = (2, 1, 358)

# Environment of the orchestrator session (code.claude.com/docs/en/env-vars): the context size at which it compacts, with
# the smallest value Claude Code takes, and whether claude.ai connectors are loaded.
ENV_COMPACT_WINDOW = "CLAUDE_CODE_AUTO_COMPACT_WINDOW"
MIN_COMPACT_WINDOW = 100_000
ENV_CLAUDEAI_CONNECTORS = "ENABLE_CLAUDEAI_MCP_SERVERS"

# Timeout of the bind-worktree hook in templates/settings.json; `worktree.setup_timeout_s` must stay below it.
BIND_HOOK_TIMEOUT_S = 660

# `git merge-tree --write-tree` (the trial merge of the merge queue) came with this release.
MIN_GIT_VERSION: tuple[int, int] = (2, 38)

# How Claude Code makes a worktree when no hook does it for it (code.claude.com/docs/en/worktrees, read 2026-12-24). A
# configured WorktreeCreate hook replaces that for the owner's own `claude --worktree` too, so ours does the same.
DEFAULT_WORKTREE_DIR = ".claude/worktrees"
DEFAULT_WORKTREE_FETCH_AGE_S = 86_400  # the remote's default branch is fetched when the last fetch is older
DEFAULT_WORKTREE_FETCH_TIMEOUT_S = 5
WORKTREE_INCLUDE = ".worktreeinclude"

# Files under protected paths that Claude Code itself creates and deletes while a session runs (its scheduler's lock).
# They are never part of a protected-files snapshot, whatever [protect].snapshot_exclude says: one of them appearing
# during a run failed `docs_unchanged` for work that had touched nothing protected.
CLAUDE_CODE_STATE_FILES: tuple[str, ...] = (".claude/scheduled_tasks.lock",)
