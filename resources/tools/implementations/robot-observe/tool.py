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

from resources.tools._robot import caps, config, handlers, local_http, store as store_mod


def _robot_data_dir():
    """机器人运行数据目录：显式 SOTABAND_USER_HOME 优先，否则按当前用户目录。"""
    explicit = _env_path("SOTABAND_USER_HOME")
    if explicit is not None:
        return explicit / "data" / "robot"
    return _user_home() / "data" / "robot"

_MODE_TO_TOOL = {
    "capabilities": "robot_capabilities_get",
    "streams": "video_streams_get",
    "ai_results": "ai_results_get",
    "media_files": "media_files_get",
}


def _text(status, message, payload):
    return {"status": status, "output_format": "text", "message": message,
            "data": {"text": json.dumps(payload, ensure_ascii=False, default=str)}}


def _execute_impl(kwargs):
    mode = kwargs.get("mode", "capabilities")
    if not isinstance(mode, str) or mode not in _MODE_TO_TOOL:
        return _text("failed", f"未知模式：{mode}",
                     {"error": "unknown_mode", "mode": mode})
    allowed = {"mode"}
    if mode == "ai_results":
        allowed |= {"result_id", "model_id", "task_id", "route_task_id", "limit"}
    elif mode == "media_files":
        allowed |= {"page", "page_size", "task_id", "request_id"}
    unknown = sorted(k for k in kwargs if k not in allowed)
    if unknown:
        return _text("failed", "未知参数：" + ", ".join(unknown),
                     {"error": "unknown_params", "unknown": unknown})
    try:
        cfg = config.load()
    except config.ConfigError as exc:
        return _text("failed", str(exc),
                     {"error": "config_error", "message": str(exc)})

    gw = local_http.LocalGateway(cfg.gateway_url, cfg.token)
    data_dir = _robot_data_dir()
    obs_dir = data_dir / "observe"
    obs_dir.mkdir(parents=True, exist_ok=True)
    # TRADEOFF: observe/ 解码的算法证据图不做工具级静默删除，归属 SOTABAND_USER_HOME/data/robot/ |
    # 降低: 巡检取证图片在不知情情况下被覆盖/清除的风险 |
    # 增加: 长期运行磁盘占用需由运维按需清理 |
    # 触发重构条件: 平台或业务方出台明确的证据目录保留周期规则时
    db = store_mod.Store(str(data_dir / "adapter.db"))
    day = time.strftime("%Y%m%d")
    mission_id = db.ensure_mission(f"adhoc:observe:{mode}:{day}")
    ctx = {
        "gw": gw,
        "store": db,
        "caps": caps.Caps(gw),
        "mission_id": mission_id,
        "step_id": f"observe-{mode}",
        "out_dir": str(obs_dir),
        "warnings": ["mission_placeholder"],
    }

    if mode == "ai_results":
        params = {"result_id": kwargs.get("result_id"),
                  "model_id": kwargs.get("model_id"),
                  "task_id": kwargs.get("task_id"),
                  "route_task_id": kwargs.get("route_task_id"),
                  "limit": kwargs.get("limit", 10)}
    elif mode == "media_files":
        params = {"page": kwargs.get("page", 1),
                  "page_size": kwargs.get("page_size", 20),
                  "task_id": kwargs.get("task_id"),
                  "request_id": kwargs.get("request_id")}
    else:
        params = {}

    outcome = handlers.dispatch(_MODE_TO_TOOL[mode], params, ctx)
    ok = (isinstance(outcome, dict) and outcome.get("phase") == "SUCCEEDED"
          and outcome.get("code") == "OK")
    if ok:
        return _text("success", f"只读查询完成：{mode}", outcome)
    msg = ((outcome.get("message") if isinstance(outcome, dict) else None)
           or f"只读查询未成功：{mode}")
    return _text("failed", str(msg), outcome)


def execute(**kwargs) -> dict:
    try:
        return _execute_impl(kwargs)
    except Exception as exc:
        return _text("failed", f"工具执行失败：{exc}",
                     {"error": type(exc).__name__, "message": str(exc)})
