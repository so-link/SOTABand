"""Policy & Safety 门（04 动作适配的安全门）。

按 04 流程图分工，本模块只做四项检查：
- R 级：动作风险级别登记与当前放行范围（R0 / R1 / SAFE；R2 及以上预留拒绝）；
- Mission 授权占位：当前动作不适用，预留需要授权的动作在无数据源前一律拒绝；
- 能力注册预检：按设备状态快照的能力声明检查通道 / 扩展；
- 外部急停状态只读检查占位：只读、不触发任何动作，未知时不阻塞。

不做参数边界校验（属于动作适配层）、不做工具选择枚举、不生成或提交报文；
本模块导入不产生任何副作用。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field

from . import caps as caps_mod
from . import envelope, errors, result
from .local_http import GatewayError

ALLOWED_RISKS = ("R0", "R1", "SAFE")

# 内部动作 -> 网关/能力声明里的动作名（用于按通道 actions 列表做动作级预检）。
_CORE_ACTIONS = {
    "ptz_position_set": "ptz_position",
    "ptz_move": "ptz_move",
    "ptz_zoom": "ptz_zoom",
    "ptz_center": "ptz_center",
    "ptz_stop": "ptz_stop",
}


@dataclass(frozen=True)
class ActionSpec:
    """动作登记项：门做 R 级与能力判定所需的最小元数据。"""

    name: str
    risk: str                       # R0 / R1 / SAFE；R2+ 预留
    capability: str | None = None   # channel / zoom / camera / hmtd；None 不预检
    mission_required: bool = False  # 预留：需要 Mission 授权的动作


ACTIONS: dict[str, ActionSpec] = {
    "robot_capabilities_get": ActionSpec("robot_capabilities_get", "R0"),
    "video_streams_get": ActionSpec("video_streams_get", "R0"),
    "ai_results_get": ActionSpec("ai_results_get", "R0"),
    "media_files_get": ActionSpec("media_files_get", "R0"),
    "ptz_position_set": ActionSpec("ptz_position_set", "R1", "channel"),
    "ptz_move": ActionSpec("ptz_move", "R1", "channel"),
    "ptz_zoom": ActionSpec("ptz_zoom", "R1", "zoom"),
    "ptz_center": ActionSpec("ptz_center", "R1", "channel"),
    "ptz_stop": ActionSpec("ptz_stop", "SAFE"),
    "photo_capture": ActionSpec("photo_capture", "R1", "camera"),
    "thermal_measure_once": ActionSpec("thermal_measure_once", "R1", "hmtd"),
}


@dataclass
class Decision:
    allowed: bool
    checks: list[dict] = field(default_factory=list)
    result: dict | None = None


def _ctx_warnings(ctx: dict) -> list[str]:
    return list(dict.fromkeys(list(ctx.get("warnings") or [])))


def _persist(ctx: dict, out: dict, started: float) -> None:
    store = ctx.get("store")
    if store is None:
        return
    store.save_result(out["request_id"], out)
    clock = ctx.get("clock", time.monotonic)
    elapsed = int(max(0.0, clock() - started) * 1000)
    err = None if out.get("code") in (None, "OK") else out.get("code")
    store.audit(out["request_id"], out["tool"], out["phase"], out["evidence"],
                err, elapsed)


def _deny(tool_id: str, ctx: dict, started: float, checks: list[dict], *,
          phase: str, code: str, message: str, failed_check: str,
          detail: str, data: dict | None = None,
          scope: str | None = None) -> Decision:
    request_id = envelope.new_id()
    spec = ACTIONS.get(tool_id)
    payload = dict(data or {})
    payload["policy"] = {
        "action": tool_id,
        "risk": spec.risk if spec else None,
        "allowed": False,
        "denied": {"check": failed_check, "reason": detail or message},
        "checks": checks,
    }
    if scope is not None:
        payload["policy"]["scope"] = scope
    receipt = {
        "outcome": {
            "phase": phase,
            "final": True,
            "code": code,
            "message": message,
            "evidence": "gateway",
        }
    }
    out = result.build(
        tool=tool_id,
        request_id=request_id,
        mission_id=ctx.get("mission_id") or "",
        step_id=ctx.get("step_id") or "",
        receipt=receipt,
        data=payload,
        quality={"status": "UNKNOWN"},
        warnings=_ctx_warnings(ctx),
        retryable=errors.is_retryable(code, dangerous=True),
    )
    _persist(ctx, out, started)
    return Decision(False, checks, out)


def _as_int(value) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip())
    return None


def _capability_need(capability: str, params: dict):
    """把语义参数映射到能力需求；参数不像合法能力请求时返回 None（跳过预检）。

    参数合法性不是门的职责：这里只看能明确对应到哪个通道 / 扩展的字段，
    识别不了就跳过能力预检，交给后面的参数校验给出参数类错误。
    """
    # None 与 actions.py 的默认值语义保持一致（channel 默认 2、camera_channel 默认 1），
    # 避免「actions 按默认 2 放行而 policy 因 None 跳过能力预检」；显式非法值仍交参数校验。
    if capability == "channel":
        raw_ch = params.get("channel")
        ch = 2 if raw_ch is None else _as_int(raw_ch)
        if ch in (2, 3):
            return ("channel", ch)
        return None
    if capability == "zoom":
        raw_ch = params.get("channel")
        ch = 2 if raw_ch is None else _as_int(raw_ch)
        direction = params.get("direction")
        direction = direction.strip().lower() if isinstance(direction, str) else ""
        if ch == 2 and direction in ("in", "out", "stop"):
            return ("channel", 2)
        return None
    if capability == "camera":
        raw_cam = params.get("camera_channel")
        cam = 1 if raw_cam is None else _as_int(raw_cam)
        if cam == 1:
            return ("channel", 2)
        if cam == 2:
            return ("channel", 3)
        return None
    if capability == "hmtd":
        typ = params.get("type")
        if isinstance(typ, str) and typ.strip().lower() in ("point", "region"):
            return ("hmtd", None)
        return None
    return None


def _cap_snapshot(ctx: dict) -> dict:
    caps_obj = ctx.get("caps")
    if caps_obj is not None:
        return caps_obj.get() or {}
    gw = ctx.get("gw")
    if gw is None:
        raise GatewayError("未提供设备状态来源")
    return gw.status() or {}


def _estop_state(ctx: dict) -> str:
    """外部急停状态只读查询：返回 active / inactive / unknown。

    只读探测入口（可选，由调用方注入）：ctx["estop_probe"] 为无参回调，
    返回布尔或 {"active": bool}；也接受 ctx["estop_active"] 布尔。
    当前没有数据源时返回 unknown。绝不触发任何动作。
    """
    probe = ctx.get("estop_probe")
    if callable(probe):
        try:
            value = probe()
        except Exception:
            return "unknown"
        if isinstance(value, dict):
            active = value.get("active")
            if active is True:
                return "active"
            if active is False:
                return "inactive"
            return "unknown"
        if value is True:
            return "active"
        if value is False:
            return "inactive"
        return "unknown"
    flag = ctx.get("estop_active")
    if flag is True:
        return "active"
    if flag is False:
        return "inactive"
    return "unknown"


def guard(tool_id: str, params: dict | None, ctx: dict | None) -> Decision:
    """对一次动作调用做安全门判定；放行返回 Decision(allowed=True)，拒绝带标准结果。"""
    params = params if isinstance(params, dict) else {}
    ctx = ctx if isinstance(ctx, dict) else {}
    started = ctx.get("clock", time.monotonic)()
    checks: list[dict] = []

    spec = ACTIONS.get(tool_id)
    if spec is None:
        checks.append({"name": "risk", "status": "deny",
                       "detail": f"动作未在安全门登记：{tool_id}"})
        return _deny(
            tool_id, ctx, started, checks,
            phase="REJECTED", code="ACTION_UNSUPPORTED",
            message=f"动作未在安全门登记，已拒绝：{tool_id}",
            failed_check="risk", detail="动作未登记",
        )

    if spec.risk not in ALLOWED_RISKS:
        checks.append({"name": "risk", "status": "deny",
                       "detail": f"风险级别 {spec.risk} 需要 Mission 授权"})
        return _deny(
            tool_id, ctx, started, checks,
            phase="REJECTED", code="PRECONDITION_FAILED",
            message="该动作需要 Mission 授权，当前授权未接入，已拒绝",
            failed_check="mission", detail="Mission 授权未接入",
        )
    checks.append({"name": "risk", "status": "pass",
                   "detail": f"风险级别 {spec.risk} 允许"})

    if spec.mission_required:
        checks.append({"name": "mission", "status": "deny",
                       "detail": "动作需要 Mission 授权，当前无授权数据源"})
        return _deny(
            tool_id, ctx, started, checks,
            phase="REJECTED", code="PRECONDITION_FAILED",
            message="Mission 授权未接入，已拒绝该动作",
            failed_check="mission", detail="Mission 授权未接入",
        )
    checks.append({"name": "mission", "status": "not_applicable", "detail": "不适用"})

    if spec.risk == "R1" and spec.capability:
        need = _capability_need(spec.capability, params)
        if need is None:
            checks.append({
                "name": "capability", "status": "pass",
                "detail": "参数不可识别为能力请求，跳过能力预检（交由参数校验处理）",
            })
        else:
            kind, value = need
            scope = "action"
            try:
                if kind == "channel":
                    snap = _cap_snapshot(ctx)
                    ok = value in caps_mod.declared_channels(snap)
                    cap_detail = f"设备未声明云台通道 {value}"
                    if not ok:
                        scope = "channel"
                    elif tool_id == "photo_capture":
                        declared = caps_mod.control_action_declared(snap, "media_library")
                        if declared is False:
                            ok = False
                            cap_detail = "设备未声明媒体库拍照能力（media_library）"
                    else:
                        act = _CORE_ACTIONS.get(tool_id)
                        if act:
                            declared = caps_mod.channel_action_declared(snap, value, act)
                            if declared is False:
                                ok = False
                                cap_detail = f"设备未声明通道 {value} 的动作 {act}"
                else:
                    snap = _cap_snapshot(ctx)
                    ok = caps_mod.hmtd_enabled(snap)
                    declared = caps_mod.hmtd_action_declared(snap, "temperature_capture")
                    if ok and declared is False:
                        ok = False
                        cap_detail = "设备未声明单次测温能力（temperature_capture）"
                    else:
                        cap_detail = "设备未声明 HM 双光谱测温能力"
            except GatewayError as exc:
                status = getattr(exc, "status_code", None)
                checks.append({"name": "capability", "status": "deny",
                               "detail": "读取设备能力失败"})
                if isinstance(status, int):
                    code, _retry = errors.map_http(status)
                    phase = ("REJECTED" if status in (400, 401, 403, 404, 413, 415)
                             else "FAILED")
                    message = f"读取设备能力失败：{exc}"
                else:
                    code, phase = "NOT_ONLINE", "FAILED"
                    message = "读取设备能力失败，无法执行该动作"
                return _deny(
                    tool_id, ctx, started, checks,
                    phase=phase, code=code,
                    message=message,
                    failed_check="capability", detail="设备能力快照读取失败",
                )
            if not ok:
                if kind == "channel":
                    detail = cap_detail
                    data = {"channel": value}
                else:
                    detail = cap_detail
                    data = None
                checks.append({"name": "capability", "status": "deny", "detail": detail})
                return _deny(
                    tool_id, ctx, started, checks,
                    phase="REJECTED", code="ACTION_UNSUPPORTED",
                    message=detail, failed_check="capability", detail=detail, data=data,
                    scope=scope,
                )
            checks.append({"name": "capability", "status": "pass",
                           "detail": "设备已声明所需能力"})
    else:
        cap_detail = (
            "该级别不预检能力" if spec.risk != "SAFE" else "安全停止不预检能力"
        )
        checks.append({"name": "capability", "status": "not_applicable", "detail": cap_detail})

    if spec.risk == "R1":
        estop = _estop_state(ctx)
        if estop == "active":
            checks.append({"name": "estop", "status": "deny", "detail": "外部急停已激活"})
            return _deny(
                tool_id, ctx, started, checks,
                phase="REJECTED", code="PRECONDITION_FAILED",
                message="外部急停已激活，已拒绝控制动作",
                failed_check="estop", detail="外部急停已激活",
            )
        if estop == "inactive":
            checks.append({"name": "estop", "status": "pass", "detail": "未激活"})
        else:
            checks.append({"name": "estop", "status": "unknown",
                           "detail": "当前无急停状态数据源，按未知处理，不阻塞"})
    else:
        estop_detail = (
            "只读查询不检查" if spec.risk == "R0" else "安全停止不受急停状态限制"
        )
        checks.append({"name": "estop", "status": "not_applicable", "detail": estop_detail})

    return Decision(True, checks, None)
