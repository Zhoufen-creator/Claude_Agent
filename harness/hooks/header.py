"""The dispatch prompt header (ARCHITECTURE §7.1 rule 3): the contract between route_task, the guard, the
recorder and run correlation. Its format is fixed; change it here only together with the docs.

    TASK_ID: T-xxx
    ROLE: work|review|merge
    ATTEMPT: n
"""

from __future__ import annotations

import re

HEADER_TASK = re.compile(r"^TASK_ID:\s*(T-\d{3})\s*$")
HEADER_ROLE = re.compile(r"^ROLE:\s*(work|review|merge)\s*$")
HEADER_FORMAT = "TASK_ID: T-xxx\nROLE: work|review|merge\nATTEMPT: n"


def parse_header(prompt: str) -> tuple[str | None, str | None]:
    """TASK_ID and ROLE must be the first two non-empty lines of the prompt."""
    lines = [ln.strip() for ln in (prompt or "").splitlines() if ln.strip()]
    task = role = None
    if lines:
        m = HEADER_TASK.match(lines[0])
        task = m.group(1) if m else None
    if len(lines) > 1:
        m = HEADER_ROLE.match(lines[1])
        role = m.group(1) if m else None
    return task, role
