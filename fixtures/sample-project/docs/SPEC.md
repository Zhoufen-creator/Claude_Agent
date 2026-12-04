# SPEC — textstats

Status: approved.

## 1. Scope

A package `textstats` with:

1. `textstats/core.py`
   - `count_words(text: str) -> int`: words are runs of non-whitespace characters.
   - `count_lines(text: str) -> int`: number of lines; an empty string has 0 lines; a trailing newline does not
     add a line.
   - `top_words(text: str, n: int = 3) -> list[tuple[str, int]]`: the `n` most frequent words, lower-cased,
     with surrounding punctuation `.,;:!?"'()` stripped; ties broken alphabetically. `n < 1` raises `ValueError`.
2. `textstats/cli.py`: `python -m textstats <file> [--top N]` prints `lines: X`, `words: Y`, then one
   `word: count` line per top word. A missing file prints an error to stderr and exits with code 2.
3. Tests in `tests/` covering every rule above, run with `pytest`.

## 2. Non-goals

No third-party dependencies. No support for stdin input.

## 3. Milestone M1

Everything in §1.
