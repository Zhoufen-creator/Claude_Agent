"""The dashboard's Bloom look and the owner's sticker folder."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from harness import config
from harness.dashboard import stickers
from harness.dashboard.app import create_app


@pytest.fixture
def client() -> TestClient:
    return TestClient(create_app(config.defaults()))


def _put(name: str, data: bytes = b"GIF89a") -> Path:
    stickers.folder().mkdir(parents=True, exist_ok=True)
    f = stickers.folder() / name
    f.write_bytes(data)
    return f


def test_mascots_until_the_owner_adds_pictures(client: TestClient) -> None:
    html = client.get("/").text
    assert "/static/theme.css" in html and "/static/theme.js" in html
    assert "m-shard" in html and "m-ripple" in html and "/stickers/" not in html
    _put("rose-1.gif")
    html = client.get("/").text  # no restart needed
    assert "/stickers/rose-1.gif" in html and "m-shard" not in html and "m-ripple" in html
    _put("wave.png")
    assert 'class="mascot' not in client.get("/").text


def test_same_first_word_shares_one_place() -> None:
    for name in ("Rose-1.gif", "rose 2.png", "wave_hi.webp", "notes.txt", "x.svg"):
        _put(name)
    got = {str(g["name"]): g["urls"] for g in stickers.groups()}
    assert sorted(got) == ["rose", "wave"]
    assert [str(u).split("?")[0] for u in got["rose"]] == ["/stickers/rose%202.png", "/stickers/Rose-1.gif"]  # type: ignore[attr-defined]


def test_only_pictures_from_the_folder_are_served(client: TestClient) -> None:
    _put("rose.gif")
    r = client.get("/stickers/rose.gif")
    assert r.status_code == 200 and r.headers["content-type"] == "image/gif" and r.content == b"GIF89a"
    _put("notes.txt")
    (stickers.folder().parent / "secret.png").write_bytes(b"x")
    for bad in ("notes.txt", "missing.png", "..%2Fsecret.png", "..%5Csecret.png"):
        assert client.get(f"/stickers/{bad}").status_code == 404
