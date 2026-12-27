"""只读四件套：能力查询、视频流状态、算法结果、媒体列表。

契约出处（工具语义）：
- 《机器狗智能体工具ToolSchema规范(1).md》T-01 / T-05 / T-08 / T-10
- 《机器狗设备能力与智能体工具接口清单(1).md》§4.1 / §7.3 / §8.5 / §11.1
只读工具不发控制报文；同步返回，evidence=gateway（Spec 10.1）。
"""
from __future__ import annotations

import time

from .. import caps as caps_mod
from .. import envelope, errors, media, result
from ..envelope import now_ms
from ..local_http import GatewayError

# P1：groups 回退串行查询总预算（秒）；组多/单组超时时避免拖到 200s 级
_AI_GROUPS_BUDGET_S = 20.0


def _base_warnings(ctx: dict) -> list[str]:
    return list(ctx.get("warnings") or [])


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
    elapsed = int((time.monotonic() - started) * 1000)
    err = None if out.get("code") in (None, "OK") else out.get("code")
    store.audit(out["request_id"], out["tool"], out["phase"], out["evidence"],
                err, elapsed)


def _ok(ctx: dict, tool: str, request_id: str, data: dict, started: float,
        *, warnings: list[str] | None = None, quality: dict | None = None) -> dict:
    receipt = {
        "outcome": {
            "phase": "SUCCEEDED",
            "final": True,
            "code": "OK",
            "message": None,
            "evidence": "gateway",
        }
    }
    warns = list(dict.fromkeys(_base_warnings(ctx) + list(warnings or [])))
    stamp = now_ms()
    out = result.build(
        tool=tool,
        request_id=request_id,
        mission_id=ctx.get("mission_id") or "",
        step_id=ctx.get("step_id") or "",
        receipt=receipt,
        data=data,
        quality=quality or {"status": "LIVE", "received_at": stamp, "age_ms": 0},
        warnings=warns,
        retryable=False,
    )
    _persist(ctx, out, started)
    return out


def _fail(ctx: dict, tool: str, request_id: str, code: str, message: str,
          started: float, *, phase: str = "FAILED", retryable: bool = False,
          data: dict | None = None, warnings: list[str] | None = None) -> dict:
    receipt = {
        "outcome": {
            "phase": phase,
            "final": True,
            "code": code,
            "message": message,
            "evidence": "gateway",
        }
    }
    warns = list(dict.fromkeys(_base_warnings(ctx) + list(warnings or [])))
    out = result.build(
        tool=tool,
        request_id=request_id,
        mission_id=ctx.get("mission_id") or "",
        step_id=ctx.get("step_id") or "",
        receipt=receipt,
        data=data or {},
        quality={"status": "UNKNOWN"},
        warnings=warns,
        retryable=retryable,
    )
    _persist(ctx, out, started)
    return out


def _detail_message(body) -> str | None:
    if isinstance(body, dict):
        detail = body.get("detail")
        if isinstance(detail, str) and detail:
            return detail
        if detail:
            return str(detail)[:200]
        msg = body.get("message")
        if isinstance(msg, str) and msg:
            return msg
        err = body.get("error")
        if isinstance(err, str) and err:
            return err
    return None


def _looks_like_error(body, expected_keys: tuple[str, ...]) -> bool:
    """响应缺任何预期关键字段（或不是对象）即视为异常，不把错形状当成功空数据。"""
    if not isinstance(body, dict):
        return True
    return not any(k in body for k in expected_keys)


def _fail_gateway(ctx: dict, tool: str, request_id: str, exc: GatewayError,
                  started: float, what: str, *,
                  warnings: list[str] | None = None) -> dict:
    """把只读接口的 GatewayError 按 HTTP 状态映射为失败，不冒充成功空数据。"""
    status = getattr(exc, "status_code", None)
    if isinstance(status, int):
        code, retryable = errors.map_http(status)
        phase = "REJECTED" if status in (400, 401, 403, 404, 413, 415) else "FAILED"
    elif getattr(exc, "timed_out", False):
        # ToolSchema 1.3：TIMEOUT 对只读查询可重试（retryable=True），区别于设备离线 NOT_ONLINE
        code, retryable, phase = "TIMEOUT", True, "TIMEOUT"
    else:
        code, retryable, phase = "NOT_ONLINE", True, "FAILED"
    return _fail(ctx, tool, request_id, code, f"{what}：{exc}", started,
                 phase=phase, retryable=retryable, warnings=warnings)


def capabilities(params: dict, ctx: dict) -> dict:
    tool = "robot_capabilities_get"
    started = time.monotonic()
    request_id = envelope.new_id()
    gw = ctx["gw"]
    try:
        snap = gw.status()
    except GatewayError as exc:
        return _fail_gateway(ctx, tool, request_id, exc, started, "读取能力失败")
    if _looks_like_error(snap, ("sn", "capabilities", "osd", "online")):
        detail = _detail_message(snap) or "状态快照格式异常"
        return _fail(ctx, tool, request_id, "PRECONDITION_FAILED", detail,
                     started, phase="REJECTED")

    caps_view = snap.get("capabilities") if isinstance(snap.get("capabilities"), dict) else snap
    core = caps_view.get("core") if isinstance(caps_view.get("core"), dict) else {}
    actions = core.get("control_actions")
    if not isinstance(actions, list):
        fallback = snap.get("control_actions")
        actions = fallback if isinstance(fallback, list) else []

    online = caps_mod.online_from_snapshot(snap)

    warnings = []
    if not actions:
        warnings.append("control_actions_missing")
    # ToolSchema T-01 输出含 extensions/core_actions/verified_flags：
    # extensions 取实时能力声明；core_actions 与 control_actions 同源（真机状态
    # 只有 capabilities.core.control_actions）；verified_flags 状态接口没有该
    # 字段，返回空对象，不编造验证结论。
    extensions = caps_view.get("extensions")
    extensions = extensions if isinstance(extensions, dict) else {}
    data = {
        "sn": snap.get("sn"),
        "control_actions": list(actions),
        "core_actions": list(actions),
        "extensions": extensions,
        "verified_flags": {},
        "ptz_channels": caps_mod.declared_channels(snap),
        "hmtd_enabled": caps_mod.hmtd_enabled(snap),
        "online": bool(online),
        "fetched_at": now_ms(),
    }
    return _ok(ctx, tool, request_id, data, started, warnings=warnings)


def streams(params: dict, ctx: dict) -> dict:
    tool = "video_streams_get"
    started = time.monotonic()
    request_id = envelope.new_id()
    gw = ctx["gw"]
    try:
        body = gw.streams()
    except GatewayError as exc:
        return _fail_gateway(ctx, tool, request_id, exc, started, "读取视频流失败")
    if _looks_like_error(body, ("streams",)):
        detail = _detail_message(body) or "视频流状态格式异常"
        return _fail(ctx, tool, request_id, "PRECONDITION_FAILED", detail,
                     started, phase="REJECTED")

    rows = []
    for item in body.get("streams") or []:
        if not isinstance(item, dict):
            continue
        rows.append({
            "channel": item.get("channel"),
            "name": item.get("name"),
            "stream_id": item.get("stream_id"),
            "state": item.get("state"),
            "rtsp_url": item.get("rtsp_url"),
            "rtmp_url": item.get("rtmp_url"),
            "error": item.get("error"),
            "source": item.get("source"),
        })
    data = {"server": body.get("server"), "streams": rows}
    for key in ("scope", "error"):
        if key in body:
            data[key] = body.get(key)
    return _ok(ctx, tool, request_id, data, started)


def _ai_row_view(row: dict) -> dict:
    """按 ToolSchema T-08 输出字段裁剪（列表不带 Base64 图片）。"""
    out = {}
    for key in ("result_id", "task_id", "model_id", "model_version", "detections",
                "pose", "ptz", "frame_timestamp"):
        if key in row:
            out[key] = row.get(key)
    return out


def _extract_rows(body) -> list:
    if isinstance(body, list):
        return body
    if not isinstance(body, dict):
        return []
    for key in ("results", "items"):
        if isinstance(body.get(key), list):
            return body[key]
    data = body.get("data")
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ("results", "items"):
            if isinstance(data.get(key), list):
                return data[key]
    return []


def ai_results(params: dict, ctx: dict) -> dict:
    tool = "ai_results_get"
    started = time.monotonic()
    clock = ctx.get("clock", time.monotonic)
    budget_deadline = clock() + _AI_GROUPS_BUDGET_S
    request_id = envelope.new_id()
    gw = ctx["gw"]
    result_id = params.get("result_id")
    if result_id is not None and not isinstance(result_id, str):
        return _fail(ctx, tool, request_id, "INVALID_PARAMS",
                     "result_id 必须是字符串", started, phase="REJECTED")

    if isinstance(result_id, str) and result_id.strip():
        out_dir = ctx.get("out_dir") or ctx.get("result_out_dir") or "."
        try:
            row = media.fetch_ai_result(gw, result_id.strip(), str(out_dir))
        except GatewayError as exc:
            return _fail_gateway(ctx, tool, request_id, exc, started,
                                 "读取算法结果失败")
        except media.MediaError as exc:
            return _fail(ctx, tool, request_id, "MEDIA_FAILED", str(exc),
                         started, retryable=True)
        data = {
            "result_id": row.get("result_id"),
            "task_id": row.get("task_id"),
            "model_id": row.get("model_id"),
            "model_version": row.get("model_version"),
            "detections": row.get("detections") or [],
            "pose": row.get("pose"),
            "ptz": row.get("ptz"),
            "frame_timestamp": row.get("frame_timestamp"),
            "image_path": row.get("image_path"),
        }
        if row.get("synthetic") is not None:
            data["synthetic"] = bool(row.get("synthetic"))
        return _ok(ctx, tool, request_id, data, started)

    raw_limit = params.get("limit")
    limit = 10 if raw_limit is None else raw_limit
    if isinstance(limit, bool) or not isinstance(limit, int):
        return _fail(ctx, tool, request_id, "INVALID_PARAMS",
                     "limit 必须是整数", started, phase="REJECTED")
    if limit < 1 or limit > 200:
        return _fail(ctx, tool, request_id, "INVALID_PARAMS",
                     "limit 必须在 1–200 之间", started, phase="REJECTED")
    # ToolSchema T-08 参数：model_id / task_id / route_task_id；原样透传给网关过滤。
    filters = {}
    for name in ("model_id", "task_id", "route_task_id"):
        val = params.get(name)
        if val is None or (isinstance(val, str) and not val.strip()):
            continue
        if not isinstance(val, str):
            return _fail(ctx, tool, request_id, "INVALID_PARAMS",
                         f"{name} 必须是字符串", started, phase="REJECTED")
        filters[name] = val.strip()
    try:
        body = gw.ai_results(**filters)
    except GatewayError as exc:
        return _fail_gateway(ctx, tool, request_id, exc, started,
                             "读取算法结果列表失败")
    if not isinstance(body, dict):
        return _fail(ctx, tool, request_id, "PRECONDITION_FAILED",
                     "算法结果列表格式异常", started, phase="REJECTED")
    if _looks_like_error(body, ("results", "groups", "items", "count")):
        detail = _detail_message(body) or "算法结果列表格式异常"
        return _fail(ctx, tool, request_id, "PRECONDITION_FAILED", detail,
                     started, phase="REJECTED")
    rows_raw = [item for item in _extract_rows(body) if isinstance(item, dict)]
    groups = body.get("groups") if isinstance(body.get("groups"), list) else None
    raw_count = body.get("count")
    total = raw_count if (isinstance(raw_count, int) and not isinstance(raw_count, bool)) else None
    in_groups_fallback = bool(groups and not rows_raw)
    warnings: list[str] = []
    if in_groups_fallback:
        # 真机网关：不带筛选时只返回 groups（各 model_id/task_id 的条数），
        # results 为空；按分组逐个带筛选查询，拼出最新的 limit 条元数据。
        # 调用方原有过滤条件（model_id/task_id/route_task_id 等）继续生效：
        # 只查匹配分组，并把其余过滤参数原样带给网关。
        caller_filters = dict(filters)
        merged: list[dict] = []
        seen: set[str] = set()
        group_attempts = 0
        group_failures = 0
        groups_budget_exhausted = False
        last_group_exc: GatewayError | None = None
        for group in groups:
            if not isinstance(group, dict) or len(merged) >= limit:
                continue
            model_id = group.get("model_id")
            task_id = group.get("task_id")
            if not (isinstance(model_id, str) and model_id):
                continue
            if caller_filters.get("model_id") and model_id != caller_filters["model_id"]:
                continue
            # task_id 过滤严格相等：分组 task_id 为 None 时同样不得放行混入其它任务结果
            if caller_filters.get("task_id") and task_id != caller_filters["task_id"]:
                continue
            if clock() >= budget_deadline:
                groups_budget_exhausted = True
                break
            query = {"model_id": model_id}
            if isinstance(task_id, str) and task_id:
                query["task_id"] = task_id
            for key, val in caller_filters.items():
                if key not in ("model_id", "task_id"):
                    query[key] = val
            group_attempts += 1
            try:
                part = gw.ai_results(**query)
            except GatewayError as exc:
                group_failures += 1
                last_group_exc = exc
                if "ai_group_query_failed" not in warnings:
                    warnings.append("ai_group_query_failed")
                continue
            for item in _extract_rows(part):
                if not isinstance(item, dict):
                    continue
                rid = item.get("result_id")
                if isinstance(rid, str):
                    if rid in seen:
                        continue
                    seen.add(rid)
                merged.append(item)
                if len(merged) >= limit:
                    break
        if groups_budget_exhausted and "ai_groups_budget_exhausted" not in warnings:
            warnings.append("ai_groups_budget_exhausted")
        if not merged and (
                (group_attempts > 0 and group_failures == group_attempts)
                or (group_attempts == 0 and groups_budget_exhausted)):
            if last_group_exc is not None and not groups_budget_exhausted:
                return _fail_gateway(ctx, tool, request_id, last_group_exc,
                                     started, "读取算法结果列表失败",
                                     warnings=warnings)
            return _fail(ctx, tool, request_id, "TIMEOUT",
                         "算法结果分组查询超出时间预算，未取得结果", started,
                         phase="TIMEOUT", retryable=True, warnings=warnings)
        rows_raw = merged
        if total is None:
            total = sum(g.get("count") for g in groups
                        if isinstance(g, dict) and isinstance(g.get("count"), int)
                        and not isinstance(g.get("count"), bool))
    rows = [_ai_row_view(item) for item in rows_raw]
    if total is None:
        total = len(rows)
    data = {"count": total, "results": rows[:limit]}
    return _ok(ctx, tool, request_id, data, started, warnings=warnings)


def media_files(params: dict, ctx: dict) -> dict:
    tool = "media_files_get"
    started = time.monotonic()
    request_id = envelope.new_id()
    gw = ctx["gw"]

    raw_page = params.get("page")
    raw_size = params.get("page_size")
    page = 1 if raw_page is None else raw_page
    page_size = 20 if raw_size is None else raw_size
    for name, val in (("page", page), ("page_size", page_size)):
        if isinstance(val, bool) or not isinstance(val, int) or val < 1:
            return _fail(ctx, tool, request_id, "INVALID_PARAMS",
                         f"{name} 必须是正整数", started, phase="REJECTED")
    if page_size > 200:
        # 与 actions._validate_media_files 的本地上限一致（处理器直调兜底）
        return _fail(ctx, tool, request_id, "INVALID_PARAMS",
                     "page_size 必须在 1–200 之间", started, phase="REJECTED")

    filters = {"page": page, "page_size": page_size}
    req_id = params.get("request_id")
    if req_id is not None:
        if not isinstance(req_id, str):
            return _fail(ctx, tool, request_id, "INVALID_PARAMS",
                         "request_id 必须是字符串", started, phase="REJECTED")
        if req_id.strip():
            filters["request_id"] = req_id.strip()
    # ToolSchema T-10 参数含 task_id，按任务过滤媒体列表。
    task_id = params.get("task_id")
    if task_id is not None:
        if not isinstance(task_id, str):
            return _fail(ctx, tool, request_id, "INVALID_PARAMS",
                         "task_id 必须是字符串", started, phase="REJECTED")
        if task_id.strip():
            filters["task_id"] = task_id.strip()
    try:
        body = gw.media_list(**filters)
    except GatewayError as exc:
        return _fail_gateway(ctx, tool, request_id, exc, started, "读取媒体列表失败")
    if _looks_like_error(body, ("items", "total")):
        detail = _detail_message(body) or "媒体列表格式异常"
        return _fail(ctx, tool, request_id, "PRECONDITION_FAILED", detail,
                     started, phase="REJECTED")

    files = []
    for item in body.get("items") or []:
        if not isinstance(item, dict):
            continue
        # 真机列表项字段：id/file_name/kind/camera/state/task_id/created_at/size/
        # upload_state/request_id；保留 ToolSchema T-10 七字段，同时补回证据链需要的
        # 文件编号(file_id←id)、上传状态、采集请求编号。测试媒体带 synthetic 标记时原样附带。
        row = {
            "file_name": item.get("file_name"),
            "type": item.get("kind"),
            "camera": item.get("camera"),
            "state": item.get("state"),
            "task_id": item.get("task_id"),
            "created_at": item.get("created_at"),
            "size_bytes": item.get("size"),
            "file_id": item.get("id"),
            "upload_state": item.get("upload_state"),
            "request_id": item.get("request_id"),
        }
        if "synthetic" in item:
            row["synthetic"] = bool(item.get("synthetic"))
        files.append(row)
    total = body.get("total")
    if not isinstance(total, int) or isinstance(total, bool):
        total = len(files)
    data = {"total": total, "files": files}
    return _ok(ctx, tool, request_id, data, started)
