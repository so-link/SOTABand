"""HM-TD5537T-7 云台遥测只读 WebSocket 客户端（临时方案）。

为什么会有这个模块（前因后果，详见 logs/04动作适配_HM云台遥测_WebSocket只读方案_2026-12-21.md）：
- 企业文档把 HM 云台位置/温度遥测只定义在 MQTT 状态主题
  `/robotdog/{SN}/osd` 的 `data.extensions.hmtd.measurements`（约 2 秒轮询、
  10 秒过期）；本地 HTTP 指令接口（《PROTOCOLV1.1-LOCAL-COMMAND.md》）只负责
  下行指令提交与回执查询，并明确“原有设备遥测、状态变化和任务进度仍按网关
  配置上报”（即仍走 MQTT）。
- 真机网关 1.3.0 的 `GET /api/status` 里 `osd` 仍是 V1 基础 OSD（sn/固件/
  控制权/心跳/电池/系统/模式），不含 `extensions.hmtd.measurements`；而
  《机器狗智能体工具ToolSchema规范》T-15/T-17 要求 HM 定位/回中必须读
  position 遥测才能判到位，形成缺口。
- 本期决定 SOTA 只走本地 HTTP、不接 MQTT。排查网关自带网页发现：HM 控制
  卡片页面 `/accessories/hmtd` 通过本机 WebSocket `/accessories/hmtd/ws/2`
  与 `/3` 读取同一份遥测（与 MQTT 扩展测量块同结构）。该接口**未写进企业
  文档**，属于未文档化的网页内部通道，我们只把它当作临时只读遥测来源。

本模块的硬边界：
- 只读：连接后只发送一帧认证 `{"token": ...}`，不发送任何动作/查询报文；
  模块内只有一处 `.send(`（单测静态守住），不引用 envelope/local_http 的
  指令提交路径。
- 短连接：每次读取新建连接，拿到第一帧 `type=state` 即断开。实测网关会在
  连接约 2.6 秒后开始推二进制预览截图；短连接避免触发预览与本地占用。
- 只读缓存、不现读：网关约每 2 秒轮询相机一次，WebSocket 推的是这份缓存；
  我们按 `received_at` 再校验一次新鲜度，超过 10 秒降级为 STALE、值为空。
- 任何失败（未安装 websocket-client、连不上、超时、鉴权失败、格式不符）都
  降级返回 None，由上层按“遥测未知/超时”处理，绝不伪造数据。
- 控制链路不受影响：定位/转动/变焦/回中/停止/拍照/测温仍走本地 HTTP 指令
  接口；本模块只给 `LocalGateway.status()` 叠加遥测用。
- 真机待验证（暂缓，不改逻辑只做注记）：只读 WS 连接是否被网关算作本地占用/触发
  LOCAL_PRIORITY、`received_at` 字段的真实类型、板卡与网关时钟偏差是否影响 10 秒
  过期判定，均未在真机落盘验证；若真机证实有占用副作用，需要调整读取策略
  （不预先猜测/不提前改协议）。
- 触发移除条件：企业在本机 HTTP 提供正式读口（如 `GET /api/hmtd` 或把扩展
  测量并入 `/api/status.osd`）后，删除本模块及 local_http 的叠加逻辑。
"""
from __future__ import annotations

import json
import logging
import math
import time
from urllib.parse import urlparse

logger = logging.getLogger(__name__)
# 最近一次只读遥测失败原因（仅诊断，不含令牌/报文内容）；成功时清空。
LAST_ERROR: str | None = None

# 网关网页 HM 控制卡片的内部 WebSocket 路径（未文档化）；通道 2=可见光、3=红外，
# 两路共用同一物理云台，位置遥测在通道 2 的状态消息里就能拿到，只开通道 2。
HMTD_WS_CHANNEL = 2
_WS_PATH = "/accessories/hmtd/ws/{channel}"

# 与《PROTOCOLV1.1-Ex-video-HM-TD5537T-7.md》第 7 节一致：位置/温度超过 10 秒过期。
STALE_AFTER_MS = 10000

# 一次读取的预算：实测首帧 state 在连接后约 20ms 内到达；超时短一点避免拖慢工具。
_RECV_TIMEOUT_S = 0.4
_TOTAL_WAIT_S = 1.2

# 短缓存：避免同一次动作内 status() 被连调时重复建连；失败也短缓存，避免反复打网关。
_CACHE_TTL_S = 0.4
_FAIL_TTL_S = 1.5


def _now_ms() -> int:
    return int(time.time() * 1000)


def ws_url(base_url: str, channel: int = HMTD_WS_CHANNEL) -> str:
    """把网关 HTTP(S) origin 换成 HM 控制卡片 WebSocket 地址。"""
    p = urlparse(str(base_url))
    scheme = "wss" if p.scheme == "https" else "ws"
    return f"{scheme}://{p.netloc}{_WS_PATH.format(channel=channel)}"


def _is_timeout(exc: Exception) -> bool:
    name = type(exc).__name__.lower()
    return "timeout" in name or "timed out" in str(exc).lower()


def _received_at_ms(value) -> int | None:
    """取毫秒时间戳；非数值/布尔/非有限值返回 None（无法核对新鲜度）。"""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value) if math.isfinite(value) else None
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip())
    return None


def _fresh_position(position: dict, now_ms: int) -> dict:
    """按文档 10 秒过期规则复检测量项；过期/无法确认新鲜度时降级为 STALE、值为空。

    适用于 position 与 temperature / temperature_capture（HM 协议与清单：位置和
    温度 10 秒过期、temperature_capture 最近结果缓存 10 秒过期）。真机 12-21 探测
    观察到 position 为 LIVE、received_at 约 2 秒更新；字段缺失或非数值时保守处理。
    本机时钟与网关时钟偏差的校正暂缓，待真机样本确认是否需要偏移处理。
    """
    out = dict(position)
    if out.get("status") != "LIVE":
        return out
    received_at = _received_at_ms(out.get("received_at"))
    if received_at is None:
        out["status"] = "STALE"
        out["value"] = None
        return out
    age = now_ms - received_at
    if age > STALE_AFTER_MS:
        out["status"] = "STALE"
        out["value"] = None
        out["age_ms"] = age
    return out


def measurements_from_state(state, now_ms: int | None = None) -> dict | None:
    """从网页状态消息里取测量块；不是状态消息或没有测量块返回 None。"""
    if not isinstance(state, dict) or state.get("type") != "state":
        return None
    raw = state.get("measurements")
    if not isinstance(raw, dict):
        return None
    out = dict(raw)
    now = _now_ms() if now_ms is None else now_ms
    # position / temperature / temperature_capture 都按文档 10 秒过期规则复检；
    # device / auxiliary 等其它块保持原样（文档未规定同样的 10 秒过期口径）。
    for key in ("position", "temperature", "temperature_capture"):
        item = raw.get(key)
        if isinstance(item, dict):
            out[key] = _fresh_position(item, now)
    return out


def read_hmtd_measurements(base_url: str, token: str, *,
                           channel: int = HMTD_WS_CHANNEL,
                           recv_timeout_s: float = _RECV_TIMEOUT_S,
                           total_wait_s: float = _TOTAL_WAIT_S) -> dict | None:
    """只读读取一次 HM 测量块（连接→认证→取首帧 state→断开）；失败返回 None。

    注意：这是未文档化的网页内部通道，仅临时使用；本函数只发送认证帧。
    """
    global LAST_ERROR
    try:
        import websocket  # 延迟导入：未安装时降级，不影响工具模块加载
    except ImportError:
        # 板卡系统 Python 为 EXTERNALLY-MANAGED，websocket-client 必须装在工具
        # 独立 .venv；缺依赖时静默返回 None 会表现为定位/回中一直超时，故显式告警。
        LAST_ERROR = ("HM 遥测依赖 websocket-client 未安装：请为工具独立环境执行 "
                      "install-deps（否则定位/回中因缺少遥测而超时）")
        logger.warning("%s", LAST_ERROR)
        return None

    url = ws_url(base_url, channel)
    host = urlparse(str(base_url)).hostname or ""
    no_proxy = [h for h in (host, "127.0.0.1", "localhost") if h]
    ws = None
    try:
        # 显式绕开环境代理（与 local_http 的 requests 行为一致）；旧版 websocket-client 也支持该选项
        ws = websocket.create_connection(url, timeout=recv_timeout_s,
                                         http_no_proxy=no_proxy)
        # 全模块唯一一次发送：认证帧；禁止在此之外发送任何消息（动作/查询/预览请求）
        ws.send(json.dumps({"token": token}))
        deadline = time.monotonic() + max(0.0, float(total_wait_s))
        while time.monotonic() < deadline:
            try:
                msg = ws.recv()
            except Exception as exc:
                if _is_timeout(exc):
                    continue
                LAST_ERROR = f"HM 只读遥测接收失败：{type(exc).__name__}"
                logger.warning("%s", LAST_ERROR)
                return None
            if isinstance(msg, bytes):
                continue  # 预览截图帧：丢弃，不落盘、不解析
            try:
                state = json.loads(msg)
            except (TypeError, ValueError):
                continue
            if isinstance(state, dict) and state.get("type") == "state":
                LAST_ERROR = None
                return measurements_from_state(state)
            # type=result 只会在发过动作后出现；本模块从不发动作，直接忽略
        LAST_ERROR = "HM 只读遥测等待 state 首帧超时"
        logger.warning("%s", LAST_ERROR)
        return None
    except Exception as exc:
        LAST_ERROR = f"HM 只读遥测连接/认证失败：{type(exc).__name__}"
        logger.warning("%s", LAST_ERROR)
        return None
    finally:
        if ws is not None:
            try:
                ws.close()
            except Exception:  # noqa: BLE001 - 关闭失败不影响只读结果，静默忽略
                pass


class HmtdWsTelemetry:
    """只读遥测读取器（极短缓存，不保持长连接）。"""

    def __init__(self, base_url: str, token: str, *,
                 channel: int = HMTD_WS_CHANNEL,
                 cache_ttl_s: float = _CACHE_TTL_S,
                 fail_ttl_s: float = _FAIL_TTL_S):
        self._base_url = str(base_url)
        self._token = token
        self._channel = int(channel)
        self._cache_ttl_s = float(cache_ttl_s)
        self._fail_ttl_s = float(fail_ttl_s)
        self._last: dict | None = None
        self._last_at = 0.0
        self._last_ok = False

    def __repr__(self) -> str:
        return (f"HmtdWsTelemetry(base_url={self._base_url!r}, "
                f"channel={self._channel}, token=***)")

    def get(self) -> dict | None:
        """返回测量块或 None；短 TTL 内复用上次结果，不建立长连接。"""
        now = time.monotonic()
        ttl = self._cache_ttl_s if self._last_ok else self._fail_ttl_s
        if self._last_at and (now - self._last_at) <= ttl:
            return self._last
        result = read_hmtd_measurements(self._base_url, self._token,
                                        channel=self._channel)
        self._last = result
        self._last_at = time.monotonic()
        self._last_ok = result is not None
        return result
