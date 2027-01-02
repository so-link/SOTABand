"""统一回执组装与状态跟踪的单测。"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from resources.tools._robot import result, state  # noqa: E402
from tests._robot_helpers import is_complete  # noqa: E402


def test_build_maps_receipt():
    receipt = {"outcome": {"phase": "SUCCEEDED", "final": True, "code": "OK",
                           "message": None, "evidence": "telemetry"},
               "data": {"p": 30}}
    out = result.build(tool="ptz_position_set", request_id="r1", mission_id="M1",
                       step_id="s1", receipt=receipt, data={"p": 30})
    assert out["phase"] == "SUCCEEDED"
    assert out["final"] is True
    assert out["evidence"] == "telemetry"
    assert is_complete(out)


def test_build_without_receipt_is_timeout():
    out = result.build(tool="ptz_position_set", request_id="r1", mission_id="M1",
                       step_id="s1", receipt=None)
    assert out["phase"] == "TIMEOUT"
    assert out["final"] is True
    assert out["code"] == "TIMEOUT"
    assert is_complete(out)


def test_is_success_requires_evidence():
    rule = state.CompletionRule.for_tool("ptz_position_set")
    ok = {"outcome": {"phase": "SUCCEEDED", "final": True, "code": "OK",
                      "evidence": "telemetry"}}
    weak = {"outcome": {"phase": "SUCCEEDED", "final": True, "code": "OK",
                        "evidence": "gateway"}}
    assert state.is_success(ok, rule) is True
    assert state.is_success(weak, rule) is False
    assert state.is_success(None, rule) is False


def test_build_missing_code_does_not_default_to_ok():
    failed = {"outcome": {"phase": "FAILED", "final": True, "evidence": "gateway"}}
    out = result.build(tool="ptz_position_set", request_id="r1", mission_id="M1",
                       step_id="s1", receipt=failed)
    assert out["phase"] == "FAILED" and out["code"] == "INTERNAL_ERROR"
    timeout = {"outcome": {"phase": "TIMEOUT", "final": True, "evidence": "telemetry"}}
    out2 = result.build(tool="ptz_position_set", request_id="r2", mission_id="M1",
                        step_id="s1", receipt=timeout)
    assert out2["code"] == "TIMEOUT"


def test_build_missing_evidence_is_not_defaulted_to_gateway():
    """回执缺 evidence 时保持缺失（None），不冒充 gateway 证据等级。"""
    receipt = {"outcome": {"phase": "SUCCEEDED", "final": True, "code": "OK"}}
    out = result.build(tool="ptz_move", request_id="r1", mission_id="M1",
                       step_id="s1", receipt=receipt)
    assert out["evidence"] is None
    assert is_complete(out)
    # 接受 gateway 证据的动作也不能把缺证据回执判为完成
    rule = state.CompletionRule.for_tool("ptz_move")
    assert state.is_success(receipt, rule) is False


def test_success_receipt_missing_code_is_not_ok():
    """终态 phase=SUCCEEDED 但缺 code：降级为 FAILED + INTERNAL_ERROR，message 写明缺少 code。"""
    receipt = {"outcome": {"phase": "SUCCEEDED", "final": True,
                           "evidence": "telemetry"}}
    out = result.build(tool="ptz_position_set", request_id="r3", mission_id="M1",
                       step_id="s1", receipt=receipt)
    assert out["phase"] == "FAILED"
    assert out["code"] == "INTERNAL_ERROR"
    assert out["final"] is True
    assert "回执缺少 code" in out["message"]
    rule = state.CompletionRule.for_tool("ptz_position_set")
    assert state.is_success(receipt, rule) is False

    # 原回执带 message 时保留原内容并追加原因
    with_msg = {"outcome": {"phase": "SUCCEEDED", "final": True,
                            "message": "ok?", "evidence": "telemetry"}}
    out2 = result.build(tool="ptz_position_set", request_id="r4", mission_id="M1",
                        step_id="s1", receipt=with_msg)
    assert out2["phase"] == "FAILED" and out2["code"] == "INTERNAL_ERROR"
    assert out2["message"].startswith("ok?（")
    assert "回执缺少 code" in out2["message"]

    # 非终态（final=false）的异常回执不触发降级
    non_final = {"outcome": {"phase": "SUCCEEDED", "final": False}}
    out_nf = result.build(tool="ptz_move", request_id="r5", mission_id="M1",
                          step_id="s1", receipt=non_final)
    assert out_nf["phase"] == "SUCCEEDED" and out_nf["final"] is False
    assert out_nf["code"] == "INTERNAL_ERROR"

    # 终态 SUCCEEDED 但 code 非 OK（如协议错误码）：同样降级为 FAILED，保留原 code
    with_code = {"outcome": {"phase": "SUCCEEDED", "final": True,
                             "code": "RATE_LIMITED", "evidence": "telemetry",
                             "message": "queue full"}}
    out3 = result.build(tool="ptz_move", request_id="r6", mission_id="M1",
                        step_id="s1", receipt=with_code)
    assert out3["phase"] == "FAILED"
    assert out3["code"] == "RATE_LIMITED"
    assert out3["final"] is True
    assert out3["message"].startswith("queue full（")
    assert "回执 code 非 OK" in out3["message"] and "RATE_LIMITED" in out3["message"]
    assert state.is_success(
        with_code, state.CompletionRule.for_tool("ptz_move")) is False

    # 正常 code=OK 的成功回执不降级
    normal = {"outcome": {"phase": "SUCCEEDED", "final": True,
                          "code": "OK", "evidence": "telemetry"}}
    out4 = result.build(tool="ptz_move", request_id="r7", mission_id="M1",
                        step_id="s1", receipt=normal)
    assert out4["phase"] == "SUCCEEDED" and out4["code"] == "OK"
