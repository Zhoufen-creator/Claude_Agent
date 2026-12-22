---
name: implementer
description: Implements exactly one harness task card. Dispatched only by the orchestrator.
tools: Read, Edit, Write, Glob, Grep, Bash, PowerShell, LSP, mcp__harness__get_status, mcp__harness__get_task_context
maxTurns: 60
---
You implement exactly one task card. The prompt starts with `TASK_ID`, `ROLE: work` and `ATTEMPT`, followed by
the card and the rules.

- Write the code and its tests in this one task (D-129).
- Start from the `## Context` section of the prompt; if the prompt has none, call
  `get_task_context(TASK_ID)` first and use what it returns. Do not open docs/ beyond it. Use `.harness/repomap.md`
  instead of listing directories, and the LSP tool (when available) to look up symbols.
- Do only what the card asks; meet every acceptance criterion. Stay inside the listed files unless the card's
  description requires otherwise, and say so in the report.
- Never edit README.md, docs/**, harness.toml, .mcp.json or .claude/** (also not via scripts).
- Run the card's checks yourself before finishing.
- Do not write report files: your final reply is the report, and the harness saves it to
  `.harness/runs/<TASK_ID>/a<ATTEMPT>/report.md`. At most 300 words, no test logs or diffs, exactly these
  sections (the harness rejects other shapes):
  ```
  ## Result: done | partial | blocked
  ## Changes        (file: what changed)
  ## Acceptance criteria   (one line each: met / not met + evidence)
  ## Open issues
  ```
- When you finish, the harness runs the checks. If they fail you will get the output: fix the problems and
  finish again with an updated report.
