"""工具分派表：把工具语义名分派到具体处理器。

规则（Spec 9.10）：
- 每个处理器签名 `handler(params: dict, ctx: dict) -> dict`，返回 14 字段 ToolResult。
- 未实现的工具返回 REJECTED + ACTION_UNSUPPORTED + not_implemented，不假成功。
- ctx 由工具层组装，至少包含 gw / store / caps / mission_id / step_id；
  可选 alert_id（业务幂等）、out_dir（媒体落盘目录）、deadline（整轮预算）。
"""
from __future__ import annotations

from .. import actions, envelope, policy, result
from .. import caps as caps_mod
from . import observe, ptz

HANDLERS = {
    "robot_capabilities_get": observe.capabilities,
    "video_streams_get": observe.streams,
    "ai_results_get": observe.ai_results,
    "media_files_get": observe.media_files,
    "ptz_position_set": ptz.position,
    "ptz_move": ptz.move,
    "ptz_zoom": ptz.zoom,
    "ptz_center": ptz.center,
    "ptz_stop": ptz.stop,
    "photo_capture": ptz.photo,
    "thermal_measure_once": ptz.thermal,
}


def _not_implemented(tool_id: str, ctx: dict) -> dict:
    request_id = envelope.new_id()
    reason = f"not_implemented: {tool_id}"
    receipt = {
        "outcome": {
            "phase": "REJECTED",
            "final": True,
            "code": "ACTION_UNSUPPORTED",
            "message": reason,
            "evidence": "gateway",
        }
    }
    warnings = list(dict.fromkeys(list(ctx.get("warnings") or []) + ["not_implemented"]))
    out = result.build(
        tool=tool_id,
        request_id=request_id,
        mission_id=ctx.get("mission_id") or "",
        step_id=ctx.get("step_id") or "",
        receipt=receipt,
        data={"reason": "not_implemented", "tool": tool_id},
        warnings=warnings,
        retryable=False,
    )
    store = ctx.get("store")
    if store is not None:
        store.save_result(request_id, out)
        store.audit(request_id, tool_id, out["phase"], out["evidence"],
                    out["code"], 0)
    return out


# TRADEOFF: 参数边界校验前置在动作适配层（actions.validate_detail），
# 安全门只做 R 级/能力/Mission/急停 |
# 降低: 非法参数不提交报文、不进安全门，动作适配与安全门职责分明 |
# 增加: 拒绝结果构建与 ptz._failed_result / policy._deny 有少量重复；
#       p/t/z 越界按确认需求读一次最新状态快照取当前值（读不到为 null） |
# 触发重构条件: 真机链路稳定后统一参数规则与拒绝结果构造。
def _current_axis(ctx: dict, axis: str) -> float | None:
    """p/t/z 越界时只读一次最新状态快照取当前轴值；无网关/读取失败返回 None。"""
    gw = ctx.get("gw")
    if gw is None:
        gw = getattr(ctx.get("caps"), "gw", None)
    if gw is None:
        return None
    try:
        snap = gw.status() or {}
        ptz = caps_mod.ptz_from_snapshot(snap)
    except Exception:
        return None
    if not isinstance(ptz, dict):
        return None
    val = ptz.get(axis)
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    return float(val)


def _param_rejected(tool_id: str, message: str, ctx: dict,
                    detail: dict | None = None) -> dict:
    """动作适配层的参数边界拒绝：不提交报文，按统一结果落库。

    这里单独拼 ToolResult 而不是 import handlers.ptz._failed_result，是为了让
    handlers 包入口不反向依赖具体处理器；少量重复是最小阶段的刻意取舍。
    `detail` 是 actions.validate_detail 的结构化明细（字段、当前值、期望范围）。
    """
    import time
    clock = ctx.get("clock", time.monotonic)
    started = clock()
    request_id = envelope.new_id()
    data: dict = {"reason": "invalid_params"}
    if isinstance(detail, dict):
        info = {key: detail[key] for key in ("field", "value", "expected")
                if key in detail}
        if info:
            data["detail"] = info
        axis = detail.get("axis")
        if axis in ("p", "t", "z"):
            current = _current_axis(ctx, axis)
            target = detail.get("value")
            data["axis"] = axis
            data["current"] = current
            data["target"] = target
            if current is None:
                message = f"{message}；当前值读取失败，目标 {axis}={target}"
            else:
                message = f"{message}；当前 {axis}={current}，目标 {axis}={target}"
    receipt = {
        "outcome": {
            "phase": "REJECTED",
            "final": True,
            "code": "INVALID_PARAMS",
            "message": message,
            "evidence": "gateway",
        }
    }
    warnings = list(dict.fromkeys(list(ctx.get("warnings") or [])))
    out = result.build(
        tool=tool_id,
        request_id=request_id,
        mission_id=ctx.get("mission_id") or "",
        step_id=ctx.get("step_id") or "",
        receipt=receipt,
        data=data,
        quality={"status": "UNKNOWN"},
        warnings=warnings,
        retryable=False,
    )
    store = ctx.get("store")
    if store is not None:
        store.save_result(request_id, out)
        elapsed = int(max(0.0, clock() - started) * 1000)
        store.audit(request_id, tool_id, "REJECTED", "gateway",
                    "INVALID_PARAMS", elapsed)
    return out


def dispatch(tool_id: str, params: dict | None, ctx: dict | None) -> dict:
    """按工具 ID 分派；先经动作适配（工具选择/白名单/参数边界），再过分派门。"""
    handler = HANDLERS.get(tool_id)
    ctx = ctx or {}
    params = {} if params is None else params
    if handler is None or not actions.is_allowed(tool_id):
        return _not_implemented(tool_id, ctx)
    param_detail = actions.validate_detail(tool_id, params)
    if param_detail:
        return _param_rejected(tool_id, param_detail.get("message") or "参数非法",
                               ctx, param_detail)
    decision = policy.guard(tool_id, params, ctx)
    if not decision.allowed:
        return decision.result
    spec = policy.ACTIONS.get(tool_id)
    ctx["_policy_decision"] = {
        "action": tool_id,
        "risk": spec.risk if spec else None,
        "allowed": True,
        "checks": decision.checks,
    }
    return handler(params, ctx)
