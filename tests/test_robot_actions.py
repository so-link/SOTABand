"""动作适配规则（工具选择 / 白名单 / 参数边界）最小测试。"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from resources.tools._robot import actions, handlers, policy, store  # noqa: E402
from tests._robot_helpers import is_complete  # noqa: E402


def test_action_table_matches_handlers_and_policy():
    assert set(actions.ACTIONS) == set(handlers.HANDLERS) == set(policy.ACTIONS)
    assert actions.WHITELIST == frozenset(actions.ACTIONS)
    for name, spec in actions.ACTIONS.items():
        assert spec["handler"] == name
        assert isinstance(spec["entry"], str) and spec["entry"]
        assert actions.is_allowed(name)
    assert not actions.is_allowed("robot_move_body")
    assert "不在白名单" in (actions.validate("robot_move_body", {}) or "")


def test_action_parameter_boundaries():
    valid_cases = [
        ("robot_capabilities_get", {}),
        ("video_streams_get", {}),
        ("ai_results_get", {"limit": 10}),
        ("media_files_get", {"page": 1, "page_size": 20}),
        ("ptz_position_set", {"channel": 2, "p": 30, "t": -10, "z": 2}),
        ("ptz_position_set", {"p": 30}),
        ("ptz_position_set", {"channel": 3, "p": 30}),
        ("ptz_move", {"direction": "right", "duration_ms": 300, "speed": 20}),
        ("ptz_zoom", {"channel": 2, "direction": "in", "duration_ms": 300}),
        ("ptz_zoom", {"channel": 2, "direction": "stop"}),
        ("ptz_center", {"channel": 3}),
        ("ptz_stop", {}),
        ("photo_capture", {"camera_channel": 1}),
        ("photo_capture", {"camera_channel": 2}),
        ("thermal_measure_once", {"type": "point", "points": [500, 500]}),
        ("thermal_measure_once", {"type": "region", "points": [420, 610, 600, 700]}),
        ("thermal_measure_once", {"type": "region", "points": [
            {"x": 420, "y": 610}, {"x": 600, "y": 700}]}),
    ]
    for tool_id, params in valid_cases:
        assert actions.validate(tool_id, params) is None, (tool_id, params)

    invalid_cases = [
        ("ptz_position_set", {"channel": 1, "p": 10}),
        ("ptz_position_set", {"channel": 2}),
        ("ptz_position_set", {"channel": 3, "z": 2}),
        ("ptz_position_set", {"channel": 2, "p": 361}),
        ("ptz_position_set", {"channel": 2, "t": -91}),
        ("ptz_position_set", {"channel": 2, "z": 33}),
        ("ptz_position_set", {"channel": 2, "p": float("nan")}),
        ("ptz_position_set", {"channel": 2, "p": 10, "verify": "maybe"}),
        ("ptz_move", {"direction": "right", "duration_ms": 50}),
        ("ptz_move", {"direction": "right", "speed": 0}),
        ("ptz_move", {"direction": "diagonal"}),
        ("ptz_move", {"channel": 1, "direction": "right"}),
        ("ptz_zoom", {"channel": 3, "direction": "in"}),
        ("ptz_zoom", {"channel": 2, "direction": "in", "duration_ms": 501}),
        ("ptz_zoom", {"channel": 2, "direction": "zoom_in"}),
        ("ptz_center", {"channel": 1}),
        ("ptz_stop", {"channel": 0}),
        ("photo_capture", {"camera_channel": 0}),
        ("thermal_measure_once", {"type": "line", "points": [500, 500]}),
        ("thermal_measure_once", {"type": "point", "points": [500]}),
        ("thermal_measure_once", {"type": "region", "points": [1, 2, 3]}),
        ("thermal_measure_once", {"type": "region", "points": [1, 1, 1, 500]}),
        ("thermal_measure_once", {"type": "point", "points": [1001, 500]}),
    ]
    for tool_id, params in invalid_cases:
        err = actions.validate(tool_id, params)
        assert isinstance(err, str) and err, (tool_id, params)


def test_invalid_params_rejected_before_policy_and_gateway(tmp_path):
    """参数边界在安全门与网关之前拒绝：没有 gw 也能返回结构化结果并落库。"""
    db = store.Store(str(tmp_path / "adapter.db"))
    ctx = {
        "store": db,
        "mission_id": "M-20261222-0001",
        "step_id": "recheck-01",
        "alert_id": "alert-test-001",
    }
    out = handlers.dispatch("ptz_position_set", {"channel": 3, "z": 2}, ctx)
    assert is_complete(out)
    assert out["phase"] == "REJECTED"
    assert out["final"] is True
    assert out["code"] == "INVALID_PARAMS"
    assert out["retryable"] is False
    assert out["data"]["reason"] == "invalid_params"
    assert db.get_result(out["request_id"]) == out


def test_dispatch_known_action_with_missing_camera_channel_defaults():
    assert actions.validate("photo_capture", {}) is None  # 默认镜头 1（HM 可见光）
    assert actions.validate("ptz_position_set", {"p": 0}) is None
    assert actions.validate("ptz_move", {"direction": "up"}) is None
    assert isinstance(actions.validate("ptz_move", {"direction": "up", "duration_ms": float("inf")}),
                      str)


def test_read_only_action_boundaries_and_dispatch_detail(tmp_path):
    valid = [
        ("ai_results_get", {}),
        ("ai_results_get", {"limit": 200}),
        # 单条查询路径沿用 observe 现行为：不校验列表过滤参数
        ("ai_results_get", {"result_id": "r-1", "limit": 999}),
        ("ai_results_get", {"model_id": "m", "task_id": "t", "route_task_id": "rt"}),
        ("media_files_get", {}),
        ("media_files_get", {"page": 1, "page_size": 200}),
        ("media_files_get", {"request_id": "req-1", "task_id": "t"}),
    ]
    for tool_id, params in valid:
        assert actions.validate(tool_id, params) is None, (tool_id, params)

    invalid = [
        ("ai_results_get", {"result_id": 1}),
        ("ai_results_get", {"limit": True}),
        ("ai_results_get", {"limit": "3"}),
        ("ai_results_get", {"limit": 0}),
        ("ai_results_get", {"limit": 201}),
        ("ai_results_get", {"model_id": 1}),
        ("media_files_get", {"page": 0}),
        ("media_files_get", {"page": True}),
        ("media_files_get", {"page_size": "20"}),
        ("media_files_get", {"page_size": 201}),
        ("media_files_get", {"page_size": 500}),
        ("media_files_get", {"task_id": 1}),
        ("media_files_get", {"request_id": 1}),
    ]
    for tool_id, params in invalid:
        detail = actions.validate_detail(tool_id, params)
        assert detail and detail.get("field"), (tool_id, params, detail)
        assert detail.get("expected") is not None
        assert isinstance(actions.validate(tool_id, params), str)

    db = store.Store(str(tmp_path / "adapter.db"))
    ctx = {"store": db, "mission_id": "M-20261223-0001", "step_id": "observe-1"}
    out = handlers.dispatch("ai_results_get", {"limit": 500}, ctx)
    assert out["phase"] == "REJECTED" and out["code"] == "INVALID_PARAMS"
    assert out["data"]["reason"] == "invalid_params"
    assert out["data"]["detail"] == {"field": "limit", "value": 500,
                                     "expected": {"min": 1, "max": 200}}
    assert db.get_result(out["request_id"]) == out

    out2 = handlers.dispatch("media_files_get", {"page": 0}, ctx)
    assert out2["phase"] == "REJECTED" and out2["code"] == "INVALID_PARAMS"
    assert out2["data"]["detail"]["field"] == "page"

    out3 = handlers.dispatch("media_files_get", {"page_size": 201}, ctx)
    assert out3["phase"] == "REJECTED" and out3["code"] == "INVALID_PARAMS"
    assert out3["data"]["detail"] == {"field": "page_size", "value": 201,
                                      "expected": {"min": 1, "max": 200}}


class _SnapGw:
    def __init__(self, ptz):
        self.ptz = ptz
        self.status_calls = 0

    def status(self):
        self.status_calls += 1
        return {
            "osd": {
                "extensions": {
                    "hmtd": {
                        "measurements": {
                            "position": {"status": "LIVE", "value": dict(self.ptz)}
                        }
                    }
                }
            }
        }


def test_t_out_of_range_reports_current_and_target(tmp_path):
    db = store.Store(str(tmp_path / "adapter.db"))
    gw = _SnapGw({"p": 1.0, "t": -3.5, "z": 2.0})
    ctx = {"store": db, "gw": gw, "mission_id": "M-20261223-0001", "step_id": "s1"}
    out = handlers.dispatch("ptz_position_set", {"channel": 2, "t": 120}, ctx)
    assert out["phase"] == "REJECTED" and out["code"] == "INVALID_PARAMS"
    assert out["data"]["reason"] == "invalid_params"
    assert out["data"]["axis"] == "t"
    assert out["data"]["current"] == -3.5
    assert out["data"]["target"] == 120.0
    assert out["data"]["detail"] == {"field": "t", "value": 120.0,
                                     "expected": {"min": -90, "max": 90}}
    assert "当前 t=-3.5" in out["message"] and "目标 t=120.0" in out["message"]
    assert gw.status_calls == 1

    # 读不到当前值（无网关）：仍按参数越界拒绝，current=null，message 写明读取失败
    out2 = handlers.dispatch("ptz_position_set", {"channel": 2, "t": 120},
                             {"store": db})
    assert out2["code"] == "INVALID_PARAMS"
    assert out2["data"]["axis"] == "t"
    assert out2["data"]["current"] is None
    assert out2["data"]["target"] == 120.0
    assert "当前值读取失败" in out2["message"]


def test_translate_operate_maps_actions_and_params():
    tr = actions.translate_operate({"action": "position", "pan_deg": 30,
                                    "tilt_deg": -10, "zoom": 2,
                                    "photo_after": True, "camera_channel": 2})
    assert tr["steps"] == [
        {"action": "ptz_position_set",
         "params": {"channel": 2, "p": 30.0, "t": -10.0, "z": 2.0}},
        {"action": "photo_capture", "params": {"camera_channel": 2}},
    ]
    assert tr["used_params"]["action"] == "position"
    assert tr["used_params"]["pan_deg"] == 30.0 and tr["used_params"]["zoom"] == 2.0
    assert tr["used_params"]["camera_channel"] == 2 and tr["used_params"]["photo_after"] is True

    move = actions.translate_operate({"action": "move"})
    assert move["steps"] == [{"action": "ptz_move",
                              "params": {"channel": 2, "direction": "right",
                                         "duration_ms": 300, "speed": 20}}]

    zoom = actions.translate_operate({"action": "zoom", "direction": "in",
                                      "duration_ms": 250})
    assert zoom["steps"] == [{"action": "ptz_zoom",
                              "params": {"channel": 2, "direction": "in",
                                         "duration_ms": 250}}]
    zoom_stop = actions.translate_operate({"action": "zoom", "direction": "stop"})
    assert zoom_stop["steps"] == [{"action": "ptz_zoom",
                                   "params": {"channel": 2, "direction": "stop"}}]

    assert actions.translate_operate({"action": "center", "channel": 3})["steps"] == [
        {"action": "ptz_center", "params": {"channel": 3}}]
    assert actions.translate_operate({"action": "stop"})["steps"] == [
        {"action": "ptz_stop", "params": {"channel": 2}}]
    assert actions.translate_operate({"action": "photo", "camera_channel": 2})["steps"] == [
        {"action": "photo_capture", "params": {"camera_channel": 2}}]
    thermal = actions.translate_operate({"action": "thermal", "type": "region",
                                         "points": [420, 610, 600, 700]})
    assert thermal["steps"] == [{"action": "thermal_measure_once",
                                 "params": {"type": "region",
                                            "points": [{"x": 420, "y": 610},
                                                       {"x": 600, "y": 700}]}}]
    assert thermal["used_params"]["points"] == [420, 610, 600, 700]


def test_translate_operate_strict_rejects_and_blank_defaults():
    cases = [
        ({"action": "position", "channel": "abc", "pan_deg": 10}, "channel"),
        ({"action": "position", "pan_deg": "abc", "tilt_deg": -10}, "pan_deg"),
        ({"action": "photo", "camera_channel": "abc"}, "camera_channel"),
        ({"action": "move", "duration_ms": "abc"}, "duration_ms"),
        ({"action": "thermal", "type": "region", "points": [1, 1, 1, 500]}, "points"),
        ({"action": "position", "pan_deg": 30, "photo_after": "maybe"}, "photo_after"),
    ]
    for params, field in cases:
        try:
            actions.translate_operate(params)
        except actions.ParamError as exc:
            assert exc.field == field, (params, exc.field)
        else:
            raise AssertionError(f"应当拒绝：{params}")

    # None/空白按未提供处理（保持原默认）
    tr = actions.translate_operate({"action": "move", "direction": "",
                                    "duration_ms": None, "speed": "  "})
    assert tr["steps"][0]["params"]["direction"] == "right"
    assert tr["steps"][0]["params"]["duration_ms"] == 300
    assert tr["steps"][0]["params"]["speed"] == 20


def test_to_int_rejects_double_minus_and_dispatch_rejects_non_dict_params(tmp_path):
    try:
        actions._to_int("--1", "channel")
    except actions.ParamError as exc:
        assert exc.field == "channel"
    else:
        raise AssertionError("--1 应当拒绝")

    db = store.Store(str(tmp_path / "adapter.db"))
    ctx = {"store": db, "mission_id": "M-1", "step_id": "s1"}
    out = handlers.dispatch("ptz_center", ["not", "dict"], ctx)
    assert out["phase"] == "REJECTED" and out["code"] == "INVALID_PARAMS"
    assert out["data"]["reason"] == "invalid_params"
    out_empty = handlers.dispatch("ptz_center", [], ctx)
    assert out_empty["phase"] == "REJECTED" and out_empty["code"] == "INVALID_PARAMS"


def test_translate_operate_photo_ignores_gimbal_channel():
    tr = actions.translate_operate({"action": "photo", "channel": 1,
                                    "camera_channel": 2})
    assert tr["steps"] == [{"action": "photo_capture",
                            "params": {"camera_channel": 2}}]
    assert tr["used_params"]["channel"] is None
    tr2 = actions.translate_operate({"action": "thermal", "channel": "abc",
                                     "type": "point", "points": [500, 500]})
    assert tr2["steps"][0]["action"] == "thermal_measure_once"
    assert tr2["used_params"]["channel"] is None


def test_translate_operate_ignores_irrelevant_fields_for_action():
    tr = actions.translate_operate({
        "action": "photo", "camera_channel": 2,
        "pan_deg": "bad", "tilt_deg": "bad", "zoom": "bad",
        "duration_ms": "bad", "speed": "bad", "type": "bad",
    })
    assert tr["steps"] == [{"action": "photo_capture",
                            "params": {"camera_channel": 2}}]
    used = tr["used_params"]
    assert used["pan_deg"] is None and used["tilt_deg"] is None
    assert used["zoom"] is None and used["duration_ms"] is None
    assert used["speed"] is None and used["type"] is None
    assert used["camera_channel"] == 2
