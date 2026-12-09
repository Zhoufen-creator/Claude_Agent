"""Plan share of the weekly window: noise from several sessions is not a weekly reset."""

from __future__ import annotations

from pathlib import Path

from harness import db, status
from tests.conftest import card, make_plan, submit_and_approve

WEEK = 1797008400


def snaps(conn, rows: list[tuple[float, int | None]]) -> None:  # type: ignore[no-untyped-def]
    with db.tx(conn):
        for pct, reset in rows:
            conn.execute("INSERT INTO usage_snapshots(ts, session_id, five_hour_pct, five_hour_resets_at, seven_day_pct,"
                         " seven_day_resets_at) VALUES (?,?,?,?,?,?)", (db.now(), "s", 10.0, 1, pct, reset))


def test_lagging_snapshot_from_another_session_is_not_a_reset(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    # the case seen on 2026-12-09: 32 -> 59, then a 58 from another session, then 60
    pid = submit_and_approve(conn, project, cfg, make_plan(card("T-001")))
    snaps(conn, [(32, WEEK), (58, WEEK), (59, WEEK), (58, WEEK), (59, WEEK), (60, WEEK)])
    assert status.plan_weekly_share(conn, pid) == 28.0


def test_real_weekly_reset_adds_segments(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    pid = submit_and_approve(conn, project, cfg, make_plan(card("T-001")))
    snaps(conn, [(70, WEEK), (75, WEEK), (2, WEEK + 7 * 86400), (6, WEEK + 7 * 86400)])
    assert status.plan_weekly_share(conn, pid) == 11.0  # 5 before the reset + 6 after


def test_without_reset_times_only_a_large_drop_is_a_reset(project: Path, cfg, conn) -> None:  # type: ignore[no-untyped-def]
    pid = submit_and_approve(conn, project, cfg, make_plan(card("T-001")))
    snaps(conn, [(40, None), (45, None), (44, None), (46, None), (3, None)])
    assert status.plan_weekly_share(conn, pid) == 9.0  # 6 + 3
