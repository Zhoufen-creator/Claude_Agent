"""Compatibility requirements of the harness itself (not owner-tunable, so not in harness.toml)."""

from __future__ import annotations

# Oldest Claude Code release with the hook, Agent-tool and status-line behaviour verified in the M0 spikes.
MIN_CLAUDE_CODE_VERSION: tuple[int, int, int] = (2, 1, 292)

# The only Claude Code release the owner channel (D-126) was verified on (spike S7). Doctor check 14 WARNs below it
# when [channel].enabled; it does not raise MIN_CLAUDE_CODE_VERSION (D-127).
MIN_CLAUDE_CODE_VERSION_CHANNEL: tuple[int, int, int] = (2, 1, 337)
