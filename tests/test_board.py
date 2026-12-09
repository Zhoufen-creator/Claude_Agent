"""Board (dashboard overview): each status column shows five cards and scrolls for the rest."""

from __future__ import annotations

import re
from pathlib import Path

from fastapi.testclient import TestClient

from harness import plan as planmod
from harness import registry
from harness.dashboard.app import create_app
from tests.conftest import card, make_plan
from tests.test_approval import BASE


def _overview(project: Path, cfg, conn, n: int) -> str:  # type: ignore[no-untyped-def]
    tasks = [card(f"T-{i:03d}", files=[f"src/m{i}.py"]) for i in range(1, n + 1)]
    out = planmod.submit(conn, project, cfg, make_plan(*tasks))
    planmod.approve(conn, project, out["plan_id"])
    pid = registry.find(str(project), cfg)["id"]
    return TestClient(create_app(cfg), base_url=BASE).get(f"/projects/{pid}/p/overview").text


def test_columns_scroll_after_five_cards(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    html = _overview(project, cfg, conn, 8)
    assert html.count('<div class="col-cards">') == 5  # one scroll area per status column
    assert "3 more below" in html  # 8 ready tasks: 5 shown, 3 below the fold
    ready = html.split('class="col ready"', 1)[1].split("</section>", 1)[0]
    assert ready.count('class="card') == 8  # all cards stay in the markup; CSS limits the visible height


def test_no_more_note_when_five_or_fewer(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    html = _overview(project, cfg, conn, 5)
    assert "more below" not in html


def test_css_limits_column_to_five_cards() -> None:
    css = (Path(__file__).resolve().parents[1] / "harness" / "dashboard" / "static" / "style.css").read_text(encoding="utf-8")
    assert re.search(r"\.col-cards\s*\{[^}]*max-height:\s*var\(--col-cards-h,\s*576px\)[^}]*overflow-y:\s*auto", css)
    assert "-webkit-line-clamp: 2" in css  # titles stay two lines, so five cards keep a fixed height
