"""The dashboard's stage (the band under the top bar): the owner's artwork and one line on how work is going.

Pictures are files in `scene/` next to the registry. They stay on this machine and are never part of the repo:
- `left-<Name>, <title>.webp` and `right-<Name>, <title>.png`: the two figures; the title is optional;
- one picture per mood, named after it: `working.webp`, `waiting.webp` and so on (see `MOODS`; `empty` is for pages with
  nothing on them).
Every picture is optional. Only names found in the folder are served, so a request can never reach another path.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from urllib.parse import quote

from .. import registry
from . import stickers

DIR_NAME = "scene"
SIDES = ("left", "right")
MOODS = ("hello", "working", "waiting", "done", "plan-done", "failed", "usage", "empty")


def folder() -> Path:
    return registry.app_dir() / DIR_NAME


def files() -> dict[str, Path]:
    return stickers.files(folder())


def pictures() -> dict[str, Any]:
    """{"left": figure or None, "right": figure or None, "moods": {mood: url}}"""
    out: dict[str, Any] = {"left": None, "right": None, "moods": {}}
    for name, f in files().items():
        try:
            url = f"/scene/{quote(name)}?v={int(f.stat().st_mtime)}"
        except OSError:  # deleted since it was listed
            continue
        side, dash, label = f.stem.partition("-")
        if f.stem.lower() in MOODS:
            out["moods"][f.stem.lower()] = url
        elif dash and side.lower() in SIDES:
            who, _, title = label.partition(",")
            out[side.lower()] = {"url": url, "name": who.strip(), "title": title.strip()}
    return out


def _scene(mood: str, line: str, href: str = "", counts: dict[str, int] | None = None, plan: str | None = None,
           done: list[dict[str, str]] | None = None) -> dict[str, Any]:
    counts = {k: v for k, v in (counts or {}).items() if k != "abandoned"}
    return {"mood": mood, "line": line, "href": href, "counts": counts, "total": sum(counts.values()), "plan": plan,
            "done": done or []}


def of_project(d: dict[str, Any] | None, base: str) -> dict[str, Any]:
    """The stage of one project; `d` is `queries.board`. What needs the owner comes first, then what is going on."""
    if d is None or not d["plan"]:
        return _scene("hello", "Chưa có kế hoạch nào. Mở Terminal để bắt đầu nhé.", f"{base}/terminal")
    c, cards = d["counts"], {col["key"]: col["cards"] for col in d["columns"]}
    live = [t for t in cards["progress"] if t["live"]]
    if d["banner"]:
        mood = ("waiting", "Claude Code đang chờ bạn trong terminal.", f"{base}/terminal")
    elif d["open_questions"]:
        mood = ("waiting", f"Có {d['open_questions']} câu hỏi đang chờ bạn trả lời.", f"{base}/inbox")
    elif d["plan"]["status"] == "proposed":
        mood = ("waiting", "Có kế hoạch mới, bạn xem rồi duyệt nhé.", f"{base}/approval")
    elif d["budget"]["stop"]:
        mood = ("usage", "Tạm nghỉ một chút: usage đã chạm giới hạn.", base)
    elif live:
        more = f" và {len(live) - 1} task khác" if len(live) > 1 else ""
        mood = ("working", f"Đang làm: {live[0]['title']}{more}", f"{base}/tasks/{live[0]['id']}")
    elif c["attention"]:
        mood = ("failed", f"{c['attention']} task chưa ổn, cần xem lại.", f"{base}/tasks")
    elif d["to_merge"]:
        mood = ("plan-done", "Kế hoạch đã xong, chờ bạn merge.", base)
    elif d["total"] and c["done"] == d["total"]:
        mood = ("plan-done", "Cả kế hoạch đã nở hoa rồi!", f"{base}/tasks")
    elif d["budget"]["warnings"] and not d["budget"]["stale"]:
        mood = ("usage", "Usage sắp chạm giới hạn, mình đi chậm lại nhé.", base)
    elif c["ready"]:
        mood = ("hello", f"{c['ready']} task đã sẵn sàng để bắt đầu.", base)
    else:
        mood = ("hello", "Mọi thứ đang yên ổn.", base)
    return _scene(*mood, counts=c, plan=d["plan"]["plan_id"],
                  done=[{"id": t["id"], "title": t["title"]} for t in cards["done"]])


def of_all(items: list[dict[str, Any]]) -> dict[str, Any]:
    """The stage of the all-projects page; `items` as `p_projects.html` gets them."""
    counts: dict[str, int] = {}
    for i in items:
        for s in (i["summary"] or {}).get("segments", []):
            counts[s["key"]] = counts.get(s["key"], 0) + s["n"]
    known = [(i, i["summary"], f"/projects/{i['id']}") for i in items if i["summary"]]
    for i, s, base in known:
        if s["banner"]:
            return _scene("waiting", f"{i['name']} đang chờ bạn trong terminal.", f"{base}/terminal", counts)
        if s["open_questions"]:
            return _scene("waiting", f"{i['name']} có câu hỏi cho bạn.", f"{base}/inbox", counts)
        if s["state"] == "awaiting approval":
            return _scene("waiting", f"{i['name']} có kế hoạch chờ bạn duyệt.", f"{base}/approval", counts)
    running = [(i, base) for i, s, base in known if s["running"]]
    if running:
        more = f" và {len(running) - 1} project khác" if len(running) > 1 else ""
        return _scene("working", f"{running[0][0]['name']}{more} đang chạy.", running[0][1], counts)
    for i, s, base in known:
        if s["attention"]:
            return _scene("failed", f"{i['name']} có {s['attention']} task cần xem lại.", base, counts)
    for i, s, base in known:
        if s["to_merge"]:
            return _scene("plan-done", f"{i['name']} đã xong kế hoạch, chờ bạn merge.", base, counts)
    if not items:
        return _scene("hello", "Chưa có project nào. Chạy harness up trong một thư mục nhé.")
    return _scene("hello", "Hôm nay mình làm project nào đây?", "", counts)
