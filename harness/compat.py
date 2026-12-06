"""Compatibility requirements of the harness itself (not owner-tunable, so not in harness.toml)."""

from __future__ import annotations

# Oldest Claude Code release with the hook, Agent-tool and status-line behaviour verified in the M0 spikes.
MIN_CLAUDE_CODE_VERSION: tuple[int, int, int] = (2, 1, 292)
