"""A card's `context` field (D-129, ARCHITECTURE §8.3, §8.5, INTEGRATION §4).

An entry is either a doc reference — `<path> §<number>`, `<path>#<heading text>` or, for headings that begin with an
id, `<path> D-018` — that names one heading of a file under `[docs].paths`, or the path of a file the worker should
read first. `<path> §3.3, §3.4` names several headings of one file. Plan validation uses `problems`;
the guard uses `section` to put the referenced text into the dispatch prompt.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import platform as plat

REPOMAP_REL = ".harness/repomap.md"
REPOMAP_LINE = f"Repo map: {REPOMAP_REL} (files and their main functions and classes)"
SECTION_HEADING = "## Context"
# headings the orchestrator writes after the Context section (ARCHITECTURE §8.3); the guard inserts before the first
FOLLOWING_HEADINGS = ("## Previous attempt", "## Interrupted run", "## Rules")

_BY_NUMBER = re.compile(r"^(?P<path>\S.*?)\s+§\s*(?P<num>\d+(?:\.\d+)*)\.?\s*$")
_BY_HEADING = re.compile(r"^(?P<path>[^#\s][^#]*?)\s*#\s*(?P<heading>\S.*?)\s*$")
_ID = r"[A-Z][A-Z0-9]*(?:-[A-Z]+)*-\d+"
_BY_ID = re.compile(rf"^(?P<path>\S.*?\.md)\s+(?P<heading>{_ID})$")
_SEVERAL = re.compile(rf"^(?P<path>\S.*?)\s+(?P<refs>(?:§\s*\d[\d.]*|{_ID})(?:\s*(?:,|;|&|and)\s*(?:§\s*\d[\d.]*|{_ID}))+)\s*$")
_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_FENCE = re.compile(r"^\s*(`{3,}|~{3,})")
_NUMBER_PREFIX = re.compile(r"^§?\s*\d+(?:\.\d+)*\.?\s+")


@dataclass(frozen=True)
class DocRef:
    path: str  # POSIX, relative to the project root
    number: str | None
    heading: str | None

    @property
    def label(self) -> str:
        return f"{self.path} §{self.number}" if self.number else f"{self.path}#{self.heading}"


def parse_ref(entry: str) -> DocRef | None:
    """A doc reference, or None when the entry is a plain file path."""
    text = entry.strip()
    m = _BY_NUMBER.match(text)
    if m:
        return DocRef(plat.to_posix_rel(m["path"]), m["num"], None)
    m = _BY_HEADING.match(text)
    if m:
        return DocRef(plat.to_posix_rel(m["path"]), None, m["heading"])
    m = _BY_ID.match(text)
    if m:
        return DocRef(plat.to_posix_rel(m["path"]), None, m["heading"])
    return None


def split_entry(entry: str) -> list[str]:
    """`docs/X.md §3.3, §3.4` as one entry per section; any other entry unchanged."""
    m = _SEVERAL.match(entry.strip())
    if not m:
        return [entry]
    return [f"{m['path']} {r}" for r in re.findall(rf"§\s*\d[\d.]*|{_ID}", m["refs"])]


def _norm(s: str) -> str:
    return " ".join(s.split()).casefold()


def headings(text: str) -> list[tuple[int, int, str]]:
    """(line index, level, heading text) of every Markdown heading outside fenced code blocks."""
    out = []
    fence: str | None = None
    for i, line in enumerate(text.splitlines()):
        f = _FENCE.match(line)
        if f:
            mark = f.group(1)
            if fence is None:
                fence = mark
            elif mark[0] == fence[0] and len(mark) >= len(fence):
                fence = None
            continue
        if fence is not None:
            continue
        m = _HEADING.match(line)
        if m:
            out.append((i, len(m.group(1)), m.group(2).strip()))
    return out


def _matches(ref: DocRef, heading: str) -> bool:
    if ref.number is not None:
        # "8.3 Dispatch prompt format", "3. Repository layout", "§8.3 ..." all carry number 8.3 / 3
        m = re.match(r"^§?\s*(\d+(?:\.\d+)*)\.?(?:\s|$)", heading)
        return m is not None and m.group(1) == ref.number
    want = _norm(ref.heading or "")
    # "#Cart page" names "## 2. Cart page" too: the heading text with or without its section number
    if re.fullmatch(_ID, ref.heading or ""):  # "D-018" names "## D-018 Any title"
        return re.match(rf"{re.escape(want)}(?![\w-])", _norm(heading)) is not None
    return _norm(heading) == want or _norm(_NUMBER_PREFIX.sub("", heading)) == want


def is_doc_path(path: str, docs_paths: list[str]) -> bool:
    rel = plat.to_posix_rel(path)
    for d in docs_paths:
        d_rel = plat.to_posix_rel(d)
        if d.endswith("/") or d.endswith("\\"):
            if plat.matches_any(rel, [d_rel + "/**"]):
                return True
        elif plat.glob_match(rel, d_rel) or plat.matches_any(rel, [d_rel + "/**"]):
            return True
    return False


def extract(root: Path, ref: DocRef) -> str | None:
    """The section's text, from its heading line to the next heading of the same or a higher level."""
    p = root / ref.path
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    lines = text.splitlines()
    hs = headings(text)
    for n, (idx, level, head) in enumerate(hs):
        if _matches(ref, head):
            end = len(lines)
            for idx2, level2, _ in hs[n + 1:]:
                if level2 <= level:
                    end = idx2
                    break
            return "\n".join(lines[idx:end]).strip()
    return None


def problems(entries: list[Any], root: Path, cfg: dict[str, Any], dep_files: set[str]) -> list[tuple[int, str, str]]:
    """(entry index, problem, fix) for one card's `context` (INTEGRATION §4 semantic rules)."""
    out: list[tuple[int, str, str]] = []
    docs_paths = cfg["docs"]["paths"]
    deps = {plat.to_posix_rel(f) for f in dep_files}
    for i, entry in enumerate(entries):
        if not isinstance(entry, str):
            continue
        for part in split_entry(entry):
            ref = parse_ref(part)
            if ref is None:
                rel = plat.to_posix_rel(part.strip())
                if not rel or not ((root / rel).is_file() or rel in deps):
                    out.append((i, f"{part!r} is neither an existing file nor in the files of a task in depends_on",
                                "list a file that exists, a file a dependency creates, or a doc section "
                                "(`docs/X.md §3.2` / `docs/X.md#Heading`)"))
            elif not is_doc_path(ref.path, docs_paths):
                out.append((i, f"{ref.path} is not under [docs].paths ({', '.join(docs_paths)})",
                            "reference a section of a project doc, or list the file by its path alone"))
            elif not (root / ref.path).is_file():
                out.append((i, f"doc {ref.path} does not exist", "use the path of an existing doc"))
            elif extract(root, ref) is None:
                out.append((i, f"no heading matches {ref.label!r} in {ref.path}",
                            "copy the section number (`<path> §3.2`) or the exact heading text (`<path>#Heading`)"))
    return out


def section(root: Path, cfg: dict[str, Any], entries: list[Any] | None, work: Path | None = None) -> str:
    """The `## Context` section of a task's brief (ARCHITECTURE §8.3). `work`: the task's worktree. It lacks files git
    does not track (the repo map, often docs/), so those are named by their path in the project folder.

    Never raises: an entry that does not resolve becomes a line naming it (ARCHITECTURE §12).
    """
    budget = int(cfg["dispatch"]["context_max_chars"])
    docs_paths = cfg["docs"]["paths"]
    parts = [SECTION_HEADING, ""]
    files: list[str] = []
    unresolved: list[str] = []
    for entry in [part for e in entries or [] if isinstance(e, str) and e.strip() for part in split_entry(e)]:
        try:
            ref = parse_ref(entry)
            if ref is None:
                rel = plat.to_posix_rel(entry.strip())
                if rel and ((work or root) / rel).is_file():
                    files.append(rel)
                elif rel and (root / rel).is_file():
                    files.append((root / rel).as_posix())
                else:
                    unresolved.append(entry)
                continue
            body = extract(root, ref) if is_doc_path(ref.path, docs_paths) else None
        except Exception:  # noqa: BLE001 — the guard has already allowed the dispatch; never fail it here
            unresolved.append(entry)
            continue
        if body is None:
            unresolved.append(entry)
            continue
        parts.append(f"### From {ref.label}")
        if budget <= 0:
            parts.append(f"[not inlined: dispatch.context_max_chars is used up; read {ref.label} in the file]")
        elif len(body) > budget:
            parts.append(body[:budget].rstrip())
            parts.append(f"[cut: {ref.label} is longer than the {cfg['dispatch']['context_max_chars']} characters "
                         f"inlined per dispatch; read the rest in {ref.path}]")
            budget = 0
        else:
            parts.append(body)
            budget -= len(body)
        parts.append("")
    if files:
        parts.append("Files to read first:")
        parts += [f"- {f}" for f in files]
        parts.append("")
    if unresolved:
        parts.append("Not found when this task was dispatched (renamed or deleted since the plan): "
                     + "; ".join(unresolved))
        parts.append("")
    parts.append(REPOMAP_LINE if work is None else REPOMAP_LINE.replace(
        REPOMAP_REL, (root / REPOMAP_REL).as_posix()))
    return "\n".join(parts).rstrip() + "\n"


def insert(prompt: str, sect: str) -> str:
    """Put the Context section before the first of Previous attempt / Interrupted run / Rules, else at the end."""
    lines = prompt.splitlines()
    start = next((i for i, ln in enumerate(lines) if ln.strip().lower() == "## task card"), 0)
    for i in range(start, len(lines)):
        s = lines[i].strip()
        if any(s.lower().startswith(h.lower()) for h in FOLLOWING_HEADINGS):
            return "\n".join(lines[:i]).rstrip() + "\n\n" + sect + "\n" + "\n".join(lines[i:]) + (
                "\n" if prompt.endswith("\n") else "")
    return prompt.rstrip() + "\n\n" + sect
