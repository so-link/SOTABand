"""只读四件套（observe.py）与能力/位姿解析（caps.py）的分支覆盖测试。

不含真机样例；全部用可配置的进程内假网关覆盖正常、异常、缺字段、空结果、
畸形返回等分支，配合 test_robot_observe_real_samples.py 的真实返回结构测试。
"""
from __future__ import annotations

import base64
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from resources.tools._robot import caps, handlers, store  # noqa: E402
from resources.tools._robot.handlers import observe  # noqa: E402
from resources.tools._robot.local_http import GatewayError  # noqa: E402

JPEG_B64 = base64.b64encode(b"\xff\xd8\xff" + b"x" * 16).decode("ascii")


class StubGateway:
    def __init__(self):
        self.status_exc = None
        self.streams_exc = None
        self.media_exc = None
        self.ai_result_exc = None
        self.ai_results_exc = None
        self.status_body = {
            "sn": "S-1",
            "robot_online": True,
            "capabilities": {
                "core": {"control_actions": ["ptz_stop"],
                         "ptz": {"channels": [{"channel": 2}]}},
                "extensions": {"hmtd": {"channels": [2],
                                        "actions": [{"name": "status"}]}},
            },
            "osd": {},
        }
        self.streams_body = {
            "server": "RUNNING",
            "streams": [{"channel": 2, "name": "n", "stream_id": "s",
                         "state": "READY", "rtsp_url": "rtsp://x"}],
        }
        self.media_body = {"total": 0, "items": []}
        self.ai_result_body = {}
        self.ai_results_body = {"count": 0, "results": []}
        self.ai_results_fn = None
        self.last_ai_filters = []
        self.last_media_filters = None

    def status(self):
        if self.status_exc:
            raise self.status_exc
        return self.status_body

    def streams(self):
        if self.streams_exc:
            raise self.streams_exc
        return self.streams_body

    def media_list(self, **filters):
        self.last_media_filters = dict(filters)
        if self.media_exc:
            raise self.media_exc
        return self.media_body

    def ai_result(self, result_id):
        if self.ai_result_exc:
            raise self.ai_result_exc
        return self.ai_result_body

    def ai_results(self, **filters):
        self.last_ai_filters.append(dict(filters))
        if self.ai_results_exc:
            raise self.ai_results_exc
        if self.ai_results_fn is not None:
            return self.ai_results_fn(**filters)
        return self.ai_results_body


def _ctx(gw, tmp_path=None, **extra):
    ctx = {
        "gw": gw,
        "mission_id": "M-20261222-0001",
        "step_id": "branch-test",
        "out_dir": str(tmp_path / "out") if tmp_path is not None else ".",
        "warnings": [],
    }
    if tmp_path is not None:
        ctx["store"] = store.Store(str(tmp_path / "adapter.db"))
        ctx["caps"] = caps.Caps(gw)
    ctx.update(extra)
    return ctx


# ── observe.py 私有辅助函数 ──────────────────────────────────

def test_observe_helper_detail_message_and_error_detection():
    assert observe._detail_message({"detail": "d"}) == "d"
    assert observe._detail_message({"detail": {"a": 1}}) == "{'a': 1}"
    assert observe._detail_message({"detail": "x" * 300}) == "x" * 300
    long_detail = observe._detail_message({"detail": {"k": "v" * 300}})
    assert len(long_detail) == 200
    assert long_detail == str({"k": "v" * 300})[:200]
    assert observe._detail_message({"detail": "", "message": "m"}) == "m"
    assert observe._detail_message({"message": 123}) is None
    assert observe._detail_message("notadict") is None

    assert observe._looks_like_error("notadict", ("x",)) is True
    assert observe._looks_like_error({"x": 1}, ("x",)) is False
    assert observe._looks_like_error({"detail": "bad"}, ("x",)) is True
    assert observe._looks_like_error({"error": "bad"}, ("x",)) is True
    assert observe._looks_like_error({"error": None}, ("x",)) is True
    assert observe._looks_like_error({}, ("x",)) is True
    assert observe._detail_message({"error": "bad"}) == "bad"
    assert observe._detail_message({"error": "e", "message": "m"}) == "m"
    assert observe._looks_like_error({"code": "LOCAL_ONLY"}, ("x",)) is True
    assert observe._looks_like_error({"raw": "oops"}, ("x",)) is True


# ── observe.py capabilities ──────────────────────────────────

def test_capabilities_error_and_fallback_branches(tmp_path):
    gw = StubGateway()
    gw.status_exc = GatewayError("down")
    out = handlers.dispatch("robot_capabilities_get", {}, _ctx(gw, tmp_path))
    assert out["phase"] == "FAILED" and out["code"] == "NOT_ONLINE"
    assert out["retryable"] is True

    gw.status_exc = None
    gw.status_body = {"detail": "bad status"}
    out = handlers.dispatch("robot_capabilities_get", {}, _ctx(gw, tmp_path))
    assert out["phase"] == "REJECTED" and out["code"] == "PRECONDITION_FAILED"
    assert out["message"] == "bad status"

    gw.status_body = {"error": "x", "message": "msg"}
    out = handlers.dispatch("robot_capabilities_get", {}, _ctx(gw, tmp_path))
    assert out["code"] == "PRECONDITION_FAILED" and out["message"] == "msg"

    gw.status_body = "notadict"
    out = handlers.dispatch("robot_capabilities_get", {}, _ctx(gw, tmp_path))
    assert out["phase"] == "REJECTED" and out["code"] == "PRECONDITION_FAILED"
    assert out["message"] == "状态快照格式异常"

    gw.status_body = {"error": "x"}
    out = handlers.dispatch("robot_capabilities_get", {}, _ctx(gw, tmp_path))
    assert out["code"] == "PRECONDITION_FAILED"
    assert out["message"] == "x"

    # 扁平快照（没有 capabilities 包装）+ 顶层 control_actions + 在线来自 robot_online
    gw.status_body = {"sn": "flat", "control_actions": ["ptz_stop"],
                      "robot_online": False}
    out = handlers.dispatch("robot_capabilities_get", {}, _ctx(gw, tmp_path))
    assert out["phase"] == "SUCCEEDED"
    assert out["data"]["control_actions"] == ["ptz_stop"]
    assert out["data"]["core_actions"] == ["ptz_stop"]
    assert out["data"]["extensions"] == {}
    assert out["data"]["online"] is False
    assert out["data"]["ptz_channels"] == []

    # 缺 control_actions 给警告；ctx 原有警告去重
    gw.status_body = {"sn": "no-actions", "capabilities": {"core": {}},
                      "osd": {}}
    out = handlers.dispatch("robot_capabilities_get", {},
                            _ctx(gw, tmp_path,
                                 warnings=["control_actions_missing"]))
    assert out["data"]["control_actions"] == []
    assert out["warnings"].count("control_actions_missing") == 1

    # control_actions 不是 list，也没有顶层回退
    gw.status_body = {"sn": "bad-actions",
                      "capabilities": {"core": {"control_actions": "x"}}}
    out = handlers.dispatch("robot_capabilities_get", {}, _ctx(gw, tmp_path))
    assert out["data"]["control_actions"] == []
    assert "control_actions_missing" in out["warnings"]

    # 没有 store 时也能返回（_persist 直接返回）
    out = handlers.dispatch("robot_capabilities_get", {},
                            {"gw": gw, "mission_id": "M", "step_id": "S"})
    assert out["phase"] == "SUCCEEDED"


# ── observe.py streams ───────────────────────────────────────

def test_streams_error_and_field_branches(tmp_path):
    gw = StubGateway()
    gw.streams_exc = GatewayError("down")
    out = handlers.dispatch("video_streams_get", {}, _ctx(gw, tmp_path))
    assert out["phase"] == "FAILED" and out["code"] == "NOT_ONLINE"
    assert out["retryable"] is True

    gw.streams_exc = None
    gw.streams_body = ["notadict"]
    out = handlers.dispatch("video_streams_get", {}, _ctx(gw, tmp_path))
    assert out["phase"] == "REJECTED" and out["code"] == "PRECONDITION_FAILED"
    assert out["message"] == "视频流状态格式异常"

    gw.streams_body = {"error": "x"}
    out = handlers.dispatch("video_streams_get", {}, _ctx(gw, tmp_path))
    assert out["phase"] == "REJECTED" and out["code"] == "PRECONDITION_FAILED"
    assert out["message"] == "x"

    gw.streams_body = {"error": "x", "message": "bad streams"}
    out = handlers.dispatch("video_streams_get", {}, _ctx(gw, tmp_path))
    assert out["code"] == "PRECONDITION_FAILED" and out["message"] == "bad streams"

    gw.streams_body = {"server": "RUNNING", "streams": ["bad", {"channel": 3}]}
    out = handlers.dispatch("video_streams_get", {}, _ctx(gw, tmp_path))
    assert out["phase"] == "SUCCEEDED"
    assert len(out["data"]["streams"]) == 1
    row = out["data"]["streams"][0]
    assert row["channel"] == 3
    assert row["name"] is None and row["state"] is None
    assert set(row) == {"channel", "name", "stream_id", "state",
                        "rtsp_url", "rtmp_url", "error", "source"}

    gw.streams_body = {}
    out = handlers.dispatch("video_streams_get", {}, _ctx(gw, tmp_path))
    assert out["phase"] == "REJECTED" and out["code"] == "PRECONDITION_FAILED"
    assert out["message"] == "视频流状态格式异常"


# ── observe.py ai_results ────────────────────────────────────

def test_ai_results_single_and_validation_branches(tmp_path):
    gw = StubGateway()
    out = handlers.dispatch("ai_results_get", {"result_id": 123},
                            _ctx(gw, tmp_path))
    assert out["phase"] == "REJECTED" and out["code"] == "INVALID_PARAMS"

    gw.ai_result_exc = GatewayError("down")
    out = handlers.dispatch("ai_results_get", {"result_id": "r1"},
                            _ctx(gw, tmp_path))
    assert out["phase"] == "FAILED" and out["code"] == "NOT_ONLINE"
    assert out["retryable"] is True

    gw.ai_result_exc = None
    gw.ai_result_body = {}
    out = handlers.dispatch("ai_results_get", {"result_id": "missing"},
                            _ctx(gw, tmp_path))
    assert out["phase"] == "FAILED" and out["code"] == "MEDIA_FAILED"
    assert out["retryable"] is True

    gw.ai_result_body = {"result_id": "bad-img",
                         "image": {"format": "jpeg", "base64": "not-base64!"}}
    out = handlers.dispatch("ai_results_get", {"result_id": "bad-img"},
                            _ctx(gw, tmp_path))
    assert out["phase"] == "FAILED" and out["code"] == "MEDIA_FAILED"

    gw.ai_result_body = {
        "result_id": "r-syn",
        "task_id": "t1",
        "model_id": "m1",
        "frame_timestamp": 123,
        "image": {"format": "jpeg", "base64": JPEG_B64},
        "detections": [{"class_name": "garbage"}],
        "pose": {"x": 1, "valid": True},
        "ptz": {"p": 1},
        "synthetic": True,
    }
    out = handlers.dispatch("ai_results_get", {"result_id": "r-syn"},
                            _ctx(gw, tmp_path))
    assert out["phase"] == "SUCCEEDED"
    data = out["data"]
    assert data["synthetic"] is True and data["task_id"] == "t1"
    assert Path(data["image_path"]).is_file()
    assert "base64" not in str(out)

    # fetch_ai_result 始终返回 synthetic(bool)；这里伪造一个没有该键的返回，
    # 覆盖“synthetic 为 None 时不写入 data”的分支
    real_fetch = observe.media.fetch_ai_result
    try:
        observe.media.fetch_ai_result = lambda _gw, _rid, _out: {
            "result_id": "r-nosyn", "image_path": "/tmp/x.jpg"}
        out = handlers.dispatch("ai_results_get", {"result_id": "r-nosyn"},
                                _ctx(gw, tmp_path))
        assert out["phase"] == "SUCCEEDED"
        assert "synthetic" not in out["data"]
    finally:
        observe.media.fetch_ai_result = real_fetch

    for bad in (True, "3", 0, 201):
        out = handlers.dispatch("ai_results_get", {"limit": bad},
                                _ctx(gw, tmp_path))
        assert out["phase"] == "REJECTED" and out["code"] == "INVALID_PARAMS"

    for bad_filter in ({"model_id": 1}, {"task_id": 1}, {"route_task_id": 1}):
        out = handlers.dispatch("ai_results_get", bad_filter,
                                _ctx(gw, tmp_path))
        assert out["phase"] == "REJECTED" and out["code"] == "INVALID_PARAMS"


def test_ai_results_list_error_and_shape_branches(tmp_path):
    gw = StubGateway()
    gw.ai_results_body = {"results": [{"result_id": "r1"}, "bad"]}
    out = handlers.dispatch("ai_results_get",
                            {"model_id": "  ", "task_id": "", "route_task_id": " "},
                            _ctx(gw, tmp_path))
    assert out["phase"] == "SUCCEEDED"
    assert gw.last_ai_filters == [{}]  # 空白过滤条件不传
    assert out["data"]["count"] == 1
    assert [r["result_id"] for r in out["data"]["results"]] == ["r1"]

    gw.ai_results_exc = GatewayError("down")
    out = handlers.dispatch("ai_results_get", {}, _ctx(gw, tmp_path))
    assert out["phase"] == "FAILED" and out["code"] == "NOT_ONLINE"
    assert out["retryable"] is True

    gw.ai_results_exc = None
    gw.ai_results_body = ["notadict"]
    out = handlers.dispatch("ai_results_get", {}, _ctx(gw, tmp_path))
    assert out["phase"] == "REJECTED" and out["code"] == "PRECONDITION_FAILED"
    assert out["message"] == "算法结果列表格式异常"

    gw.ai_results_body = {"error": "x"}
    out = handlers.dispatch("ai_results_get", {}, _ctx(gw, tmp_path))
    assert out["phase"] == "REJECTED" and out["code"] == "PRECONDITION_FAILED"
    assert out["message"] == "x"

    gw.ai_results_body = {"error": "x", "message": "bad ai list"}
    out = handlers.dispatch("ai_results_get", {}, _ctx(gw, tmp_path))
    assert out["code"] == "PRECONDITION_FAILED" and out["message"] == "bad ai list"

    # results 与 groups 同时存在时不走 groups 回退
    gw.ai_results_body = {"count": 5, "results": [{"result_id": "r1"}],
                          "groups": [{"model_id": "m", "count": 9}]}
    out = handlers.dispatch("ai_results_get", {}, _ctx(gw, tmp_path))
    assert out["data"]["count"] == 5 and len(out["data"]["results"]) == 1

    assert observe._extract_rows([{"result_id": "x"}]) == [{"result_id": "x"}]
    assert observe._extract_rows({"results": [1]}) == [1]
    assert observe._extract_rows({"items": [2]}) == [2]
    assert observe._extract_rows({"data": [3]}) == [3]
    assert observe._extract_rows({"data": {"results": [4]}}) == [4]
    assert observe._extract_rows({"data": {"items": [5]}}) == [5]
    assert observe._extract_rows({"data": {"results": "x", "items": [6]}}) == [6]
    assert observe._extract_rows({"data": {"other": 1}}) == []
    assert observe._extract_rows({"other": 1}) == []
    assert observe._extract_rows("weird") == []


def test_ai_results_groups_edge_branches(tmp_path):
    gw = StubGateway()
    calls = []

    def fake(**filters):
        if not filters:
            return {"groups": [
                {"model_id": "m1", "task_id": "t1", "count": 3},
                {"model_id": "m2", "count": 2},
                {"count": 9},
            ], "results": []}
        calls.append(dict(filters))
        if filters.get("model_id") == "m1":
            return {"results": [{"result_id": "r1"}, {"result_id": "r1"},
                                {"result_id": "r2"}, "bad",
                                {"detections": []}]}
        if filters.get("model_id") == "m2":
            raise GatewayError("group query down")
        return {"results": []}

    gw.ai_results_fn = fake
    out = handlers.dispatch("ai_results_get", {"limit": 5},
                            _ctx(gw, tmp_path))
    assert out["phase"] == "SUCCEEDED"
    # count 来自 groups 里的整数 count 求和（含无 model_id 的分组）
    assert out["data"]["count"] == 14
    assert [r.get("result_id") for r in out["data"]["results"]] == ["r1", "r2", None]
    assert calls == [{"model_id": "m1", "task_id": "t1"},
                     {"model_id": "m2"}]
    assert "ai_group_query_failed" in out["warnings"]


# ── observe.py media_files ───────────────────────────────────

def test_media_files_validation_and_error_branches(tmp_path):
    gw = StubGateway()
    for page, page_size in ((True, 1), (0, 1), ("1", 1),
                            (1, True), (1, 0)):
        out = handlers.dispatch("media_files_get",
                                {"page": page, "page_size": page_size},
                                _ctx(gw, tmp_path))
        assert out["phase"] == "REJECTED" and out["code"] == "INVALID_PARAMS"

    for params in ({"request_id": 1}, {"task_id": 1}):
        out = handlers.dispatch("media_files_get", params, _ctx(gw, tmp_path))
        assert out["phase"] == "REJECTED" and out["code"] == "INVALID_PARAMS"

    gw.media_body = {"total": 1, "items": ["bad", {
        "file_name": "a.jpg", "kind": "photo",
        "camera": {"type": "body"}, "state": "ready", "task_id": "t",
        "created_at": 1, "size": 2}]}
    out = handlers.dispatch("media_files_get",
                            {"page": 1, "page_size": 20,
                             "request_id": "  ", "task_id": ""},
                            _ctx(gw, tmp_path))
    assert out["phase"] == "SUCCEEDED"
    assert gw.last_media_filters == {"page": 1, "page_size": 20}
    assert out["data"]["total"] == 1
    assert len(out["data"]["files"]) == 1

    gw.media_body = {"items": [{"file_name": "b.jpg"}]}
    out = handlers.dispatch("media_files_get", {}, _ctx(gw, tmp_path))
    assert out["data"]["total"] == 1
    assert out["data"]["files"][0]["file_name"] == "b.jpg"
    assert out["data"]["files"][0]["type"] is None

    gw.media_exc = GatewayError("down")
    out = handlers.dispatch("media_files_get", {}, _ctx(gw, tmp_path))
    assert out["phase"] == "FAILED" and out["code"] == "NOT_ONLINE"
    assert out["retryable"] is True

    gw.media_exc = None
    gw.media_body = ["notadict"]
    out = handlers.dispatch("media_files_get", {}, _ctx(gw, tmp_path))
    assert out["phase"] == "REJECTED" and out["code"] == "PRECONDITION_FAILED"
    assert out["message"] == "媒体列表格式异常"

    gw.media_body = {"error": "x"}
    out = handlers.dispatch("media_files_get", {}, _ctx(gw, tmp_path))
    assert out["phase"] == "REJECTED" and out["code"] == "PRECONDITION_FAILED"
    assert out["message"] == "x"

    gw.media_body = {"error": "x", "message": "bad media"}
    out = handlers.dispatch("media_files_get", {}, _ctx(gw, tmp_path))
    assert out["code"] == "PRECONDITION_FAILED" and out["message"] == "bad media"


# ── caps.py 分支 ─────────────────────────────────────────────

def test_caps_malformed_and_channel_parsing_branches():
    assert caps.declared_channels(None) == []
    assert caps.declared_channels("notadict") == []
    assert caps.declared_channels({}) == []
    assert caps.declared_channels({"capabilities": "x"}) == []
    assert caps.declared_channels(
        {"capabilities": {"extensions": "x", "core": "x"}}) == []
    assert caps.declared_channels(
        {"capabilities": {"extensions": {"hmtd": {"channels": "x"}},
                          "core": {"ptz": {"channels": "x"}}}}) == []
    assert caps.declared_channels(
        {"capabilities": {"extensions": {"hmtd": "x"},
                          "core": {"ptz": {"channels": [2]}}}}) == [2]
    assert caps.declared_channels(
        {"capabilities": {"extensions": {"hmtd": {"channels": [2]}},
                          "core": {"ptz": {"channels": [
                              {"channel": 2}, {"channel": "3"}, "5", 6,
                              True, "bad", {"channel": True}, {}]}}}}) == [2, 3, 5, 6]
    snap = {"capabilities": {
        "extensions": {"hmtd": {"channels": [2, "3", True, "x", 2.5, " 4 "]}},
        "core": {"ptz": {"channels": [{"channel": 2}, {"channel": "3"},
                                      "5", 6]}},
    }}
    assert caps.declared_channels(snap) == [2, 3, 4, 5, 6]


def test_caps_position_temperature_hmtd_online_branches():
    bad_snaps = [
        None, {}, {"osd": "x"}, {"osd": {}},
        {"osd": {"extensions": "x"}},
        {"osd": {"extensions": {}}},
        {"osd": {"extensions": {"hmtd": "x"}}},
        {"osd": {"extensions": {"hmtd": {}}}},
        {"osd": {"extensions": {"hmtd": {"measurements": "x"}}}},
        {"osd": {"extensions": {"hmtd": {"measurements": {}}}}},
        {"osd": {"extensions": {"hmtd": {
            "measurements": {"position": "x", "temperature_capture": "x"}}}}},
    ]
    for snap in bad_snaps:
        assert caps.ptz_from_snapshot(snap) is None
        assert caps.position_quality(snap) == {"status": "UNKNOWN"}
        assert caps.temperature_capture_from_snapshot(snap) is None

    snap = {"osd": {"extensions": {"hmtd": {"measurements": {
        "position": {"status": "LIVE", "received_at": 1, "age_ms": 2,
                     "value": {"p": 1, "t": True, "z": 2.5}},
        "temperature_capture": {"status": "LIVE",
                                "value": {"request_id": "r", "max": 3.5}},
    }}}}}
    assert caps.ptz_from_snapshot(snap) == {"p": 1.0, "t": None, "z": 2.5}
    assert caps.position_quality(snap) == {
        "status": "LIVE", "received_at": 1, "age_ms": 2}
    assert caps.temperature_capture_from_snapshot(snap) == {
        "request_id": "r", "max": 3.5}

    snap2 = {"osd": {"extensions": {"hmtd": {"measurements": {
        "position": {"value": {"p": True, "t": "x"}},
        "temperature_capture": {"value": "bad"},
    }}}}}
    assert caps.ptz_from_snapshot(snap2) is None
    assert caps.position_quality(snap2) == {
        "status": "UNKNOWN", "received_at": None, "age_ms": None}
    assert caps.temperature_capture_from_snapshot(snap2) is None

    snap3 = {"osd": {"extensions": {"hmtd": {"measurements": {
        "position": {"value": "notdict"},
        "temperature_capture": {"value": None},
    }}}}}
    assert caps.ptz_from_snapshot(snap3) is None
    assert caps.temperature_capture_from_snapshot(snap3) is None

    # hmtd_enabled 各分支
    assert caps.hmtd_enabled({"osd": {"extensions": {"hmtd": {"enabled": False}}},
                              "capabilities": {"extensions": {"hmtd": {}}}}) is False
    assert caps.hmtd_enabled({"osd": {"extensions": {"hmtd": {"enabled": True}}}}) is True
    assert caps.hmtd_enabled({"osd": {"extensions": {"hmtd": {"enabled": "yes"}}},
                              "capabilities": {"extensions": {"hmtd": {}}}}) is True
    assert caps.hmtd_enabled({"osd": {}, "capabilities": {}}) is False
    # 只有 core.ptz.channels[2] 而无 extensions.hmtd：不认作 HM 扩展已启用
    assert caps.hmtd_enabled({"osd": {}, "capabilities": {
        "core": {"ptz": {"channels": [2]}}}}) is False
    assert caps.hmtd_enabled(None) is False

    # hmtd_action_declared 各分支
    assert caps.hmtd_action_declared(None, "x") is None
    assert caps.hmtd_action_declared({}, "x") is None
    assert caps.hmtd_action_declared(
        {"capabilities": {"extensions": {"hmtd": {}}}}, "x") is None
    assert caps.hmtd_action_declared(
        {"capabilities": {"extensions": {"hmtd": {"actions": "x"}}}}, "x") is None
    assert caps.hmtd_action_declared(
        {"capabilities": {"extensions": {"hmtd": {"actions": ["x"]}}}}, "x") is True
    assert caps.hmtd_action_declared(
        {"capabilities": {"extensions": {"hmtd": {"actions": [{"action": "y"}]}}}},
        "y") is True
    assert caps.hmtd_action_declared(
        {"capabilities": {"extensions": {"hmtd": {"actions": ["z"]}}}}, "x") is False

    # online_from_snapshot 各分支
    assert caps.online_from_snapshot(None) is False
    assert caps.online_from_snapshot({"robot_online": True}) is True
    assert caps.online_from_snapshot({"robot_online": False}) is False
    assert caps.online_from_snapshot(
        {"osd": {"core": {"connection": {"online": True}}}}) is True
    assert caps.online_from_snapshot(
        {"osd": {"core": {"connection": {"online": False}}}}) is False
    assert caps.online_from_snapshot({"osd": {"core": {}}}) is False
    assert caps.online_from_snapshot(
        {"osd": {"core": {"connection": {"online": "yes"}}}}) is False
    assert caps.online_from_snapshot(
        {"robot_online": "yes", "osd": "x"}) is False


def test_caps_pose_and_normalize_branches():
    empty = {"x": 0.0, "y": 0.0, "z": 0.0, "yaw": 0.0, "valid": False,
             "frame": None, "yaw_unit": None, "source_time": None, "map_id": None}
    assert caps.pose_from_status(None) == empty

    snap = {"pose": {"x": 1, "y": 2, "z": 3, "yaw": 4, "valid": True,
                     "map_id": "m1", "frame": "f", "yaw_unit": "deg",
                     "source_time": 10},
            "navigation": {"live": False, "mapId": "navmap", "pose_time": 20,
                           "navigation": {"x": 9, "calibrated": True}}}
    assert caps.pose_from_status(snap) == {
        "x": 1.0, "y": 2.0, "z": 3.0, "yaw": 4.0, "valid": True,
        "frame": "f", "yaw_unit": "deg", "source_time": 10, "map_id": "m1"}

    # 无 pose：数值取 navigation.navigation；valid 需 calibrated 且 live=True
    snap2 = {"navigation": {
        "live": True, "mapId": "map-x", "pose_time": 5.5,
        "navigation": {"x": 1, "y": True, "calibrated": True,
                       "source_timestamp": 99}}}
    pose2 = caps.pose_from_status(snap2)
    assert pose2["x"] == 1.0 and pose2["y"] == 0.0
    assert pose2["valid"] is True
    assert pose2["map_id"] == "map-x"
    assert pose2["yaw_unit"] == "rad"
    assert pose2["source_time"] == 5

    # live=False 时即使 calibrated=True 也判无效并清零
    snap3 = {"navigation": {"live": False, "mapId": "m",
                            "navigation": {"x": 1, "y": 2, "z": 3, "yaw": 4,
                                           "calibrated": True}}}
    pose3 = caps.pose_from_status(snap3)
    assert pose3["valid"] is False
    assert (pose3["x"], pose3["y"], pose3["z"], pose3["yaw"]) == (0.0,) * 4

    # 扁平 navigation（没有内层 navigation）
    snap4 = {"navigation": {"live": True, "x": 7, "calibrated": True,
                            "map_id": "flatmap", "source_timestamp": "bad"}}
    pose4 = caps.pose_from_status(snap4)
    assert pose4["x"] == 7.0 and pose4["valid"] is True
    assert pose4["map_id"] == "flatmap"
    assert pose4["source_time"] is None

    # 显式 valid 非 bool 走 navigation；pose.frame 非 str 丢弃；pose 数字缺失取 nav
    snap5 = {"pose": {"x": True, "frame": 123, "yaw_unit": 5, "valid": "yes"},
             "navigation": {"live": True, "mapId": "m",
                            "navigation": {"x": 8, "calibrated": True}}}
    pose5 = caps.pose_from_status(snap5)
    assert pose5["x"] == 8.0 and pose5["frame"] is None
    assert pose5["yaw_unit"] == "rad" and pose5["valid"] is True

    # map_id 缺省，pose.frame 存在也不当 map_id
    snap6 = {"pose": {"frame": "platform_map", "valid": True}}
    assert caps.pose_from_status(snap6)["map_id"] is None

    assert caps.normalize_pose("x") is None
    assert caps.normalize_pose({"valid": "yes", "x": 5, "mapId": "m",
                                "source_time": "bad", "frame": 1,
                                "yaw_unit": 2}) == {
        "x": 0.0, "y": 0.0, "z": 0.0, "yaw": 0.0, "valid": False,
        "frame": None, "yaw_unit": None, "source_time": None, "map_id": "m"}
    assert caps.normalize_pose({"valid": True, "x": 1, "y": 2, "z": 3,
                                "yaw": 4, "map_id": "mm", "frame": "f",
                                "yaw_unit": "rad", "source_time": 12}) == {
        "x": 1.0, "y": 2.0, "z": 3.0, "yaw": 4.0, "valid": True,
        "frame": "f", "yaw_unit": "rad", "source_time": 12, "map_id": "mm"}

    assert caps.normalize_ptz(None) is None
    assert caps.normalize_ptz({"p": True, "t": "x"}) is None
    assert caps.normalize_ptz({"p": 1, "t": 2.5, "z": True}) == {
        "p": 1.0, "t": 2.5, "z": None}
    assert caps._pick_number({"x": True, "y": "bad", "z": 2}, ("x", "y", "z")) == 2.0
    assert caps._pick_number({"x": None}, ("x",)) is None


def test_caps_cache_and_tolerance_branches():
    class G:
        def __init__(self):
            self.calls = 0
            self.body = None

        def status(self):
            self.calls += 1
            return self.body

    gw = G()
    c = caps.Caps(gw, max_age_s=60)
    assert c.get() == {}
    assert c.get() == {} and gw.calls == 1
    c._fetched_at -= 100  # 模拟过期
    c.get()
    assert gw.calls == 2
    gw.body = {"capabilities": {"extensions": {"hmtd": {"channels": [2]}}}}
    c.get(force=True)
    assert c.has_channel(2) is True and c.has_channel(3) is False
    gw.body = {"osd": {"extensions": {"hmtd": {"measurements": {
        "position": {"status": "LIVE",
                     "value": {"p": 1.0, "t": 2.0, "z": 3.0}}}}}}}
    assert c.current_ptz() == {"p": 1.0, "t": 2.0, "z": 3.0}
    gw.body = None
    assert c.current_ptz() is None
    assert c.get(force=True) == {}

    assert caps.within_tolerance(None, {"p": 1}) is False
    assert caps.within_tolerance({}, {"p": 1}) is False
    assert caps.within_tolerance({"p": 1}, {}) is True
    assert caps.within_tolerance({"t": 1}, {"p": 1}) is False
    assert caps.within_tolerance({"p": 1}, {"p": 1, "t": 0}) is False
    assert caps.within_tolerance({"p": 2.2}, {"p": 1}) is False
    assert caps.within_tolerance({"p": 1.9, "t": 0, "z": 1.2},
                                 {"p": 1, "t": 0, "z": 1}) is True
    assert caps.within_tolerance({"z": 1.21}, {"z": 1}) is False


def test_fail_gateway_maps_http_status(tmp_path):
    gw = StubGateway()
    gw.status_exc = GatewayError("denied", status_code=401)
    out = handlers.dispatch("robot_capabilities_get", {}, _ctx(gw, tmp_path))
    assert out["phase"] == "REJECTED" and out["code"] == "PRECONDITION_FAILED"
    assert out["retryable"] is False
    assert "读取能力失败" in (out["message"] or "")

    gw.status_exc = GatewayError("busy", status_code=503)
    out = handlers.dispatch("robot_capabilities_get", {}, _ctx(gw, tmp_path))
    assert out["phase"] == "FAILED" and out["code"] == "NOT_ONLINE"
    assert out["retryable"] is True


def test_streams_passthrough_scope_and_error(tmp_path):
    gw = StubGateway()
    gw.streams_body = {"server": "RUNNING", "scope": "loopback", "error": None,
                       "streams": []}
    out = handlers.dispatch("video_streams_get", {}, _ctx(gw, tmp_path))
    assert out["data"] == {"server": "RUNNING", "scope": "loopback",
                           "error": None, "streams": []}


def test_ai_results_groups_keep_caller_filters(tmp_path):
    gw = StubGateway()
    calls = []

    def fake(**filters):
        calls.append(dict(filters))
        if len(calls) == 1:
            return {"groups": [
                {"model_id": "m1", "task_id": "t1", "count": 1},
                {"model_id": "m2", "task_id": "t2", "count": 1},
            ], "results": []}
        return {"results": [{"result_id": "r1", "model_id": filters.get("model_id"),
                             "model_version": "v1"}]}

    gw.ai_results_fn = fake
    out = handlers.dispatch(
        "ai_results_get",
        {"route_task_id": "rt1", "model_id": "m1", "limit": 5},
        _ctx(gw, tmp_path))
    assert out["phase"] == "SUCCEEDED"
    assert calls == [
        {"model_id": "m1", "route_task_id": "rt1"},
        {"model_id": "m1", "task_id": "t1", "route_task_id": "rt1"},
    ]
    assert out["data"]["results"][0]["model_version"] == "v1"


def test_pose_source_timestamp_seconds_converted_to_ms():
    snap = {"navigation": {"live": True, "mapId": "m",
                           "navigation": {"x": 1, "calibrated": True,
                                          "source_timestamp": 1797930930}}}
    assert caps.pose_from_status(snap)["source_time"] == 1797930930000


def test_non_live_measurements_are_ignored():
    snap = {"osd": {"extensions": {"hmtd": {"measurements": {
        "position": {"status": "STALE", "value": {"p": 1, "t": 2, "z": 3}},
        "temperature_capture": {"status": "STALE",
                                "value": {"request_id": "r", "max": 3.5}},
    }}}}}
    assert caps.ptz_from_snapshot(snap) is None
    assert caps.temperature_capture_from_snapshot(snap) is None


def test_fail_gateway_status_200_non_json_maps_internal_error(tmp_path):
    gw = StubGateway()
    gw.status_exc = GatewayError("响应不是 JSON", status_code=200)
    out = handlers.dispatch("robot_capabilities_get", {}, _ctx(gw, tmp_path))
    assert out["phase"] == "FAILED" and out["code"] == "INTERNAL_ERROR"
    assert out["retryable"] is False
