---
name: task-card
description: How to write a harness task card that routes well and passes plan validation. Use when writing task cards for submit_plan, and when fixing a card after route_task returns needs_refinement.
---

# Writing harness task cards

A task card is everything two readers know about a task:
- the subagent that does it, which starts with no other context;
- the router (Jev), which judges clarity, complexity and risk from the card text alone.

Write each card so a fresh subagent can finish it without asking anything.

## Fields (schema: docs/INTEGRATION.md §4)

- **title** (5–80 chars): starts with a verb and names the thing, e.g. "Add top_words to textstats core".
- **agent**: `implementer` writes or changes code; `tester` writes tests for behaviour that already exists.
- **description** (20–4000 chars): what to build, where, and what to leave alone. Point to the doc section that requires it (e.g. "docs/SPEC.md §1.2"). Plain prose: no source code, logs, secrets or environment values, because the card text is sent to Jev.
- **acceptance_criteria** (1–10): one observable behaviour each, checkable by a test, a command or reading one file. Not "works correctly", "clean code" or "fast".
- **checks**: commands that prove the criteria. Only prefixes from `[checks].allowlist` in harness.toml, no shell operators (`;` `&&` `|` `>` backtick `$(`). Prefer the narrowest test file.
- **files** (≤ 30): the files you expect to change. Never protected paths: README.md, docs/**, harness.toml, .mcp.json, .claude/**, .harness/*.
- **depends_on**: tasks whose output this task needs. No cycles.
- **review**: `required` for authentication, security, data persistence or migrations, shared interfaces other tasks depend on, or anything hard to revert. `auto` otherwise. `skip` only for trivial mechanical edits (high risk still forces a review).

## Size

One subagent, one session: aim for at most 5 files and 10 criteria. Split a task when:
- it mixes an interface other tasks depend on with its implementation (interface first);
- it needs both new code and a separate test suite (implementer, then tester);
- its criteria cover unrelated behaviours.

Never put an open product or architecture decision in a card. Stop and ask the owner instead.

## What the router reads

Jev answers three questions from the card (docs/INTEGRATION.md §2.3):
- **well_specified**: high for concrete scope, named files or components and testable criteria; low for vague scope, missing criteria or an open design choice. Below 0.3 the task comes back as `needs_refinement`.
- **complexity**: trivial, small, moderate or hard.
- **risk**: low, medium or high.

Describe the task honestly. Do not play down risk to get a cheaper model, and do not pad a card to look harder. Cheap routing comes from small, well-specified cards.

## Fixing a card after needs_refinement

1. Read the `hint` that route_task returned.
2. Usually: make the criteria testable, name the files, remove the open choice. If the open choice is a product or architecture decision, ask the owner; do not pick one.
3. Resubmit the plan with submit_plan. The new revision needs the owner's approval.

## Example: a card that routes well

```json
{
  "id": "T-001",
  "title": "Add core counting functions to textstats",
  "agent": "implementer",
  "description": "Create textstats/core.py with count_words, count_lines and top_words as specified in docs/SPEC.md section 1. Pure functions on a str input; no file I/O here (the CLI is T-002). Do not change docs/.",
  "acceptance_criteria": [
    "count_words splits on runs of whitespace",
    "count_lines returns 0 for empty text and does not count a trailing newline as an extra line",
    "top_words lower-cases, strips punctuation and breaks ties alphabetically",
    "top_words raises ValueError when n < 1"
  ],
  "checks": ["python -m pytest -q tests/test_core.py"],
  "files": ["textstats/__init__.py", "textstats/core.py", "tests/test_core.py"],
  "depends_on": [],
  "review": "auto"
}
```

## Example: a card that comes back as needs_refinement

```json
{
  "id": "T-009",
  "title": "Improve the CLI",
  "agent": "implementer",
  "description": "Make the command line nicer and more user friendly.",
  "acceptance_criteria": ["The CLI works well"],
  "checks": [],
  "files": [],
  "depends_on": [],
  "review": "auto"
}
```

Why: no named files, a criterion nobody can test, no checks, and "nicer" hides an open design choice.

## Before you submit

- [ ] Every criterion is observable and has a check or a file to read that proves it.
- [ ] Files are named, none is protected, and the task fits one session.
- [ ] No source code, logs or secrets in the text.
- [ ] Dependencies are listed; review is `required` where risk is high.
- [ ] No open product or architecture decision is left inside the card.
