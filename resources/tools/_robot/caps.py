"""能力缓存与云台角度读取。

规则（Spec 9.7）：
- 能力可以缓存，默认 60 秒；
- **云台角度不能缓存**：每次判定到位时实时读 /api/status。

解析原则（Spec 7.6）：按真机文档结构解析；字段缺失时降级，不编造。
- 能力在 /api/status 的 capabilities 下：云台通道看
  capabilities.extensions.hmtd.channels 与 capabilities.core.ptz.channels；
- 遥测在 /api/status 的 osd 下（osd 即 OSD 事件的 data 本身，无 data 包装）：
  osd.extensions.hmtd.measurements.position；
  注意：真机 1.3.0 的 /api/status.osd 没有 extensions（扩展遥测只在 MQTT
  状态主题）。临时方案由 local_http.LocalGateway.status() 用只读 WebSocket
  把测量块叠加到这个路径（见 hmtd_ws.py），本模块解析路径与降级逻辑不变；
- 在线状态看 robot_online，缺省时看 osd.core.connection.online。
"""
from __future__ import annotations

import math
import time


def _capabilities_view(snapshot: dict) -> dict:
    caps = snapshot.get("capabilities") if isinstance(snapshot, dict) else None
    if isinstance(caps, dict):
        return caps
    return snapshot if isinstance(snapshot, dict) else {}


def _as_int_channel(value) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def declared_channels(snapshot: dict) -> list[int]:
    """从状态快照解析已声明的云台通道编号（升序）。"""
    caps = _capabilities_view(snapshot)
    found: set[int] = set()

    extensions = caps.get("extensions")
    if isinstance(extensions, dict):
        hmtd = extensions.get("hmtd")
        if isinstance(hmtd, dict):
            channels = hmtd.get("channels")
            if isinstance(channels, list):
                for item in channels:
                    ch = _as_int_channel(item)
                    if ch is not None:
                        found.add(ch)

    core = caps.get("core")
    if isinstance(core, dict):
        ptz = core.get("ptz")
        if isinstance(ptz, dict):
            channels = ptz.get("channels")
            if isinstance(channels, list):
                for item in channels:
                    if isinstance(item, dict):
                        ch = _as_int_channel(item.get("channel"))
                    else:
                        ch = _as_int_channel(item)
                    if ch is not None:
                        found.add(ch)

    return sorted(found)


def _osd_data(snapshot: dict) -> dict:
    """真机 /api/status：osd 就是 OSD 事件的 data 本身（无 data 包装）。"""
    osd = snapshot.get("osd") if isinstance(snapshot, dict) else None
    return osd if isinstance(osd, dict) else {}


def _position_measurement(snapshot: dict) -> dict | None:
    osd = _osd_data(snapshot)
    extensions = osd.get("extensions")
    if not isinstance(extensions, dict):
        return None
    hmtd = extensions.get("hmtd")
    if not isinstance(hmtd, dict):
        return None
    measurements = hmtd.get("measurements")
    if not isinstance(measurements, dict):
        return None
    q = measurements.get("position")
    return q if isinstance(q, dict) else None


def ptz_from_snapshot(snapshot: dict) -> dict | None:
    """从 /api/status 取实时云台角度；取不到返回 None。"""
    q = _position_measurement(snapshot)
    if q is None or q.get("status") != "LIVE":
        return None
    value = q.get("value")
    if not isinstance(value, dict):
        return None
    out = {}
    for axis in ("p", "t", "z"):
        raw = value.get(axis)
        if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(raw):
            out[axis] = None
        else:
            out[axis] = float(raw)
    if all(v is None for v in out.values()):
        return None
    return out


def position_quality(snapshot: dict) -> dict:
    """云台位置测量项的质量对象（Q）；缺失返回 UNKNOWN。"""
    q = _position_measurement(snapshot)
    if q is None:
        return {"status": "UNKNOWN"}
    return {
        "status": q.get("status") or "UNKNOWN",
        "received_at": q.get("received_at"),
        "age_ms": q.get("age_ms"),
    }


def temperature_capture_from_snapshot(snapshot: dict) -> dict | None:
    """从状态快照取最近一次单次测温结果（temperature_capture 测量项的 value）。

    出处：《PROTOCOLV1.1-Ex-video-HM-TD5537T-7.md》§10.2（最近一次成功结果保存在
    data.extensions.hmtd.measurements.temperature_capture.value，10 秒过期）。
    真机本地 HTTP 查询回执里通常没有厂商事件结果，这里作为备用来源；调用方必须
    再核对 value.request_id 与本次请求一致，不能把旧结果当新结果。
    """
    osd = _osd_data(snapshot)
    extensions = osd.get("extensions")
    if not isinstance(extensions, dict):
        return None
    hmtd = extensions.get("hmtd")
    if not isinstance(hmtd, dict):
        return None
    measurements = hmtd.get("measurements")
    if not isinstance(measurements, dict):
        return None
    item = measurements.get("temperature_capture")
    if not isinstance(item, dict) or item.get("status") != "LIVE":
        return None
    value = item.get("value")
    return value if isinstance(value, dict) else None


def channel_action_declared(snapshot: dict, channel: int, action: str) -> bool | None:
    """通道的 actions 列表是否声明某动作；缺清单返回 None（无法判断，不阻塞）。"""
    caps = _capabilities_view(snapshot)
    core = caps.get("core")
    ptz = core.get("ptz") if isinstance(core, dict) else None
    channels = ptz.get("channels") if isinstance(ptz, dict) else None
    if not isinstance(channels, list):
        return None
    for item in channels:
        if not isinstance(item, dict) or _as_int_channel(item.get("channel")) != channel:
            continue
        acts = item.get("actions")
        if not isinstance(acts, list):
            return None
        for a in acts:
            if isinstance(a, str) and a == action:
                return True
            if isinstance(a, dict) and (a.get("name") == action or a.get("action") == action):
                return True
        return False
    return None


def control_action_declared(snapshot: dict, action: str) -> bool | None:
    """capabilities.core.control_actions 是否声明某动作；缺清单返回 None。"""
    caps = _capabilities_view(snapshot)
    core = caps.get("core")
    if not isinstance(core, dict):
        return None
    acts = core.get("control_actions")
    if not isinstance(acts, list):
        return None
    return any(isinstance(a, str) and a == action for a in acts)


def hmtd_enabled(snapshot: dict) -> bool:
    """HM 双光谱扩展是否启用/声明（以 extensions.hmtd / osd enabled 为准）。"""
    osd = _osd_data(snapshot)
    try:
        enabled = osd["extensions"]["hmtd"]["enabled"]
        if isinstance(enabled, bool):
            return enabled
    except (KeyError, TypeError):
        pass
    caps = _capabilities_view(snapshot)
    extensions = caps.get("extensions")
    return isinstance(extensions, dict) and isinstance(extensions.get("hmtd"), dict)


def hmtd_action_declared(snapshot: dict, action: str) -> bool | None:
    """HM 扩展动作是否已在能力里声明。

    返回 None 表示能力快照里没有提供动作清单（无法判断，交给启用状态兜底）；
    返回 False 表示清单存在但未声明该动作。
    """
    if not isinstance(snapshot, dict):
        return None
    caps = _capabilities_view(snapshot)
    extensions = caps.get("extensions")
    if not isinstance(extensions, dict):
        return None
    hmtd = extensions.get("hmtd")
    if not isinstance(hmtd, dict) or "actions" not in hmtd:
        return None
    actions = hmtd.get("actions")
    if not isinstance(actions, list):
        return None
    for item in actions:
        if isinstance(item, str) and item == action:
            return True
        if isinstance(item, dict) and (item.get("name") == action or item.get("action") == action):
            return True
    return False


def online_from_snapshot(snapshot: dict) -> bool:
    """设备是否在线：/api/status 的 robot_online；缺省时看 OSD connection.online。"""
    if not isinstance(snapshot, dict):
        return False
    val = snapshot.get("robot_online")
    if isinstance(val, bool):
        return val
    osd = _osd_data(snapshot)
    try:
        val = osd["core"]["connection"]["online"]
        if isinstance(val, bool):
            return val
    except (KeyError, TypeError):
        pass
    return False


def _pick_number(raw: dict, keys: tuple[str, ...]):
    for key in keys:
        val = raw.get(key)
        if isinstance(val, bool) or val is None:
            continue
        if isinstance(val, (int, float)) and math.isfinite(val):
            return float(val)
    return None


def pose_from_status(snapshot: dict) -> dict:
    """解析拍摄时刻位姿；缺失/无效时 valid=false，不用 0 冒充真实原点。

    兼容两种返回：
    - status.pose = {x, y, yaw, valid, map_id}
    - status.navigation = {navigation: {x, y, z, yaw, calibrated}, mapId}
    """
    raw_pose = snapshot.get("pose") if isinstance(snapshot, dict) else None
    nav = snapshot.get("navigation") if isinstance(snapshot, dict) else None
    nav_inner = nav.get("navigation") if isinstance(nav, dict) and \
        isinstance(nav.get("navigation"), dict) else nav

    primary = raw_pose if isinstance(raw_pose, dict) else {}
    nav_dict = nav_inner if isinstance(nav_inner, dict) else {}

    # 位姿按来源整包选择，不逐轴混用两个来源（避免拼出不同坐标系的位姿）。
    primary_axes = ("x", "y", "z", "yaw")
    has_primary = any(_pick_number(primary, (axis,)) is not None
                      for axis in primary_axes)
    src = primary if has_primary else nav_dict
    x = _pick_number(src, ("x",))
    y = _pick_number(src, ("y",))
    z = _pick_number(src, ("z",))
    yaw = _pick_number(src, ("yaw",))

    valid = primary.get("valid")
    if not isinstance(valid, bool):
        calibrated = nav_dict.get("calibrated")
        live = nav.get("live") if isinstance(nav, dict) else None
        # 文档（清单 §3.1 / ToolSchema T-04）：navigation.live=true 才代表定位有效
        # （要求最近 2 秒有效坐标且 calibrated=true）；不能只看 calibrated。
        valid = bool(calibrated) and live is True

    map_id = primary.get("map_id")
    if map_id is None and isinstance(nav, dict):
        map_id = nav.get("mapId", nav.get("map_id"))
    if map_id is None and isinstance(primary.get("frame"), str):
        # frame 不是 map_id，不能套用；保持 None。
        map_id = None

    if not valid:
        # 文档：位姿无效时数值为 0 且 valid=false，不得当真实原点/有效坐标。
        x = y = z = yaw = 0.0

    source_time = primary.get("source_time")
    if source_time is None and isinstance(nav, dict):
        source_time = nav.get("pose_time")
    if source_time is None:
        source_time = nav_dict.get("source_timestamp")
        # 真机 navigation.navigation.source_timestamp 是秒（如 1797930930），
        # 而协议/EXIF 的 source_time 统一为毫秒；这里按量级把秒换算成毫秒。
        if isinstance(source_time, (int, float)) and not isinstance(source_time, bool) \
                and 0 < source_time < 10 ** 11:
            source_time = source_time * 1000
    if (
        isinstance(source_time, bool)
        or not isinstance(source_time, (int, float))
        or not math.isfinite(source_time)
    ):
        source_time = None

    return {
        "x": 0.0 if x is None else x,
        "y": 0.0 if y is None else y,
        "z": 0.0 if z is None else z,
        "yaw": 0.0 if yaw is None else yaw,
        "valid": bool(valid),
        "frame": primary.get("frame") if isinstance(primary.get("frame"), str) else None,
        "yaw_unit": primary.get("yaw_unit") if isinstance(primary.get("yaw_unit"), str)
        else ("rad" if nav_dict else None),
        "source_time": int(source_time) if source_time is not None else None,
        "map_id": map_id if isinstance(map_id, str) and map_id else None,
    }


def normalize_pose(raw) -> dict | None:
    """把网关回执里的 pose 归一化为协议字段；不是对象返回 None。"""
    if not isinstance(raw, dict):
        return None
    x = _pick_number(raw, ("x",))
    y = _pick_number(raw, ("y",))
    z = _pick_number(raw, ("z",))
    yaw = _pick_number(raw, ("yaw",))
    valid = raw.get("valid")
    valid = valid if isinstance(valid, bool) else False
    if not valid:
        # 文档：位姿无效时数值为 0 且 valid=false，不得当真实原点。
        x = y = z = yaw = 0.0
    map_id = raw.get("map_id", raw.get("mapId"))
    source_time = raw.get("source_time")
    if (
        isinstance(source_time, bool)
        or not isinstance(source_time, (int, float))
        or not math.isfinite(source_time)
    ):
        source_time = None
    return {
        "x": 0.0 if x is None else x,
        "y": 0.0 if y is None else y,
        "z": 0.0 if z is None else z,
        "yaw": 0.0 if yaw is None else yaw,
        "valid": valid,
        "frame": raw.get("frame") if isinstance(raw.get("frame"), str) else None,
        "yaw_unit": raw.get("yaw_unit") if isinstance(raw.get("yaw_unit"), str) else None,
        "source_time": int(source_time) if source_time is not None else None,
        "map_id": map_id if isinstance(map_id, str) and map_id else None,
    }


def normalize_ptz(raw) -> dict | None:
    """把网关回执里的 ptz 归一化为 {p,t,z}；取不到或 valid=false 返回 None。"""
    if not isinstance(raw, dict):
        return None
    if raw.get("valid") is False:
        # 协议（清单 §8.3）：valid=false 的云台角不是拍摄时刻真实角度。
        return None
    out = {}
    for axis in ("p", "t", "z"):
        val = raw.get(axis)
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
            out[axis] = None
        else:
            out[axis] = float(val)
    if all(v is None for v in out.values()):
        return None
    return out


class Caps:
    def __init__(self, gw, max_age_s: int = 60):
        self.gw = gw
        self.max_age_s = int(max_age_s)
        self._snapshot: dict | None = None
        self._fetched_at = 0.0

    def get(self, force: bool = False) -> dict:
        """能力与状态快照（带缓存）。"""
        if force or self._snapshot is None or \
                (time.monotonic() - self._fetched_at) > self.max_age_s:
            self._snapshot = self.gw.status() or {}
            self._fetched_at = time.monotonic()
        return self._snapshot

    def has_channel(self, channel: int) -> bool:
        return channel in declared_channels(self.get())

    def current_ptz(self) -> dict | None:
        """实时读云台角度（不走缓存）。取不到返回 None。"""
        snap = self.gw.status() or {}
        return ptz_from_snapshot(snap)


def within_tolerance(actual: dict, target: dict,
                     angle_tol: float = 1.0, zoom_tol: float = 0.2) -> bool:
    """云台到位判定：p/t 角差在 1 度内，z 差在 0.2 内；未提供的轴不检查。

    注意：1°/0.2 的数值出自 K40T 协议文档（《PROTOCOLV1.1-Ex-video-K40T.md》）。
    HM 文档只要求“观察 position 和画面判断到位”，没有给数值容差；当前对 HM
    沿用这组数值是平台暂定口径，真机未实测，待样本/现场确认后再调整。
    p 轴是 0–360° 圆周坐标，差值按圆周最短距离算，避免 359.8° 与 0° 被当成
    相差 359.8° 的跨零点误判。
    """
    if not actual:
        return False
    for axis, tol in (("p", angle_tol), ("t", angle_tol), ("z", zoom_tol)):
        want = target.get(axis)
        got = actual.get(axis)
        if want is None:
            continue
        if got is None:
            return False
        try:
            got_f = float(got)
            want_f = float(want)
        except (TypeError, ValueError):
            return False
        if not (math.isfinite(got_f) and math.isfinite(want_f)):
            return False
        diff = abs(got_f - want_f)
        if axis == "p":
            wrapped = diff % 360.0
            diff = min(wrapped, 360.0 - wrapped)
        if diff > tol:
            return False
    return True
