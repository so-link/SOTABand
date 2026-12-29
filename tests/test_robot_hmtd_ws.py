"""HM 云台遥测只读 WebSocket 客户端与状态叠加的单测（不连真实网关）。"""
from __future__ import annotations

import json
import logging
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from resources.tools._robot import caps, config, hmtd_ws, local_http  # noqa: E402


class FakeWs:
    def __init__(self, messages):
        self.messages = list(messages)
        self.sent = []
        self.closed = False

    def send(self, text):
        self.sent.append(text)

    def recv(self):
        if not self.messages:
            raise TimeoutError("timed out")
        item = self.messages.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def close(self):
        self.closed = True


def _install_fake_ws(monkeypatch, ws_or_factory):
    calls = []

    def create_connection(url, timeout=None, **options):
        calls.append({"url": url, "timeout": timeout, "options": options})
        if callable(ws_or_factory):
            return ws_or_factory(url, timeout, options)
        return ws_or_factory

    fake = types.ModuleType("websocket")
    fake.create_connection = create_connection
    monkeypatch.setitem(sys.modules, "websocket", fake)
    return calls


def _token_file(tmp_path, text="secret-token") -> str:
    return "secret-token"


class FakeResp:
    def __init__(self, body):
        self.status_code = 200
        self._body = body
        self.text = ""

    def json(self):
        return self._body


def test_ws_url_conversion():
    assert hmtd_ws.ws_url("http://192.0.2.15:8088") == \
        "ws://192.0.2.15:8088/accessories/hmtd/ws/2"
    assert hmtd_ws.ws_url("https://gw.example:8443/") == \
        "wss://gw.example:8443/accessories/hmtd/ws/2"
    assert hmtd_ws.ws_url("http://127.0.0.1:8088", channel=3) == \
        "ws://127.0.0.1:8088/accessories/hmtd/ws/3"


def test_measurements_from_state_freshness():
    now = 1_800_000_000_000
    fresh = {"type": "state", "measurements": {"position": {
        "status": "LIVE", "received_at": now - 1000, "age_ms": 1000,
        "value": {"p": 10.0, "t": -5.0, "z": 2.0}}}}
    got = hmtd_ws.measurements_from_state(fresh, now_ms=now)
    assert got["position"]["status"] == "LIVE"
    assert got["position"]["value"] == {"p": 10.0, "t": -5.0, "z": 2.0}

    stale = {"type": "state", "measurements": {"position": {
        "status": "LIVE", "received_at": now - 20_000, "age_ms": 100,
        "value": {"p": 10.0, "t": -5.0, "z": 2.0}}}}
    got = hmtd_ws.measurements_from_state(stale, now_ms=now)
    assert got["position"]["status"] == "STALE"
    assert got["position"]["value"] is None
    assert got["position"]["age_ms"] == 20_000

    waiting = {"type": "state", "measurements": {"position": {
        "status": "WAITING", "received_at": now - 20_000, "value": None}}}
    got = hmtd_ws.measurements_from_state(waiting, now_ms=now)
    assert got["position"]["status"] == "WAITING"

    # LIVE 但 received_at 缺失/非数值：无法核对新鲜度，保守降级 STALE、值清空
    for bad_ts in (None, "not-a-time", True, float("nan")):
        unknown = {"type": "state", "measurements": {"position": {
            "status": "LIVE", "received_at": bad_ts, "value": {"p": 1.0}}}}
        got = hmtd_ws.measurements_from_state(unknown, now_ms=now)
        assert got["position"]["status"] == "STALE"
        assert got["position"]["value"] is None

    # 数字字符串时间戳按毫秒解析，仍可判新鲜
    numeric_str = {"type": "state", "measurements": {"position": {
        "status": "LIVE", "received_at": str(now - 1000), "value": {"p": 1.0}}}}
    got = hmtd_ws.measurements_from_state(numeric_str, now_ms=now)
    assert got["position"]["status"] == "LIVE"

    assert hmtd_ws.measurements_from_state({"type": "result"}, now_ms=now) is None
    assert hmtd_ws.measurements_from_state({"type": "state"}, now_ms=now) is None
    assert hmtd_ws.measurements_from_state("oops", now_ms=now) is None


def test_read_sends_only_auth_frame_and_ignores_binary(monkeypatch):
    now_ms = hmtd_ws._now_ms()
    state = {"type": "state", "measurements": {"position": {
        "status": "LIVE", "received_at": now_ms - 50, "age_ms": 50,
        "value": {"p": 12.5, "t": 1.0, "z": 2.0}}}}
    ws = FakeWs([
        b"\xff\xd8preview",
        json.dumps({"type": "result", "id": "x"}),
        json.dumps(state),
    ])
    calls = _install_fake_ws(monkeypatch, ws)

    got = hmtd_ws.read_hmtd_measurements("http://127.0.0.1:8088", "secret",
                                         recv_timeout_s=0.01, total_wait_s=0.5)
    assert got["position"]["value"]["p"] == 12.5
    assert ws.sent == [json.dumps({"token": "secret"})]  # 只发认证帧
    assert ws.closed is True
    assert calls[0]["url"] == "ws://127.0.0.1:8088/accessories/hmtd/ws/2"
    assert "127.0.0.1" in calls[0]["options"]["http_no_proxy"]


def test_read_returns_none_on_timeout_connect_error_or_missing_lib(monkeypatch):
    ws = FakeWs([])
    _install_fake_ws(monkeypatch, ws)
    assert hmtd_ws.read_hmtd_measurements("http://127.0.0.1:8088", "t",
                                          recv_timeout_s=0.005,
                                          total_wait_s=0.03) is None
    assert ws.closed is True

    def boom(*_a, **_k):
        raise OSError("refused")

    _install_fake_ws(monkeypatch, boom)
    assert hmtd_ws.read_hmtd_measurements("http://127.0.0.1:8088", "t") is None

    monkeypatch.setitem(sys.modules, "websocket", None)
    assert hmtd_ws.read_hmtd_measurements("http://127.0.0.1:8088", "t") is None


def test_missing_ws_lib_logs_explicit_warning(monkeypatch, caplog):
    """缺 websocket-client 时仍降级返回 None，但必须显式告警，避免误判成定位超时。"""
    monkeypatch.setitem(sys.modules, "websocket", None)
    hmtd_ws.LAST_ERROR = None
    with caplog.at_level(logging.WARNING, logger=hmtd_ws.__name__):
        assert hmtd_ws.read_hmtd_measurements("http://127.0.0.1:8088", "t") is None
    assert "websocket-client" in caplog.text and "install-deps" in caplog.text
    assert hmtd_ws.LAST_ERROR and "websocket-client" in hmtd_ws.LAST_ERROR


def test_reader_short_cache_and_fail_cache(monkeypatch):
    calls = {"n": 0}
    result = {"position": {"status": "LIVE", "value": {"p": 1, "t": 2, "z": 3}}}

    def fake_read(*_a, **_k):
        calls["n"] += 1
        return result

    monkeypatch.setattr(hmtd_ws, "read_hmtd_measurements", fake_read)
    reader = hmtd_ws.HmtdWsTelemetry("http://127.0.0.1:8088", "t",
                                     cache_ttl_s=10.0, fail_ttl_s=10.0)
    assert reader.get() is result
    assert reader.get() is result
    assert calls["n"] == 1

    calls["n"] = 0
    monkeypatch.setattr(hmtd_ws, "read_hmtd_measurements",
                        lambda *_a, **_k: (calls.__setitem__("n", calls["n"] + 1) or None))
    reader2 = hmtd_ws.HmtdWsTelemetry("http://127.0.0.1:8088", "t",
                                      cache_ttl_s=10.0, fail_ttl_s=10.0)
    assert reader2.get() is None
    assert reader2.get() is None
    assert calls["n"] == 1


def test_local_gateway_status_overlays_ws_measurements(tmp_path, monkeypatch):
    gw = local_http.LocalGateway("http://127.0.0.1:8088", _token_file(tmp_path),
                                 hmtd_ws=True)
    body = {"osd": {"sn": "", "battery": {"soc": 38}},
            "capabilities": {"extensions": {"hmtd": {"channels": [2, 3]}}}}
    monkeypatch.setattr(gw, "_request", lambda *a, **k: FakeResp(body))
    now_ms = hmtd_ws._now_ms()
    measured = {"position": {"status": "LIVE", "received_at": now_ms - 100,
                             "age_ms": 100,
                             "value": {"p": 5.0, "t": -10.0, "z": 1.5}}}
    monkeypatch.setattr(hmtd_ws, "read_hmtd_measurements",
                        lambda *a, **k: measured)

    snap = gw.status()
    hmtd = snap["osd"]["extensions"]["hmtd"]
    assert hmtd["measurements"] is measured
    assert hmtd["source"] == "ws_accessory"
    assert caps.ptz_from_snapshot(snap) == {"p": 5.0, "t": -10.0, "z": 1.5}
    assert caps.position_quality(snap)["status"] == "LIVE"


def test_local_gateway_prefers_http_hmtd_and_degrades(tmp_path, monkeypatch):
    gw = local_http.LocalGateway("http://127.0.0.1:8088", _token_file(tmp_path),
                                 hmtd_ws=True)
    http_pos = {"status": "LIVE", "received_at": 1, "age_ms": 1,
                "value": {"p": 9.0, "t": 9.0, "z": 9.0}}
    body = {"osd": {"extensions": {"hmtd": {"measurements": {"position": http_pos}}}}}
    monkeypatch.setattr(gw, "_request", lambda *a, **k: FakeResp(body))
    monkeypatch.setattr(hmtd_ws, "read_hmtd_measurements",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("不应调用 WS")))
    snap = gw.status()
    assert snap["osd"]["extensions"]["hmtd"]["measurements"]["position"] is http_pos

    gw2 = local_http.LocalGateway("http://127.0.0.1:8088", _token_file(tmp_path),
                                  hmtd_ws=True)
    monkeypatch.setattr(gw2, "_request",
                        lambda *a, **k: FakeResp({"osd": {"sn": ""}}))
    monkeypatch.setattr(hmtd_ws, "read_hmtd_measurements", lambda *a, **k: None)
    snap2 = gw2.status()
    assert "extensions" not in snap2["osd"]

    gw3 = local_http.LocalGateway("http://127.0.0.1:8088", _token_file(tmp_path))
    monkeypatch.setattr(gw3, "_request",
                        lambda *a, **k: FakeResp({"osd": {"sn": ""}}))
    monkeypatch.setattr(hmtd_ws, "read_hmtd_measurements",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("未启用不应调用 WS")))
    snap3 = gw3.status()
    assert "extensions" not in snap3["osd"]


def test_config_hmtd_ws_default_on_and_explicit_off(tmp_path):
    token = "secret-token"
    env_file = tmp_path / ".env.robot.local"
    env_file.write_text(
        f"ROBOT_GATEWAY_URL=http://127.0.0.1:8088\nROBOT_TOKEN={token}\nROBOT_HMTD_WS=0\n",
        encoding="utf-8",
    )
    # 不再作为 .env.robot.local 配置项：即使写了 0 也保持默认开启；只在直接调用/测试里可显式关闭
    assert config.load(env_file=env_file).hmtd_ws is True
    assert config.load(env_file=env_file, hmtd_ws=False).hmtd_ws is False


def test_hmtd_ws_module_is_read_only_by_construction():
    src = (ROOT / "resources" / "tools" / "_robot" / "hmtd_ws.py").read_text(encoding="utf-8")
    assert src.count("ws.send(") == 1  # 只有认证帧那一处发送
    assert '"token": token' in src
    assert "/api/local/command" not in src
    assert "def submit" not in src


def test_measurements_from_state_freshness_covers_temperature_and_capture():
    now = 1_000_000
    state = {"type": "state", "measurements": {
        "position": {"status": "LIVE", "received_at": now - 1000,
                     "value": {"p": 1.0, "t": 2.0, "z": 3.0}},
        "temperature": {"status": "LIVE", "received_at": now - 20000,
                        "value": [{"id": 1}]},
        "temperature_capture": {"status": "LIVE", "received_at": now - 20000,
                                "value": {"request_id": "r", "max": 30}},
    }}
    got = hmtd_ws.measurements_from_state(state, now_ms=now)
    assert got["position"]["status"] == "LIVE"
    assert got["temperature"]["status"] == "STALE"
    assert got["temperature"]["value"] is None
    assert got["temperature_capture"]["status"] == "STALE"
    assert got["temperature_capture"]["value"] is None
