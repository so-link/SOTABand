"""从工作台 API 经真实 HTTP 访问独立的本地 Hub 替身，无需线上账号或数据库。"""

import hashlib
import io
import json
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import pytest
import requests
from fastapi.testclient import TestClient

pytestmark = pytest.mark.api
TOOL = str(UUID(int=1))
OLD = str(UUID(int=2))
NEW = str(UUID(int=3))


@pytest.fixture
def hub(monkeypatch):
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("sample.txt", "历史版本")
    raw = archive.getvalue()
    digest = hashlib.sha256(raw).hexdigest()
    releases = [
        dict(id=rid, version=version, notes="", dependencies="", minAppVersion=None,
             fileName="sample.zip", size=len(raw), sha256=digest)
        for rid, version in [(NEW, "2.0"), (OLD, "1.0")]
    ]
    tool = dict(id=TOOL, title="表格工具", summary="CSV", description="处理表格",
                license="MIT", tags=["数据"], author={"name": "发布者"}, releases=releases)
    releases[0].update(inspection="generic", formatVersion=0)
    releases[1]["formatVersion"] = 1  # 旧 Hub 的发布表单声明过版本，但没有检测记录。
    hits = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = urlsplit(self.path)
            query = parse_qs(path.query)
            hits.append((path.path, query, self.headers.get("Authorization"),
                         self.headers.get("Cookie")))
            if path.path == "/api/v1/resources":
                items = [tool] if query.get("q") == ["表格"] else []
                data = dict(items=items, page=int(query["page"][0]), total=len(items),
                            pages=int(bool(items)))
            elif path.path == f"/api/v1/resources/{TOOL}":
                data = tool
            elif path.path == f"/api/v1/releases/{OLD}/download":
                data = {"url": site + "/files/sample.zip?sig=old%2Bversion"}
            elif self.path == "/files/sample.zip?sig=old%2Bversion":
                self.send_response(200)
                self.end_headers()
                self.wfile.write(raw)
                return
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(data).encode())

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        site = f"http://127.0.0.1:{server.server_port}"
        monkeypatch.setenv("SOTABAND_HUB_URL", site)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield site, hits
        finally:
            server.shutdown()
            worker.join()


@pytest.fixture
def client(monkeypatch):
    from app import main

    # 只替换本地身份来源，实际走 FastAPI 路由、中间件、HTTP 请求和响应校验。
    # 不进入应用 lifespan，避免带起整个 Agent 和定时任务系统。
    monkeypatch.setattr(main, "_multiuser_enabled", lambda: True)
    monkeypatch.setattr(main, "verify_token", lambda token: {"uid": "123", "role": "user"}
                        if token == "market-local-test" else None)
    client = TestClient(main.app, base_url="http://127.0.0.1",
                        headers={"Authorization": "Bearer market-local-test"})
    try:
        yield client
    finally:
        client.close()


def test_search_detail_and_download_old_release(client, hub):
    site, hits = hub
    client.cookies.set("local-session", "private")
    response = client.get("/api/market/tools", params={"q": " 表格 ", "page": 1})
    assert response.status_code == 200
    catalog = response.json()
    assert catalog["site"] == site
    assert [tool["id"] for tool in catalog["items"]] == [TOOL]
    assert hits[0][1] == {"q": ["表格"], "type": ["tool"], "page": ["1"]}

    detail = client.get(f"/api/market/tools/{TOOL}")
    assert detail.status_code == 200
    assert detail.json() == catalog["items"][0]
    latest, old = detail.json()["releases"]
    assert [latest["id"], old["id"]] == [NEW, OLD]
    assert "通用 ZIP" in latest["compatibilityHint"]
    assert old["compatibilityHint"] == "兼容性未检测"
    link = client.get(f"/api/market/releases/{old['id']}/download")
    assert link.status_code == 200
    assert link.headers["Cache-Control"] == "no-store"
    assert link.json()["url"] == site + "/files/sample.zip?sig=old%2Bversion"
    with requests.Session() as session:
        session.trust_env = False
        attachment = session.get(link.json()["url"], timeout=5)
    attachment.raise_for_status()
    assert hashlib.sha256(attachment.content).hexdigest() == old["sha256"]
    assert all(auth is None and cookie is None for _, _, auth, cookie in hits)


def test_empty_results_and_missing_resources(client, hub):
    site, _ = hub
    response = client.get("/api/market/tools", params={"q": "不存在", "page": 2})
    assert response.json() == dict(site=site, items=[], total=0, page=2, pages=0)
    assert client.get(f"/api/market/tools/{OLD}").status_code == 404
    assert client.get(f"/api/market/releases/{TOOL}/download").status_code == 404


@pytest.mark.parametrize("path", ["tools?page=0", "tools?page=1001",
                                  "tools?q=" + "a"*101, "tools/invalid", "releases/invalid/download"])
def test_invalid_requests_do_not_contact_hub(client, hub, path):
    _, hits = hub
    assert client.get("/api/market/" + path).status_code == 422
    assert not hits


def test_market_requires_local_login_in_multiuser_mode(client, hub):
    _, hits = hub
    del client.headers["Authorization"]
    for path in ("tools", f"tools/{TOOL}", f"releases/{OLD}/download"):
        assert client.get("/api/market/" + path).status_code == 401
    assert not hits
