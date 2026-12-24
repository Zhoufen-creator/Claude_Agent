"""The owner's own pictures for the dashboard banner: files dropped into `stickers/` next to the registry.

They stay on this machine and are never part of the repo. Files whose names start with the same word share one place
in the banner (`rose-1.gif`, `rose-2.png` -> one sticker; a click shows the next). Only names found by `files()` are
served, so a request can never reach another path.
"""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import quote

from .. import registry

DIR_NAME = "stickers"
# no SVG: it can carry scripts
MEDIA_TYPES = {".gif": "image/gif", ".png": "image/png", ".apng": "image/apng", ".webp": "image/webp",
               ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}
FIRST_WORD = re.compile(r"[^\W\d_]+")


def folder() -> Path:
    return registry.app_dir() / DIR_NAME


def files(where: Path | None = None) -> dict[str, Path]:
    """The pictures in the sticker folder (or in `where`), by file name."""
    try:
        return {f.name: f for f in sorted((where or folder()).iterdir(), key=lambda f: f.name.lower())
                if f.suffix.lower() in MEDIA_TYPES and f.is_file()}
    except OSError:  # no folder yet
        return {}


def groups() -> list[dict[str, object]]:
    """One entry per place in the banner: its name and the picture URLs that take turns there."""
    out: dict[str, list[str]] = {}
    for name, f in files().items():
        m = FIRST_WORD.match(f.stem)
        key = m.group(0).lower() if m else f.stem.lower()
        try:
            version = int(f.stat().st_mtime)
        except OSError:  # deleted since it was listed
            continue
        out.setdefault(key, []).append(f"/stickers/{quote(name)}?v={version}")
    return [{"name": k, "urls": v} for k, v in out.items()]


def media_type(path: Path) -> str:
    return MEDIA_TYPES[path.suffix.lower()]
