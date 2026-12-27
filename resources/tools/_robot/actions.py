"""动作适配规则（工具选择 / 白名单 / 参数边界）——纯规则，不读网、不发报文。

口径（2026-12-22 / 2026-12-23 用户确认）：
- 本模块是“动作适配 Agent”的规则实现：动作语义名 → 现有处理器/工具入口、
  本期白名单、参数类型/必填/范围/通道/镜头边界校验，以及
  `ptz-closed-loop-control` operate 外部参数到内部动作名+规范参数的映射（工具选择）。
- 安全门仍由 policy.py 负责（R 级 / 能力注册 / Mission 占位 / 急停占位）；
  本模块不做 R 级与能力判定，也不生成或提交网关报文。
- 参数范围严格按《PROTOCOLV1.1-Ex-video-HM-TD5537T-7.md》与真机 2026-12-21
  `/api/status` 能力声明（HM 通道 2/3、p 0–360°、t -90–90°、z 1–32 仅通道 2、
  通道 3 不接受 z、move/zoom duration_ms 100–500、move speed 1–100、
  拍照镜头 1=可见光/2=红外、测温坐标 0–1000 整数）。
- 2026-12-23 收口：
  - 只读四件套（R0）的参数边界也并入本模块（`ai_results_get` / `media_files_get`；
    `robot_capabilities_get` / `video_streams_get` 无参数仅白名单）；handlers/observe.py
    的旧校验暂留兜底，直接调处理器的测试不受影响。
  - `validate_detail()` 返回结构化错误（字段、当前值、期望范围；越界轴带 axis），
    `validate()` 保持返回字符串消息的旧接口；handlers.dispatch 用 detail 构造
    `data={"reason":"invalid_params","detail":{...}}` 并在 p/t/z 越界时读一次
    最新状态快照补 `axis/current/target`。
  - 新增 `translate_operate()`：把 ptz-closed-loop-control(operate) 的外部参数
    （action/pan_deg/tilt_deg/zoom/camera_channel/...）翻译成内部动作语义名 +
    规范参数，并在 `dry_run` 与真实执行前统一做严格校验（不再用宽松转换把
    非法字符串静默当默认值）。
  现有 handlers/ptz.py 与 interactive_agent/agent.py 的旧校验/临时交互规则暂留兜底，
  真机链路稳定后再收口删除；参数范围以现有处理器与 12-21 真机能力声明为准，
  不额外加入猜测性的更严限制，避免误拦真机合法参数。
"""
from __future__ import annotations

import json
import math
from typing import Any

# TRADEOFF: 动作适配层做唯一入口校验与 operate 参数映射，旧处理器校验保留兜底 |
# 降低: 非法参数不进安全门/网关、动作选择与参数边界只有一份规则 |
# 增加: 入口转换比旧实现严格（非法字符串不再静默回默认值），需要同步测试与定义 |
# 触发重构条件: 真机链路稳定后把处理器校验改为调用本模块并删除旧副本。

# 动作语义名 -> 现有执行入口。键名与 handlers.HANDLERS / policy.ACTIONS 一致。
ACTIONS: dict[str, dict[str, Any]] = {
    "robot_capabilities_get": {
        "handler": "robot_capabilities_get",
        "entry": "robot-observe:capabilities",
    },
    "video_streams_get": {
        "handler": "video_streams_get",
        "entry": "robot-observe:streams",
    },
    "ai_results_get": {
        "handler": "ai_results_get",
        "entry": "robot-observe:ai_results",
    },
    "media_files_get": {
        "handler": "media_files_get",
        "entry": "robot-observe:media_files",
    },
    "ptz_position_set": {
        "handler": "ptz_position_set",
        "entry": "ptz-closed-loop-control:operate(action=position)",
    },
    "ptz_move": {
        "handler": "ptz_move",
        "entry": "ptz-closed-loop-control:operate(action=move)",
    },
    "ptz_zoom": {
        "handler": "ptz_zoom",
        "entry": "ptz-closed-loop-control:operate(action=zoom)",
    },
    "ptz_center": {
        "handler": "ptz_center",
        "entry": "ptz-closed-loop-control:operate(action=center)",
    },
    "ptz_stop": {
        "handler": "ptz_stop",
        "entry": "ptz-closed-loop-control:operate(action=stop)",
    },
    "photo_capture": {
        "handler": "photo_capture",
        "entry": "ptz-closed-loop-control:operate(action=photo)",
    },
    "thermal_measure_once": {
        "handler": "thermal_measure_once",
        "entry": "ptz-closed-loop-control:operate(action=thermal)",
    },
}

# 本期白名单：表内 11 个已实现动作；不在表内/不在白名单一律拒绝。
WHITELIST = frozenset(ACTIONS)

# ptz-closed-loop-control(operate) 对外 action 枚举与内部动作语义名的映射。
# 工具选择/参数改名统一在这里维护，tool.py 不再另写一份。
OPERATE_ACTIONS = ("position", "move", "zoom", "center", "stop", "photo", "thermal")

_CHANNELS = (2, 3)
_CAMERA_CHANNELS = (1, 2)
_MOVE_DIRECTIONS = ("up", "down", "left", "right")
_ZOOM_DIRECTIONS = ("in", "out", "stop")


class ParamError(ValueError):
    """参数边界错误：str() 是给人看的消息，detail() 是结构化字段信息。"""

    def __init__(self, message: str, *, field: str | None = None,
                 value: Any = None, expected: Any = None,
                 axis: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.field = field
        self.value = value
        self.expected = expected
        self.axis = axis

    def detail(self) -> dict:
        out: dict[str, Any] = {"message": self.message}
        if self.field is not None:
            out["field"] = self.field
            out["value"] = _json_safe(self.value)
        if self.expected is not None:
            out["expected"] = self.expected
        if self.axis is not None:
            out["axis"] = self.axis
        return out


def _json_safe(value):
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    return value


def _blank(value) -> bool:
    """None 与空白字符串在外部入口处按“未提供”处理。"""
    return value is None or (isinstance(value, str) and not value.strip())


def is_allowed(action: str) -> bool:
    """动作是否在工具选择表与本期的白名单内。"""
    return action in WHITELIST


def _to_number(value, name: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ParamError(f"参数 {name} 必须是数字", field=name, value=value,
                         expected={"type": "number"})
    try:
        num = float(value)
    except (OverflowError, ValueError, TypeError) as exc:
        raise ParamError(f"参数 {name} 必须是有限数字", field=name, value=value,
                         expected={"type": "finite number"}) from exc
    if not math.isfinite(num):
        raise ParamError(f"参数 {name} 必须是有限数字", field=name, value=value,
                         expected={"type": "finite number"})
    return num


def _to_int(value, name: str, default: int | None = None) -> int:
    if value is None:
        if default is None:
            raise ParamError(f"缺少参数 {name}", field=name, value=None,
                             expected={"type": "int"})
        return default
    if isinstance(value, bool):
        raise ParamError(f"参数 {name} 必须是整数", field=name, value=value,
                         expected={"type": "int"})
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        body = text[1:] if text.startswith("-") else text
        if body.isascii() and body.isdigit():
            return int(text)
    raise ParamError(f"参数 {name} 必须是整数", field=name, value=value,
                     expected={"type": "int"})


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
    raise ParamError(f"参数 {name} 必须是布尔值", field=name, value=value,
                     expected={"type": "bool"})


# 外部入口用的严格转换：None/空白字符串当未提供取默认或 None；其余非法值报错。
def number_or_none(value, name: str) -> float | None:
    if _blank(value):
        return None
    return _to_number(value, name)


def int_or_default(value, name: str, default: int) -> int:
    if _blank(value):
        return default
    return _to_int(value, name)


def bool_or_default(value, name: str, default: bool) -> bool:
    if _blank(value):
        return default
    return _to_bool(value, name)


# ── 控制动作参数边界 ────────────────────────────────────────

def _validate_position(params: dict) -> None:
    channel = _to_int(params.get("channel"), "channel", default=2)
    p = _to_number(params.get("p"), "p")
    t = _to_number(params.get("t"), "t")
    z = _to_number(params.get("z"), "z")
    _to_bool(params.get("verify"), "verify", default=True)
    if channel not in _CHANNELS:
        raise ParamError("channel 仅支持 2（HM 可见光）或 3（HM 红外），本期不使用 K40T",
                         field="channel", value=channel, expected={"enum": [2, 3]})
    if p is None and t is None and z is None:
        raise ParamError("p、t、z 至少提供一个", expected={"any_of": ["p", "t", "z"]})
    if channel == 3 and z is not None:
        raise ParamError("通道 3 红外不接受变焦参数 z", field="z", value=z,
                         expected={"only_channel": 2})
    if p is not None and not (0.0 <= p <= 360.0):
        raise ParamError("p 超出范围 0–360 度", field="p", value=p,
                         expected={"min": 0, "max": 360}, axis="p")
    if t is not None and not (-90.0 <= t <= 90.0):
        raise ParamError("t 超出范围 -90–90 度", field="t", value=t,
                         expected={"min": -90, "max": 90}, axis="t")
    if z is not None and not (1.0 <= z <= 32.0):
        raise ParamError("z 超出范围 1–32", field="z", value=z,
                         expected={"min": 1, "max": 32}, axis="z")


def _validate_move(params: dict) -> None:
    channel = _to_int(params.get("channel"), "channel", default=2)
    direction = str(params.get("direction", "") or "").strip().lower()
    duration = _to_int(params.get("duration_ms"), "duration_ms", default=300)
    speed = _to_int(params.get("speed"), "speed", default=20)
    if channel not in _CHANNELS:
        raise ParamError("channel 仅支持 2（HM 可见光）或 3（HM 红外）",
                         field="channel", value=channel, expected={"enum": [2, 3]})
    if direction not in _MOVE_DIRECTIONS:
        raise ParamError("direction 必须是 up / down / left / right",
                         field="direction", value=params.get("direction"),
                         expected={"enum": list(_MOVE_DIRECTIONS)})
    if not (100 <= duration <= 500):
        raise ParamError("duration_ms 必须在 100–500 之间", field="duration_ms",
                         value=duration, expected={"min": 100, "max": 500})
    if not (1 <= speed <= 100):
        raise ParamError("speed 必须在 1–100 之间", field="speed", value=speed,
                         expected={"min": 1, "max": 100})


def _validate_zoom(params: dict) -> None:
    channel = _to_int(params.get("channel"), "channel", default=2)
    direction = str(params.get("direction", "") or "").strip().lower()
    duration = _to_int(params.get("duration_ms"), "duration_ms", default=300)
    if channel != 2:
        raise ParamError("ptz_zoom 仅支持通道 2（HM 可见光）；通道 3 红外不接受变焦",
                         field="channel", value=channel, expected={"enum": [2]})
    if direction not in _ZOOM_DIRECTIONS:
        raise ParamError("direction 必须是 in / out / stop",
                         field="direction", value=params.get("direction"),
                         expected={"enum": list(_ZOOM_DIRECTIONS)})
    if direction in ("in", "out") and not (100 <= duration <= 500):
        raise ParamError("duration_ms 必须在 100–500 之间", field="duration_ms",
                         value=duration, expected={"min": 100, "max": 500})


def _validate_center(params: dict) -> None:
    channel = _to_int(params.get("channel"), "channel", default=2)
    if channel not in _CHANNELS:
        raise ParamError("channel 仅支持 2（HM 可见光）或 3（HM 红外）",
                         field="channel", value=channel, expected={"enum": [2, 3]})


def _validate_stop(params: dict) -> None:
    channel = _to_int(params.get("channel"), "channel", default=2)
    if channel not in _CHANNELS:
        raise ParamError("channel 仅支持 2 或 3", field="channel", value=channel,
                         expected={"enum": [2, 3]})


def _validate_photo(params: dict) -> None:
    camera_channel = _to_int(params.get("camera_channel"), "camera_channel", default=1)
    if camera_channel not in _CAMERA_CHANNELS:
        raise ParamError(
            "camera_channel 仅支持 1（HM 可见光）或 2（HM 红外）；0（K40T）本期禁用",
            field="camera_channel", value=camera_channel, expected={"enum": [1, 2]})


def _require_camera_channel(camera_channel: int) -> None:
    if camera_channel not in _CAMERA_CHANNELS:
        raise ParamError(
            "拍照镜头只能填 1（HM 可见光）或 2（HM 红外）；K40T 镜头 0 本期禁用",
            field="camera_channel", value=camera_channel, expected={"enum": [1, 2]})


def _coord(value, label: str) -> int:
    if isinstance(value, bool):
        raise ParamError(f"{label} 必须是 0–1000 的整数", field=label, value=value,
                         expected={"type": "int", "min": 0, "max": 1000})
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if not isinstance(value, int):
        raise ParamError(f"{label} 必须是 0–1000 的整数", field=label, value=value,
                         expected={"type": "int", "min": 0, "max": 1000})
    if not (0 <= value <= 1000):
        raise ParamError(f"{label} 超出范围 0–1000", field=label, value=value,
                         expected={"min": 0, "max": 1000})
    return value


def _thermal_points(typ: str, points) -> list[dict]:
    if isinstance(points, str):
        try:
            points = json.loads(points)
        except ValueError as exc:
            raise ParamError("points 必须是数组", field="points", value=points,
                             expected={"type": "array"}) from exc
    if not isinstance(points, (list, tuple)):
        raise ParamError("points 必须是数组", field="points", value=points,
                         expected={"type": "array"})
    points = list(points)

    def as_point(item, idx: int) -> dict:
        if isinstance(item, dict) and "x" in item and "y" in item:
            return {"x": _coord(item.get("x"), f"points[{idx}].x"),
                    "y": _coord(item.get("y"), f"points[{idx}].y")}
        raise ParamError(f"points[{idx}] 必须是含 x、y 的对象", field=f"points[{idx}]",
                         value=item, expected={"type": "point", "keys": ["x", "y"]})

    if typ == "point":
        if len(points) == 1 and isinstance(points[0], dict):
            return [as_point(points[0], 0)]
        if len(points) == 2 and not any(isinstance(p, dict) for p in points):
            return [{"x": _coord(points[0], "points[0]"),
                     "y": _coord(points[1], "points[1]")}]
        raise ParamError("point 测温 points 需要 [x, y]（或 1 个含 x、y 的对象）",
                         field="points", value=points, expected={"shape": "[x, y]"})

    if len(points) == 2 and all(isinstance(p, dict) for p in points):
        p1, p2 = as_point(points[0], 0), as_point(points[1], 1)
    elif len(points) == 4 and not any(isinstance(p, dict) for p in points):
        p1 = {"x": _coord(points[0], "points[0]"), "y": _coord(points[1], "points[1]")}
        p2 = {"x": _coord(points[2], "points[2]"), "y": _coord(points[3], "points[3]")}
    else:
        raise ParamError("region 测温 points 需要 [x1, y1, x2, y2]（或 2 个含 x、y 的对象）",
                         field="points", value=points, expected={"shape": "[x1, y1, x2, y2]"})
    if p1["x"] == p2["x"] or p1["y"] == p2["y"]:
        raise ParamError("region 测温矩形的宽高不得为零", field="points", value=points,
                         expected={"nonzero_size": True})
    return [p1, p2]


def _validate_thermal(params: dict) -> None:
    raw_type = params.get("type")
    typ = raw_type.strip().lower() if isinstance(raw_type, str) else ""
    if typ not in ("point", "region"):
        raise ParamError("type 必须是 point 或 region", field="type",
                         value=raw_type, expected={"enum": ["point", "region"]})
    _thermal_points(typ, params.get("points"))


# ── 只读动作参数边界（2026-12-23 从 handlers/observe.py 并入） ──────

def _validate_ai_results(params: dict) -> None:
    result_id = params.get("result_id")
    if result_id is not None and not isinstance(result_id, str):
        raise ParamError("result_id 必须是字符串", field="result_id", value=result_id,
                         expected={"type": "string"})
    if isinstance(result_id, str) and result_id.strip():
        # 单条查询会拼进网关 URL 路径段：拒绝路径分隔/查询/片段/上跳与控制字符，
        # 避免带管理令牌的请求被引到其它网关端点（local_http 侧另有 URL 编码兜底）。
        bad = (any(ch in result_id for ch in ("/", "\\", "?", "#"))
               or ".." in result_id
               or any(ord(ch) < 32 or ord(ch) == 127 for ch in result_id))
        if bad:
            raise ParamError("result_id 含非法路径字符", field="result_id", value=result_id,
                             expected={"pattern": "不含 / \\ ? # .. 与控制字符"})
        # 单条查询路径：与 handlers/observe.py 现行为一致，不校验列表过滤参数。
        return
    raw_limit = params.get("limit")
    limit = 10 if raw_limit is None else raw_limit
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise ParamError("limit 必须是整数", field="limit", value=limit,
                         expected={"type": "int", "min": 1, "max": 200})
    if limit < 1 or limit > 200:
        raise ParamError("limit 必须在 1–200 之间", field="limit", value=limit,
                         expected={"min": 1, "max": 200})
    for name in ("model_id", "task_id", "route_task_id"):
        val = params.get(name)
        if val is None or (isinstance(val, str) and not val.strip()):
            continue
        if not isinstance(val, str):
            raise ParamError(f"{name} 必须是字符串", field=name, value=val,
                             expected={"type": "string"})


def _validate_media_files(params: dict) -> None:
    raw_page = params.get("page")
    page = 1 if raw_page is None else raw_page
    if isinstance(page, bool) or not isinstance(page, int) or page < 1:
        raise ParamError("page 必须是正整数", field="page", value=page,
                         expected={"type": "int", "min": 1})
    raw_size = params.get("page_size")
    page_size = 20 if raw_size is None else raw_size
    if isinstance(page_size, bool) or not isinstance(page_size, int) or page_size < 1:
        raise ParamError("page_size 必须是正整数", field="page_size",
                         value=page_size, expected={"type": "int", "min": 1})
    # 本地上限（企业媒体库文档只给了默认 20 条，未规定上限）：与 ai_results
    # 的 limit 1–200 对齐，防止超大 page_size 拉大网关响应/内存占用。
    if page_size > 200:
        raise ParamError("page_size 必须在 1–200 之间", field="page_size",
                         value=page_size, expected={"min": 1, "max": 200})
    for name in ("request_id", "task_id"):
        val = params.get(name)
        if val is None:
            continue
        if not isinstance(val, str):
            raise ParamError(f"{name} 必须是字符串", field=name, value=val,
                             expected={"type": "string"})


_VALIDATORS = {
    "ai_results_get": _validate_ai_results,
    "media_files_get": _validate_media_files,
    "ptz_position_set": _validate_position,
    "ptz_move": _validate_move,
    "ptz_zoom": _validate_zoom,
    "ptz_center": _validate_center,
    "ptz_stop": _validate_stop,
    "photo_capture": _validate_photo,
    "thermal_measure_once": _validate_thermal,
}


def validate_detail(action: str, params: dict | None = None) -> dict | None:
    """校验动作白名单与参数边界；通过返回 None，否则返回结构化错误详情。"""
    if not is_allowed(action):
        return {"message": f"动作不在白名单：{action}"}
    if params is not None and not isinstance(params, dict):
        return {"message": "params 必须是对象"}
    params = params if isinstance(params, dict) else {}
    validator = _VALIDATORS.get(action)
    if validator is None:
        return None
    try:
        validator(params)
    except ParamError as exc:
        return exc.detail()
    except ValueError as exc:
        return {"message": str(exc)}
    return None


def validate(action: str, params: dict | None = None) -> str | None:
    """校验动作是否在白名单、参数是否满足边界；返回错误消息，None 表示通过。"""
    detail = validate_detail(action, params)
    return detail["message"] if detail else None


def _raise_if_invalid(action: str, params: dict) -> None:
    validator = _VALIDATORS.get(action)
    if validator is not None:
        validator(params)


def translate_operate(params: dict | None = None) -> dict:
    """把 ptz-closed-loop-control(operate) 的外部参数翻成受限动作序列。

    - 输入是工具的扁平入参（action/pan_deg/tilt_deg/zoom/camera_channel/...）；
    - 输出 {"steps": [{"action": 内部动作语义名, "params": 规范参数}],
            "used_params": {...}}，步骤外壳由工具层组装；
    - 参数非法抛 ParamError（带结构化 detail）；
    - 纯规则，不读网、不发报文。
    """
    params = params if isinstance(params, dict) else {}

    action = str(params.get("action", "position") or "position").strip().lower()
    if action not in OPERATE_ACTIONS:
        raise ParamError("action 只能填 " + " / ".join(OPERATE_ACTIONS),
                         field="action", value=params.get("action"),
                         expected={"enum": list(OPERATE_ACTIONS)})

    # channel 只对云台动作有意义；拍照/测温不使用 channel（拍照看 camera_channel）。
    channel: int | None = None
    if action in ("position", "move", "zoom", "center", "stop"):
        channel = int_or_default(params.get("channel"), "channel", 2)
        if channel not in _CHANNELS:
            raise ParamError("云台通道只能填 2（HM 可见光）或 3（HM 红外）；K40T 通道 1 本期未启用",
                             field="channel", value=channel, expected={"enum": [2, 3]})

    # 只解析/校验当前 action 实际会用到的参数；其它字段（例如拍照时的 pan_deg）
    # 忽略，不解析、不报错，报告 used_params 里也为 null。与 channel 的处理一致。
    pan = None
    tilt = None
    zoom = None
    camera_channel = None
    photo_after = False
    direction = ""
    duration_ms = None
    speed = None
    thermal_type = ""
    thermal_points = None

    if action == "position":
        pan = number_or_none(params.get("pan_deg"), "pan_deg")
        tilt = number_or_none(params.get("tilt_deg"), "tilt_deg")
        zoom = number_or_none(params.get("zoom"), "zoom")
        photo_after = bool_or_default(params.get("photo_after"), "photo_after", False)
        if photo_after:
            camera_channel = int_or_default(params.get("camera_channel"),
                                            "camera_channel", 1)
    elif action == "move":
        direction = str(params.get("direction", "") or "").strip().lower()
        duration_ms = int_or_default(params.get("duration_ms"), "duration_ms", 300)
        speed = int_or_default(params.get("speed"), "speed", 20)
    elif action == "zoom":
        direction = str(params.get("direction", "") or "").strip().lower()
        duration_ms = int_or_default(params.get("duration_ms"), "duration_ms", 300)
    elif action == "photo":
        camera_channel = int_or_default(params.get("camera_channel"),
                                        "camera_channel", 1)
    elif action == "thermal":
        thermal_type = str(params.get("type", "") or "").strip().lower()
        thermal_points = params.get("points")

    steps: list[dict[str, Any]] = []

    if action == "position":
        if pan is None and tilt is None and zoom is None:
            raise ParamError("action=position 时 pan_deg / tilt_deg / zoom 至少填一个",
                             expected={"any_of": ["pan_deg", "tilt_deg", "zoom"]})
        canonical = {"channel": channel}
        if pan is not None:
            canonical["p"] = pan
        if tilt is not None:
            canonical["t"] = tilt
        if zoom is not None:
            canonical["z"] = zoom
        _raise_if_invalid("ptz_position_set", canonical)
        steps.append({"action": "ptz_position_set", "params": canonical})
        if photo_after:
            _require_camera_channel(camera_channel)
            photo_params = {"camera_channel": camera_channel}
            _raise_if_invalid("photo_capture", photo_params)
            steps.append({"action": "photo_capture", "params": photo_params})
    elif action == "move":
        direction = direction or "right"
        if direction not in _MOVE_DIRECTIONS:
            raise ParamError("action=move 时 direction 只能填 up / down / left / right",
                             field="direction", value=params.get("direction"),
                             expected={"enum": list(_MOVE_DIRECTIONS)})
        canonical = {"channel": channel, "direction": direction,
                     "duration_ms": duration_ms, "speed": speed}
        _raise_if_invalid("ptz_move", canonical)
        steps.append({"action": "ptz_move", "params": canonical})
    elif action == "zoom":
        direction = direction or "in"
        if channel != 2:
            raise ParamError("action=zoom 仅支持通道 2（HM 可见光）；通道 3 红外不接受变焦",
                             field="channel", value=channel, expected={"enum": [2]})
        if direction not in _ZOOM_DIRECTIONS:
            raise ParamError("action=zoom 时 direction 只能填 in / out / stop",
                             field="direction", value=params.get("direction"),
                             expected={"enum": list(_ZOOM_DIRECTIONS)})
        canonical = {"channel": channel, "direction": direction}
        if direction in ("in", "out"):
            canonical["duration_ms"] = duration_ms
        _raise_if_invalid("ptz_zoom", canonical)
        steps.append({"action": "ptz_zoom", "params": canonical})
    elif action == "center":
        canonical = {"channel": channel}
        _raise_if_invalid("ptz_center", canonical)
        steps.append({"action": "ptz_center", "params": canonical})
    elif action == "stop":
        canonical = {"channel": channel}
        _raise_if_invalid("ptz_stop", canonical)
        steps.append({"action": "ptz_stop", "params": canonical})
    elif action == "photo":
        _require_camera_channel(camera_channel)
        canonical = {"camera_channel": camera_channel}
        _raise_if_invalid("photo_capture", canonical)
        steps.append({"action": "photo_capture", "params": canonical})
    elif action == "thermal":
        if thermal_type not in ("point", "region"):
            raise ParamError("action=thermal 时 type 必须填 point 或 region",
                             field="type", value=params.get("type"),
                             expected={"enum": ["point", "region"]})
        canonical_points = _thermal_points(thermal_type, thermal_points)
        canonical = {"type": thermal_type, "points": canonical_points}
        _raise_if_invalid("thermal_measure_once", canonical)
        steps.append({"action": "thermal_measure_once", "params": canonical})

    used_params = {
        "channel": channel,
        "action": action,
        "pan_deg": pan,
        "tilt_deg": tilt,
        "zoom": zoom,
        "camera_channel": camera_channel,
        "photo_after": photo_after,
        "direction": direction or None,
        "duration_ms": duration_ms,
        "speed": speed,
        "type": thermal_type or None,
        "points": thermal_points,
    }
    return {"steps": steps, "used_params": used_params}
