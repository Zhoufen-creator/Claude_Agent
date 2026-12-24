"""Dispatch prompt header (harness/hooks/header.py): format unchanged by the move out of guard_agent."""

from __future__ import annotations

import pytest

from harness.hooks import correlate, guard_agent, record
from harness.hooks.header import HEADER_FORMAT, parse_header


@pytest.mark.parametrize("prompt,expected", [
    ("TASK_ID: T-001\nROLE: work\nATTEMPT: 1\n\n## Task card", ("T-001", "work")),
    ("\n\n  TASK_ID: T-042  \n  ROLE: review\n", ("T-042", "review")),  # blank lines and padding ignored
    ("TASK_ID:T-007\nROLE:work", ("T-007", "work")),
    ("TASK_ID: T-001\nATTEMPT: 1\nROLE: work", ("T-001", None)),          # ROLE must be the second line
    ("ROLE: work\nTASK_ID: T-001", (None, None)),                         # order is fixed
    ("TASK_ID: T-1\nROLE: work", (None, "work")),                         # three digits
    ("TASK_ID: T-001\nROLE: plan", ("T-001", None)),                      # only work|review
    ("task_id: T-001\nrole: work", (None, None)),                         # case-sensitive
    ("", (None, None)),
])
def test_parse_header(prompt: str, expected: tuple[str | None, str | None]) -> None:
    assert parse_header(prompt) == expected


def test_header_format_round_trips() -> None:
    filled = HEADER_FORMAT.replace("T-xxx", "T-123").replace("work|review|merge", "review").replace(" n", " 2")
    assert parse_header(filled) == ("T-123", "review")


def test_hook_modules_share_one_parser() -> None:
    assert guard_agent.parse_header is parse_header
    assert record.parse_header is parse_header
    assert correlate.parse_header is parse_header
