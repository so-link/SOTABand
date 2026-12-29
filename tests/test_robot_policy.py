"""Policy & Safety 门单测：R 级、Mission 占位、能力预检、急停只读占位与拒绝行为。

全部用进程内假网关，不发真实网络请求。参数边界不归门，这里只验证门自身的判定。
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from resources.tools._robot import caps, handlers, policy, store  # noqa: E402
from tests._robot_helpers import is_complete  # noqa: E402
from resources.tools._robot.handlers import ptz as ptz_handlers  # noqa: E402
from resources.tools._robot.local_http import GatewayError  # noqa: E402

R0_ACTIONS = ("robot_capabilities_get", "video_streams_get",
              "ai_results_get", "media_files_get")
R1_ACTIONS = ("ptz_position_set", "ptz_move", "ptz_zoom",
              "ptz_center", "photo_capture", "thermal_measure_once")


class FGw:
    def __init__(self, *, channels=(2, 3), hmtd=True, status_raises=False,
                 hmtd_actions=None):
        self.channels = list(channels)
        self.hmtd = hmtd
        self.status_raises = status_raises
        self.hmtd_actions = hmtd_actions
        self.status_calls = 0
        self.submitted = []

    def status(self):
        self.status_calls += 1
        if self.status_raises:
            raise GatewayError("status down")
        caps_view = {
            "core": {"control_actions": ["ptz_position", "ptz_stop", "media_library"],
                     "ptz": {"channels": [{"channel": c, "name": f"ch{c}"}
                                          for c in self.channels]}},
            "extensions": {"hmtd": {"version": 1, "channels": list(self.channels)}},
        }
        if self.hmtd_actions is not None:
            caps_view["extensions"]["hmtd"]["actions"] = list(self.hmtd_actions)
        return {
            "sn": "SIM-POL-001",
            "robot_online": True,
            "capabilities": caps_view,
            "osd": {"extensions": {"hmtd": {
                "enabled": self.hmtd,
                "channels": list(self.channels),
                "measurements": {"position": {
                    "status": "LIVE", "received_at": 1, "age_ms": 1,
                    "value": {"p": 0.0, "t": 0.0, "z": 1.0}}},
            }}},
        }

    def submit(self, topic, envelope):
        self.submitted.append((topic, envelope))
        return {"status_code": 200, "body": {
            "version": "1.1", "id": envelope["id"], "event": "command_result",
            "outcome": {"phase": "SUCCEEDED", "final": True, "code": "OK",
                        "message": None, "evidence": "gateway"},
            "data": {},
        }}

    def query(self, request_id, topic="control"):
        return None


def _ctx(gw, tmp_path, **extra):
    db = store.Store(str(tmp_path / "adapter.db"))
    ctx = {
        "gw": gw,
        "store": db,
        "caps": caps.Caps(gw),
        "mission_id": "M-20261221-0001",
        "step_id": "recheck-01",
        "warnings": ["mission_placeholder"],
    }
    ctx.update(extra)
    return ctx


def test_policy_registry_matches_handlers():
    assert set(policy.ACTIONS) == set(handlers.HANDLERS)
    assert all(policy.ACTIONS[a].risk == "R0" for a in R0_ACTIONS)
    assert all(policy.ACTIONS[a].risk == "R1" for a in R1_ACTIONS)
    assert policy.ACTIONS["ptz_stop"].risk == "SAFE"


def test_unknown_action_denied_without_gateway(tmp_path):
    gw = FGw()
    ctx = _ctx(gw, tmp_path)
    for action in ("robot_move_body", "vendor_action", "robot_stop",
                   "robot_sdk_emergency_stop", "route_task_start"):
        d = policy.guard(action, {}, ctx)
        assert not d.allowed
        out = d.result
        assert is_complete(out)
        assert out["phase"] == "REJECTED"
        assert out["final"] is True
        assert out["code"] == "ACTION_UNSUPPORTED"
        assert out["data"]["policy"]["allowed"] is False
        assert out["data"]["policy"]["denied"]["check"] == "risk"
        assert out["request_id"]
        assert "mission_placeholder" in out["warnings"]
    assert gw.status_calls == 0
    assert gw.submitted == []


def test_r0_allowed_without_any_gateway_read(tmp_path):
    gw = FGw(status_raises=True)
    ctx = _ctx(gw, tmp_path)
    for action in R0_ACTIONS:
        d = policy.guard(action, {}, ctx)
        assert d.allowed and d.result is None
        assert any(c["name"] == "risk" and c["status"] == "pass" for c in d.checks)
    assert gw.status_calls == 0
    assert gw.submitted == []


def test_r1_allowed_records_checks(tmp_path):
    gw = FGw()
    ctx = _ctx(gw, tmp_path)
    d = policy.guard("ptz_position_set", {"channel": 2, "p": 10}, ctx)
    assert d.allowed and d.result is None
    names = {c["name"]: c["status"] for c in d.checks}
    assert names["risk"] == "pass"
    assert names["mission"] == "not_applicable"
    assert names["capability"] == "pass"
    assert names["estop"] == "unknown"
    assert gw.status_calls == 1
    assert gw.submitted == []


def test_capability_channel_missing_denied_no_submit(tmp_path):
    gw = FGw(channels=(3,))
    ctx = _ctx(gw, tmp_path)
    d = policy.guard("ptz_position_set", {"channel": 2, "p": 10}, ctx)
    assert not d.allowed
    out = d.result
    assert out["phase"] == "REJECTED"
    assert out["code"] == "ACTION_UNSUPPORTED"
    assert out["retryable"] is False
    assert out["data"]["channel"] == 2
    assert out["data"]["policy"]["denied"]["check"] == "capability"
    assert gw.submitted == []

    gw2 = FGw(channels=(2, 3))
    d2 = policy.guard("ptz_position_set", {"channel": 2, "p": 10},
                      _ctx(gw2, tmp_path))
    assert d2.allowed


def test_capability_status_failure_is_offline_retryable(tmp_path):
    gw = FGw(status_raises=True)
    ctx = _ctx(gw, tmp_path)
    d = policy.guard("ptz_center", {"channel": 2}, ctx)
    assert not d.allowed
    out = d.result
    assert out["phase"] == "FAILED"
    assert out["code"] == "NOT_ONLINE"
    assert out["retryable"] is True
    assert out["data"]["policy"]["denied"]["check"] == "capability"
    assert gw.submitted == []


def test_photo_camera_channel_mapping(tmp_path):
    gw3 = FGw(channels=(3,))
    d = policy.guard("photo_capture", {"camera_channel": 1}, _ctx(gw3, tmp_path))
    assert not d.allowed and d.result["code"] == "ACTION_UNSUPPORTED"
    d = policy.guard("photo_capture", {"camera_channel": 2}, _ctx(gw3, tmp_path))
    assert d.allowed

    gw2 = FGw(channels=(2,))
    d = policy.guard("photo_capture", {"camera_channel": 2}, _ctx(gw2, tmp_path))
    assert not d.allowed
    d = policy.guard("photo_capture", {"camera_channel": 1}, _ctx(gw2, tmp_path))
    assert d.allowed

    # 不可识别的镜头通道：门不做参数判定，跳过能力预检交给后续参数校验
    gw = FGw()
    d = policy.guard("photo_capture", {"camera_channel": 0}, _ctx(gw, tmp_path))
    assert d.allowed and gw.status_calls == 0


def test_zoom_capability_and_selector_skip(tmp_path):
    gw = FGw(channels=(3,))
    d = policy.guard("ptz_zoom", {"channel": 2, "direction": "in"}, _ctx(gw, tmp_path))
    assert not d.allowed and d.result["code"] == "ACTION_UNSUPPORTED"

    gw_skip = FGw(channels=(3,))
    d = policy.guard("ptz_zoom", {"channel": 3, "direction": "in"},
                     _ctx(gw_skip, tmp_path))
    assert d.allowed and gw_skip.status_calls == 0

    gw2 = FGw(channels=(2,))
    d = policy.guard("ptz_zoom", {"channel": 2, "direction": "stop"},
                     _ctx(gw2, tmp_path))
    assert d.allowed


def test_thermal_requires_hmtd(tmp_path):
    gw_off = FGw(channels=(2, 3), hmtd=False)
    d = policy.guard("thermal_measure_once", {"type": "point"},
                     _ctx(gw_off, tmp_path))
    assert not d.allowed
    assert d.result["phase"] == "REJECTED"
    assert d.result["code"] == "ACTION_UNSUPPORTED"
    assert d.result["data"]["policy"]["denied"]["check"] == "capability"

    gw_on = FGw(channels=(2, 3), hmtd=True)
    d = policy.guard("thermal_measure_once", {"type": "point"},
                     _ctx(gw_on, tmp_path))
    assert d.allowed

    # 非法类型交给后续参数校验，门不抢参数判定
    gw_unknown = FGw(channels=(2, 3), hmtd=False)
    d = policy.guard("thermal_measure_once", {"type": "bad"},
                     _ctx(gw_unknown, tmp_path))
    assert d.allowed and gw_unknown.status_calls == 0


def test_safe_stop_exempt_from_capability_and_estop(tmp_path):
    gw = FGw(status_raises=True)
    ctx = _ctx(gw, tmp_path, estop_probe=lambda: True)
    d = policy.guard("ptz_stop", {"channel": 2}, ctx)
    assert d.allowed and d.result is None
    assert gw.status_calls == 0
    assert gw.submitted == []


def test_estop_probe_only_blocks_r1(tmp_path):
    gw = FGw()
    d = policy.guard("ptz_position_set", {"channel": 2, "p": 10},
                     _ctx(gw, tmp_path, estop_probe=lambda: True))
    assert not d.allowed
    out = d.result
    assert out["phase"] == "REJECTED" and out["code"] == "PRECONDITION_FAILED"
    assert out["data"]["policy"]["denied"]["check"] == "estop"
    assert gw.submitted == []

    d = policy.guard("ptz_position_set", {"channel": 2, "p": 10},
                     _ctx(gw, tmp_path, estop_probe=lambda: {"active": False}))
    assert d.allowed

    d = policy.guard("ptz_position_set", {"channel": 2, "p": 10},
                     _ctx(gw, tmp_path, estop_probe=lambda: (_ for _ in ()).throw(RuntimeError("x"))))
    assert d.allowed
    assert any(c["name"] == "estop" and c["status"] == "unknown" for c in d.checks)


def test_mission_required_placeholder_denied(tmp_path, monkeypatch):
    monkeypatch.setitem(
        policy.ACTIONS, "future_mission_action",
        policy.ActionSpec("future_mission_action", "R2", None, True),
    )
    gw = FGw()
    d = policy.guard("future_mission_action", {}, _ctx(gw, tmp_path))
    assert not d.allowed
    out = d.result
    assert out["phase"] == "REJECTED"
    assert out["code"] == "PRECONDITION_FAILED"
    assert out["data"]["policy"]["denied"]["check"] == "mission"


def test_denied_result_persisted_with_one_audit(tmp_path):
    gw = FGw(channels=(3,))
    ctx = _ctx(gw, tmp_path)
    d = policy.guard("ptz_position_set", {"channel": 2, "p": 10}, ctx)
    out = d.result
    rid = out["request_id"]
    assert ctx["store"].get_result(rid) == out

    db_path = str(tmp_path / "adapter.db")
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT tool, phase, error_code FROM audit WHERE request_id=?",
            (rid,),
        ).fetchall()
    finally:
        conn.close()
    assert rows == [("ptz_position_set", "REJECTED", "ACTION_UNSUPPORTED")]


def test_dispatch_denies_before_handler_then_param_errors_stay_params(tmp_path):
    gw = FGw(channels=(3,))
    out = handlers.dispatch("ptz_position_set", {"channel": 2, "p": 10},
                            _ctx(gw, tmp_path))
    assert out["phase"] == "REJECTED"
    assert out["code"] == "ACTION_UNSUPPORTED"
    assert out["data"]["policy"]["allowed"] is False
    assert gw.submitted == []

    # 通道已声明但参数非法：门放行，由处理器参数校验报 INVALID_PARAMS
    gw2 = FGw(channels=(2, 3))
    out2 = handlers.dispatch("ptz_position_set", {"channel": 3, "z": 2},
                             _ctx(gw2, tmp_path))
    assert out2["phase"] == "REJECTED" and out2["code"] == "INVALID_PARAMS"
    assert gw2.submitted == []


def test_dispatch_allows_r0_through(tmp_path):
    gw = FGw()
    out = handlers.dispatch("robot_capabilities_get", {}, _ctx(gw, tmp_path))
    assert out["phase"] == "SUCCEEDED"
    assert out["code"] == "OK"


def test_follow_stop_goes_through_policy(tmp_path, monkeypatch):
    gw = FGw()
    ctx = _ctx(gw, tmp_path)
    calls = []
    original = policy.guard

    def spy(tool_id, params, ctx_):
        calls.append(tool_id)
        return original(tool_id, params, ctx_)

    monkeypatch.setattr(policy, "guard", spy)
    info = ptz_handlers._follow_stop(ctx, 2)
    assert "ptz_stop" in calls
    assert info["accepted"] is True
    assert [env["action"] for _, env in gw.submitted] == ["ptz_stop"]


def test_policy_source_has_no_submit_or_body_stop_paths():
    src = Path(policy.__file__).read_text(encoding="utf-8")
    for bad in (".submit(", "/api/stop", "robot_stop", "robot_sdk_emergency_stop",
                "emergency_stop", "requests."):
        assert bad not in src, bad


def test_thermal_requires_declared_action_when_actions_present(tmp_path):
    gw_undec = FGw(hmtd_actions=["other_action"])
    d = policy.guard("thermal_measure_once", {"type": "point"},
                     _ctx(gw_undec, tmp_path))
    assert not d.allowed
    assert d.result["code"] == "ACTION_UNSUPPORTED"
    assert "temperature_capture" in d.result["data"]["policy"]["denied"]["reason"]

    gw_declared = FGw(hmtd_actions=["temperature_capture"])
    assert policy.guard("thermal_measure_once", {"type": "point"},
                        _ctx(gw_declared, tmp_path)).allowed


def test_capability_action_level_declared(tmp_path):
    gw = FGw()
    orig = gw.status

    def status_with_actions():
        snap = orig()
        for ch in snap["capabilities"]["core"]["ptz"]["channels"]:
            ch["actions"] = ["ptz_position", "ptz_center"]  # 不含 ptz_zoom
        return snap

    gw.status = status_with_actions
    d = policy.guard("ptz_zoom", {"channel": 2, "direction": "in"}, _ctx(gw, tmp_path))
    assert not d.allowed and d.result["code"] == "ACTION_UNSUPPORTED"
    assert "ptz_zoom" in d.result["data"]["policy"]["denied"]["reason"]

    gw2 = FGw()
    orig2 = gw2.status

    def status_no_media():
        snap = orig2()
        snap["capabilities"]["core"]["control_actions"] = ["ptz_position", "ptz_stop"]
        return snap

    gw2.status = status_no_media
    d2 = policy.guard("photo_capture", {"camera_channel": 1}, _ctx(gw2, tmp_path))
    assert not d2.allowed and d2.result["code"] == "ACTION_UNSUPPORTED"
    assert "media_library" in d2.result["data"]["policy"]["denied"]["reason"]
