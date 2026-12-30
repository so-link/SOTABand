"""2026-12-22 真机只读样例形状的解析回归（数据内联，不读取 logs 目录）。

夹具取自 2026-12-22 网关 1.3.0 只读样例的脱敏/精简版本：状态能力块、HM 只读
WebSocket 首帧 state、媒体库条目、下载/预览响应形状；所有编号/ID 已替换为合成值。
数据直接写在本文件里，不再依赖被 gitignore 的样例目录。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from resources.tools._robot import caps, handlers, hmtd_ws, local_http, store  # noqa: E402

STATUS_122 = {
    "sn": "REAL-SAMPLE-SN",
    "gateway_version": "1.3.0",
    "robot_online": True,
    "sdk_online": False,
    "osd": {
        "sn": "REAL-SAMPLE-SN", "authority": {}, "battery": {}, "control": {},
        "debug": {}, "device_status": {}, "firmware": {}, "heartbeat": {},
        "last_seen": 0, "mode": "x", "system": {},
    },
    "capabilities": {
        "core": {
            "control_actions": [
                "stop", "move", "start_live", "stop_live", "ptz_move", "ptz_stop",
                "ptz_center", "ptz_zoom", "ptz_position", "vendor_action",
                "charge", "ai", "media_library",
            ],
            "ptz": {"channels": [
                {"channel": 2, "shared_gimbal": "hmtd",
                 "actions": ["ptz_move", "ptz_stop", "ptz_center",
                             "ptz_zoom", "ptz_position"]},
                {"channel": 3, "shared_gimbal": "hmtd",
                 "actions": ["ptz_move", "ptz_stop", "ptz_center",
                             "ptz_position"]},
            ]},
        },
        "extensions": {"hmtd": {
            "channels": [2, 3],
            "actions": [{"name": "status"}, {"name": "temperature_mode"},
                        {"name": "temperature_capture"}],
        }},
    },
    "navigation": {
        "live": True, "mapId": "1000000000000000006",
        "navigation": {
            "x": 7.340820348422025, "y": 4.11117860932274,
            "z": -0.43381826331993767, "yaw": 0.038157367640873394,
            "calibrated": True, "source_timestamp": 1797930930,
        },
    },
}

WS_STATE_122 = {
    "type": "state",
    "channels": [2, 3],
    "measurements": {
        "device": {"status": "LIVE", "received_at": 1797931285941,
                   "age_ms": 1366, "value": "HM-TD5537T-7/W/GLT"},
        "auxiliary": {"status": "LIVE", "received_at": 1797931285941,
                      "age_ms": 1366, "value": {}},
        "position": {"received_at": 1797931285941, "age_ms": 1366,
                     "status": "LIVE",
                     "value": {"p": 0.02, "t": -0.03, "z": 1.0}},
        "temperature": {"status": "LIVE", "received_at": 1797931285941,
                        "age_ms": 1366, "value": []},
        "temperature_capture": {"received_at": 1797923975192, "value": None,
                                "age_ms": 7312115, "status": "STALE"},
    },
}

MEDIA_122 = {
    "total": 316, "page": 1, "page_size": 5,
    "items": [{
        "id": "00000000-0000-4000-8000-000000000011",
        "file_name": "00000000-0000-4000-8000-000000000011_20261220103444.jpg",
        "request_id": "req-sample-0011_2",
        "created_at": 1797734084794,
        "camera": {"type": "extension", "channel": 1},
        "channel": 2, "kind": "photo", "state": "ready", "size": 682692,
        "upload_state": "uploaded", "task_id": "1000000000000000007",
    }],
}

DOWNLOAD_122 = {"url": "/media-library/download/ticket123"}
PREVIEW_122 = {"ticket": "ticket123",
               "url": "/media-library/preview/ticket123",
               "expires_in": 300}


def test_real_status_capabilities_online_and_pose():
    st = STATUS_122
    assert st["gateway_version"] == "1.3.0"
    assert caps.declared_channels(st) == [2, 3]
    assert caps.hmtd_enabled(st) is True
    assert caps.hmtd_action_declared(st, "temperature_capture") is True
    assert caps.online_from_snapshot(st) is True  # robot_online=true，不依赖 sdk_online
    pose = caps.pose_from_status(st)
    assert pose["valid"] is True
    assert pose["map_id"] == "1000000000000000006"
    assert pose["x"] != 0 or pose["y"] != 0 or pose["yaw"] != 0


def test_real_ws_state_position_and_temperature_capture_key():
    state = WS_STATE_122
    assert state["type"] == "state" and state["channels"] == [2, 3]
    raw_pos = state["measurements"]["position"]
    now = int(raw_pos["received_at"]) + 1000
    got = hmtd_ws.measurements_from_state(state, now_ms=now)
    assert got is not None
    assert got["position"]["status"] == "LIVE"
    assert got["position"]["value"] == {"p": 0.02, "t": -0.03, "z": 1.0}
    assert "temperature_capture" in got
    assert got["temperature_capture"]["value"] is None
    assert got["temperature_capture"]["status"] == "STALE"
    assert set(got) >= {"device", "auxiliary", "position", "temperature",
                        "temperature_capture"}

    snapshot = {"osd": {"extensions": {"hmtd": {
        "enabled": True, "channels": [2, 3], "measurements": got}}}}
    assert caps.ptz_from_snapshot(snapshot) == {"p": 0.02, "t": -0.03, "z": 1.0}
    assert caps.position_quality(snapshot)["status"] == "LIVE"
    assert caps.temperature_capture_from_snapshot(snapshot) is None


def test_real_media_files_exposes_id_upload_state_request_id(tmp_path):
    body = MEDIA_122

    class Gw:
        def media_list(self, **filters):
            return body

    ctx = {
        "gw": Gw(),
        "store": store.Store(str(tmp_path / "adapter.db")),
        "mission_id": "M-20261222-0001",
        "step_id": "observe-media",
        "warnings": [],
    }
    out = handlers.dispatch("media_files_get", {"page": 1, "page_size": 5}, ctx)
    assert out["phase"] == "SUCCEEDED"
    first = out["data"]["files"][0]
    assert first["file_id"] == "00000000-0000-4000-8000-000000000011"
    assert first["upload_state"] == "uploaded"
    assert first["request_id"] == "req-sample-0011_2"
    assert "synthetic" not in first


def test_real_media_download_and_preview_shapes():
    dl = DOWNLOAD_122
    url = local_http._find_download_url(dl)
    assert url is not None and url.startswith("/media-library/download/")
    assert not url.startswith("http")

    pv = PREVIEW_122
    assert set(pv) >= {"ticket", "url", "expires_in"}
    assert pv["url"].startswith("/media-library/preview/")
    assert pv["expires_in"] == 300
