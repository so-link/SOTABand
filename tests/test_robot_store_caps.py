"""存储、业务幂等、能力缓存的单测。"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from resources.tools._robot import caps, dedup, store  # noqa: E402


def test_store_roundtrip(tmp_path):
    s = store.Store(str(tmp_path / "adapter.db"))
    s.remember_request("r1", "ptz_position_set", "control", {"version": "1.1"})
    s.update_outcome("r1", {"phase": "SUCCEEDED", "final": True})
    s.save_result("r1", {"phase": "SUCCEEDED", "final": True})
    assert s.get_result("r1")["phase"] == "SUCCEEDED"
    s.audit("r1", "ptz_position_set", "SUCCEEDED", "telemetry", None, 120)
    s.record_media("f1", "f1.jpg", "/tmp/f1.jpg", "hash")
    assert s.get_result("missing") is None


def test_dedup_window(tmp_path):
    s = store.Store(str(tmp_path / "adapter.db"))
    key = dedup.biz_key("alert-1", "recheck-01", "ptz_position")
    assert dedup.lookup(s, key) is None
    dedup.remember(s, key, "req-1")
    assert dedup.lookup(s, key) == "req-1"
    # 窗口设 0 秒，视为过期
    assert dedup.lookup(s, key, window_s=0) is None


class FakeGw:
    def __init__(self):
        self.calls = 0
        self.ptz = {"p": 30.0, "t": -10.0, "z": 2.0}

    def status(self):
        self.calls += 1
        return {
            "sn": "SIM-1",
            "robot_online": True,
            "capabilities": {
                "core": {"ptz": {"channels": [{"channel": 2}, {"channel": 3}]}},
                "extensions": {"hmtd": {"channels": [2, 3]}},
            },
            "osd": {"extensions": {"hmtd": {"enabled": True,
                                            "measurements": {"position": {
                                                "status": "LIVE", "value": dict(self.ptz)}}}}},
        }


def test_caps_cache_and_realtime_ptz():
    gw = FakeGw()
    c = caps.Caps(gw, max_age_s=60)
    assert c.has_channel(2) is True
    assert c.has_channel(5) is False
    first = gw.calls
    assert c.get()["sn"] == "SIM-1"
    assert gw.calls == first          # 缓存命中，不再请求

    # 云台角度必须实时读
    assert c.current_ptz()["p"] == 30.0
    gw.ptz = {"p": 45.0, "t": -20.0, "z": 4.0}
    assert c.current_ptz()["p"] == 45.0
    assert gw.calls > first


def test_within_tolerance():
    assert caps.within_tolerance({"p": 30.5, "t": -10.0, "z": 2.1},
                                 {"p": 30, "t": -10, "z": 2}) is True
    assert caps.within_tolerance({"p": 35.0, "t": -10.0, "z": 2.0},
                                 {"p": 30}) is False
    assert caps.within_tolerance(None, {"p": 30}) is False
    # p 轴 0/360 跨零点按圆周最短距离判断
    assert caps.within_tolerance({"p": 359.8}, {"p": 0}) is True
    assert caps.within_tolerance({"p": 0.2}, {"p": 360}) is True
    assert caps.within_tolerance({"p": 2.0}, {"p": 0}) is False


def test_caps_supports_real_status_flat_osd_and_robot_online():
    """真机 /api/status：osd 是 OSD 的 data 本身（无 data 包装），在线字段为 robot_online。"""
    snap = {
        "sn": "REAL-SN",
        "robot_online": True,
        "capabilities": {
            "core": {"control_actions": ["ptz_position", "ptz_stop"]},
            "extensions": {"hmtd": {
                "version": 1, "channels": [2, 3],
                "actions": [{"name": "temperature_capture"}]}},
        },
        "osd": {
            "core": {"connection": {"online": True}},
            "extensions": {"hmtd": {
                "enabled": True, "online": True, "channels": [2, 3],
                "measurements": {"position": {
                    "status": "LIVE", "received_at": 123, "age_ms": 5,
                    "value": {"p": 12.5, "t": -3.0, "z": 2.0}}}}},
        },
    }
    assert caps.declared_channels(snap) == [2, 3]
    assert caps.online_from_snapshot(snap) is True
    assert caps.hmtd_enabled(snap) is True
    assert caps.ptz_from_snapshot(snap) == {"p": 12.5, "t": -3.0, "z": 2.0}
    q = caps.position_quality(snap)
    assert q == {"status": "LIVE", "received_at": 123, "age_ms": 5}
    assert caps.hmtd_action_declared(snap, "temperature_capture") is True
    assert caps.hmtd_action_declared(snap, "other_action") is False

    # 没有动作清单时返回 None，由启用状态兜底；robot_online=false 表示离线
    snap2 = {"robot_online": False,
             "capabilities": {"extensions": {"hmtd": {"channels": [2, 3]}}},
             "osd": {"extensions": {"hmtd": {"enabled": False}}}}
    assert caps.online_from_snapshot(snap2) is False
    assert caps.hmtd_enabled(snap2) is False
    assert caps.hmtd_action_declared(snap2, "temperature_capture") is None
