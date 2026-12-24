"""Which ready tasks may run at the same time (D-131, PARALLEL-PROPOSAL §2).

Two tasks are related when
- one depends on the other, directly or through a chain of `depends_on` (`dependency`), or
- their `files` overlap: equal, or one matches the other as a glob (`files`).
A pair that neither rule decides is `unclear`: Jev answers it (INTEGRATION §2), or, when Jev is off, it counts as
related, so the tasks run one after the other.

Pure functions only: the service layer does the Jev calls and the caching.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from .. import platform as plat

DEPENDENCY = "dependency"
FILES = "files"
UNCLEAR = "unclear"


def ancestors(task_id: str, deps: Mapping[str, Iterable[str]]) -> set[str]:
    """Every task that must finish before `task_id` (transitive `depends_on`)."""
    seen: set[str] = set()
    stack = list(deps.get(task_id, ()))
    while stack:
        d = stack.pop()
        if d in seen:
            continue
        seen.add(d)
        stack.extend(deps.get(d, ()))
    return seen


def _norm(path: str) -> str:
    return str(path).replace("\\", "/").strip()


def files_overlap(a: Iterable[str], b: Iterable[str]) -> bool:
    """True when some path of `a` and some path of `b` are equal or match each other as globs."""
    for x in map(_norm, a):
        for y in map(_norm, b):
            if x == y or plat.glob_match(x, y) or plat.glob_match(y, x):
                return True
    return False


def rule_relation(a: str, b: str, cards: Mapping[str, Mapping[str, Any]], deps: Mapping[str, Iterable[str]]) -> str:
    """DEPENDENCY, FILES or UNCLEAR for the pair (a, b). `cards` maps task id -> card (its `files`)."""
    if a in ancestors(b, deps) or b in ancestors(a, deps):
        return DEPENDENCY
    fa = cards.get(a, {}).get("files") or []
    fb = cards.get(b, {}).get("files") or []
    if fa and fb and files_overlap(fa, fb):
        return FILES
    return UNCLEAR


@dataclass(frozen=True)
class Held:
    task_id: str
    reason: str


def select(candidates: list[str], running: list[str], slots: int, related: Callable[[str, str], tuple[bool, str]],
           cap_reason: str = "limits.max_parallel_writers") -> tuple[list[str], list[Held]]:
    """Greedy batch: candidates in the given order; a candidate joins when `related` says no to every running task
    and every task already chosen in this batch, while free slots remain. `related` returns (related, why).
    Returns (batch, held with reasons)."""
    chosen: list[str] = []
    held: list[Held] = []
    free = max(0, slots)
    for c in candidates:
        if len(chosen) >= free:
            held.append(Held(c, f"no free writer slot ({cap_reason})"))
            continue
        blocked = None
        for other in [*running, *chosen]:
            rel, why = related(c, other)
            if rel:
                blocked = f"related to {other} ({why}): runs after it"
                break
        if blocked is not None:
            held.append(Held(c, blocked))
            continue
        chosen.append(c)
    return chosen, held
