"""统一回执 ToolResult 组装（14 字段）。

契约出处：《机器狗智能体工具ToolSchema规范(1).md》第 1.2 节。
规则：回执缺失按 TIMEOUT 处理；不把令牌、下载链接、图片 Base64 放进 data。
"""
from __future__ import annotations

from .envelope import now_ms


def build(*, tool: str, request_id: str, mission_id: str, step_id: str,
          receipt: dict | None, data: dict | None = None,
          quality: dict | None = None, warnings: list[str] | None = None,
          retryable: bool = False) -> dict:
    """把网关回执组装成 14 字段 ToolResult。

    receipt 形状：{"outcome": {"phase","final","code","message","evidence"}, "data": {...}}
    receipt 为 None 时按 TIMEOUT（未确认终态）处理。
    """
    outcome = (receipt or {}).get("outcome") or {}
    phase = outcome.get("phase") or "TIMEOUT"
    final = outcome.get("final")
    if final is None:
        final = phase not in ("ACCEPTED", "RUNNING")
    missing_code = not outcome.get("code")
    if outcome.get("code"):
        code = outcome.get("code")
    elif receipt is None:
        code = "TIMEOUT"
    elif phase == "TIMEOUT":
        code = "TIMEOUT"
    else:
        # 缺 code 不冒充 OK（包括 phase=SUCCEEDED 的异常回执）：按 INTERNAL_ERROR 处理，
        # 由完成判定（state.is_success / tool._terminal）判为不成功。
        code = "INTERNAL_ERROR"
    message = outcome.get("message")
    if receipt is not None and final and phase == "SUCCEEDED" and code != "OK":
        # 终态 SUCCEEDED 但 code 非 OK（含缺 code；协议 outcome.code 必带）：阶段
        # 一并降级为 FAILED，与 _is_failure / 完成判定的口径一致，并在 message 写明原因。
        phase = "FAILED"
        if missing_code:
            code = "INTERNAL_ERROR"
            note = "回执缺少 code，按 FAILED/INTERNAL_ERROR 处理"
        else:
            note = f"回执 code 非 OK（{code}），按 FAILED 处理"
        message = f"{message}（{note}）" if message else note
    # 证据等级只认回执里真实给出的值；缺失保持 None（不冒充 gateway），
    # 完成判定按“证据不达要求”处理（见 state.is_success / tool._terminal）。
    evidence = outcome.get("evidence")

    payload = dict(data or {})
    if receipt is None:
        payload.setdefault("reason", "未收到回执，不代表设备未执行")

    return {
        "request_id": request_id,
        "mission_id": mission_id,
        "step_id": step_id,
        "tool": tool,
        "phase": phase,
        "final": bool(final),
        "code": code,
        "message": message,
        "evidence": evidence,
        "observed_at": now_ms(),
        "data": payload,
        "quality": quality or {"status": "UNKNOWN"},
        "retryable": bool(retryable),
        "warnings": list(warnings or []),
    }
