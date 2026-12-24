---
name: task-card
description: How to write a harness task card that a fresh subagent can finish and the router can judge. Use when writing task cards for submit_plan, and when fixing a card after route_task returns needs_refinement.
---

# Writing harness task cards

Two readers see a card: the subagent that does the work, which starts with nothing else, and the router (Jev), which judges the card text alone. Write so a fresh subagent can finish without asking and without exploring.

## Fields

- **title**: a verb and the thing, at most 80 characters. "Add the cart page".
- **agent**: `implementer` writes the code and its tests. `tester` only adds tests for code that already exists.
- **description**: what to build, where, and what to leave alone, in plain prose. No code, logs or secrets: the text is sent to Jev.
- **context** (1–8): what to read first. Doc sections as `docs/SPEC.md §3.2` or `docs/SPEC.md#Cart page`; existing files by path. The harness pastes the named doc sections into the prompt, so name the exact section, not a whole file.
- **files**: files to create or change. Never README.md, docs/**, harness.toml, .mcp.json, .claude/** or .harness/*.
- **acceptance_criteria** (1–10): one observable behaviour each, proved by a test, a command or one file. Not "works well" or "clean code".
- **checks**: commands that prove the criteria. Only prefixes from `[checks].allowlist` in harness.toml; no `;` `&&` `|` `>` backtick `$(`. If the command you need is not allowed, keep the criterion and say so in your reply so the owner can extend the allowlist; never drop the check silently.
- **depends_on**: tasks whose output this one needs.
- **review**: `required` for security, login, payments, stored data, interfaces other tasks use, or anything hard to undo; otherwise `auto`.

## Size

One subagent, one session: up to about 10 files and 10 criteria. Code and its tests go in the same task. Split when a task mixes an interface other tasks depend on with its implementation, or covers unrelated behaviours. Never leave a product or design decision inside a card: ask the owner instead.

## The router

Jev scores clarity, complexity and risk from the text. Concrete scope, named files and testable criteria route cheaply; vague cards come back as `needs_refinement`. Describe risk honestly.

## After needs_refinement

Read the `hint`. Make the criteria testable, name the files and the context, and remove the open choice (or ask the owner if it is a product decision). Resubmit with submit_plan; the owner approves the new revision.

## Example

```json
{
  "id": "T-001",
  "title": "Add core counting functions to textstats",
  "agent": "implementer",
  "description": "Create textstats/core.py with count_words, count_lines and top_words as pure functions on a str. No file I/O here (the CLI is T-002). Add their tests in tests/test_core.py.",
  "context": ["docs/SPEC.md §1"],
  "files": ["textstats/__init__.py", "textstats/core.py", "tests/test_core.py"],
  "acceptance_criteria": [
    "count_words splits on runs of whitespace",
    "count_lines returns 0 for empty text and ignores a trailing newline",
    "top_words lower-cases, strips punctuation and breaks ties alphabetically",
    "top_words raises ValueError when n < 1"
  ],
  "checks": ["python -m pytest -q tests/test_core.py"],
  "depends_on": [],
  "review": "auto"
}
```

## Before you submit

- [ ] Context names exact doc sections and files.
- [ ] Every criterion has a check or a file that proves it.
- [ ] Files are named, none is protected, and the task fits one session.
- [ ] No code, logs, secrets or open decisions in the text.
