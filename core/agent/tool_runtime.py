"""ToolRuntime — Agent 级工具常驻运行时

设计原则（见 docs/agent-types-design.md）：
- **工具保持纯粹**：工具代码不被修改，仍是无状态、可独立运行的功能单元。
- **常驻由 Agent 负责**：Web 服务式 Agent 将其依赖的工具进程常驻化，
  进程启动时一次性完成重型库导入（如 torch/mmyolo）与模型加载，
  之后反复接收任务，避免每次调用都重复付出数秒的启动开销。

工作方式：
    主进程(Agent) ──(JSON 行任务)──> 常驻 Worker 进程（已预热）
                 <──(JSON 行结果)──

Worker 本质上是运行工具的长期进程，通过 stdin 接收 {tool_id, params}，
通过 stdout 返回 {status, message, data}。首次启动时预热（import + 加载），
后续调用仅付出「推理时间」。

尚未派发时允许一次性执行。派发后失联时，仅可重试的普通软件工具允许回退。
"""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import suppress
from pathlib import Path

logger = logging.getLogger(__name__)

# 常驻 Worker 的宿主脚本：先预热常用重型库，再循环处理任务。
# 拆成两段：安全前导（审计钩子 + 资源限制，由父进程按策略生成）注入在
# 预热与工具加载之间，保证工具代码的 import 与执行同受审计——与
# ToolExecutor 一次性路径的模板结构一致。
_WORKER_PRELUDE = r"""
import sys, os, json, io, traceback

# JSONL uses UTF-8 even when the interpreter ignores environment settings.
sys.stdin.reconfigure(encoding="utf-8", errors="strict")
sys.stdout.reconfigure(encoding="utf-8", errors="strict", newline="\n")

# 项目根（由父进程通过环境变量注入）
PROJECT_ROOT = os.environ.get("SOTABAND_ROOT", "")
if PROJECT_ROOT and PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

# 工具目录（用于定位 tool.py 与其独立 venv 依赖）
TOOL_DIR = os.environ.get("TOOL_DIR", "")
if TOOL_DIR and TOOL_DIR not in sys.path:
    sys.path.insert(0, TOOL_DIR)

# ── 预热：一次性导入重型库（这些在每次新进程执行中都是主要开销）──
_WARMUP_ERRS = []
for _mod in ("torch", "numpy"):
    try:
        __import__(_mod)
    except Exception as e:
        _WARMUP_ERRS.append(f"{_mod}: {e}")
try:
    from mmyolo.utils import register_all_modules
    register_all_modules()
except Exception as e:
    _WARMUP_ERRS.append(f"mmyolo: {e}")
"""

_WORKER_TAIL = r"""
# ── 加载工具代码 ──
_TOOL_CODE = ""
try:
    with open(os.path.join(TOOL_DIR, "tool.py"), encoding="utf-8") as f:
        _TOOL_CODE = f.read()
    os.environ.setdefault("TOOL_DIR", TOOL_DIR)
    exec(compile(_TOOL_CODE, os.path.join(TOOL_DIR, "tool.py"), "exec"), globals())
    _LOADED = True
except Exception as e:
    _LOADED = False
    _LOAD_ERR = f"{e}\n{traceback.format_exc()}"

# 通知父进程：Worker 已就绪（含预热信息）
sys.stdout.write(json.dumps({
    "event": "ready",
    "warmup_errors": _WARMUP_ERRS,
    "loaded": _LOADED,
}) + "\n")
sys.stdout.flush()

# ── 任务循环 ──
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    try:
        task = json.loads(line)
    except Exception:
        continue
    if task.get("type") == "shutdown":
        break
    if task.get("type") != "call":
        continue
    try:
        if not _LOADED:
            result = {"status": "failed", "message": f"工具加载失败: {_LOAD_ERR[:300]}"}
        else:
            out = execute(**task.get("params", {}))
            result = out if isinstance(out, dict) else {"status": "success", "data": out}
    except Exception as e:
        result = {"status": "failed", "message": f"执行异常: {e}\n{traceback.format_exc()[:800]}"}
    result = _sec_merge(result)
    sys.stdout.write(json.dumps({"event": "result", "result": result}, ensure_ascii=False) + "\n")
    sys.stdout.flush()
"""


class ToolRuntime:
    """管理某 Agent 依赖工具的常驻进程。

    产物归属：常驻 Worker 属于**服务所有者**（Agent 注册 owner），不是逐次
    调用方。Web 服务的调用方可能没有平台身份、且可能并行成百上千，按调用方
    分池/切池都会带来内存与抖动问题；而调用方真正需要的是 HTTP 响应里的数据，
    不是服务器上的 runs/ 目录。因此这里把 ``SOTABAND_USER_HOME`` 固定为 owner
    home，worker 全程复用，不因调用方变化而重启。
    """

    def __init__(self, project_root: Path, owner_uid: str | None = None):
        import os

        from core.user_paths import SYSTEM_UID

        self.project_root = project_root
        self.owner_uid = (str(owner_uid).strip() if owner_uid
                          else os.environ.get("SOTABAND_OWNER_UID", "").strip()
                          or SYSTEM_UID)
        # {tool_id: {"proc": Process, "ready": bool, "load_error": str}}
        self._workers: dict[str, dict] = {}
        self._lock = asyncio.Lock()
        self._calls: dict[str, asyncio.Lock] = {}

    # ── 进程探测 ──

    @staticmethod
    def _tool_space_dirs() -> list[Path]:
        """工具空间目录列表（内置 + 私有）。"""
        try:
            from core.resource import paths as _paths

            return [r / "tools" for r in _paths.resource_roots()]
        except Exception:
            logger.debug("_tool_space_dirs 捕获异常", exc_info=True)
            from pathlib import Path as _P

            return [_P(__file__).resolve().parent.parent.parent / "resources" / "tools"]

    def _python_exe(self, tool_id: str) -> str:
        """选择执行工具的 Python：工具 .venv → 项目 venv → 当前解释器。

        委托 ToolExecutor，保证常驻 worker 与一次性执行用同一解释器。
        """
        from core.executor.tool_executor import ToolExecutor

        return ToolExecutor._get_python_exe(tool_id)

    def _tool_dir(self, tool_id: str) -> Path:
        """在「内置 + 私有」资源根中定位工具实现目录。"""
        for space in self._tool_space_dirs():
            d = space / "implementations" / tool_id
            if (d / "tool.py").exists():
                return d
        return self._tool_space_dirs()[0] / "implementations" / tool_id

    def _has_worker_script(self, tool_id: str) -> bool:
        return (self._tool_dir(tool_id) / "tool.py").exists()

    # ── 启动 / 预热 ──

    async def ensure_started(self, tool_ids: list[str]) -> dict:
        """为给定的工具集启动常驻 Worker（幂等）。返回每项启动状态。"""
        status = {}
        for tid in tool_ids:
            status[tid] = await self._start_one(tid)
        return status

    async def _start_one(self, tool_id: str) -> dict:
        from core.agent.base import in_graph_execution
        from core.user_paths import is_onboard_mode

        if is_onboard_mode() or in_graph_execution():
            return {"tool_id": tool_id, "status": "blocked", "error": "ToolGateway required"}
        async with self._lock:
            from core.resource.legacy_governance import MigrationRequired, execution_meta
            from core.resource.registry.tool_registry import find_tool_entry

            try:
                meta = execution_meta("tool", tool_id, find_tool_entry(tool_id))
            except MigrationRequired as exc:
                return {"tool_id": tool_id, "status": "blocked", "error": str(exc)}
            if meta.execution_mode != "worker" or meta.trust_level != "standard":
                return {"tool_id": tool_id, "status": "skipped", "reason": "使用一次性调试执行"}
            w = self._workers.get(tool_id)
            if w and w["proc"].returncode is None and w.get("ready"):
                return {"tool_id": tool_id, "status": "already_running"}

            if not self._has_worker_script(tool_id):
                return {"tool_id": tool_id, "status": "skipped", "reason": "工具实现不存在"}

            # 与 ToolExecutor 同一道执行前静态闸门：常驻路径不得比一次性
            # 路径宽松——否则被拦截的代码换个预热入口照样能跑。
            from core.executor.tool_executor import ToolExecutor

            tool_dir_path = self._tool_dir(tool_id)
            try:
                tool_code = (tool_dir_path / "tool.py").read_text(encoding="utf-8")
            except Exception as e:
                logger.debug("_start_one 捕获异常", exc_info=True)
                return {"tool_id": tool_id, "status": "failed", "error": f"读取工具代码失败: {e}"}
            blocked = ToolExecutor._registry_gate(tool_id, tool_code)
            if blocked is not None:
                return {
                    "tool_id": tool_id,
                    "status": "blocked",
                    "error": blocked.get("message", "静态安全审查未通过"),
                }

            proc = None
            try:
                tool_dir = str(tool_dir_path)
                from core.user_paths import runtime_env, user_home

                # 产物归属服务所有者：worker 全程以 owner 身份运行，不随调用方切换。
                _home = user_home(self.owner_uid)
                _home.mkdir(parents=True, exist_ok=True)
                script = (
                    _WORKER_PRELUDE
                    + ToolExecutor._security_preamble(tool_dir, str(self.project_root), tool_id)
                    + _WORKER_TAIL
                )
                env = dict(
                    **runtime_env(
                        {
                            "TOOL_DIR": tool_dir,
                            "SOTABAND_USER_HOME": str(_home),
                            "SOTABAND_USER_ID": self.owner_uid,
                        }
                    ),
                    PYTHONUNBUFFERED="1",
                    PYTHONIOENCODING="utf-8",
                    PYTHONPATH=str(self.project_root),
                )
                proc = await asyncio.create_subprocess_exec(
                    self._python_exe(tool_id),
                    "-c",
                    script,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                    cwd=str(_home),
                    env={**__import__("os").environ, **env},
                )
                # 等待 ready 事件（预热可能耗时数秒，给足超时）
                ready = False
                load_error = ""
                try:
                    line = await asyncio.wait_for(proc.stdout.readline(), timeout=180)
                    if line:
                        evt = json.loads(line.decode("utf-8", "replace"))
                        ready = bool(evt.get("loaded"))
                        if not ready:
                            load_error = "工具加载失败（详见 Worker 预热）"
                except TimeoutError:
                    load_error = "预热超时"

                if not ready:
                    await ToolExecutor._reap(proc)
                    return {
                        "tool_id": tool_id,
                        "status": "failed",
                        "error": load_error or "Worker 未就绪",
                    }
                self._workers[tool_id] = {"proc": proc, "ready": ready, "load_error": load_error}
                return {
                    "tool_id": tool_id,
                    "status": "started" if ready else "failed",
                    "pid": proc.pid,
                    "error": load_error or None,
                }
            except (Exception, asyncio.CancelledError) as e:
                if proc is not None:
                    await ToolExecutor._reap(proc)
                if isinstance(e, asyncio.CancelledError):
                    raise
                logger.debug("_start_one 捕获异常", exc_info=True)
                return {"tool_id": tool_id, "status": "failed", "error": str(e)}

    # ── 调用 ──

    async def call(self, tool_id: str, params: dict, timeout: float | None = 300) -> dict | None:
        """同一个 Worker 一次只允许一组完整请求与响应。"""
        from core.agent.base import in_graph_execution
        from core.user_paths import is_onboard_mode

        if is_onboard_mode() or in_graph_execution():
            return {
                "status": "failed",
                "code": "POLICY_FORBIDDEN",
                "message": "ToolGateway required",
            }
        async with self._calls.setdefault(tool_id, asyncio.Lock()):
            from core.executor.tool_executor import ToolExecutor
            from core.resource.legacy_governance import MigrationRequired, execution_meta
            from core.resource.registry.tool_registry import find_tool_entry

            try:
                meta = execution_meta("tool", tool_id, find_tool_entry(tool_id))
            except MigrationRequired as exc:
                return {"status": "rejected", "code": "ACCESS_DENIED",
                        "dispatch_state": "not_dispatched", "message": str(exc)}
            if ToolExecutor.requires_gateway(tool_id, meta):
                return {"status":"rejected","code":"ACCESS_DENIED","dispatch_state":"not_dispatched"}
            if meta.execution_mode!="worker" or meta.trust_level!="standard":
                return None
            return await self._call_locked(tool_id, params, timeout)

    async def _call_locked(self, tool_id, params, timeout):
        w = self._workers.get(tool_id)
        if not w or w["proc"].returncode is not None or not w.get("ready"):
            # 尝试按需启动
            await self._start_one(tool_id)
            w = self._workers.get(tool_id)
            if not w or w["proc"].returncode is not None or not w.get("ready"):
                return None

        proc = w["proc"]
        dispatched = False
        try:
            task = json.dumps({"type": "call", "params": params}, ensure_ascii=False) + "\n"
            proc.stdin.write(task.encode("utf-8"))
            dispatched = True
            await proc.stdin.drain()
            line = await asyncio.wait_for(proc.stdout.readline(), timeout=timeout)
            if not line:
                raise RuntimeError("Worker 无响应")
            evt = json.loads(line.decode("utf-8", "replace"))
            if evt.get("event") != "result":
                raise RuntimeError(f"Worker 返回异常事件: {evt.get('event')}")
            if not isinstance(evt.get("result"), dict):
                raise TypeError("Worker 缺少有效执行结果")
            return evt["result"]
        except (Exception, asyncio.CancelledError) as e:
            # 读被打断后旧响应不能留给下一次调用。
            from core.executor.tool_executor import ToolExecutor

            self._workers.pop(tool_id, None)
            await ToolExecutor._reap(proc)
            if isinstance(e, asyncio.CancelledError):
                raise
            w["ready"] = False
            if not dispatched:
                return None
            # 请求交给管道后，即使 drain 失败也不能假定没有执行。
            return {"status": "failed", "message": f"常驻调用失败: {e}", "_runtime_error": True}

    # ── 状态 / 停止 ──

    def status(self) -> dict:
        return {
            tid: {
                "running": w["proc"].returncode is None,
                "ready": bool(w.get("ready")),
                "pid": w["proc"].pid,
            }
            for tid, w in self._workers.items()
        }

    async def stop_all(self):
        """停止并回收所有常驻 Worker 进程。

        先发送 shutdown 命令请求优雅退出；若超时未退出则强制终止。
        Worker 进程退出后，其加载的模型与占用的显存/内存由操作系统自动释放。
        """
        for tid, w in list(self._workers.items()):
            proc = w.get("proc")
            if proc and proc.returncode is None:
                # 1) 请求优雅退出
                try:
                    proc.stdin.write((json.dumps({"type": "shutdown"}) + "\n").encode())
                    await proc.stdin.drain()
                    proc.stdin.close()
                except Exception:
                    logger.debug("stop_all 捕获异常", exc_info=True)
                # 2) 等待退出（给模型释放留出时间）
                try:
                    await asyncio.wait_for(proc.wait(), timeout=8)
                except TimeoutError:
                    # 3) 超时兜底：强制终止
                    try:
                        with suppress(ProcessLookupError):
                            proc.terminate()
                        try:
                            await asyncio.wait_for(proc.wait(), timeout=3)
                        except TimeoutError:
                            with suppress(ProcessLookupError):
                                proc.kill()
                            await proc.wait()
                    except Exception:
                        logger.debug("stop_all 捕获异常", exc_info=True)
            self._workers.pop(tid, None)
