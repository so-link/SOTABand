"""机器狗只读解析的回归测试（数据内联，不读取 logs 目录，不访问网络）。

夹具是 2026-12-21 真机只读样例的脱敏/精简版本：只保留测试会用到的字段形状，
包括能力结构、状态快照、本地流列表、媒体库条目、AI 结果分组/列表/详情，以及
非回环访问本地指令接口的 403 错误体；所有编号/ID 已替换为合成值，不携带真机
设备批次信息。所有数据直接写在本文件里，仓库任何环境都能跑，不再依赖被
gitignore 的样例目录。
"""
from __future__ import annotations

import base64
import copy
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from resources.tools._robot import caps, errors, handlers, store  # noqa: E402

STATUS = {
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
                {"channel": 2, "name": "可见光", "shared_gimbal": "hmtd",
                 "actions": ["ptz_move", "ptz_stop", "ptz_center",
                             "ptz_zoom", "ptz_position"]},
                {"channel": 3, "name": "红外", "shared_gimbal": "hmtd",
                 "actions": ["ptz_move", "ptz_stop", "ptz_center",
                             "ptz_position"]},
            ]},
        },
        "extensions": {"hmtd": {
            "version": 1, "channels": [2, 3], "discovered": True,
            "model": "HM-TD5537T-7",
            "actions": [
                {"name": "status"},
                {"name": "temperature_mode"},
                {"name": "temperature_capture"},
            ],
            "telemetry": ["device", "position", "temperature",
                          "temperature_capture"],
        }},
    },
    "navigation": {
        "connected": True, "live": True, "mapId": "1000000000000000001",
        "pose_time": 1797839373143,
        "navigation": {
            "x": 12.773157748713075, "y": 4.830310282350014,
            "z": -0.4021103168911074, "yaw": 1.8819409916654373,
            "calibrated": True, "source_timestamp": 1797839367,
        },
    },
}

STREAMS = {
    "scope": "loopback", "server": "RUNNING", "error": None,
    "streams": [
        {"channel": 0, "name": "机器狗本体", "stream_id": "REAL-SAMPLE-SN-0",
         "source": "small_brain", "state": "READY",
         "rtsp_url": "rtsp://127.0.0.1:8554/live/REAL-SAMPLE-SN-0",
         "rtmp_url": "rtmp://127.0.0.1:1935/live/REAL-SAMPLE-SN-0",
         "error": None},
        {"channel": 2, "name": "云台可见光", "stream_id": "REAL-SAMPLE-SN-2",
         "source": "camera", "state": "READY",
         "rtsp_url": "rtsp://127.0.0.1:8554/live/REAL-SAMPLE-SN-2",
         "rtmp_url": "rtmp://127.0.0.1:1935/live/REAL-SAMPLE-SN-2",
         "error": None},
        {"channel": 3, "name": "云台红外", "stream_id": "REAL-SAMPLE-SN-3",
         "source": "camera", "state": "READY",
         "rtsp_url": "rtsp://127.0.0.1:8554/live/REAL-SAMPLE-SN-3",
         "rtmp_url": "rtmp://127.0.0.1:1935/live/REAL-SAMPLE-SN-3",
         "error": None},
    ],
}

MEDIA = {
    "total": 316, "page": 1, "page_size": 5,
    "items": [{
        "id": "00000000-0000-4000-8000-000000000001",
        "file_name": "00000000-0000-4000-8000-000000000001_20261220103444.jpg",
        "request_id": "req-sample-0001_2",
        "created_at": 1797734084794,
        "camera": {"type": "extension", "channel": 1},
        "channel": 2, "kind": "photo", "state": "ready", "size": 682692,
        "upload_state": "uploaded", "attempts": 1,
        "batch_id": "00000000-0000-4000-8000-000000000002",
        "error": None, "object_key": "sanitized/object",
        "bucket": "test-bucket", "endpoint": "http://192.0.2.15:9000",
        "task_id": "1000000000000000002",
    }],
}

AI_ROW = {
    "delivered": True,
    "result_id": "result-task-sample0001-000008",
    "task_id": "task-sample0001",
    "model_id": "yolov12x_smoking_rk3588",
    "model_version": "1.0.0",
    "local_stream_id": "REAL-SAMPLE-SN-2",
    "frame_timestamp": 1797839004050,
    "received_at": 1797839004050,
    "sn": "REAL-SAMPLE-SN",
    "detections": [{"class_id": 0, "class_name": "人员吸烟",
                    "confidence": 0.7065, "bbox": [783, 72, 857, 93]}],
    "pose": {"x": 12.552793822231665, "y": 4.515445825966318,
             "z": -0.41021822840488453, "yaw": 1.0427284488445854,
             "valid": True, "frame": "platform_map", "yaw_unit": "rad",
             "source_time": 1797839006730, "map_id": "1000000000000000001"},
    "ptz": {"channel": 2, "p": 359.89, "t": 0.05, "z": 1.0, "valid": True,
            "angle_unit": "deg", "zoom_unit": "ratio",
            "source_time": 1797839005358},
    "image": {"format": "jpeg", "width": 1280, "height": 720},
    "extensions": {"task_id": "1000000000000000003"},
}

AI_ALL = {
    "groups": [{"model_id": "yolov12x_smoking_rk3588",
                "task_id": "task-sample0001", "count": 158}],
    "results": [],
    "retention": "最近200条 / 32 MiB",
}

AI_FILTERED = {
    "groups": AI_ALL["groups"],
    "results": [
        AI_ROW,
        {**AI_ROW, "result_id": "result-task-sample0001-000007"},
    ],
    "retention": "最近200条 / 32 MiB",
}

# 最小可解码 JPEG 字节（只有 SOI/填充/EOI），替代真实照片 Base64。
_JPEG_SMALL = b"\xff\xd8\xff" + b"\x00" * 200 + b"\xff\xd9"
AI_DETAIL = {
    **AI_ROW,
    "image": {"format": "jpeg", "width": 16, "height": 16,
              "base64": base64.b64encode(_JPEG_SMALL).decode("ascii")},
}


class RealSampleGateway:
    """把内联的真机样例形状返回给 Adapter；不访问网络。"""

    def __init__(self):
        self.status_body = STATUS
        self.streams_body = STREAMS
        self.media_body = MEDIA
        self.ai_all = AI_ALL
        self.ai_filtered = AI_FILTERED
        self.ai_detail = AI_DETAIL
        self.media_filters = None
        self.ai_calls = []

    def status(self):
        return copy.deepcopy(self.status_body)

    def streams(self):
        return copy.deepcopy(self.streams_body)

    def media_list(self, **filters):
        self.media_filters = dict(filters)
        return copy.deepcopy(self.media_body)

    def ai_result(self, result_id):
        if result_id == self.ai_detail.get("result_id"):
            return copy.deepcopy(self.ai_detail)
        return {}

    def ai_results(self, **filters):
        self.ai_calls.append(dict(filters))
        if not filters:
            return copy.deepcopy(self.ai_all)
        first = self.ai_all["groups"][0]
        if (filters.get("model_id") == first["model_id"]
                and filters.get("task_id") == first["task_id"]):
            return copy.deepcopy(self.ai_filtered)
        return {"groups": [], "results": []}


def _ctx(gw, tmp_path):
    return {
        "gw": gw,
        "store": store.Store(str(tmp_path / "adapter.db")),
        "caps": caps.Caps(gw),
        "mission_id": "M-20261222-0001",
        "step_id": "real-sample",
        "out_dir": str(tmp_path / "out"),
        "warnings": ["mission_placeholder"],
    }


def test_real_status_sample_capabilities_and_parsers(tmp_path):
    gw = RealSampleGateway()
    status = gw.status_body
    assert status.get("sn") == "REAL-SAMPLE-SN"
    assert "extensions" not in status.get("osd", {})

    out = handlers.dispatch("robot_capabilities_get", {}, _ctx(gw, tmp_path))
    assert out["phase"] == "SUCCEEDED" and out["code"] == "OK"
    assert out["evidence"] == "gateway"
    data = out["data"]
    assert data["sn"] == "REAL-SAMPLE-SN"
    assert data["ptz_channels"] == [2, 3]
    assert data["hmtd_enabled"] is True
    assert data["online"] is True
    assert data["verified_flags"] == {}
    assert data["core_actions"] == data["control_actions"]
    assert "media_library" in data["control_actions"]
    assert "vendor_action" in data["control_actions"]
    hmtd = data["extensions"]["hmtd"]
    assert hmtd["channels"] == [2, 3]
    action_names = [a.get("name") for a in hmtd["actions"] if isinstance(a, dict)]
    assert {"status", "temperature_mode", "temperature_capture"} <= set(action_names)

    # 低层解析：真机 capabilities 能识别通道/HM/在线/位姿，但 osd 没有 HM 遥测
    assert caps.declared_channels(status) == [2, 3]
    assert caps.hmtd_enabled(status) is True
    assert caps.online_from_snapshot(status) is True
    assert caps.ptz_from_snapshot(status) is None
    assert caps.position_quality(status) == {"status": "UNKNOWN"}
    assert caps.temperature_capture_from_snapshot(status) is None
    assert caps.hmtd_action_declared(status, "temperature_capture") is True
    assert caps.hmtd_action_declared(status, "not_an_action") is False
    pose = caps.pose_from_status(status)
    assert pose["valid"] is True
    assert pose["map_id"]
    assert pose["x"] == pytest.approx(12.773157748713075)
    assert pose["yaw"] == pytest.approx(1.8819409916654373)


def test_real_streams_sample(tmp_path):
    gw = RealSampleGateway()
    out = handlers.dispatch("video_streams_get", {}, _ctx(gw, tmp_path))
    assert out["phase"] == "SUCCEEDED"
    data = out["data"]
    assert data["server"] == "RUNNING"
    assert [s["channel"] for s in data["streams"]] == [0, 2, 3]
    assert all(s["state"] == "READY" for s in data["streams"])
    assert data["streams"][0]["stream_id"].endswith("-0")
    assert data["streams"][1]["stream_id"].endswith("-2")
    assert data["streams"][2]["stream_id"].endswith("-3")
    assert data["streams"][0]["rtsp_url"].startswith("rtsp://127.0.0.1:8554/")


def test_real_media_library_sample(tmp_path):
    gw = RealSampleGateway()
    out = handlers.dispatch(
        "media_files_get",
        {"page": 1, "page_size": 5, "task_id": "task-x", "request_id": "  "},
        _ctx(gw, tmp_path),
    )
    assert gw.media_filters == {"page": 1, "page_size": 5, "task_id": "task-x"}
    assert out["phase"] == "SUCCEEDED"
    data = out["data"]
    assert data["total"] == 316
    files = data["files"]
    assert len(files) == 1
    first = files[0]
    assert first == {
        "file_name": "00000000-0000-4000-8000-000000000001_20261220103444.jpg",
        "type": "photo",
        "camera": {"type": "extension", "channel": 1},
        "state": "ready",
        "task_id": "1000000000000000002",
        "created_at": 1797734084794,
        "size_bytes": 682692,
        "file_id": "00000000-0000-4000-8000-000000000001",
        "upload_state": "uploaded",
        "request_id": "req-sample-0001_2",
    }


def test_real_ai_results_groups_fallback_and_filtered_list(tmp_path):
    gw = RealSampleGateway()
    ctx = _ctx(gw, tmp_path)
    out = handlers.dispatch("ai_results_get", {"limit": 3}, ctx)
    assert out["phase"] == "SUCCEEDED"
    data = out["data"]
    assert data["count"] == 158
    assert len(data["results"]) == 2
    for row in data["results"]:
        assert row["result_id"]
        assert row["model_id"] == "yolov12x_smoking_rk3588"
        assert row["task_id"] == "task-sample0001"
        assert row.get("model_version")
        assert "image" not in row and "base64" not in row
    assert any(c.get("model_id") == "yolov12x_smoking_rk3588" for c in gw.ai_calls)
    assert "base64" not in json.dumps(out, ensure_ascii=False)

    gw2 = RealSampleGateway()
    out2 = handlers.dispatch(
        "ai_results_get",
        {"model_id": "yolov12x_smoking_rk3588",
         "task_id": "task-sample0001", "limit": 10},
        _ctx(gw2, tmp_path),
    )
    assert out2["phase"] == "SUCCEEDED"
    assert out2["data"]["count"] == 158
    assert len(out2["data"]["results"]) == 2
    assert gw2.ai_calls == [{"model_id": "yolov12x_smoking_rk3588",
                             "task_id": "task-sample0001"}]


def test_real_ai_result_detail_decodes_image(tmp_path):
    gw = RealSampleGateway()
    detail = gw.ai_detail
    out = handlers.dispatch("ai_results_get",
                            {"result_id": detail["result_id"]},
                            _ctx(gw, tmp_path))
    assert out["phase"] == "SUCCEEDED"
    data = out["data"]
    assert data["result_id"] == detail["result_id"]
    assert data["model_version"] == detail["model_version"]
    assert data["detections"] == detail["detections"]
    assert data["pose"] == detail["pose"]
    assert data["ptz"] == detail["ptz"]
    image_path = Path(data["image_path"])
    assert image_path.is_file()
    raw = image_path.read_bytes()
    assert raw.startswith(b"\xff\xd8\xff")
    assert len(raw) > 100
    assert "base64" not in json.dumps(out, ensure_ascii=False)


def test_real_local_only_403_mapping():
    sample = {"code": "LOCAL_ONLY"}
    assert sample == {"code": "LOCAL_ONLY"}
    assert errors.map_http(403) == ("PRECONDITION_FAILED", False)
    assert errors.is_retryable("PRECONDITION_FAILED") is False
