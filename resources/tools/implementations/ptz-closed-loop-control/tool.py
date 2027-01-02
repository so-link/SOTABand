# === SOTABand 工具标准模板 ===
import os, sys, json, time
from pathlib import Path
from typing import Any
import requests

# ── 运行目录（由平台注入，禁止写死绝对路径或按 __file__ 层级反推）──
# SOTABAND_ROOT      系统根：代码 + 内置资源，视为只读
# SOTABAND_USER_HOME 当前用户目录：本工具的一切产物写这里
# TOOL_DIR           本工具实现目录
def _env_path(name):
    v = os.environ.get(name, "").strip()
    return Path(v) if v else None

def _find_up(path, marker):
    """兜底：向上找 marker 所在目录。只按特征文件定位，不假定固定层级。"""
    p = path
    for _ in range(12):
        if (p / marker).exists():
            return p
        if p.parent == p:
            break
        p = p.parent
    return None

_tool_dir = _env_path("TOOL_DIR") or (Path(__file__).resolve().parent if "__file__" in globals() else Path.cwd())
_PROJECT_ROOT = _env_path("SOTABAND_ROOT") or _find_up(_tool_dir, "core") or Path.cwd()
# 用户目录：env 缺失时按「SOTABAND_HOME 根 + uid」还原，绝不退回系统根
_USER_HOME = _env_path("SOTABAND_USER_HOME") or (
    (_env_path("SOTABAND_HOME") or _PROJECT_ROOT.parent / "SB-USER")
    / (os.environ.get("SOTABAND_USER_ID", "").strip() or "0")
)
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

def _user_home():
    """当前执行用户目录：平台实现优先（实时身份），env 兜底。

    常驻 Worker 复用同一进程服务多个调用方时，模块级 ``_USER_HOME`` 只是
    进程归属（服务所有者）；需要「每次调用现算」的场景用本函数。
    """
    try:
        from core.user_paths import user_home as _platform_user_home
        return _platform_user_home()
    except Exception:
        return _USER_HOME

# ── 数据目录（产物一律落用户目录，系统根随 git 分发不可写脏）──
# _DATA_DIR 是进程级快照（一次性子进程里等于当前用户；常驻 Worker 里等于
# 服务所有者）。需要跟随当轮身份的代码请走 _out_dir() / _user_home()。
_DATA_DIR = _USER_HOME / "data"
_DOWNLOADS_DIR = _DATA_DIR / "downloads"

def _out_dir(*parts) -> Path:
    """本工具产物目录：user_home()/data/<工具或子目录>/<...>，自动创建。"""
    base = _user_home() / "data"
    d = base.joinpath(*parts) if parts else base
    d.mkdir(parents=True, exist_ok=True)
    return d

# ── API 调用辅助 ──
def _call_api(api_name: str, **params) -> dict:
    """调用系统 API"""
    from core.api import get_api
    api = get_api(api_name)
    return api.call(**params)

# ── LLM 调用辅助（统一走系统配置的 LLM_PROVIDER / LLM_API_KEY / LLM_MODEL） ──
def _llm_chat(messages: list, **kwargs) -> str:
    """同步调用系统统一大模型客户端，返回完整文本。

    跟随全局配置（config/settings.py 的 PROVIDER_PRESETS）自动选择服务商：
    DeepSeek / OpenAI / Kimi / 智谱 / 通义 / 硅基流动 / MiniMax / MiMo / 豆包 等。
    禁止在本工具内直连任何具体服务商端点或硬编码模型名。
    """
    import asyncio
    from core.llm.client import create_llm_client
    client = create_llm_client()
    loop = asyncio.new_event_loop()
    try:
        result = loop.run_until_complete(client.chat(messages, **kwargs))
        loop.run_until_complete(client.aclose())
        return result
    finally:
        loop.close()

# ── 资源根（私有 + 系统公共层，私有优先）──
def _resource_roots():
    """当前用户私有根 + 系统公共层根，私有在前（覆盖层语义：用户副本覆盖公共版本）。

    优先向 core.resource.paths 询问（平台权威实现）；不可用时按 env 还原。
    """
    try:
        from core.resource import paths as _p
        return list(_p.resource_roots())
    except Exception:
        _sb = _env_path("SOTABAND_HOME") or (_PROJECT_ROOT.parent / "SB-USER")
        return [_USER_HOME,
                _sb / (os.environ.get("SOTABAND_SYSTEM_UID", "100").strip() or "100")]

# ── 工具调用辅助 ──
def _call_tool(tool_name: str, **params) -> dict:
    """调用已注册的工具（通过 registry.json 查找工具 ID 对应的实现目录）"""
    from core.user_paths import is_onboard_mode
    if is_onboard_mode():
        return {"status":"failed","code":"POLICY_FORBIDDEN","message":"请由 Agent 经 ToolGateway 调用"}
    import subprocess as _sp
    roots = list(_resource_roots())  # 私有根在前，优先级更高
    # 从「私有 + 内置」资源根的 registry.json 中查找工具 ID（目录名）
    tool_id = tool_name  # 默认用名称作为 ID
    for _root in roots:
        reg_path = _root / "tools" / "registry.json"
        if not reg_path.exists():
            continue
        try:
            tools = json.loads(reg_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        # 先精确匹配 id，再匹配 name
        for t in tools:
            if t.get("id") == tool_name or t.get("name") == tool_name:
                tool_id = t["id"]
        if tool_id != tool_name:
            break
    # 在「私有 + 内置」资源根中定位工具实现
    tool_dir = None
    for _root in roots:
        _cand = _root / "tools" / "implementations" / tool_id
        if (_cand / "tool.py").exists():
            tool_dir = _cand
            break
    if tool_dir is None:
        return {"status": "failed", "message": f"Tool '{tool_name}' (id={tool_id}) not found"}
    from core.executor.tool_executor import ToolExecutor
    tool_file = tool_dir / "tool.py"
    blocked = ToolExecutor._registry_gate(tool_id, tool_file.read_bytes().decode("utf-8"))
    if blocked is not None:
        return blocked
    py_exe = sys.executable
    for _rel in (("bin", "python"), ("Scripts", "python.exe")):
        _cand = tool_dir.joinpath(".venv", *_rel)
        if _cand.exists():
            py_exe = str(_cand)
            break
    script = f"import json, sys; sys.path.insert(0, {str(_PROJECT_ROOT)!r}); exec(open({str(tool_file)!r}, encoding='utf-8').read()); print(json.dumps(execute(**{params!r}), default=str, ensure_ascii=False))"
    # encoding/errors 必须显式：工具输出是含中文的 UTF-8 JSON，
    # Windows 下 text=True 默认按 GBK 解码会直接 UnicodeDecodeError
    proc = _sp.run([py_exe, "-c", script], stdin=_sp.DEVNULL, capture_output=True, text=True,
                   encoding="utf-8", errors="replace", timeout=30)
    try:
        return json.loads(proc.stdout.strip())
    except:
        return {"status": "failed", "message": proc.stderr[:500]}

# ── 资源空间访问辅助（模型空间 / 数据空间） ──
def _run_async(coro):
    """在同步上下文中执行异步注册中心调用。

    execute() 是同步函数（不能 async/await），而 ModelRegistry / DataRegistry /
    ToolRegistry 的 get / register / list_all 都是 async 方法。直接调用只会拿到
    coroutine 对象，运行时报 'coroutine' object has no attribute 'get'。
    所有注册中心调用必须经过本函数。
    """
    import asyncio, threading
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    box = {}
    def _worker():
        try:
            box["value"] = asyncio.run(coro)
        except Exception as exc:
            box["error"] = exc
    t = threading.Thread(target=_worker)
    t.start()
    t.join()
    if "error" in box:
        raise box["error"]
    return box.get("value")

def _model_entry(model_id: str) -> dict:
    """从模型空间读取模型登记项（同步封装，永不返回 coroutine）。"""
    from core.resource.registry.model_registry import ModelRegistry
    return _run_async(ModelRegistry().get(model_id)) or {}

def _model_data(model_id: str) -> dict:
    """读取模型空间中的模型产物内容（model.json 的 dict）。

    model_path 是相对「模型资源根」的路径（形如 models/<id>/model.json），
    必须按资源根解析；按项目根解析会命中项目根下残留的同名文件，出现读旧模型的问题。
    """
    entry = _model_entry(model_id)
    rel = (entry or {}).get("model_path") or f"models/{model_id}/model.json"
    candidates = []
    p = Path(rel)
    if p.is_absolute():
        candidates.append(p)
    else:
        roots = []
        try:
            from core.resource import paths as _paths
            roots = list(_paths.resource_roots())
        except Exception:
            roots = []
        # resource_roots() 已私有在前（新建模型只写私有根）
        candidates.extend(Path(str(r)) / "models" / rel for r in roots)
    candidates.append(Path(_resolve_path(f"models/{model_id}/model.json")))
    for cand in candidates:
        for c in (cand, cand / "model.json"):
            try:
                if c.is_file():
                    with open(c, "r", encoding="utf-8") as f:
                        return json.load(f)
            except Exception:
                continue
    return {}

def _dataset_dir(dataset_id: str) -> str:
    """从数据空间取数据集的本地目录（同步封装，永不返回 coroutine）。"""
    from core.resource.registry.data_registry import DataRegistry
    entry = _run_async(DataRegistry().get(dataset_id)) or {}
    return entry.get("data_path", "") or ""

def _dataset_file(dataset_id: str, name: str = "", ext: str = "") -> str:
    """从数据空间取数据集里的**一个具体文件**的绝对路径（找不到返回 ""）。

    name 给定时先按文件名匹配（不区分大小写，可省略扩展名）；否则/找不到时
    按 ext（如 "csv"）取目录下第一个该类型文件；都未指定则取目录下第一个文件。
    数据集目录里有多少文件、叫什么名字是运行期事实，不能在代码里假设。
    """
    import os as _os
    d = _dataset_dir(dataset_id)
    if not d or not _os.path.isdir(d):
        return ""
    files = sorted(
        _os.path.join(d, f) for f in _os.listdir(d)
        if _os.path.isfile(_os.path.join(d, f))
    )
    if ext:
        files = [f for f in files if f.lower().endswith("." + ext.lower().lstrip("."))]
    if name:
        want = _os.path.basename(name).lower()
        want_noext = _os.path.splitext(want)[0]
        for f in files:
            base = _os.path.basename(f).lower()
            if base == want:
                return f
        for f in files:
            base = _os.path.basename(f).lower()
            if _os.path.splitext(base)[0] == want_noext:
                return f
        return ""
    return files[0] if files else ""

# ── 文件路径辅助 ──
def _resolve_path(path: str) -> str:
    """将相对/绝对路径转为绝对路径（基于 _PROJECT_ROOT）。

    跨平台边界统一在此处理：展开 ~ 用户目录、Windows 反斜杠分隔符
    一律归一为 /（posix 与 nt 的 pathlib 均可解析）、消除 . 与 .. 跳转、
    剥离首尾空白与包裹引号。相对路径一律相对 _PROJECT_ROOT 解析。
    """
    s = str(path).strip().strip('"').strip("'").replace("\\", "/")
    p = Path(s).expanduser()
    if not p.is_absolute():
        p = _PROJECT_ROOT / p
    return str(Path(os.path.normpath(str(p))))

# === 头部结束，以下由 LLM 生成 ===

import hashlib
import re
import secrets

from resources.tools._robot import (
    actions,
    caps as caps_mod,
    config,
    handlers,
    local_http,
    progress as progress_mod,
    state as state_mod,
    store as store_mod,
)


def _robot_data_dir():
    """机器人运行数据目录：显式 SOTABAND_USER_HOME 优先，否则按当前用户目录。"""
    explicit = _env_path("SOTABAND_USER_HOME")
    if explicit is not None:
        return explicit / "data" / "robot"
    return _user_home() / "data" / "robot"


def _prune_progress_files(data_dir: Path, keep: int = 50) -> None:
    """保留最近 keep 份 progress-*.jsonl，避免长期运行在 data/robot/ 下无限堆积。"""
    try:
        files = sorted(
            data_dir.glob("progress-*.jsonl"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return
    for old in files[keep:]:
        try:
            old.unlink()
        except OSError:
            pass

# 当前 Adapter（动作适配库）支持的云台动作：
# position / move / zoom / center / stop / photo / thermal。
# 本机当前只有狗本体相机（本地通道 0）与 HM 双光谱云台（通道 2/3）；K40T 通道 1 未接入，本期不使用。
# 2026-12-23 收口：operate 的动作选择/参数改名/边界校验统一由 resources/tools/_robot/actions.py
# （translate_operate）负责；本文件只做步骤外壳与执行，dry_run 同样逐步骤过 actions 校验。
_GIMBAL = {
    2: {"name": "双光谱云台可见光", "p": (0.0, 360.0), "t": (-90.0, 90.0),
        "zoom_ok": True, "test_pan": (90.0, 180.0), "test_tilt": (30.0, -60.0)},
    3: {"name": "双光谱云台红外", "p": (0.0, 360.0), "t": (-90.0, 90.0),
        "zoom_ok": False, "test_pan": (90.0, 180.0), "test_tilt": (30.0, -60.0)},
}
_CAMERA = {1: "HM 可见光", 2: "HM 红外"}
_PHOTO_FOR_GIMBAL = {2: (1, 2), 3: (2,)}
_DOC = {
    "robot_capabilities_get": "T-01 / Schema §6.5 能力门控",
    "ptz_position_set": "T-15:234-240 / 清单 §6.1",
    "ptz_move": "T-16:242-248 / 清单 §6.1",
    "ptz_center": "T-17:250-256 / 清单 §6.1",
    "ptz_zoom": "T-18:258-264 / 清单 §6.1",
    "ptz_stop": "T-14:222-228 / Schema §1.4 SAFE",
    "photo_capture": "T-19 / 清单 §8.1、§8.2",
    "thermal_measure_once": "T-24 / 清单 §6.2",
}
# 步间固定等待；测试里置 0 以免拖慢回归。
STEP_INTERVAL_S = 1.0
# P3：整轮时间预算（秒）。test 24 步各步预算之和 + 步间等待会超过平台对话调用
# 300s 客户端超时（超时只在前端返回、不取消子进程）；预算耗尽后剩余步骤标 skipped
# 并中止，每一步与失败收尾都经 ctx["deadline"] 共享同一个绝对截止时间。
ROUND_BUDGET_S = 260.0
# PDF 4.2 abort_on / 4.5 人工优先让渡：命中这三类码立即中止且不再下发任何收尾/后续动作
_ABORT_CODES = frozenset({"SUPERSEDED", "CONTROL_OCCUPIED", "LOCAL_PRIORITY"})


def _text(status, message, payload):
    body = {"status": status}
    body.update(payload)
    return {"status": status, "output_format": "text", "message": message,
            "data": {"text": json.dumps(body, ensure_ascii=False, default=str)}}


def _ok(message, payload):
    return _text("success", message, payload)


def _fail(message, payload=None):
    body = {"chain_ok": False, "passed": 0, "total": 0, "broken": 0,
            "steps": [], "reasons": [message], "tool_audit": {}}
    if payload:
        body.update(payload)
    return _text("failed", message, body)


def _audit(used, chain_ok):
    raw = json.dumps(used, ensure_ascii=False, sort_keys=True, default=str)
    return {"tool_name": "ptz-closed-loop-control",
            "arguments_digest": hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16],
            "policy_decision": "per_step_policy_gate",
            "note": "每步经 handlers.dispatch 先过 Policy & Safety 门（逐项决策见 steps[].policy "
                    "或被拒步骤 result.data.policy），再由 Adapter 生成报文走网关本地 HTTP；"
                    "不直接拼报文、不直连设备",
            "outcome": "chain_ok" if chain_ok else "broken", "timeline": []}


def _step(tool_id, params, completion, note="", ability=None, channel=None):
    return {"seq": 0, "tool_id": tool_id, "params": params, "channel": channel,
            "ability": ability or _ABILITY[tool_id], "completion": completion,
            "doc": _DOC.get(tool_id, ""), "note": note,
            "skipped": False, "skip_reason": ""}


_ABILITY = {
    "robot_capabilities_get": "能力门控",
    "ptz_position_set": "云台绝对定位",
    "ptz_move": "方向短租约转动",
    "ptz_center": "云台回中",
    "ptz_zoom": "可见光连续变焦",
    "ptz_stop": "停止云台",
    "photo_capture": "拍照",
    "thermal_measure_once": "单次测温",
}


def _parse_channels(raw, default=(2, 3)):
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return list(default), None
    if isinstance(raw, (list, tuple)):
        parts = list(raw)
    else:
        parts = str(raw).replace("，", ",").split(",")
    out = []
    for part in parts:
        if isinstance(part, str) and not part.strip():
            continue
        try:
            ch = int(part)
        except (TypeError, ValueError):
            return None, f"channels 只能填 2/3，收到 {part}"
        if ch not in _GIMBAL:
            return None, f"未知或不支持的云台通道 {ch}，当前只支持 HM 通道 2/3"
        if ch not in out:
            out.append(ch)
    return (out or list(default)), None


# test 模式 24 步仅研发在开发机做验收用（2026-12-23 用户确认），不是业务/03
# 对外动作路径；真机首验走 operate 小角度（先只读 → 小角度定位 → stop → 拍照 →
# 测温）。离线侧先保留现状，不做拆分/改接口。
def _plan_test(channels, include_photo):
    steps = [_step("robot_capabilities_get", {},
                   "查实时能力注册；未声明能力由 Adapter 返回 ACTION_UNSUPPORTED")]
    for ch in channels:
        g = _GIMBAL[ch]
        name = g["name"]
        # 文档：HM 回中回的是“设备初始位置，不是零位”；开头/结尾复位用 ptz_center，
        # 不假设初始位置一定是 0/0/1。
        steps.append(_step("ptz_center", {"channel": ch},
                           f"{name} 回设备初始位置（不是零位）",
                           ability="开头复位", channel=ch))
        p1, p2 = g["test_pan"]
        steps.append(_step("ptz_position_set", {"channel": ch, "p": p1},
                           f"{name} 水平方向 1 到位", channel=ch))
        steps.append(_step("ptz_position_set", {"channel": ch, "p": p2},
                           f"{name} 水平方向 2 到位", channel=ch))
        t1, t2 = g["test_tilt"]
        steps.append(_step("ptz_position_set", {"channel": ch, "t": t1},
                           f"{name} 俯仰向上到位", channel=ch))
        steps.append(_step("ptz_position_set", {"channel": ch, "t": t2},
                           f"{name} 俯仰向下到位", channel=ch))
        steps.append(_step("ptz_stop", {"channel": ch},
                           f"{name} 停止云台", channel=ch))
        steps.append(_step("ptz_move", {"channel": ch, "direction": "right",
                                        "duration_ms": 300, "speed": 20},
                           f"{name} 方向短租约转动（到期/结束后自动 ptz_stop）",
                           channel=ch))
        if g["zoom_ok"]:
            steps.append(_step("ptz_zoom", {"channel": ch, "direction": "in",
                                            "duration_ms": 300},
                               f"{name} 连续变焦拉近（结束后自动 ptz_stop）",
                               channel=ch))
            steps.append(_step("ptz_zoom", {"channel": ch, "direction": "out",
                                            "duration_ms": 300},
                               f"{name} 连续变焦拉远（结束后自动 ptz_stop）",
                               channel=ch))
        steps.append(_step("ptz_center", {"channel": ch},
                           f"{name} 回中并读实时位置遥测确认稳定", channel=ch))
        if include_photo:
            for cam in _PHOTO_FOR_GIMBAL[ch]:
                steps.append(_step("photo_capture", {"camera_channel": cam},
                                   f"{name} 拍照（{_CAMERA[cam]}）", channel=ch))
        steps.append(_step("ptz_center", {"channel": ch},
                           f"{name} 结尾回设备初始位置（不是零位）",
                           ability="结尾复位", channel=ch))
    for i, s in enumerate(steps, 1):
        s["seq"] = i
    return steps


_OPERATE_PARAM_NAMES = ("channel", "action", "pan_deg", "tilt_deg", "zoom",
                        "camera_channel", "photo_after", "direction",
                        "duration_ms", "speed", "type", "points")

_OPERATE_COMPLETION = {
    "thermal_measure_once": "单次测温，按请求编号关联温度事件",
    "ptz_move": "方向短租约转动；结束后自动 ptz_stop，禁止自动重试",
    "ptz_zoom": "可见光连续变焦；in/out 结束后自动 ptz_stop",
    "ptz_center": "回中并读实时位置遥测确认稳定",
    "ptz_position_set": "绝对定位到位（读状态快照确认角度在容差内）",
    "ptz_stop": "SAFE 停止云台",
    "photo_capture": "拍照，回执成功拿到 file_id",
}


_PHOTO_TO_GIMBAL = {1: 2, 2: 3}


def _plan_operate(translated_steps):
    """把 actions.translate_operate 的映射结果包成工具步骤（外壳/序号在这里组装）。"""
    steps = []
    for item in translated_steps:
        action = item["action"]
        p = item["params"]
        completion = _OPERATE_COMPLETION[action]
        if action == "photo_capture" and steps:
            completion = "定位后拍照，回执成功拿到 file_id"
        ch = p.get("channel")
        if ch is None and action == "photo_capture":
            ch = _PHOTO_TO_GIMBAL.get(p.get("camera_channel"))
        steps.append(_step(action, p, completion, channel=ch))
    for i, s in enumerate(steps, 1):
        s["seq"] = i
    return steps


def _terminal(result, tool_id):
    # 完成判定的证据等级要求以 _robot/state.py 的 RULES 为唯一来源；
    # 这里只做工具层额外条件（ptz_position_set 显式 verify=false 的警告放行）。
    reasons = []
    if result.get("phase") != "SUCCEEDED":
        reasons.append(f"phase={result.get('phase')}，未到 SUCCEEDED")
    if result.get("final") is not True:
        reasons.append("final 不为 true，不是终态")
    if result.get("code") != "OK":
        reasons.append(f"前置 error: {result.get('code')}")
    ev = result.get("evidence")
    if tool_id == "ptz_position_set":
        # 默认 verify=true 时必须 telemetry 才算到位；显式 verify=false 是调用方
        # 主动放弃到位确认，处理器会带 position_not_verified 警告并保留网关受理
        # 证据（gateway/sdk），这里如实接受但保留警告，避免与处理器支持的能力矛盾。
        warnings = result.get("warnings") or []
        if ev == "telemetry":
            pass
        elif ev in ("gateway", "sdk") and "position_not_verified" in warnings:
            pass
        else:
            reasons.append(
                f"evidence={ev} 未达该工具要求（需要 telemetry；"
                "verify=false 时接受 gateway/sdk 并带 position_not_verified）")
    else:
        need = state_mod.CompletionRule.for_tool(tool_id).terminal_evidence
        if ev not in need:
            reasons.append(f"evidence={ev} 未达该工具要求（需要 {'/'.join(sorted(need))}）")
    return (not reasons), reasons


def _cleanup_after_failure(step, ctx, mode):
    """运动类步骤失败/未终态后收尾：补停云台，再尝试回中复原。

    收尾动作同样经 handlers.dispatch 过安全门；任一收尾失败只记结果，
    不递归、不中止后续测试步骤。
    """
    tool_id = step.get("tool_id")
    ch = step.get("channel")
    if ch not in (2, 3):
        params = step.get("params") if isinstance(step.get("params"), dict) else {}
        ch = params.get("channel")
    if ch not in (2, 3):
        return None
    if tool_id not in ("ptz_position_set", "ptz_center", "ptz_move", "ptz_zoom"):
        return None

    def _run_cleanup(tool, params, suffix):
        cleanup_ctx = {
            "gw": ctx["gw"],
            "store": ctx["store"],
            "caps": ctx["caps"],
            "mission_id": ctx["mission_id"],
            "alert_id": ctx.get("alert_id"),
            "out_dir": ctx["out_dir"],
            # TRADEOFF: 收尾 step_id 带纳秒唯一后缀避免命中 60s 业务幂等 |
            # 降低: 失败重试时收尾 stop/center 被旧缓存吞掉却假报已复原 |
            # 增加: adapter.db 每次收尾多一条真实请求审计记录（允许） |
            # 触发重构条件: 若 _send 暴露显式 dedup=False 参数可改回固定语义 step_id
            "step_id": (f"ptz-cleanup-{mode}-{int(step.get('seq') or 0):02d}"
                        f"-{suffix}-{time.time_ns()}"),
            "warnings": ["mission_placeholder"],
            "progress_file": ctx.get("progress_file"),
        }
        for key in ("home_position", "clock", "sleeper", "deadline"):
            if key in ctx:
                cleanup_ctx[key] = ctx[key]
        try:
            tr = handlers.dispatch(tool, params, cleanup_ctx)
        except Exception as exc:
            return {"request_id": None, "phase": "FAILED", "final": True,
                    "code": "INTERNAL_ERROR", "evidence": "gateway",
                    "accepted": False, "settled": False,
                    "error": f"{type(exc).__name__}: {exc}"}
        data = tr.get("data") if isinstance(tr.get("data"), dict) else {}
        return {
            "request_id": tr.get("request_id"),
            "phase": tr.get("phase"),
            "final": tr.get("final"),
            "code": tr.get("code"),
            "evidence": tr.get("evidence"),
            "accepted": bool(data.get("accepted")),
            "settled": bool(data.get("settled")),
            "reported": data.get("reported"),
            "message": tr.get("message"),
        }

    result = step.get("result") if isinstance(step.get("result"), dict) else {}
    data = result.get("data") if isinstance(result.get("data"), dict) else {}
    previous_stop = data.get("stop") if isinstance(data.get("stop"), dict) else None
    if (tool_id in ("ptz_move", "ptz_zoom")
            and previous_stop and previous_stop.get("accepted") is True):
        stop_summary = dict(previous_stop)
        stop_summary.setdefault("accepted", True)
        stop_summary.setdefault("phase", "SUCCEEDED")
    else:
        stop_summary = _run_cleanup("ptz_stop", {"channel": ch}, "stop")
    center_summary = _run_cleanup("ptz_center", {"channel": ch}, "center")
    restored = bool(center_summary.get("phase") == "SUCCEEDED"
                    and center_summary.get("settled"))
    return {
        "channel": ch,
        "request_id": stop_summary.get("request_id"),
        "phase": stop_summary.get("phase"),
        "code": stop_summary.get("code"),
        "accepted": bool(stop_summary.get("accepted")),
        "stop": stop_summary,
        "center": center_summary,
        "restored": restored,
    }


def _cleanup_reason(seq, c):
    stop = c.get("stop") or {}
    center = c.get("center") or {}
    return (f"第 {seq} 步失败后收尾：补停="
            + ("已受理" if stop.get("accepted") else "未确认")
            + f"，回中复原={'已完成' if c.get('restored') else '未确认'}"
            + (f"（{center.get('code')}）" if center.get("code") not in (None, "OK") else ""))


def _run_steps(steps, mode, used, progress_token=None):
    try:
        cfg = config.load()
    except config.ConfigError as exc:
        return _fail(str(exc))
    # 临时方案：real 环境默认启用 HM 遥测只读 WebSocket 叠加（真机 /api/status
    # 不含 HM 位置遥测；控制仍走本地 HTTP 指令接口，见 _robot/hmtd_ws.py）。
    gw = local_http.LocalGateway(cfg.gateway_url, cfg.token,
                                 hmtd_ws=cfg.hmtd_ws)
    data_dir = _robot_data_dir()
    data_dir.mkdir(parents=True, exist_ok=True)
    db = store_mod.Store(str(data_dir / "adapter.db"))
    caps_obj = caps_mod.Caps(gw)
    # 业务幂等：operate 按「规范化动作步骤」做 60 秒同参去重复用（与无关的
    # 输入字段无关）；test 每次运行必须真正执行，使用一次性 alert_id。
    if mode == "test":
        alert_id = f"adhoc:ptz:test:{time.time_ns()}"
    else:
        seed = [{"tool_id": s.get("tool_id"), "params": s.get("params")} for s in steps]
        used_digest = hashlib.sha256(
            json.dumps(seed, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()[:16]
        alert_id = f"adhoc:ptz:operate:{used_digest}"
    mission_id = db.ensure_mission(alert_id)
    out_path = data_dir / "ptz-test"
    out_path.mkdir(parents=True, exist_ok=True)
    # TRADEOFF: 仅裁剪 progress-*.jsonl 与 adapter.db 流水，不自动删除 ptz-test/ 下拍照图片 |
    # 降低: 工具层静默淘汰历史图片导致真实巡检/异常取证 JPEG 丢失的风险 |
    # 增加: 长期高频拍照时需由运维或上层按需清理 SOTABAND_USER_HOME/data/robot/ |
    # 触发重构条件: 平台引入统一证据媒体生命周期策略或板卡明确定额上限时
    out_dir = str(out_path)
    # 每次运行写独立进度文件（progress-<run_id>.jsonl）：run_id 取工具自有公开
    # 可选参数 progress_token（交互层把 step 事件的 run 同值传入，前端按它轮询），
    # 缺失/非法时本工具自生成；不经平台环境变量透传。
    raw_run = str(progress_token or "").strip()
    run_id = raw_run if re.fullmatch(r"[A-Za-z0-9_-]{1,80}", raw_run) else ""
    if not run_id:
        run_id = f"run-{int(time.time() * 1000)}-{secrets.token_hex(4)}"
    progress_file = str(data_dir / f"progress-{run_id}.jsonl")
    _prune_progress_files(data_dir)
    progress_mod.emit({"progress_file": progress_file},
                      f"开始{'云台全功能测试' if mode == 'test' else '云台操作'}，"
                      f"共 {len(steps)} 步")

    reasons, passed, total, broken = [], 0, 0, 0
    unavailable = set()
    cleanups = []
    home_position = None
    aborted = False
    budget_exhausted = False
    round_deadline = time.monotonic() + ROUND_BUDGET_S

    def _mark_skipped_range(start_idx, reason_text):
        for rest in steps[start_idx:]:
            rest["skipped"] = True
            rest["skip_reason"] = reason_text
            rest["attempted"] = False
            rest["dispatched"] = False
            rest["finished"] = False

    for idx, s in enumerate(steps):
        ch = s.get("channel")
        if ch in unavailable:
            s["skipped"] = True
            s["unavailable"] = True
            s["skip_reason"] = f"通道 {ch} 未声明能力，其余步骤不再执行"
            s["attempted"] = False
            s["dispatched"] = False
            s["finished"] = False
            continue
        ctx = {
            "gw": gw,
            "store": db,
            "caps": caps_obj,
            "mission_id": mission_id,
            "alert_id": alert_id,
            "step_id": f"ptz-test-{mode}-{s['seq']:02d}",
            "out_dir": out_dir,
            "warnings": ["mission_placeholder"],
            "progress_file": progress_file,
            "deadline": round_deadline,
        }
        if home_position is not None:
            ctx["home_position"] = home_position
        if time.monotonic() >= round_deadline:
            budget_exhausted = True
            _mark_skipped_range(idx, "整轮时间预算耗尽，剩余步骤不再下发")
            reasons.append(f"整轮时间预算（{int(ROUND_BUDGET_S)}s）耗尽，剩余步骤不再下发")
            progress_mod.emit(ctx, "整轮时间预算耗尽，中止剩余步骤")
            break
        progress_mod.emit(ctx, f"第 {s['seq']} 步开始：{s.get('ability') or s['tool_id']}")
        step_started = time.monotonic()
        try:
            tr = handlers.dispatch(s["tool_id"], s["params"], ctx)
        except Exception as exc:
            tr = {"phase": "FAILED", "final": True, "code": "INTERNAL_ERROR",
                  "evidence": "gateway", "message": f"{type(exc).__name__}: {exc}"}
        s["elapsed_ms"] = int((time.monotonic() - step_started) * 1000)
        decision = ctx.get("_policy_decision")
        if isinstance(decision, dict):
            s["policy"] = decision
        s["attempted"] = True
        s["dispatched"] = True
        s["finished"] = tr.get("final") is True
        s["result"] = tr
        s["phase"] = tr.get("phase")
        s["final"] = tr.get("final")
        s["evidence"] = tr.get("evidence")
        s["code"] = tr.get("code")
        s["differences"] = None
        s["error"] = None
        if tr.get("code") == "ACTION_UNSUPPORTED":
            policy_info = (tr.get("data") or {}).get("policy")
            denied_check = None
            scope = None
            if isinstance(policy_info, dict):
                denied_check = (policy_info.get("denied") or {}).get("check")
                scope = policy_info.get("scope")
            if denied_check == "capability" and (scope == "action" or ch is not None):
                s["unavailable"] = True
                if scope == "action":
                    reasons.append(
                        f"第 {s['seq']} 步 {s['tool_id']} 所需动作/媒体能力未声明，仅跳过本步，"
                        "不影响后续回中等复原步骤")
                else:
                    data_info = tr.get("data") if isinstance(tr.get("data"), dict) else {}
                    deny_ch = data_info.get("channel")
                    target_ch = deny_ch if deny_ch in (2, 3) else ch
                    unavailable.add(target_ch)
                    reasons.append(
                        f"通道 {target_ch}（{_GIMBAL[target_ch]['name']}）未声明能力"
                        "（ACTION_UNSUPPORTED），该通道其余步骤不适用，不计断链")
                continue
        total += 1
        if not s["finished"]:
            broken += 1
            reasons.append(
                f"第 {s['seq']} 步 {s['tool_id']}：远端未返回终态（final=false），记录断链并继续")
            step_ok = False
        else:
            step_ok, why = _terminal(tr, s["tool_id"])
            if step_ok:
                passed += 1
                if s["tool_id"] == "ptz_center" and home_position is None:
                    reported = (tr.get("data") or {}).get("reported")
                    if isinstance(reported, dict) and any(
                            isinstance(reported.get(axis), (int, float))
                            for axis in ("p", "t", "z")):
                        home_position = {axis: reported.get(axis) for axis in ("p", "t", "z")}
            else:
                broken += 1
                reasons.append(f"第 {s['seq']} 步 {s['tool_id']}：" + "；".join(why))
        step_code = tr.get("code")
        if step_code in _ABORT_CODES:
            # TRADEOFF: abort_on 让渡码不发 stop/center 不抢本地优先控制权 |
            # 降低: 与本地人工操控争用云台或覆盖新指令 | 增加: 角度由本地操作者自行恢复 |
            # 触发重构条件: 企业提供明确的接管后安全复位协议时再评估恢复动作
            aborted = True
            reasons.append(
                f"第 {s['seq']} 步返回 {step_code}：按让渡规则立即中止，"
                "不发送收尾补停/回中，不再下发剩余步骤")
            progress_mod.emit(ctx, f"收到 {step_code}，立即让渡并中止剩余步骤")
            _mark_skipped_range(idx + 1, f"因 {step_code} 让渡中止，不再下发")
            break
        if not step_ok:
            c = _cleanup_after_failure(s, ctx, mode)
            if c is not None:
                cleanups.append(c)
                s["cleanup"] = c
                text = _cleanup_reason(s["seq"], c)
                reasons.append(text)
                progress_mod.emit(ctx, text)
            if mode == "operate":
                # operate 的连续动作存在目标依赖（如定位后拍照），前序失败不在错误位姿继续取证
                _mark_skipped_range(idx + 1, "前序 operate 步骤未成功，跳过依赖后续动作")
                break
        if idx < len(steps) - 1 and STEP_INTERVAL_S > 0 and not s.get("unavailable"):
            remaining = round_deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(STEP_INTERVAL_S, remaining))

    planned_total = len([x for x in steps
                         if not x.get("skipped") and not x.get("unavailable")])
    not_run = len([x for x in steps
                   if x.get("skipped") and not x.get("attempted") and not x.get("unavailable")])
    tested_control = len([x for x in steps
                          if x.get("attempted") and not x.get("unavailable")
                          and x.get("tool_id") != "robot_capabilities_get"])
    if tested_control == 0 and not aborted:
        reasons.append("没有执行任何云台控制类步骤（通道未声明或计划为空），不能判定链路完整")
    chain_ok = (broken == 0 and total == planned_total and total > 0
                and tested_control > 0 and not_run == 0 and not aborted)
    title = "云台全功能测试" if mode == "test" else "云台操作"
    message = (f"{title}：尝试 {total} 步 / 通过 {passed} 步 / 断链 {broken} 步"
               + (f" / 计划 {planned_total} 步" if total != planned_total else "")
               + ("，链路完整" if chain_ok else "，链路有断点"))
    if aborted:
        message += "（触发本地优先/控制权让渡，已中止剩余步骤）"
    if budget_exhausted:
        message += f"（整轮时间预算 {int(ROUND_BUDGET_S)}s 耗尽，已中止剩余步骤）"
    report = {
        "mode": mode, "chain_ok": chain_ok, "planned_only": False,
        "passed": passed, "total": total, "planned_total": planned_total,
        "broken": broken, "aborted": aborted, "budget_exhausted": budget_exhausted,
        "not_run": not_run,
        "cleanup": cleanups, "used_params": used, "steps": steps,
        "reasons": reasons or (["各步终态均为 SUCCEEDED，链路完整"] if chain_ok else []),
        "tool_audit": _audit(used, chain_ok),
        "note": "经 Adapter 共享库生成报文并走网关本地 HTTP；动作范围：能力查询、"
                "绝对定位、方向短租约、可见光变焦、回中、停止、拍照、单次测温"
                "（K40T 本期未启用）",
    }
    return _text("success" if chain_ok else "failed", message, report)

def _execute_impl(kwargs):
    # 默认必须是安全的单动作模式；全量验收（24 步大幅转动）必须显式传 mode=test。
    mode = str(kwargs.get("mode", "operate") or "operate").strip().lower()
    if mode not in ("test", "operate"):
        return _fail(f"未知 mode={mode}；可选 test（全量验收）/ operate（按参数操作）")
    allowed = {"mode", "dry_run", "progress_token"}
    if mode == "test":
        allowed |= {"channels", "include_photo"}
    else:
        allowed |= set(_OPERATE_PARAM_NAMES)
    unknown = sorted(k for k in kwargs if k not in allowed)
    if unknown:
        return _fail("未知参数：" + ", ".join(unknown))
    try:
        dry_run = actions.bool_or_default(kwargs.get("dry_run"), "dry_run", False)
    except actions.ParamError as exc:
        return _fail(str(exc))

    if mode == "test":
        channels, ch_err = _parse_channels(kwargs.get("channels"))
        if ch_err:
            return _fail(ch_err)
        try:
            include_photo = actions.bool_or_default(
                kwargs.get("include_photo"), "include_photo", True)
        except actions.ParamError as exc:
            return _fail(str(exc))
        steps = _plan_test(channels, include_photo)
        used = {"mode": mode, "channels": ",".join(str(c) for c in channels),
                "channel": channels[0], "include_photo": include_photo,
                "dry_run": dry_run}
    else:
        try:
            translated = actions.translate_operate({
                "channel": kwargs.get("channel"),
                "action": kwargs.get("action"),
                "pan_deg": kwargs.get("pan_deg"),
                "tilt_deg": kwargs.get("tilt_deg"),
                "zoom": kwargs.get("zoom"),
                "camera_channel": kwargs.get("camera_channel"),
                "photo_after": kwargs.get("photo_after"),
                "direction": kwargs.get("direction"),
                "duration_ms": kwargs.get("duration_ms"),
                "speed": kwargs.get("speed"),
                "type": kwargs.get("type"),
                "points": kwargs.get("points"),
            })
        except actions.ParamError as exc:
            return _fail(str(exc))
        steps = _plan_operate(translated["steps"])
        used = {"mode": mode, **translated["used_params"], "dry_run": dry_run}

    if dry_run:
        # dry_run 不读配置、不连网关，但参数边界校验必须与真实执行一致（走 actions）。
        for s in steps:
            detail = actions.validate_detail(s["tool_id"], s["params"])
            if detail:
                return _fail("参数校验失败：" + str(detail.get("message") or ""),
                             {"invalid_step": s["tool_id"]})
        for s in steps:
            s["attempted"] = False
            s["dispatched"] = False
            s["finished"] = False
        return _ok("已生成计划（dry_run，未下发任何指令）", {
            "mode": mode, "chain_ok": False, "planned_only": True, "steps": steps,
            "used_params": used, "passed": 0, "total": len(steps),
            "planned_total": len(steps), "broken": 0,
            "reasons": ["只生成计划，未下发任何控制指令"],
            "tool_audit": _audit(used, False)})

    return _run_steps(steps, mode, used, kwargs.get("progress_token"))


def execute(**kwargs) -> dict:
    """顶层兜底：任何异常都返回 failed + message，不把 traceback 抛给平台。"""
    try:
        return _execute_impl(kwargs)
    except Exception as exc:
        return _text("failed", "执行失败：" + type(exc).__name__, {
            "chain_ok": False, "passed": 0, "total": 0, "broken": 0,
            "steps": [], "reasons": [type(exc).__name__], "tool_audit": {}})
