"""Table-driven tests for every routing policy rule (ARCHITECTURE §6.2-6.4)."""

from __future__ import annotations

from typing import Any

import pytest

from harness import config
from harness.router import fallback, policy
from harness.router.policy import Override, Signals

CFG = config.defaults()


def sig(c: float = 1.0, conf: float = 0.9, risk: float = 0.2, ws: float = 0.9) -> Signals:
    return Signals(complexity=c, complexity_confidence=conf, risk=risk, risk_confidence=0.9, well_specified=ws)


CARD: dict[str, Any] = {"review": "auto"}

# (name, signals, attempt, card overrides, expected status, model, effort, review)
CASES = [
    ("r1 clarity gate", sig(ws=0.29), 1, {}, "needs_refinement", None, None, False),
    ("r2 trivial -> haiku low", sig(c=0.1), 1, {}, "ok", "haiku", "low", False),
    ("r3 small haiku -> medium", sig(c=0.45), 1, {}, "ok", "haiku", "medium", False),
    ("r2 boundary haiku_below -> sonnet", sig(c=0.6), 1, {}, "ok", "sonnet", "medium", False),
    ("r3 sonnet high effort", sig(c=1.6), 1, {}, "ok", "sonnet", "high", False),
    ("r2 opus", sig(c=2.5), 1, {}, "ok", "opus", "high", True),  # r6: c >= 2.4 -> review
    ("r4 medium risk -> review", sig(c=0.1, risk=1.0), 1, {}, "ok", "haiku", "low", True),
    ("r4 risk below the review threshold", sig(c=0.1, risk=0.9), 1, {}, "ok", "haiku", "low", False),
    ("r4 high risk -> sonnet/high + review", sig(c=0.1, risk=1.6), 1, {}, "ok", "sonnet", "high", True),
    ("r5 confidence < 0.5 -> tier+1", sig(c=0.1, conf=0.4), 1, {}, "ok", "sonnet", "low", False),
    ("r5 confidence 0.5-0.7 -> effort+1", sig(c=0.1, conf=0.6), 1, {}, "ok", "haiku", "medium", False),
    ("r5 well_specified < 0.7 -> effort+1", sig(c=0.1, ws=0.5), 1, {}, "ok", "haiku", "medium", False),
    ("r6 complexity review", sig(c=2.4), 1, {}, "ok", "opus", "high", True),
    ("r6 complexity below the review threshold", sig(c=2.3), 1, {}, "ok", "sonnet", "high", False),
    ("r7 attempt 2 -> effort+1", sig(c=0.1), 2, {}, "ok", "haiku", "medium", False),
    ("r7 attempt 2 at max effort -> tier+1", sig(c=1.6), 2, {}, "ok", "opus", "high", False),
    ("r7 attempt 3 -> tier+1", sig(c=0.1), 3, {}, "ok", "sonnet", "low", False),
    ("r7 attempt > max -> blocked", sig(c=0.1), 4, {}, "blocked", None, None, False),
    ("r9 clamp max_effort", sig(c=2.5, conf=0.6, ws=0.5), 1, {}, "ok", "opus", "high", True),
    ("r9 tier clamp at opus", sig(c=2.5, conf=0.3), 3, {}, "ok", "opus", "high", True),
    ("r10 card review required", sig(c=0.1), 1, {"review": "required"}, "ok", "haiku", "low", True),
    ("r10 skip disables complexity review", sig(c=2.5), 1, {"review": "skip"}, "ok", "opus", "high", False),
    ("r10 risk wins over skip", sig(c=0.1, risk=1.0), 1, {"review": "skip"}, "ok", "haiku", "low", True),
]


@pytest.mark.parametrize("name,s,attempt,card,status,model,effort,review", CASES, ids=[c[0] for c in CASES])
def test_work_rules(name: str, s: Signals, attempt: int, card: dict[str, Any], status: str, model: str | None,
                    effort: str | None, review: bool) -> None:
    d = policy.decide_work(s, {**CARD, **card}, attempt, CFG)
    assert d.status == status, d.trace
    if status == "ok":
        assert (d.model, d.effort, d.review_required) == (model, effort, review), d.trace


def test_rules_only_raise() -> None:
    # escalation never lowers tier or effort relative to attempt 1
    for c in (0.1, 0.7, 1.6, 2.5):
        base = policy.decide_work(sig(c=c), CARD, 1, CFG)
        for attempt in (2, 3):
            d = policy.decide_work(sig(c=c), CARD, attempt, CFG)
            assert policy.tier_idx(d.model) >= policy.tier_idx(base.model)
            assert policy.tier_idx(d.model) > policy.tier_idx(base.model) or \
                policy.effort_idx(d.effort) >= policy.effort_idx(base.effort)


@pytest.mark.parametrize("ov,ok", [
    (Override("opus", "high", "previous attempt failed on a race"), True),
    (Override("sonnet", "high", "needs more careful reasoning"), True),
    (Override("haiku", "low", "cheaper please, it is easy"), False),      # tier downgrade
    (Override("sonnet", "low", "lower effort is enough here"), False),     # effort downgrade
    (Override("opus", "high", "short"), False),                             # reason too short
    (Override("fable", "high", "the strongest model please"), False),       # unknown tier
])
def test_override(ov: Override, ok: bool) -> None:
    d = policy.decide_work(sig(c=1.0), CARD, 1, CFG, override=ov)
    if ok:
        assert d.status == "ok" and (d.model, d.effort) == (ov.model, ov.effort)
        assert d.override_reason == ov.reason
        assert (d.computed_model, d.computed_effort) == ("sonnet", "medium")
    else:
        assert d.status == "override_rejected"
        assert (d.computed_model, d.computed_effort) == ("sonnet", "medium")


def test_override_clamped_to_max_effort() -> None:
    d = policy.decide_work(sig(c=1.0), CARD, 1, CFG, override=Override("opus", "max", "maximum effort for this one"))
    assert (d.model, d.effort) == ("opus", "high")


@pytest.mark.parametrize("agent,attempt,expected", [
    ("implementer", 1, ("sonnet", "medium")),
    ("tester", 1, ("sonnet", "low")),
    ("implementer", 2, ("sonnet", "high")),
    ("implementer", 3, ("opus", "medium")),
    ("unknown-agent", 1, ("sonnet", "medium")),
])
def test_fallback(agent: str, attempt: int, expected: tuple[str, str]) -> None:
    d = policy.decide_work(None, CARD, attempt, CFG, fallback=fallback.base(agent, CFG))
    assert (d.model, d.effort) == expected


def test_fallback_card_review_flag() -> None:
    d = policy.decide_work(None, {"review": "required"}, 1, CFG, fallback=("sonnet", "medium"))
    assert d.review_required


@pytest.mark.parametrize("writer,expected", [("haiku", "sonnet"), ("sonnet", "sonnet"), ("opus", "opus"), (None, "sonnet")])
def test_review_routing(writer: str | None, expected: str) -> None:
    d = policy.decide_review(writer, {}, CFG)
    assert (d.status, d.model, d.effort) == ("ok", expected, "medium")


def test_review_override_downgrade_rejected() -> None:
    d = policy.decide_review("opus", {}, CFG, Override("sonnet", "medium", "the review is simple enough"))
    assert d.status == "override_rejected"


def test_allowed_tiers_clamp() -> None:
    cfg = config.defaults()
    cfg["routing"]["allowed_tiers"] = ["sonnet", "opus"]
    d = policy.decide_work(sig(c=0.1), CARD, 1, cfg)
    assert d.model == "sonnet"


def test_unsupported_effort_falls_back_below() -> None:
    cfg = config.defaults()
    cfg["routing"]["supported_effort"]["haiku"] = ["low", "high"]
    d = policy.decide_work(sig(c=0.45), CARD, 1, cfg)  # haiku/medium unsupported -> low
    assert (d.model, d.effort) == ("haiku", "low")
