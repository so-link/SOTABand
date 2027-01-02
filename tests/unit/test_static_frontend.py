"""后端托管 frontend/dist 的静态路由单测（不起完整应用/不启子进程）。"""

import asyncio

import pytest
from fastapi import HTTPException
from fastapi.responses import FileResponse

from app import main as app_main


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture()
def fake_dist(monkeypatch, tmp_path):
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<html>index</html>", encoding="utf-8")
    (dist / "assets" / "app.js").write_text("console.log(1)", encoding="utf-8")
    monkeypatch.setattr(app_main, "_FRONTEND_DIST", dist)
    return dist


def test_root_serves_index_when_dist_exists(fake_dist):
    resp = _run(app_main.root())
    assert isinstance(resp, FileResponse)
    assert str(resp.path).endswith("index.html")


def test_root_keeps_json_when_dist_missing(monkeypatch, tmp_path):
    monkeypatch.setattr(app_main, "_FRONTEND_DIST", tmp_path / "missing")
    resp = _run(app_main.root())
    assert isinstance(resp, dict)
    assert resp["status"] == "running"


def test_static_asset_served(fake_dist):
    resp = _run(app_main.frontend_static("assets/app.js"))
    assert isinstance(resp, FileResponse)
    assert str(resp.path).endswith("app.js")


def test_spa_fallback_for_unknown_non_api_path(fake_dist):
    resp = _run(app_main.frontend_static("some/deep/link"))
    assert isinstance(resp, FileResponse)
    assert str(resp.path).endswith("index.html")


def test_missing_asset_is_404_not_spa(fake_dist):
    with pytest.raises(HTTPException) as exc:
        _run(app_main.frontend_static("assets/nope.js"))
    assert exc.value.status_code == 404


def test_unknown_api_path_returns_404(fake_dist):
    for path in ("api/does-not-exist", "api"):
        with pytest.raises(HTTPException) as exc:
            _run(app_main.frontend_static(path))
        assert exc.value.status_code == 404


def test_path_traversal_rejected(fake_dist):
    with pytest.raises(HTTPException) as exc:
        _run(app_main.frontend_static("../secret.txt"))
    assert exc.value.status_code == 404


def test_static_404_when_dist_missing(monkeypatch, tmp_path):
    monkeypatch.setattr(app_main, "_FRONTEND_DIST", tmp_path / "missing")
    with pytest.raises(HTTPException) as exc:
        _run(app_main.frontend_static("assets/app.js"))
    assert exc.value.status_code == 404
