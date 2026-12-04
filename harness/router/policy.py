"""Routing policy: signals -> {model, effort, review_required} (ARCHITECTURE §6.2). Pure functions, no I/O.

All thresholds come from `cfg["routing"]` (harness.toml). Rules only ever raise tier or effort, except the
final clamp (rule 9).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..config import EFFORTS, TIERS


@dataclass(frozen=True)
class Signals:
    complexity: float
    complexity_confidence: float
    risk: float
    risk_confidence: float
    well_specified: float


@dataclass(frozen=True)
class Override:
    model: str
    effort: str
    reason: str


@dataclass
class Decision:
    status: str  # ok | needs_refinement | blocked | override_rejected
    model: str | None = None
    effort: str | None = None
    computed_model: str | None = None
    computed_effort: str | None = None
    review_required: bool = False
    override_reason: str | None = None
    message: str = ""
    trace: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {k: getattr(self, k) for k in (
            "status", "model", "effort", "computed_model", "computed_effort", "review_required", "override_reason",
            "message", "trace")}


def tier_idx(t: str) -> int:
    return TIERS.index(t)


def effort_idx(e: str) -> int:
    return EFFORTS.index(e)


def bump_tier(t: str, n: int = 1) -> str:
    return TIERS[min(len(TIERS) - 1, tier_idx(t) + n)]


def bump_effort(e: str, n: int = 1) -> str:
    return EFFORTS[min(len(EFFORTS) - 1, effort_idx(e) + n)]


def at_least_tier(t: str, floor: str) -> str:
    return t if tier_idx(t) >= tier_idx(floor) else floor


def at_least_effort(e: str, floor: str) -> str:
    return e if effort_idx(e) >= effort_idx(floor) else floor


def effort_cap(tier: str, r: dict[str, Any]) -> str:
    """Highest effort usable on a tier: min(routing.max_effort, highest supported level of the tier)."""
    supported = r["supported_effort"].get(tier, list(EFFORTS))
    top = max(supported, key=effort_idx)
    return top if effort_idx(top) <= effort_idx(r["max_effort"]) else r["max_effort"]


def clamp(tier: str, effort: str, r: dict[str, Any]) -> tuple[str, str]:
    """Rule 9: clamp to allowed tiers, the tier's supported efforts and max_effort."""
    allowed = [t for t in TIERS if t in r["allowed_tiers"]]
    if tier not in allowed:
        higher = [t for t in allowed if tier_idx(t) >= tier_idx(tier)]
        tier = higher[0] if higher else allowed[-1]
    cap = effort_cap(tier, r)
    if effort_idx(effort) > effort_idx(cap):
        effort = cap
    supported = r["supported_effort"].get(tier, list(EFFORTS))
    if effort not in supported:
        # an unsupported level falls back to the highest supported level below it
        below = [e for e in supported if effort_idx(e) <= effort_idx(effort)]
        effort = max(below, key=effort_idx) if below else min(supported, key=effort_idx)
    return tier, effort


def _escalate_for_attempt(tier: str, effort: str, attempt: int, r: dict[str, Any], trace: list[str]) -> tuple[str, str]:
    """Rule 7."""
    if attempt == 2:
        if effort_idx(effort) >= effort_idx(effort_cap(tier, r)):
            tier = bump_tier(tier)
            trace.append(f"r7 attempt 2 at max effort -> tier {tier}")
        else:
            effort = bump_effort(effort)
            trace.append(f"r7 attempt 2 -> effort {effort}")
    elif attempt >= 3:
        tier = bump_tier(tier)
        trace.append(f"r7 attempt {attempt} -> tier {tier}")
    return tier, effort


def _apply_override(d: Decision, override: Override | None, r: dict[str, Any]) -> Decision:
    """Rule 8: upward only, with a reason."""
    if override is None:
        return d
    assert d.model and d.effort
    problems = []
    if override.model not in TIERS:
        problems.append(f"unknown tier {override.model!r}")
    if override.effort not in EFFORTS:
        problems.append(f"unknown effort {override.effort!r}")
    if len(override.reason.strip()) < r["override_min_reason_chars"]:
        problems.append(f"reason must be at least {r['override_min_reason_chars']} characters")
    if not problems:
        if tier_idx(override.model) < tier_idx(d.model):
            problems.append(f"tier {override.model} is below computed {d.model} (downgrades are not allowed)")
        if effort_idx(override.effort) < effort_idx(d.effort):
            problems.append(f"effort {override.effort} is below computed {d.effort} (downgrades are not allowed)")
    if problems:
        return Decision("override_rejected", d.model, d.effort, d.computed_model, d.computed_effort, d.review_required,
                        None, "; ".join(problems), d.trace)
    d.model, d.effort, d.override_reason = override.model, override.effort, override.reason
    d.trace.append(f"r8 override -> {override.model}/{override.effort}")
    return d


def _finish(tier: str, effort: str, review: bool, risk_review: bool, card: dict[str, Any], override: Override | None,
            r: dict[str, Any], trace: list[str]) -> Decision:
    d = Decision("ok", tier, effort, tier, effort, review, trace=trace)
    d = _apply_override(d, override, r)
    if d.status != "ok":
        d.computed_model, d.computed_effort = clamp(tier, effort, r)
        return d
    assert d.model and d.effort
    clamped = clamp(d.model, d.effort, r)
    if clamped != (d.model, d.effort):
        d.trace.append(f"r9 clamp {d.model}/{d.effort} -> {clamped[0]}/{clamped[1]} "
                       f"(allowed_tiers, supported_effort, max_effort={r['max_effort']})")
    d.model, d.effort = clamped
    d.computed_model, d.computed_effort = clamp(tier, effort, r)
    # rule 10: card review flag; risk wins over `skip`
    flag = card.get("review", "auto")
    if flag == "required":
        d.review_required = True
    elif flag == "skip":
        d.review_required = risk_review
    return d


def decide_work(signals: Signals | None, card: dict[str, Any], attempt: int, cfg: dict[str, Any],
                override: Override | None = None, fallback: tuple[str, str] | None = None) -> Decision:
    """Route one work attempt. `signals=None` means Jev was unavailable: start from `fallback`, apply rules 7-10."""
    r = cfg["routing"]
    trace: list[str] = []
    if attempt > r["max_attempts"]:
        return Decision("blocked", message=f"attempt {attempt} exceeds max_attempts {r['max_attempts']}; "
                                           "refine the card, abandon the task or ask the owner", trace=trace)
    review = False
    risk_review = False
    if signals is None:
        assert fallback is not None
        tier, effort = fallback
        trace.append(f"fallback base {tier}/{effort}")
    else:
        c, ws = signals.complexity, signals.well_specified
        # rule 1: clarity gate
        if ws < r["well_specified_refine_below"]:
            return Decision("needs_refinement", message="the card is too unclear to execute "
                            f"(well_specified {ws:.2f} < {r['well_specified_refine_below']})",
                            trace=[f"r1 well_specified {ws:.2f} -> needs_refinement"])
        # rule 2: base tier
        if c < r["haiku_below"]:
            tier = "haiku"
        elif c < r["opus_at_or_above"]:
            tier = "sonnet"
        else:
            tier = "opus"
        # rule 3: base effort
        if tier == "haiku":
            effort = "low" if c < r["haiku_low_effort_below"] else "medium"
        elif tier == "sonnet":
            effort = "medium" if c < r["sonnet_high_effort_at_or_above"] else "high"
        else:
            effort = "high"
        trace.append(f"r2/r3 complexity {c:.2f} -> {tier}/{effort}")
        # rule 4: risk
        if signals.risk >= r["risk_high_at_or_above"]:
            tier, effort = at_least_tier(tier, "sonnet"), at_least_effort(effort, "high")
            review = risk_review = True
            trace.append(f"r4 risk {signals.risk:.2f} high -> >= sonnet/high, review")
        elif signals.risk >= r["risk_review_at_or_above"]:
            review = risk_review = True
            trace.append(f"r4 risk {signals.risk:.2f} -> review")
        # rule 5: uncertainty
        conf = signals.complexity_confidence
        if conf < r["confidence_escalate_below"]:
            tier = bump_tier(tier)
            trace.append(f"r5 complexity confidence {conf:.2f} -> tier {tier}")
        elif conf < r["confidence_bump_below"]:
            effort = bump_effort(effort)
            trace.append(f"r5 complexity confidence {conf:.2f} -> effort {effort}")
        if ws < r["well_specified_bump_below"]:
            effort = bump_effort(effort)
            trace.append(f"r5 well_specified {ws:.2f} -> effort {effort}")
        # rule 6: complexity review rule
        if c >= r["complexity_review_at_or_above"]:
            review = True
            trace.append(f"r6 complexity {c:.2f} -> review")
    tier, effort = _escalate_for_attempt(tier, effort, attempt, r, trace)
    return _finish(tier, effort, review, risk_review, card, override, r, trace)


def decide_review(writer_tier: str | None, card: dict[str, Any], cfg: dict[str, Any],
                  override: Override | None = None) -> Decision:
    """Reviewer routing (§6.4): tier = max(review_min_tier, writer tier); effort review_effort; then rules 9-10."""
    r = cfg["routing"]
    tier = r["review_min_tier"]
    if writer_tier in TIERS:
        tier = at_least_tier(tier, writer_tier)
    effort = r["review_effort"]
    trace = [f"review: max({r['review_min_tier']}, writer {writer_tier}) -> {tier}/{effort}"]
    d = _finish(tier, effort, False, False, {}, override, r, trace)
    d.review_required = False
    return d
