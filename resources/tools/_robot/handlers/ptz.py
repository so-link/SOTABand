"""云台、拍照、测温动作处理器。

契约出处：
- 《PROTOCOLV1.1-Ex-video-HM-TD5537T-7.md》§4 / §6 / §7 / §10
- 《PROTOCOLV1.1-MEDIA-LIBRARY.md》文件与镜头约定、云端下发指令
- 《机器狗智能体工具ToolSchema规范(1).md》T-14 / T-15 / T-19 / T-24
- 《机器狗设备能力与智能体工具接口清单(1).md》§6.1 / §8.1 / §8.2

规则：
- 所有下发经 envelope.build 生成报文，由 local_http 提交；本模块只负责
  参数校验、业务幂等、回执归一化、完成判定与 ToolResult 组装；能力预检由 policy.py 的安全门负责。
- 只对通道 2/3 下发定位；通道 3 不接受 z；红外与可见光共用同一云台。
- 最小阶段说明（2026-12-22）：动作适配入口校验已前置在 handlers/__init__.py
  （`actions.validate`）；本模块保留的参数类型/范围校验用于处理器直调与兜底，
  不是第二套权威；真机链路稳定后再收口删重，不是遗漏。
- 业务幂等（`_send`）只在缓存结果为成功时复用；失败/超时结果不占用幂等键，
  同参重试会下发新请求（人工重试，不是自动重试）。
- 真机实测与待闭环项（2026-12-28 板卡手工抓数已校准）：
  已通过板卡本机回环抓数证实：只读 WS 短连接（收首帧即断）不触发 LOCAL_PRIORITY、
  板卡与网关时钟一致、`ptz_*` 均返回 `SUCCEEDED`（`evidence=sdk`，定位实测误差
  0.01°–0.05° 在 `1°/0.2` 容差内）、拍照返回 `SUCCEEDED` 终态（`evidence=gateway`）、
  单次测温终态仅 `evidence=gateway` 且本地 HTTP 与只读 WS 均拿不到温度数值；
  待闭环项为单次测温取数路径拍板、`z/t` 到位耗时采样、拍照时导航位姿一致性核对，
  以及 Python 工具整链上板长稳联调。
"""
from __future__ import annotations

import json
import math
import time

from .. import caps as caps_mod
from .. import dedup, envelope, errors, media, progress, result, state
from ..envelope import now_ms
from ..local_http import GatewayError

_XYZ = ("p", "t", "z")
_PHASE_CN = {
    "ACCEPTED": "已受理",
    "RUNNING": "执行中",
    "SUCCEEDED": "成功",
    "FAILED": "失败",
    "REJECTED": "被拒绝",
    "DUPLICATE": "重复",
    "TIMEOUT": "超时未确认",
}
_ACTION_CN = {
    "ptz_position": "云台定位",
    "ptz_move": "方向短时转动",
    "ptz_zoom": "连续变焦",
    "ptz_center": "云台回中",
    "ptz_stop": "停止云台",
    "media_library": "拍照",
    "vendor_action": "单次测温",
}
_PROGRESS_MAX_SAMPLES = 40


def _xyz_text(value: dict | None) -> str:
    parts = []
    for axis in _XYZ:
        raw = (value or {}).get(axis)
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            parts.append(f"{axis}={round(float(raw), 1)}")
    return " ".join(parts) or "-"


def _emit_receipt_phase(ctx: dict, receipt: dict | None, label: str = "回执") -> None:
    outcome = (receipt or {}).get("outcome") or {}
    phase = outcome.get("phase")
    if isinstance(phase, str) and phase:
        progress.emit(ctx, f"{label}：{_PHASE_CN.get(phase, phase)}")


def _trace_sample(polls: int, started: float, clock, reported: dict | None,
                  quality: dict | None) -> dict:
    elapsed_ms = int(max(0.0, clock() - started) * 1000)
    return {
        "n": polls,
        "at_ms": elapsed_ms,
        "reported": {axis: (reported or {}).get(axis) for axis in _XYZ},
        "quality": (quality or {}).get("status"),
    }


# ── 通用小工具 ──────────────────────────────────────────────

def _warn_merge(ctx: dict, extra: list[str] | None) -> list[str]:
    return list(dict.fromkeys(list(ctx.get("warnings") or []) + list(extra or [])))


def _persist(ctx: dict, out: dict, started: float) -> None:
    store = ctx.get("store")
    if store is None:
        return
    store.save_result(out["request_id"], out)
    store.update_outcome(out["request_id"], {
        "phase": out.get("phase"), "final": out.get("final"),
        "code": out.get("code"), "evidence": out.get("evidence"),
        "message": out.get("message"),
    })
    clock = ctx.get("clock", time.monotonic)
    elapsed = int((clock() - started) * 1000)
    err = None if out.get("code") in (None, "OK") else out.get("code")
    store.audit(out["request_id"], out["tool"], out["phase"], out["evidence"],
                err, elapsed)


def _to_number(value, name: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"参数 {name} 必须是数字")
    num = float(value)
    if not math.isfinite(num):
        raise ValueError(f"参数 {name} 必须是有限数字")
    return num


def _to_int(value, name: str, default: int | None = None) -> int:
    if value is None:
        if default is None:
            raise ValueError(f"缺少参数 {name}")
        return default
    if isinstance(value, bool):
        raise ValueError(f"参数 {name} 必须是整数")
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        body = text.removeprefix("-")
        if body.isascii() and body.isdigit():
            return int(text)
    raise ValueError(f"参数 {name} 必须是整数")


def _to_bool(value, name: str, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("true", "1", "yes", "on"):
            return True
        if low in ("false", "0", "no", "off"):
            return False
    raise ValueError(f"参数 {name} 必须是布尔值")


def _xyz(value: dict | None) -> dict:
    out = {}
    for axis in _XYZ:
        raw = (value or {}).get(axis)
        if raw is None or isinstance(raw, bool) or not isinstance(raw, (int, float)):
            out[axis] = None
        else:
            out[axis] = float(raw)
    return out


def _delta(target: dict, actual: dict | None) -> dict:
    out = {}
    for axis in _XYZ:
        want = target.get(axis)
        got = (actual or {}).get(axis)
        if want is None or got is None:
            out[axis] = None
        elif axis == "p":
            # p 为 0–360 圆周角：与 caps.within_tolerance 一致输出最短有符号角差
            # （如 359.9→0 为 +0.1）
            out[axis] = round(((float(got) - float(want) + 180.0) % 360.0) - 180.0, 4)
        else:
            out[axis] = round(float(got) - float(want), 4)
    return out


def _failed_result(ctx: dict, tool: str, request_id: str, code: str,
                   message: str, started: float, *, phase: str = "REJECTED",
                   data: dict | None = None, warnings: list[str] | None = None,
                   retryable: bool | None = None) -> dict:
    code = errors.normalize(code) if code not in (None, "OK") else "INTERNAL_ERROR"
    if retryable is None:
        retryable = errors.is_retryable(code, dangerous=True)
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
        tool=tool,
        request_id=request_id,
        mission_id=ctx.get("mission_id") or "",
        step_id=ctx.get("step_id") or "",
        receipt=receipt,
        data=data or {},
        quality={"status": "UNKNOWN"},
        warnings=_warn_merge(ctx, warnings),
        retryable=bool(retryable),
    )
    _persist(ctx, out, started)
    return out


# ── 回执归一化 ──────────────────────────────────────────────

_ENVELOPE_KEYS = frozenset({
    "version", "sn", "ts", "event", "id", "outcome", "module", "event_id",
    "occurred_at", "data", "type",
})


def _normalize_receipt(body, request_id: str) -> dict | None:
    """把网关各种回执形状归一化为 {outcome, data}；编号不匹配返回 None。

    2026-12-24 板卡实测的本地 HTTP `command_result` 顶层形状为
    `event/id/outcome/ts/version/sn`（无 data/extensions），其中 outcome 含
    phase/final/code/message/evidence；本函数首个分支已覆盖该形状，且
    `_ENVELOPE_KEYS` 已排除 event/sn/ts/version，data 不会被信封字段污染。
    其余兼容分支来自企业文档与本地假网关形状，保留不删。
    """
    if not isinstance(body, dict):
        return None
    outcome = None
    data: dict = {}
    rid = body.get("id")

    if isinstance(body.get("outcome"), dict):
        outcome = dict(body["outcome"])
        if isinstance(body.get("data"), dict):
            data = dict(body["data"])
        else:
            data = {k: v for k, v in body.items() if k not in _ENVELOPE_KEYS}
    elif isinstance(body.get("data"), dict) and isinstance(body["data"].get("outcome"), dict):
        data = dict(body["data"])
        outcome = dict(data.get("outcome") or {})
        if rid is None:
            rid = data.get("id")
    elif isinstance(body.get("phase"), str):
        outcome = {k: body.get(k) for k in ("phase", "final", "code", "message",
                                            "evidence")}
        if isinstance(body.get("data"), dict):
            data = dict(body["data"])
        else:
            data = {k: v for k, v in body.items() if k not in _ENVELOPE_KEYS}
    else:
        return None

    if rid is not None and rid != request_id:
        return None

    code = outcome.get("code")
    if code in errors.DEVICE_ERRORS:
        data.setdefault("raw_diagnostic", {"code": code})
        outcome["code"] = "SDK_REJECTED"
    elif code not in (None, "OK"):
        norm = errors.normalize(code)
        if norm == "INTERNAL_ERROR" and code not in errors.TOOL_ERRORS:
            data.setdefault("raw_diagnostic", {"code": code})
        outcome["code"] = norm
    # 不补默认证据等级：回执缺 evidence 时保持缺失（None），由完成判定判为不达标
    # （协议里 evidence 是必带字段，补成 gateway 会让缺字段回执冒充达标）。
    outcome.setdefault("message", None)
    return {"outcome": outcome, "data": data}


def _is_final(receipt: dict | None) -> bool:
    return bool(receipt and (receipt.get("outcome") or {}).get("final"))


def _accepted_receipt(message=None) -> dict:
    """SAFE 停止类的“受理即返回”回执（ToolSchema T-12：evidence=gateway）。"""
    return {"outcome": {"phase": "SUCCEEDED", "final": True, "code": "OK",
                        "message": message, "evidence": "gateway"}}


def _is_failure(receipt: dict) -> bool:
    outcome = receipt.get("outcome") or {}
    if not outcome.get("final"):
        return False
    if outcome.get("phase") != "SUCCEEDED":
        return True
    # 缺 code 的 SUCCEEDED 回执不是明确成功（协议 outcome.code 必带），按失败处理；
    # 不把缺字段回执当成功继续走到位验证/后续动作。
    return outcome.get("code") != "OK"


def _stats_from(obj, request_id: str) -> dict | None:
    # 严格核对统计自带的 request_id：调用方（事件/快照）均已先校验 request_id 一致，
    # 绝不用本次 request_id 顶替缺失或异请求的编号。
    if not isinstance(obj, dict) or obj.get("request_id") != request_id:
        return None
    min_v = obj.get("min", obj.get("min_temperature"))
    max_v = obj.get("max", obj.get("max_temperature"))
    avg_v = obj.get("average", obj.get("average_temperature"))
    if min_v is None and max_v is None and avg_v is None:
        return None
    count = obj.get("sample_count")
    if isinstance(count, bool) or not isinstance(count, int):
        count = None
    measured_at = obj.get("measured_at")
    if isinstance(measured_at, bool) or not isinstance(measured_at, int):
        measured_at = None
    return {
        "request_id": request_id,
        "min": min_v,
        "max": max_v,
        "average": avg_v,
        "sample_count": count,
        "measured_at": measured_at,
    }


def _thermal_from_body(body, request_id: str) -> dict | None:
    """仅从 vendor_event(hmtd_temperature_result) 提取温度统计；严格按 request_id 关联。"""
    if not isinstance(body, dict):
        return None
    if body.get("event") != "vendor_event" or body.get("name") != "hmtd_temperature_result":
        return None
    data = body.get("data")
    if not isinstance(data, dict):
        return None
    result_obj = data.get("result") if isinstance(data.get("result"), dict) else data
    rid = data.get("request_id") or result_obj.get("request_id")
    if rid != request_id:
        return None
    return _stats_from(result_obj, request_id)


def _thermal_stats_from_status(ctx: dict, request_id: str) -> dict | None:
    """从状态快照的 temperature_capture 测量项取测温结果（备用来源）。

    真机本地 HTTP 查询回执通常只给 command_result，不返回 MQTT 事件主题上的
    hmtd_temperature_result 厂商事件；文档 §10.2 写明最近一次成功结果同时保存在
    data.extensions.hmtd.measurements.temperature_capture.value（10 秒过期），
    我们通过只读 WebSocket 叠加的测量块可以读到它。必须核对 request_id 与本次
    请求一致，避免把旧结果当新结果。
    """
    gw = ctx.get("gw")
    if gw is None:
        return None
    try:
        snap = gw.status() or {}
    except GatewayError:
        return None
    value = caps_mod.temperature_capture_from_snapshot(snap)
    if not isinstance(value, dict) or value.get("request_id") != request_id:
        return None
    return _stats_from(value, request_id)


def _deadline_for(ctx: dict, budget_ms: int) -> float:
    clock = ctx.get("clock", time.monotonic)
    deadline = clock() + budget_ms / 1000.0
    outer = ctx.get("deadline")
    if isinstance(outer, (int, float)):
        deadline = min(deadline, float(outer))
    return deadline


def _poll_terminal(gw, request_id: str, rule: state.CompletionRule, ctx: dict,
                   *, deadline: float, topic: str = "control",
                   thermal: bool = False,
                   stats_probe=None,
                   stats_source: list[str] | None = None) -> tuple[dict | None, dict | None]:
    """轮询到终态/预算耗尽；返回 (规范回执或None, 温度统计或None)。"""
    clock = ctx.get("clock", time.monotonic)
    sleeper = ctx.get("sleeper", time.sleep)
    interval = max(0.0, rule.poll_interval_ms / 1000.0)
    last = None
    stats = None
    last_phase = None
    polls = 0
    while True:
        polls += 1
        try:
            got = gw.query(request_id, topic)
        except GatewayError:
            got = None
        if got:
            if isinstance(got, dict):
                qstatus = got.get("status_code")
                if isinstance(qstatus, int) and qstatus not in (200, 202):
                    if qstatus == 404:
                        got = None
                    else:
                        code, _retry = errors.map_http(qstatus)
                        phase = ("REJECTED"
                                 if qstatus in (400, 401, 403, 413, 415)
                                 else "FAILED")
                        return {
                            "outcome": {
                                "phase": phase, "final": True, "code": code,
                                "message": _http_message(qstatus, got.get("body")),
                                "evidence": "gateway",
                            }
                        }, None
            if got:
                body = got.get("body") if isinstance(got, dict) and "body" in got else got
                norm = _normalize_receipt(body, request_id)
            if norm:
                last = norm
            if thermal:
                found = _thermal_from_body(body, request_id)
                if found:
                    stats = found
                    if stats_source is not None and "vendor_event" not in stats_source:
                        stats_source.append("vendor_event")
            phase = ((last or {}).get("outcome") or {}).get("phase")
            if isinstance(phase, str) and phase != last_phase:
                last_phase = phase
                detail = f"回执：{_PHASE_CN.get(phase, phase)}（已查询 {polls} 次）"
                if thermal and stats is None and phase != "FAILED":
                    detail += "，等待测温结果事件"
                progress.emit(ctx, detail)
            # 测温结果备用来源：回执已终态成功但本地查询没有厂商事件时，从状态快照
            # 的 temperature_capture 测量项按 request_id 取（见 _thermal_stats_from_status）。
            if (thermal and stats is None and stats_probe is not None and last is not None
                    and _is_final(last) and not _is_failure(last)):
                try:
                    stats = stats_probe()
                except Exception:  # noqa: BLE001 - 备用来源失败按没有处理
                    stats = None
                if stats is not None and stats_source is not None \
                        and "status_measurement" not in stats_source:
                    stats_source.append("status_measurement")
            if thermal and stats is not None and (last is None or not _is_failure(last)):
                return last, stats
            if _is_final(last):
                return last, stats
        now = clock()
        if now >= deadline:
            progress.emit(ctx, "回执超时：预算内未确认终态（不代表未执行）")
            return last, stats
        sleeper(min(interval, max(0.0, deadline - now)))


def _cached_result_is_success(cached) -> bool:
    """缓存结果是否可作为幂等复用；失败/超时或下载未完成结果允许同业务键重试。"""
    if not (isinstance(cached, dict)
            and cached.get("phase") == "SUCCEEDED"
            and cached.get("code") in (None, "", "OK")):
        return False
    data = cached.get("data")
    # 拍照回执成功但下载失败（download_state=FAILED）不是可取用的完整结果，不占成功幂等
    return not (isinstance(data, dict) and data.get("download_state") == "FAILED")


def _reuse_will_hit(ctx: dict, biz_action: str) -> bool:
    """与 _send 的业务幂等条件一致：命中且缓存成功时，_send 不会再下发/验位。"""
    store = ctx.get("store")
    if store is None or not ctx.get("alert_id") or not ctx.get("step_id"):
        return False
    existing = dedup.lookup(store, dedup.biz_key(ctx["alert_id"], ctx["step_id"],
                                                 biz_action))
    if not existing:
        return False
    cached = store.get_result(existing)
    return cached is not None and _cached_result_is_success(cached)


def _send(ctx: dict, tool: str, action: str, params: dict, biz_action: str,
          rule: state.CompletionRule, *, deadline: float,
          dedup_enabled: bool = True, wait_final: bool = True) -> dict:
    """构造报文、处理幂等、提交并轮询。返回统一传输结果 dict。

    wait_final=False 用于 SAFE 停止类（ToolSchema §1.4：不等待、不阻塞，调用后
    读状态确认；T-12 受理即返回 evidence=gateway）：提交成功即返回“已受理”结果，
    不再轮询终态。
    """
    gw = ctx["gw"]
    store = ctx.get("store")
    warnings: list[str] = []
    thermal_source: list[str] = []
    reused = False
    rid = envelope.new_id()
    dedup_key = None
    previous_failed = False

    # 2026-12-28 板卡实测本机与网关时钟一致，当前直接采用本机时钟 ts。
    try:
        env = envelope.build(action, params, request_id=rid)
    except ValueError as exc:
        return {"request_id": rid, "reused": reused, "receipt": None,
                "error": {"phase": "REJECTED", "code": "INVALID_PARAMS",
                          "message": str(exc), "retryable": False},
                "warnings": warnings, "thermal_stats": None}
    problems = envelope.validate(env)
    if problems:
        return {"request_id": rid, "reused": reused, "receipt": None,
                "error": {"phase": "REJECTED", "code": "INVALID_PARAMS",
                          "message": "；".join(problems), "retryable": False},
                "warnings": warnings, "thermal_stats": None}

    if dedup_enabled and store is not None and ctx.get("alert_id") and ctx.get("step_id"):
        dedup_key = dedup.biz_key(ctx["alert_id"], ctx["step_id"], biz_action)
        # TRADEOFF: 单事务占位业务幂等键，替代「先查后写」两次连接 |
        # 降低: 并发同业务键各自查空后重复下发物理动作 | 增加: 同库写锁串行等待（上限 30s） |
        # 触发重构条件: 业务幂等迁移到服务端或改由平台统一分配请求编号时
        rid, created, previous_failed = store.dedup_reserve(
            dedup_key, rid, 60, is_success=_cached_result_is_success)
        if not created:
            reused = True
        elif previous_failed:
            # 上一次同业务请求明确未成功（含本地/网关拒绝、执行失败、超时）：
            # 不占用 60 秒幂等窗口，本次人工/上层重试按新请求重新下发。
            progress.emit(ctx, "上次同业务请求未成功，本次重试下发新请求")

    if reused:
        warnings.append("dedup_reused")
        progress.emit(ctx, f"业务幂等命中，复用原请求 {rid}")
        if store is not None:
            cached = store.get_result(rid)
            if cached:
                copy = json.loads(json.dumps(cached, ensure_ascii=False))
                copy["warnings"] = list(dict.fromkeys(
                    list(copy.get("warnings") or []) + warnings))
                return {"request_id": rid, "reused": True, "receipt": None,
                        "cached": copy, "warnings": [], "thermal_stats": None}
        if not wait_final:
            return {"request_id": rid, "reused": True,
                    "receipt": _accepted_receipt(None), "warnings": warnings,
                    "thermal_stats": None}
        receipt, stats = _poll_terminal(
            gw, rid, rule, ctx, deadline=deadline,
            thermal=(tool == "thermal_measure_once"),
            stats_probe=(lambda: _thermal_stats_from_status(ctx, rid))
            if tool == "thermal_measure_once" else None,
            stats_source=thermal_source,
        )
        return {"request_id": rid, "reused": True, "receipt": receipt,
                "warnings": warnings, "thermal_stats": stats,
                "thermal_stats_source": thermal_source[0] if thermal_source else None}

    if store is not None:
        store.remember_request(rid, tool, "control", env)

    progress.emit(ctx, f"已提交指令：{_ACTION_CN.get(action, action)}（请求 {rid}）")
    try:
        ack = gw.submit("control", env)
    except GatewayError as exc:
        if getattr(exc, "timed_out", False):
            progress.emit(ctx, "提交超时：结果未知（不代表未执行）")
            return {"request_id": rid, "reused": False, "receipt": None,
                    "error": {"phase": "TIMEOUT", "code": "TIMEOUT",
                              "message": "网关请求超时，结果未知（不代表未执行）",
                              "retryable": False},
                    "warnings": warnings, "thermal_stats": None}
        progress.emit(ctx, "提交失败：网关请求失败（结果未知）")
        return {"request_id": rid, "reused": False, "receipt": None,
                "error": {"phase": "FAILED", "code": "NOT_ONLINE",
                          "message": f"网关请求失败：{exc}", "retryable": True},
                "warnings": warnings, "thermal_stats": None}

    status = ack.get("status_code") if isinstance(ack, dict) else None
    body = ack.get("body") if isinstance(ack, dict) else None

    if status in (200, 202):
        norm = _normalize_receipt(body, rid)
        if not wait_final:
            # SAFE 停止类：受理即返回，不等待终态；若网关已明确拒绝/失败则如实返回。
            if norm and _is_failure(norm):
                _emit_receipt_phase(ctx, norm)
                return {"request_id": rid, "reused": False, "receipt": norm,
                        "warnings": warnings, "thermal_stats": None}
            message = ((norm or {}).get("outcome") or {}).get("message")
            return {"request_id": rid, "reused": False,
                    "receipt": _accepted_receipt(message),
                    "warnings": warnings, "thermal_stats": None}
        stats = None
        if tool == "thermal_measure_once":
            found = _thermal_from_body(body, rid)
            if found:
                stats = found
                thermal_source.append("vendor_event")
        if tool == "thermal_measure_once" and stats is not None and \
                (norm is None or not _is_failure(norm)):
            progress.emit(ctx, "已收到测温结果事件")
            return {"request_id": rid, "reused": False, "receipt": norm,
                    "warnings": warnings, "thermal_stats": stats,
                    "thermal_stats_source": "vendor_event"}
        if norm and _is_final(norm) and (
            tool != "thermal_measure_once" or stats is not None or _is_failure(norm)
        ):
            _emit_receipt_phase(ctx, norm)
            return {"request_id": rid, "reused": False, "receipt": norm,
                    "warnings": warnings, "thermal_stats": stats}
        receipt, late_stats = _poll_terminal(
            gw, rid, rule, ctx, deadline=deadline,
            thermal=(tool == "thermal_measure_once"),
            stats_probe=(lambda: _thermal_stats_from_status(ctx, rid))
            if tool == "thermal_measure_once" else None,
            stats_source=thermal_source,
        )
        if receipt is None:
            receipt = norm
        if stats is None:
            stats = late_stats
        return {"request_id": rid, "reused": False, "receipt": receipt,
                "warnings": warnings, "thermal_stats": stats,
                "thermal_stats_source": thermal_source[0] if thermal_source else None}

    if isinstance(body, dict):
        norm = _normalize_receipt(body, rid)
        if norm:
            return {"request_id": rid, "reused": False, "receipt": norm,
                    "warnings": warnings, "thermal_stats": None}

    code, retry = errors.map_http(status if isinstance(status, int) else 0)
    message = _http_message(status, body)
    phase = "REJECTED" if status in (400, 401, 403, 413, 415) else "FAILED"
    return {"request_id": rid, "reused": False, "receipt": None,
            "error": {"phase": phase, "code": code, "message": message,
                      "retryable": retry},
            "warnings": warnings, "thermal_stats": None}


def _http_message(status, body) -> str:
    if status == 401:
        return "网关鉴权失败（HTTP 401），请检查项目根 .env.robot.local 中的 ROBOT_TOKEN 配置"
    if status == 403:
        return "非本机访问（HTTP 403），请检查部署位置：仅允许网关本机回环访问"
    if status == 429:
        return "网关队列已满（HTTP 429），按 RATE_LIMITED 处理"
    if status == 504:
        return "网关分发超时（HTTP 504），结果未知，不代表设备未执行"
    detail = None
    if isinstance(body, dict):
        detail = body.get("detail") or body.get("message")
    if detail:
        return f"网关返回 HTTP {status}：{str(detail)[:200]}"
    return f"网关返回 HTTP {status}"


def _build_from_transfer(ctx: dict, tool: str, sent: dict, data: dict, *,
                         started: float, quality: dict | None = None,
                         warnings: list[str] | None = None) -> dict | None:
    """处理 cached / error / timeout；成功终态回执返回 None 由调用方细化。"""
    rid = sent["request_id"]
    extra_warnings = list(sent.get("warnings") or []) + list(warnings or [])
    cached = sent.get("cached")
    if cached:
        copy = json.loads(json.dumps(cached, ensure_ascii=False))
        if extra_warnings:
            copy["warnings"] = list(dict.fromkeys(
                list(copy.get("warnings") or []) + extra_warnings))
        return copy
    err = sent.get("error")
    if err:
        return _failed_result(
            ctx, tool, rid, err["code"], err["message"], started,
            phase=err.get("phase") or "FAILED", data=data, warnings=extra_warnings,
            retryable=err.get("retryable", False),
        )
    receipt = sent.get("receipt")
    if receipt is None or not _is_final(receipt):
        last_phase = None
        last_evidence = None
        if receipt:
            outcome = receipt.get("outcome") or {}
            last_phase = outcome.get("phase")
            last_evidence = outcome.get("evidence")
        timeout_data = dict(data or {})
        timeout_data.setdefault("reason", "预算内未确认终态，不代表设备未执行")
        if last_phase:
            timeout_data.setdefault("last_phase", last_phase)
        timeout_receipt = {
            "outcome": {
                "phase": "TIMEOUT",
                "final": True,
                "code": "TIMEOUT",
                "message": (receipt or {}).get("outcome", {}).get("message")
                if receipt else None,
                "evidence": last_evidence,
            }
        }
        out = result.build(
            tool=tool, request_id=rid,
            mission_id=ctx.get("mission_id") or "",
            step_id=ctx.get("step_id") or "",
            receipt=timeout_receipt, data=timeout_data,
            quality=quality or {"status": "UNKNOWN"},
            warnings=_warn_merge(ctx, extra_warnings),
            retryable=False,
        )
        _persist(ctx, out, started)
        return out
    return None


def _retryable_for(code: str) -> bool:
    if code in (None, "OK"):
        return False
    return errors.is_retryable(code, dangerous=True)


def _finalize_result(ctx: dict, tool: str, request_id: str, receipt: dict,
                     data: dict, *, started: float, quality: dict | None = None,
                     warnings: list[str] | None = None, evidence: str | None = None,
                     phase: str | None = None, code: str | None = None,
                     message: str | None = None, retryable: bool | None = None) -> dict:
    if phase is not None or evidence is not None or code is not None:
        rec = {"outcome": dict(receipt.get("outcome") or {}),
               "data": dict(receipt.get("data") or {})}
        if phase is not None:
            rec["outcome"]["phase"] = phase
        if evidence is not None:
            rec["outcome"]["evidence"] = evidence
        if code is not None:
            rec["outcome"]["code"] = code
        if message is not None:
            rec["outcome"]["message"] = message
        rec["outcome"]["final"] = True
        receipt = rec
    out_code = (receipt.get("outcome") or {}).get("code")
    out = result.build(
        tool=tool, request_id=request_id,
        mission_id=ctx.get("mission_id") or "",
        step_id=ctx.get("step_id") or "",
        receipt=receipt, data=data, quality=quality,
        warnings=_warn_merge(ctx, warnings),
        retryable=_retryable_for(out_code) if retryable is None else retryable,
    )
    _persist(ctx, out, started)
    return out


# ── 云台定位 ────────────────────────────────────────────────

def position(params: dict, ctx: dict) -> dict:
    tool = "ptz_position_set"
    clock = ctx.get("clock", time.monotonic)
    started = clock()
    gateway_request_id = None

    def reject(code: str, message: str, data: dict | None = None) -> dict:
        rid = gateway_request_id or envelope.new_id()
        return _failed_result(ctx, tool, rid, code, message, started,
                              phase="REJECTED", data=data or {})

    try:
        channel = _to_int(params.get("channel"), "channel", default=2)
        p = _to_number(params.get("p"), "p")
        t = _to_number(params.get("t"), "t")
        z = _to_number(params.get("z"), "z")
        verify = _to_bool(params.get("verify"), "verify", default=True)
    except ValueError as exc:
        return reject("INVALID_PARAMS", str(exc))

    if channel not in (2, 3):
        return reject("INVALID_PARAMS",
                      "channel 仅支持 2（HM 可见光）或 3（HM 红外），本期不使用 K40T")
    if p is None and t is None and z is None:
        return reject("INVALID_PARAMS", "p、t、z 至少提供一个")
    if channel == 3 and z is not None:
        return reject("INVALID_PARAMS", "通道 3 红外不接受变焦参数 z")
    if p is not None and not (0.0 <= p <= 360.0):
        return reject("INVALID_PARAMS", "p 超出范围 0–360 度")
    if t is not None and not (-90.0 <= t <= 90.0):
        return reject("INVALID_PARAMS", "t 超出范围 -90–90 度")
    if z is not None and not (1.0 <= z <= 32.0):
        return reject("INVALID_PARAMS", "z 超出范围 1–32")

    target_full = {"p": p, "t": t, "z": z}
    target_view = _xyz(target_full)
    empty_view = _xyz(None)

    raw_params = {"channel": channel}
    for axis in _XYZ:
        if target_full[axis] is not None:
            raw_params[axis] = target_full[axis]

    rule = state.CompletionRule.for_tool(tool)
    deadline = _deadline_for(ctx, rule.budget_ms)
    # 到位确认要求样本在指令之后刷新（received_at 推进），避免拿命令前的旧 LIVE
    # 样本当到位；读不到 pre 快照时退化为不比较（与 center 的 fresh 口径一致）。
    # 业务幂等命中且缓存成功时不读快照（_send 会直接返回缓存，不再验位）。
    pre_received = None
    if not _reuse_will_hit(ctx, "ptz_position"):
        try:
            snap0 = ctx["gw"].status() or {}
            pre_received = caps_mod.position_quality(snap0).get("received_at")
        except GatewayError:
            pre_received = None
    sent = _send(ctx, tool, "ptz_position", raw_params, "ptz_position", rule,
                 deadline=deadline)
    gateway_request_id = sent["request_id"]
    base_data = {"target": target_view, "reported": empty_view,
                 "delta": _delta(target_view, None), "settled": False}
    early = _build_from_transfer(ctx, tool, sent, base_data, started=started)
    if early is not None:
        return early

    receipt = sent["receipt"]
    rid = sent["request_id"]
    if _is_failure(receipt):
        out = _finalize_result(
            ctx, tool, rid, receipt, base_data, started=started,
            warnings=sent.get("warnings"),
        )
        return out

    # 成功回执：HM 回执只表示受理；按 verify 读实时状态快照确认到位。
    # 快照里的位置遥测：真机 /api/status 本身没有，靠 LocalGateway 叠加的只读
    # WebSocket 测量块（临时方案，见 _robot/hmtd_ws.py）；读不到时 settled 保持
    # False 并走到下方 TIMEOUT 分支，不把“受理”当“到位”。
    # 2026-12-28 真机实测 WS position 为 LIVE 且随指令到位（实测误差 0.01°–0.05°
    # 在 1°/0.2 容差内）；z/t 轴到位耗时与 Python 整链 25s 预算尚待上板实测。
    reported = None
    quality = {"status": "UNKNOWN"}
    settled = False
    verify_warnings: list[str] = []

    if verify:
        clock = ctx.get("clock", time.monotonic)
        sleeper = ctx.get("sleeper", time.sleep)
        interval = max(0.0, rule.poll_interval_ms / 1000.0)
        polls = 0
        samples: list[dict] = []
        while True:
            try:
                snap = ctx["gw"].status() or {}
            except GatewayError:
                snap = {}
                verify_warnings.append("status_unavailable")
            reported = caps_mod.ptz_from_snapshot(snap) if snap else None
            quality = caps_mod.position_quality(snap) if snap else {"status": "UNKNOWN"}
            recv = quality.get("received_at")
            fresh = True
            if isinstance(pre_received, int) and isinstance(recv, int) and recv <= pre_received:
                fresh = False
            polls += 1
            if len(samples) < _PROGRESS_MAX_SAMPLES:
                sample = _trace_sample(polls, started, clock, reported, quality)
                sample["fresh"] = fresh
                samples.append(sample)
            settled = bool(quality.get("status") == "LIVE" and fresh
                           and caps_mod.within_tolerance(reported, target_view))
            cur_txt = _xyz_text(reported) if reported else "未读到"
            progress.emit(
                ctx,
                f"第 {polls} 次读遥测：{'已到位' if settled else '等待到位'}"
                f"（当前 {cur_txt}，目标 {_xyz_text(target_view)}）",
            )
            if settled:
                break
            now = clock()
            if now >= deadline:
                break
            sleeper(min(interval, max(0.0, deadline - now)))
        poll_elapsed_ms = int(max(0.0, clock() - started) * 1000)
        if not settled:
            if reported is None:
                verify_warnings.append("hmtd_position_unavailable")
            progress.emit(ctx, f"遥测等待超时：共 {polls} 次，仍未确认到位")
        data = {
            "target": target_view,
            "reported": _xyz(reported),
            "delta": _delta(target_view, reported),
            "settled": settled,
            "verify": {
                "polls": polls,
                "elapsed_ms": poll_elapsed_ms,
                "samples": samples,
            },
        }
        if not settled:
            timeout_receipt = {
                "outcome": {
                    "phase": "TIMEOUT",
                    "final": True,
                    "code": "TIMEOUT",
                    "message": "云台未在预算内到达目标位置",
                    "evidence": "telemetry",
                }
            }
            data["reason"] = "云台未在预算内到位；已下发请求不代表到位"
            out = result.build(
                tool=tool, request_id=rid,
                mission_id=ctx.get("mission_id") or "",
                step_id=ctx.get("step_id") or "",
                receipt=timeout_receipt, data=data, quality=quality,
                warnings=_warn_merge(ctx, (sent.get("warnings") or []) + verify_warnings),
                retryable=False,
            )
            _persist(ctx, out, started)
            return out
        return _finalize_result(
            ctx, tool, rid, receipt, data, started=started, quality=quality,
            warnings=(sent.get("warnings") or []) + verify_warnings,
            evidence="telemetry", phase="SUCCEEDED", code="OK",
            message=(receipt.get("outcome") or {}).get("message"),
            retryable=False,
        )

    # verify=false：不做到位确认，如实标注。
    # settled 必须为 False：未做遥测确认就不能声称“已到位”，即使网关回执带了
    # 某个 evidence 字段也不是到位证据；工具层对带 position_not_verified 警告的
    # gateway/sdk 回执按明确放弃验证放行，telemetry 仍按正常运行判定。
    verify_warnings.append("position_not_verified")
    try:
        snap = ctx["gw"].status() or {}
        reported = caps_mod.ptz_from_snapshot(snap)
        quality = caps_mod.position_quality(snap)
    except GatewayError:
        pass
    data = {
        "target": target_view,
        "reported": _xyz(reported),
        "delta": _delta(target_view, reported),
        "settled": False,
    }
    return _finalize_result(
        ctx, tool, rid, receipt, data, started=started, quality=quality,
        warnings=(sent.get("warnings") or []) + verify_warnings,
    )


# ── 停止云台 ────────────────────────────────────────────────

def stop(params: dict, ctx: dict) -> dict:
    tool = "ptz_stop"
    clock = ctx.get("clock", time.monotonic)
    started = clock()
    try:
        channel = _to_int(params.get("channel"), "channel", default=2)
    except ValueError as exc:
        rid = envelope.new_id()
        return _failed_result(ctx, tool, rid, "INVALID_PARAMS", str(exc), started,
                              phase="REJECTED")
    if channel not in (2, 3):
        rid = envelope.new_id()
        return _failed_result(ctx, tool, rid, "INVALID_PARAMS",
                              "channel 仅支持 2 或 3", started, phase="REJECTED")

    rule = state.CompletionRule.for_tool(tool)
    deadline = _deadline_for(ctx, rule.budget_ms)
    # SAFE 停止类按 ToolSchema §1.4/T-12：不等待、不阻塞，受理即返回（evidence=gateway）；
    # 调用方需要再用状态/遥测确认是否停住，本工具不把受理当“已停稳”。
    # 2026-12-28 真机实测 ptz_stop 返回 SUCCEEDED（evidence=sdk）且 move 补停后停稳；
    # 本处按受理即成功（T-12）返回，若需进一步确认停稳由调用方查状态/遥测。
    sent = _send(ctx, tool, "ptz_stop", {"channel": channel}, "ptz_stop", rule,
                 deadline=deadline, wait_final=False)
    receipts_data = {"accepted": False}
    early = _build_from_transfer(ctx, tool, sent, receipts_data, started=started)
    if early is not None:
        return early
    receipt = sent["receipt"]
    rid = sent["request_id"]
    outcome = receipt.get("outcome") or {}
    accepted = (outcome.get("phase") == "SUCCEEDED"
                and outcome.get("code") in (None, "OK"))
    return _finalize_result(
        ctx, tool, rid, receipt, {"accepted": bool(accepted)},
        started=started,
        quality={"status": "UNKNOWN"},
        warnings=sent.get("warnings"),
        retryable=False,
    )


def _wait_lease_elapsed(ctx: dict, clock, started: float, duration_ms: int,
                        sent: dict) -> None:
    """短租约动作：终态回执若早于 duration_ms 返回，补足剩余时间再补停。"""
    if duration_ms <= 0 or sent.get("error"):
        return
    receipt = sent.get("receipt")
    if not isinstance(receipt, dict) or not _is_final(receipt) or _is_failure(receipt):
        return
    remaining = duration_ms / 1000.0 - (clock() - started)
    if remaining > 0:
        ctx.get("sleeper", time.sleep)(remaining)


def _follow_stop(ctx: dict, channel: int) -> dict:
    """短租约动作结束后兜底发 ptz_stop；经分发入口过安全门，返回回执摘要，不递归、不自动重试。

    使用独立的 ctx 副本：dispatch 会把 ptz_stop 的 SAFE 放行决策写回
    ctx["_policy_decision"]，不能覆盖调用方步骤本身的 policy 记录。
    """
    from . import dispatch as _dispatch
    progress.emit(ctx, f"补发停止云台（通道 {channel}）")
    stop_ctx = dict(ctx)
    stop_ctx.pop("_policy_decision", None)
    try:
        tr = _dispatch("ptz_stop", {"channel": channel}, stop_ctx)
    except Exception as exc:
        return {"accepted": False, "error": f"{type(exc).__name__}: {exc}"}
    data = tr.get("data") or {}
    return {
        "request_id": tr.get("request_id"),
        "phase": tr.get("phase"),
        "final": tr.get("final"),
        "code": tr.get("code"),
        "evidence": tr.get("evidence"),
        "accepted": bool(data.get("accepted")),
    }


def _mark_non_retryable(ctx: dict, out: dict) -> dict:
    """危险/短租约动作失败时不向调用方建议自动重试。"""
    if not out.get("retryable"):
        return out
    out["retryable"] = False
    store = ctx.get("store")
    if store is not None and out.get("request_id"):
        try:
            store.save_result(out["request_id"], out)
        except Exception:
            pass
    return out


# ── 方向短租约转动 ──────────────────────────────────────────

def move(params: dict, ctx: dict) -> dict:
    """ptz_move：单次短租约方向转动；结束后自动调 ptz_stop，禁止续发/自动重试。"""
    tool = "ptz_move"
    clock = ctx.get("clock", time.monotonic)
    started = clock()

    def reject(code: str, message: str, data: dict | None = None) -> dict:
        return _failed_result(ctx, tool, envelope.new_id(), code, message, started,
                              phase="REJECTED", data=data or {}, retryable=False)

    try:
        channel = _to_int(params.get("channel"), "channel", default=2)
        direction = str(params.get("direction", "") or "").strip().lower()
        duration = _to_int(params.get("duration_ms"), "duration_ms", default=300)
        speed = _to_int(params.get("speed"), "speed", default=20)
    except ValueError as exc:
        return reject("INVALID_PARAMS", str(exc))
    if channel not in (2, 3):
        return reject("INVALID_PARAMS", "channel 仅支持 2（HM 可见光）或 3（HM 红外）")
    if direction not in ("up", "down", "left", "right"):
        return reject("INVALID_PARAMS",
                      "direction 必须是 up / down / left / right")
    if not (100 <= duration <= 500):
        return reject("INVALID_PARAMS", "duration_ms 必须在 100–500 之间")
    if not (1 <= speed <= 100):
        return reject("INVALID_PARAMS", "speed 必须在 1–100 之间")

    raw_params = {"channel": channel, "direction": direction,
                  "duration_ms": duration, "speed": speed}
    rule = state.CompletionRule.for_tool(tool)
    deadline = _deadline_for(ctx, rule.budget_ms)
    sent = _send(ctx, tool, "ptz_move", raw_params, "ptz_move", rule,
                 deadline=deadline)
    if sent.get("cached"):
        return _mark_non_retryable(ctx, sent["cached"])
    # 终态回执若在 SDK 受理时提前返回，补足 duration_ms 后再补停，避免截短短租约
    _wait_lease_elapsed(ctx, clock, started, duration, sent)

    data = {"channel": channel, "direction": direction,
            "duration_ms": duration, "speed": speed,
            "accepted": False, "stop": None}
    stop_info = _follow_stop(ctx, channel)
    data["stop"] = stop_info
    warns = list(sent.get("warnings") or [])
    if not stop_info.get("accepted"):
        warns.append("ptz_stop_not_confirmed")

    early = _build_from_transfer(ctx, tool, sent, data, started=started,
                                 warnings=warns)
    if early is not None:
        return _mark_non_retryable(ctx, early)

    receipt = sent["receipt"]
    rid = sent["request_id"]
    if _is_failure(receipt):
        return _mark_non_retryable(ctx, _finalize_result(
            ctx, tool, rid, receipt, data, started=started, warnings=warns,
            retryable=False,
        ))
    data["accepted"] = True
    return _finalize_result(
        ctx, tool, rid, receipt, data, started=started,
        quality={"status": "UNKNOWN"},
        warnings=warns, retryable=False,
    )


# ── 可见光连续变焦 ──────────────────────────────────────────

def zoom(params: dict, ctx: dict) -> dict:
    """ptz_zoom：仅 HM 通道 2；in/out 为短租约，结束后自动 ptz_stop；stop 不续发。"""
    tool = "ptz_zoom"
    clock = ctx.get("clock", time.monotonic)
    started = clock()

    def reject(code: str, message: str, data: dict | None = None) -> dict:
        return _failed_result(ctx, tool, envelope.new_id(), code, message, started,
                              phase="REJECTED", data=data or {}, retryable=False)

    try:
        channel = _to_int(params.get("channel"), "channel", default=2)
        direction = str(params.get("direction", "") or "").strip().lower()
        duration_raw = params.get("duration_ms", 300)
        duration = _to_int(duration_raw, "duration_ms", default=300)
    except ValueError as exc:
        return reject("INVALID_PARAMS", str(exc))
    if channel != 2:
        return reject("INVALID_PARAMS",
                      "ptz_zoom 仅支持通道 2（HM 可见光）；通道 3 红外不接受变焦")
    if direction not in ("in", "out", "stop"):
        return reject("INVALID_PARAMS", "direction 必须是 in / out / stop")

    raw_params = {"channel": 2, "direction": direction}
    if direction in ("in", "out"):
        if not (100 <= duration <= 500):
            return reject("INVALID_PARAMS", "duration_ms 必须在 100–500 之间")
        raw_params["duration_ms"] = duration
    else:
        duration = None

    rule = state.CompletionRule.for_tool(tool)
    deadline = _deadline_for(ctx, rule.budget_ms)
    sent = _send(ctx, tool, "ptz_zoom", raw_params, "ptz_zoom", rule,
                 deadline=deadline)
    if sent.get("cached"):
        return _mark_non_retryable(ctx, sent["cached"])
    if duration is not None:
        _wait_lease_elapsed(ctx, clock, started, duration, sent)

    data = {"channel": 2, "direction": direction, "duration_ms": duration,
            "accepted": False, "stop": None}
    warns = list(sent.get("warnings") or [])
    if direction in ("in", "out"):
        stop_info = _follow_stop(ctx, 2)
        data["stop"] = stop_info
        if not stop_info.get("accepted"):
            warns.append("ptz_stop_not_confirmed")

    early = _build_from_transfer(ctx, tool, sent, data, started=started,
                                 warnings=warns)
    if early is not None:
        return _mark_non_retryable(ctx, early)

    receipt = sent["receipt"]
    rid = sent["request_id"]
    if _is_failure(receipt):
        return _mark_non_retryable(ctx, _finalize_result(
            ctx, tool, rid, receipt, data, started=started, warnings=warns,
            retryable=False,
        ))
    data["accepted"] = True
    return _finalize_result(
        ctx, tool, rid, receipt, data, started=started,
        quality={"status": "UNKNOWN"},
        warnings=warns, retryable=False,
    )


# ── 回中 ────────────────────────────────────────────────────

def center(params: dict, ctx: dict) -> dict:
    """ptz_center：HM 回设备初始位置（不是改零位）；读实时位置遥测确认稳定。

    2026-12-28 真机实测 ptz_center 可回设备初始位并回归 WS position（1°/0.2 容差内）；
    25 秒预算在 Python 整链长跑中尚待上板实测。
    """
    tool = "ptz_center"
    clock = ctx.get("clock", time.monotonic)
    started = clock()

    def reject(code: str, message: str, data: dict | None = None) -> dict:
        return _failed_result(ctx, tool, envelope.new_id(), code, message, started,
                              phase="REJECTED", data=data or {}, retryable=False)

    try:
        channel = _to_int(params.get("channel"), "channel", default=2)
    except ValueError as exc:
        return reject("INVALID_PARAMS", str(exc))
    if channel not in (2, 3):
        return reject("INVALID_PARAMS", "channel 仅支持 2（HM 可见光）或 3（HM 红外）")

    pre_received = None
    if not _reuse_will_hit(ctx, "ptz_center"):
        try:
            snap0 = ctx["gw"].status() or {}
            pre_received = caps_mod.position_quality(snap0).get("received_at")
        except GatewayError:
            pre_received = None

    rule = state.CompletionRule.for_tool(tool)
    deadline = _deadline_for(ctx, rule.budget_ms)
    sent = _send(ctx, tool, "ptz_center", {"channel": channel}, "ptz_center",
                 rule, deadline=deadline)
    if sent.get("cached"):
        return sent["cached"]

    base_data = {"channel": channel, "reported": _xyz(None), "settled": False,
                 "quality": {"status": "UNKNOWN"}}
    early = _build_from_transfer(ctx, tool, sent, base_data, started=started)
    if early is not None:
        return early

    receipt = sent["receipt"]
    rid = sent["request_id"]
    if _is_failure(receipt):
        return _finalize_result(
            ctx, tool, rid, receipt, base_data, started=started,
            quality={"status": "UNKNOWN"}, warnings=sent.get("warnings"),
        )

    clock = ctx.get("clock", time.monotonic)
    sleeper = ctx.get("sleeper", time.sleep)
    interval = max(0.0, rule.poll_interval_ms / 1000.0)
    warnings = list(sent.get("warnings") or [])
    reported = None
    quality = {"status": "UNKNOWN"}
    settled = False
    home_target = ctx.get("home_position") if isinstance(ctx.get("home_position"), dict) else None
    first_sample = None
    first_recv = None
    polls = 0
    samples: list[dict] = []
    while True:
        try:
            snap = ctx["gw"].status() or {}
        except GatewayError:
            snap = {}
        if not snap and "status_unavailable" not in warnings:
            warnings.append("status_unavailable")
        reported = caps_mod.ptz_from_snapshot(snap) if snap else None
        quality = caps_mod.position_quality(snap) if snap else {"status": "UNKNOWN"}
        recv = quality.get("received_at")
        fresh = True
        if isinstance(pre_received, int) and isinstance(recv, int) and recv <= pre_received:
            fresh = False
        polls += 1
        if len(samples) < _PROGRESS_MAX_SAMPLES:
            sample = _trace_sample(polls, started, clock, reported, quality)
            sample["fresh"] = fresh
            samples.append(sample)
        if reported is not None and quality.get("status") == "LIVE" and fresh:
            if first_sample is None:
                first_sample = reported
                first_recv = recv if recv is not None else "sample-1"
            elif recv != first_recv and caps_mod.within_tolerance(reported, first_sample):
                matches_home = (
                    home_target is None
                    or caps_mod.within_tolerance(reported, home_target)
                )
                if matches_home:
                    settled = True
                    progress.emit(
                        ctx,
                        f"第 {polls} 次读遥测：位置已稳定（{_xyz_text(reported)}）",
                    )
                    break
                # 位置稳定但未回到本次测试记录的设备初始基准，继续等下一次刷新
                first_sample = reported
                first_recv = recv if recv is not None else "sample-next"
            elif recv != first_recv:
                first_sample = reported
                first_recv = recv if recv is not None else "sample-next"
        else:
            first_sample = None
            first_recv = None
        progress.emit(
            ctx,
            f"第 {polls} 次读遥测：等待稳定（当前 {_xyz_text(reported) if reported else '未读到'}"
            f"{'，遥测不是 LIVE' if quality.get('status') != 'LIVE' else ''}"
            f"{'，样本未刷新' if not fresh else ''}）",
        )
        now = clock()
        if now >= deadline:
            break
        sleeper(min(interval, max(0.0, deadline - now)))

    poll_elapsed_ms = int(max(0.0, clock() - started) * 1000)
    if not settled:
        if reported is None and "hmtd_position_unavailable" not in warnings:
            warnings.append("hmtd_position_unavailable")
        progress.emit(ctx, f"遥测等待超时：共 {polls} 次，仍未确认稳定")
    data = {"channel": channel, "reported": _xyz(reported),
            "settled": settled, "quality": quality,
            "verify": {
                "polls": polls,
                "elapsed_ms": poll_elapsed_ms,
                "samples": samples,
            }}
    if not settled:
        timeout_receipt = {
            "outcome": {
                "phase": "TIMEOUT",
                "final": True,
                "code": "TIMEOUT",
                "message": "云台回中后未在预算内确认稳定位置",
                "evidence": "telemetry",
            }
        }
        data["reason"] = "回中回执已受理，但未读到回中后的稳定位置遥测"
        out = result.build(
            tool=tool, request_id=rid,
            mission_id=ctx.get("mission_id") or "",
            step_id=ctx.get("step_id") or "",
            receipt=timeout_receipt, data=data, quality=quality,
            warnings=_warn_merge(ctx, warnings), retryable=False,
        )
        _persist(ctx, out, started)
        return out
    return _finalize_result(
        ctx, tool, rid, receipt, data, started=started, quality=quality,
        warnings=warnings, evidence="telemetry", phase="SUCCEEDED", code="OK",
        message=(receipt.get("outcome") or {}).get("message"),
        retryable=False,
    )


# ── 拍照 ────────────────────────────────────────────────────

def photo(params: dict, ctx: dict) -> dict:
    tool = "photo_capture"
    clock = ctx.get("clock", time.monotonic)
    started = clock()
    try:
        camera_channel = _to_int(params.get("camera_channel"), "camera_channel",
                                 default=1)
    except ValueError as exc:
        rid = envelope.new_id()
        return _failed_result(ctx, tool, rid, "INVALID_PARAMS", str(exc), started,
                              phase="REJECTED")
    if camera_channel not in (1, 2):
        rid = envelope.new_id()
        return _failed_result(
            ctx, tool, rid, "INVALID_PARAMS",
            "camera_channel 仅支持 1（HM 可见光）或 2（HM 红外）；0（K40T）本期禁用",
            started, phase="REJECTED",
        )

    # 2026-12-28 真机实测拍照无需预检视频流 READY 即可提交并收到 SUCCEEDED 终态
    # （evidence=gateway）；当前直接提交，失败由网关回执返回。
    raw_params = {
        "operation": "photo",
        "camera": {"type": "extension", "channel": camera_channel},
    }
    rule = state.CompletionRule.for_tool(tool)
    deadline = _deadline_for(ctx, rule.budget_ms)
    sent = _send(ctx, tool, "media_library", raw_params,
                 f"photo_capture:{camera_channel}", rule, deadline=deadline)
    empty_data = {
        "file_id": None, "file_name": None, "local_path": None,
        "sha256": None, "pose": None, "ptz": None,
        "quality": {"status": "UNKNOWN"},
    }
    early = _build_from_transfer(ctx, tool, sent, empty_data, started=started)
    if early is not None:
        return early

    receipt = sent["receipt"]
    rid = sent["request_id"]
    rdata = receipt.get("data") or {}
    file_id = rdata.get("file_id")
    file_name = rdata.get("file_name")
    warnings: list[str] = list(sent.get("warnings") or [])

    if _is_failure(receipt):
        return _finalize_result(
            ctx, tool, rid, receipt, {
                **empty_data, "file_id": file_id, "file_name": file_name,
                "pose": caps_mod.normalize_pose(rdata.get("pose")),
                "ptz": caps_mod.normalize_ptz(rdata.get("ptz")),
            }, started=started, warnings=warnings,
        )

    if not state.is_success(receipt, rule):
        timeout_receipt = {
            "outcome": {
                "phase": "TIMEOUT",
                "final": True,
                "code": "TIMEOUT",
                "message": "回执证据等级不满足拍照完成判定",
                "evidence": (receipt.get("outcome") or {}).get("evidence"),
            }
        }
        data = {**empty_data, "file_id": file_id, "file_name": file_name,
                "reason": "回执终态成功但证据等级不达标"}
        out = result.build(
            tool=tool, request_id=rid,
            mission_id=ctx.get("mission_id") or "",
            step_id=ctx.get("step_id") or "",
            receipt=timeout_receipt, data=data,
            quality={"status": "UNKNOWN"},
            warnings=_warn_merge(ctx, warnings), retryable=False,
        )
        _persist(ctx, out, started)
        return out

    if not isinstance(file_id, str) or not file_id:
        data = {**empty_data, "file_id": file_id, "file_name": file_name,
                "reason": "回执成功但未返回 file_id"}
        return _failed_result(
            ctx, tool, rid, "MEDIA_FAILED", "回执成功但未返回 file_id",
            started, phase="FAILED", data=data, warnings=warnings,
            retryable=True,
        )

    # 立即下载并计算哈希（下载链接 60 秒一次性）。
    out_dir = ctx.get("out_dir") or "."
    progress.emit(ctx, f"拍照成功（文件 {file_id}），开始下载并校验")
    try:
        downloaded = media.download(
            ctx["gw"], file_id, str(out_dir),
            store=ctx.get("store"), retry=1,
        )
    except media.MediaError as exc:
        # 回执已成功且拿到 file_id：按 ToolSchema T-19/清单 §8.2，拍照完成判据是
        # 文件就绪（file_id），不是本地下载成功。下载/哈希失败不再把整步标
        # FAILED/retryable（否则上层可能误重拍），改为成功回执 + download_state=FAILED
        # + warning，并在 data 里保留失败原因。
        downloaded = {
            "file_id": file_id,
            "local_path": None,
            "sha256": None,
            "size": None,
            "download_state": "FAILED",
            "download_error": str(exc),
        }
        if "media_download_failed" not in warnings:
            warnings.append("media_download_failed")

    snap = {}
    try:
        snap = ctx["gw"].status() or {}
    except GatewayError:
        warnings.append("status_unavailable")
    quality = caps_mod.position_quality(snap) if snap else {"status": "UNKNOWN"}

    # EXIF ImageDescription（真机版本化 JSON）是拍摄时刻的严格 pose/ptz 来源；
    # 下载成功时优先读取，缺失/损坏/无 EXIF 再回退网关回执与状态快照。
    exif_meta = None
    if downloaded.get("local_path"):
        try:
            exif_meta = media.read_exif_metadata(downloaded.get("local_path"))
        except Exception:
            exif_meta = None

    exif_pose = (caps_mod.normalize_pose(exif_meta.get("pose"))
                 if exif_meta and isinstance(exif_meta.get("pose"), dict) else None)
    pose = exif_pose
    if pose is None:
        pose = caps_mod.normalize_pose(rdata.get("pose")) if rdata.get("pose") else None
    if pose is None:
        pose = caps_mod.pose_from_status(snap) if snap else {
            "x": 0.0, "y": 0.0, "yaw": 0.0, "valid": False, "map_id": None}
    if pose.get("map_id") is None:
        warnings.append("map_id_missing")

    # 云台角：优先 EXIF 拍摄时刻角度；没有再用网关回执；最后回退当前状态快照
    # （状态快照是拍照后读到的值，不是拍摄时刻严格同步值）。
    exif_ptz_raw = exif_meta.get("ptz") if exif_meta else None
    if isinstance(exif_ptz_raw, dict) and exif_ptz_raw.get("valid") is False:
        # 协议（清单 §8.3）：valid=false 的云台角不可当作拍摄时刻真实角度。
        exif_ptz = None
        if "exif_ptz_invalid" not in warnings:
            warnings.append("exif_ptz_invalid")
    else:
        exif_ptz = (caps_mod.normalize_ptz(exif_ptz_raw)
                    if isinstance(exif_ptz_raw, dict) else None)
    ptz = exif_ptz
    if ptz is None:
        ptz = caps_mod.normalize_ptz(rdata.get("ptz")) if rdata.get("ptz") else None
    if ptz is None and snap:
        ptz = caps_mod.ptz_from_snapshot(snap)
    if ptz is None:
        warnings.append("ptz_missing")

    download_state = downloaded.get("download_state") or "DOWNLOADED"
    data = {
        "file_id": file_id,
        "file_name": file_name,
        "local_path": downloaded.get("local_path"),
        "sha256": downloaded.get("sha256"),
        "pose": pose,
        "ptz": ptz,
        "quality": quality,
        "download_state": download_state,
    }
    if downloaded.get("download_error"):
        data["download_error"] = downloaded.get("download_error")
    if exif_meta:
        exif_data = exif_meta.get("data")
        data["exif"] = (exif_data if isinstance(exif_data, dict)
                        else {"image_description": exif_meta.get("image_description")})
        if exif_meta.get("synthetic"):
            data["synthetic"] = True
            if "synthetic_media" not in warnings:
                warnings.append("synthetic_media")
    return _finalize_result(
        ctx, tool, rid, receipt, data, started=started, quality=quality,
        warnings=warnings,
    )


# ── 单次测温 ────────────────────────────────────────────────

def _coord(value, label: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{label} 必须是 0–1000 的整数")
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if not isinstance(value, int):
        raise ValueError(f"{label} 必须是 0–1000 的整数")
    if not (0 <= value <= 1000):
        raise ValueError(f"{label} 超出范围 0–1000")
    return value


def _thermal_points(typ: str, points) -> list[dict]:
    if isinstance(points, str):
        try:
            points = json.loads(points)
        except ValueError as exc:
            raise ValueError("points 必须是数组") from exc
    if not isinstance(points, (list, tuple)):
        raise ValueError("points 必须是数组")
    points = list(points)

    def as_point(item, idx: int) -> dict:
        if isinstance(item, dict) and "x" in item and "y" in item:
            return {"x": _coord(item.get("x"), f"points[{idx}].x"),
                    "y": _coord(item.get("y"), f"points[{idx}].y")}
        raise ValueError(f"points[{idx}] 必须是含 x、y 的对象")

    if typ == "point":
        if len(points) == 1 and isinstance(points[0], dict):
            return [as_point(points[0], 0)]
        if len(points) == 2 and not any(isinstance(p, dict) for p in points):
            return [{"x": _coord(points[0], "points[0]"),
                     "y": _coord(points[1], "points[1]")}]
        raise ValueError("point 测温 points 需要 [x, y]（或 1 个含 x、y 的对象）")

    # region：轴对齐矩形，恰好 2 个对角点，宽高不得为零
    if len(points) == 2 and all(isinstance(p, dict) for p in points):
        p1, p2 = as_point(points[0], 0), as_point(points[1], 1)
    elif len(points) == 4 and not any(isinstance(p, dict) for p in points):
        p1 = {"x": _coord(points[0], "points[0]"), "y": _coord(points[1], "points[1]")}
        p2 = {"x": _coord(points[2], "points[2]"), "y": _coord(points[3], "points[3]")}
    else:
        raise ValueError("region 测温 points 需要 [x1, y1, x2, y2]（或 2 个含 x、y 的对象）")
    if p1["x"] == p2["x"] or p1["y"] == p2["y"]:
        raise ValueError("region 测温矩形的宽高不得为零")
    return [p1, p2]


def thermal(params: dict, ctx: dict) -> dict:
    """单次测温：按 request_id 关联温度结果；本地回执无厂商事件时读状态快照的
    temperature_capture 测量项兜底。

    2026-12-28 真机实测单次测温 GET 终态为 SUCCEEDED（evidence=gateway）、无
    hmtd_temperature_result 且 WS temperature_capture 为 STALE（value=null），周期
    测温统计不可冒充单点结果；真实取数路径待业务侧拍板，不在离线侧猜协议字段。
    """
    tool = "thermal_measure_once"
    clock = ctx.get("clock", time.monotonic)
    started = clock()
    raw_type = params.get("type")
    typ = raw_type.strip().lower() if isinstance(raw_type, str) else ""
    if typ not in ("point", "region"):
        rid = envelope.new_id()
        return _failed_result(ctx, tool, rid, "INVALID_PARAMS",
                              "type 必须是 point 或 region", started,
                              phase="REJECTED")
    try:
        raw_points = _thermal_points(typ, params.get("points"))
    except ValueError as exc:
        rid = envelope.new_id()
        return _failed_result(ctx, tool, rid, "INVALID_PARAMS", str(exc),
                              started, phase="REJECTED")

    raw_params = {
        "namespace": "hmtd",
        "name": "temperature_capture",
        "arguments": {"type": typ, "points": raw_points},
    }
    rule = state.CompletionRule.for_tool(tool)
    deadline = _deadline_for(ctx, rule.budget_ms)

    # HM 专门协议第 10 节（2026-11-06）：temperature_capture 无需预置位、专家模式或
    # 机器人控制权，也不修改设备测温模式和参数（需要 expert 的是 temperature_rule
    # 测温规则）。这里直接发单次测温，不预切 temperature_mode=expert。
    sent = _send(ctx, tool, "vendor_action", raw_params, "thermal_measure_once",
                 rule, deadline=deadline)
    empty_data = {"request_id": sent["request_id"], "min": None, "max": None,
                  "average": None, "sample_count": None, "evidence_source": None}
    rid = sent["request_id"]
    receipt = sent.get("receipt")
    stats = sent.get("thermal_stats")
    stats_source = sent.get("thermal_stats_source")

    if sent.get("cached") or sent.get("error"):
        early = _build_from_transfer(ctx, tool, sent, empty_data, started=started)
        return early
    if receipt is not None and _is_failure(receipt):
        return _finalize_result(
            ctx, tool, rid, receipt, empty_data, started=started,
            warnings=sent.get("warnings"),
        )
    # 本地查询没拿到厂商事件时，再从状态快照的 temperature_capture 测量项取一次
    # （回执终态成功才认；必须 request_id 匹配，见 _thermal_stats_from_status）。
    if stats is None and receipt is not None and _is_final(receipt) \
            and not _is_failure(receipt):
        stats = _thermal_stats_from_status(ctx, rid)
        if stats is not None:
            stats_source = "status_measurement"
    if stats is None:
        early = _build_from_transfer(ctx, tool, sent, empty_data, started=started)
        if early is not None:
            return early
        timeout_data = dict(empty_data)
        timeout_data["reason"] = "未按 request_id 关联到 hmtd_temperature_result"
        timeout_receipt = {
            "outcome": {
                "phase": "TIMEOUT",
                "final": True,
                "code": "TIMEOUT",
                "message": timeout_data["reason"],
                "evidence": None,
            }
        }
        out = result.build(
            tool=tool, request_id=rid,
            mission_id=ctx.get("mission_id") or "",
            step_id=ctx.get("step_id") or "",
            receipt=timeout_receipt, data=timeout_data,
            quality={"status": "WAITING"},
            warnings=_warn_merge(ctx, sent.get("warnings")),
            retryable=False,
        )
        _persist(ctx, out, started)
        return out

    data = {
        "request_id": rid,
        "min": stats.get("min"),
        "max": stats.get("max"),
        "average": stats.get("average"),
        "sample_count": stats.get("sample_count"),
        # 口径 A（HM §10.2 / ToolSchema 1.2）：最终回执 evidence 如实取 gateway，
        # 温度数值的实际载体另记在此，不把测量值冒充最终回执的证据等级。
        "evidence_source": stats_source,
    }
    success_receipt = {
        "outcome": {
            "phase": "SUCCEEDED",
            "final": True,
            "code": "OK",
            "message": (receipt or {}).get("outcome", {}).get("message")
            if receipt else None,
            "evidence": "gateway",
        }
    }
    # 测量质量来自结果里的真实 measured_at（HM 协议 §10.2：网关完成抓取与计算的
    # 时间）；没有实测时间就不伪造 LIVE/年龄 0，按 UNKNOWN 返回。
    measured_at = stats.get("measured_at")
    if isinstance(measured_at, int) and not isinstance(measured_at, bool):
        quality = {"status": "LIVE", "received_at": measured_at,
                   "age_ms": max(0, now_ms() - measured_at)}
    else:
        quality = {"status": "UNKNOWN"}
    return _finalize_result(
        ctx, tool, rid, success_receipt, data, started=started,
        quality=quality,
        warnings=sent.get("warnings"), retryable=False,
    )
