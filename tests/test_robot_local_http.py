"""local_http 客户端的单测：URL 校验、鉴权头、回执查询、下载解析。

不发起真实网络请求：用假响应替换 requests。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from resources.tools._robot import local_http  # noqa: E402


class FakeResp:
    def __init__(self, status_code=200, body=None, text=""):
        self.status_code = status_code
        self._body = body if body is not None else {}
        self.text = text

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body

    def iter_content(self, size):
        yield b"abc"
        yield b"def"


def _token(_tmp_path=None) -> str:
    return "secret-token"


def test_rejects_non_origin_url(tmp_path):
    token = _token(tmp_path)
    for url in ("127.0.0.1:8088", "http://user:pass@host", "http://host/api"):
        with pytest.raises(local_http.GatewayError):
            local_http.LocalGateway(url, token)


def test_rejects_empty_token(tmp_path):
    with pytest.raises(local_http.GatewayError) as exc:
        local_http.LocalGateway("http://127.0.0.1:8088", "  ")
    assert "令牌为空" in str(exc.value)


def test_repr_hides_token(tmp_path):
    gw = local_http.LocalGateway("http://127.0.0.1:8099", _token(tmp_path))
    assert "secret-token" not in repr(gw)
    assert "***" in repr(gw)


def test_submit_sends_bearer_and_envelope(tmp_path, monkeypatch):
    seen = {}

    def fake_request(method, url, **kwargs):
        seen.update({"method": method, "url": url, **kwargs})
        return FakeResp(200, {"outcome": {"phase": "SUCCEEDED"}})

    monkeypatch.setattr(local_http.requests, "request", fake_request)
    gw = local_http.LocalGateway("http://127.0.0.1:8099", _token(tmp_path))
    env = {"version": "1.1", "id": "r1", "ts": 1, "ttl_ms": 5000,
           "action": "ptz_stop", "params": {"channel": 2}}
    out = gw.submit("control", env)

    assert out["status_code"] == 200
    assert seen["method"] == "POST"
    # 默认 control 主题不带 ?topic=，与本地指令文档示例一致
    assert seen["url"] == "http://127.0.0.1:8099/api/local/command"
    assert seen["headers"]["Authorization"] == "Bearer secret-token"
    assert seen["json"] == env
    assert seen["allow_redirects"] is False


def test_submit_non_control_topic_uses_query(tmp_path, monkeypatch):
    seen = {}

    def fake_request(method, url, **kwargs):
        seen.update({"method": method, "url": url, **kwargs})
        return FakeResp(200, {"outcome": {"phase": "SUCCEEDED"}})

    monkeypatch.setattr(local_http.requests, "request", fake_request)
    gw = local_http.LocalGateway("http://127.0.0.1:8099", _token(tmp_path))
    gw.submit("nav", {"version": "1.1", "id": "r1", "ts": 1, "ttl_ms": 5000})
    assert seen["url"] == "http://127.0.0.1:8099/api/local/command?topic=nav"


def test_request_timeout_is_flagged(tmp_path, monkeypatch):
    def fake_request(*a, **k):
        raise local_http.requests.exceptions.ReadTimeout("slow")

    monkeypatch.setattr(local_http.requests, "request", fake_request)
    gw = local_http.LocalGateway("http://127.0.0.1:8099", _token(tmp_path))
    with pytest.raises(local_http.GatewayError) as exc:
        gw.submit("control", {"version": "1.1", "id": "r1", "ts": 1,
                              "ttl_ms": 5000, "action": "ptz_stop", "params": {}})
    assert exc.value.timed_out is True


def test_query_uses_topic_only_for_non_control(tmp_path, monkeypatch):
    seen = []

    def fake_request(method, url, **kwargs):
        seen.append(url)
        return FakeResp(404, {"detail": "not found"})

    monkeypatch.setattr(local_http.requests, "request", fake_request)
    gw = local_http.LocalGateway("http://127.0.0.1:8099", _token(tmp_path))
    assert gw.query("r1") is None
    assert gw.query("r1", "services") is None
    assert seen[0].endswith("/api/local/command/r1")
    assert seen[1].endswith("/api/local/command/r1?topic=services")


def test_query_returns_none_on_404(tmp_path, monkeypatch):
    monkeypatch.setattr(local_http.requests, "request",
                        lambda *a, **k: FakeResp(404, {"detail": "not found"}))
    gw = local_http.LocalGateway("http://127.0.0.1:8099", _token(tmp_path))
    assert gw.query("missing") is None


def test_media_list_passes_filters(tmp_path, monkeypatch):
    seen = {}

    def fake_request(method, url, **kwargs):
        seen.update(kwargs)
        return FakeResp(200, {"total": 0, "files": []})

    monkeypatch.setattr(local_http.requests, "request", fake_request)
    gw = local_http.LocalGateway("http://127.0.0.1:8099", _token(tmp_path))
    gw.media_list(page=1, page_size=20)
    assert seen["params"] == {"page": 1, "page_size": 20}


def test_media_download_writes_file(tmp_path, monkeypatch):
    urls = []

    def fake_request(method, url, **kwargs):
        urls.append(url)
        return FakeResp(200, {"url": "http://127.0.0.1:8099/tmp/file.jpg"})

    def fake_get(url, **kwargs):
        urls.append(url)
        return FakeResp(200, None)

    monkeypatch.setattr(local_http.requests, "request", fake_request)
    monkeypatch.setattr(local_http.requests, "get", fake_get)
    gw = local_http.LocalGateway("http://127.0.0.1:8099", _token(tmp_path))
    dest = tmp_path / "evidence" / "a.jpg"
    path = gw.media_download("f1", str(dest))

    assert Path(path).is_file()
    assert Path(path).read_bytes() == b"abcdef"
    assert any("/api/media-library/files/f1/download" in u for u in urls)


def test_media_download_resolves_relative_url_from_real_sample(tmp_path, monkeypatch):
    """真机 2026-12-22：下载响应里 url 是相对路径 /media-library/download/<ticket>。"""
    urls = []

    def fake_request(method, url, **kwargs):
        return FakeResp(200, {"url": "/media-library/download/ticket123"})

    def fake_get(url, **kwargs):
        urls.append(url)
        return FakeResp(200, None)

    monkeypatch.setattr(local_http.requests, "request", fake_request)
    monkeypatch.setattr(local_http.requests, "get", fake_get)
    gw = local_http.LocalGateway("http://127.0.0.1:8099", _token(tmp_path))
    path = gw.media_download("f1", str(tmp_path / "a.jpg"))
    assert Path(path).read_bytes() == b"abcdef"
    assert urls == ["http://127.0.0.1:8099/media-library/download/ticket123"]


class _BadJsonResp(FakeResp):
    def json(self):
        raise ValueError("no json")


def test_read_methods_reject_http_error_and_non_json(tmp_path, monkeypatch):
    """只读接口不能把 401/5xx/HTML 当成功空数据。"""
    monkeypatch.setattr(
        local_http.requests, "request",
        lambda *a, **k: FakeResp(401, {"error": "Invalid access token"}))
    gw = local_http.LocalGateway("http://127.0.0.1:8099", _token(tmp_path))
    with pytest.raises(local_http.GatewayError) as exc:
        gw.status()
    assert exc.value.status_code == 401
    assert "Invalid access token" in str(exc.value)

    monkeypatch.setattr(
        local_http.requests, "request",
        lambda *a, **k: FakeResp(503, {"code": "BUSY"}))
    with pytest.raises(local_http.GatewayError) as exc2:
        gw.streams()
    assert exc2.value.status_code == 503

    monkeypatch.setattr(
        local_http.requests, "request",
        lambda *a, **k: _BadJsonResp(200, {}))
    with pytest.raises(local_http.GatewayError) as exc3:
        gw.media_list()
    assert "不是 JSON" in str(exc3.value)


def test_media_download_rejects_cross_origin_and_redirects(tmp_path, monkeypatch):
    monkeypatch.setattr(
        local_http.requests, "request",
        lambda *a, **k: FakeResp(200, {"url": "http://evil.example/x.jpg"}))
    gw = local_http.LocalGateway("http://127.0.0.1:8099", _token(tmp_path))
    with pytest.raises(local_http.GatewayError):
        gw.media_download("f1", str(tmp_path / "a.jpg"))

    monkeypatch.setattr(
        local_http.requests, "request",
        lambda *a, **k: FakeResp(200, {"url": "/media-library/download/t"}))
    seen = {}

    def fake_get(url, **kwargs):
        seen.update(kwargs)
        return FakeResp(302, {"detail": "redirect"})

    monkeypatch.setattr(local_http.requests, "get", fake_get)
    with pytest.raises(local_http.GatewayError):
        gw.media_download("f1", str(tmp_path / "b.jpg"))
    assert seen.get("allow_redirects") is False


def test_media_download_midstream_error_becomes_gateway_error(tmp_path, monkeypatch):
    monkeypatch.setattr(
        local_http.requests, "request",
        lambda *a, **k: FakeResp(200, {"url": "/media-library/download/t"}))

    class BrokenResp(FakeResp):
        def iter_content(self, size):
            raise local_http.requests.exceptions.ChunkedEncodingError("broken")

    monkeypatch.setattr(local_http.requests, "get",
                        lambda *a, **k: BrokenResp(200, None))
    gw = local_http.LocalGateway("http://127.0.0.1:8099", _token(tmp_path))
    with pytest.raises(local_http.GatewayError) as exc:
        gw.media_download("f1", str(tmp_path / "a.jpg"))
    assert "下载中断" in str(exc.value)
    assert not (tmp_path / "a.jpg").exists()
