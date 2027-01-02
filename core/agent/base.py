"""Agent 基类 — 所有 Agent 的抽象"""

import asyncio
import logging
import os
import time
from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Literal

from core.agent.protocol import RunContext


class AgentRole(Enum):
    """Agent 类型 — 三类体系

    - INTERACTIVE  交互式    ：与用户对话，理解意图并调用工具完成任务
    - TASK         任务式    ：按既定流程依次调用工具完成任务
    - WEB_SERVICE  Web 服务式：以 HTTP API 形式对外提供服务，组合调用工具

    所有类型运行于独立进程，均支持手动启动 / 关闭。
    """

    INTERACTIVE = "interactive"      # 交互式 — 对话式完成任务
    TASK = "task"                    # 任务式 — 按既定流程执行工具
    WEB_SERVICE = "web-service"      # Web 服务式 — 以 HTTP API 对外提供服务

    @classmethod
    def _missing_(cls, value):
        """容忍历史/未知取值，避免旧数据导致解析崩溃。

        orchestrator（编排型）并入 task；observer（观测型）并入 web-service；
        其余未知值一律回退为 TASK。
        """
        if not isinstance(value, str):
            return None
        v = value.strip().lower()
        if v == "orchestrator":
            return cls.TASK
        if v == "observer":
            return cls.WEB_SERVICE
        if v in ("web_service", "webservice", "web-service"):
            return cls.WEB_SERVICE
        return cls.TASK


@dataclass
class AgentContext:
    """每次调用的执行上下文"""

    agent_id: str
    session_id: str
    user_id: str = "default"
    metadata: dict = field(default_factory=dict)
    run: RunContext = field(default_factory=dict)
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    caller_agent_id: str = ""
    entry_port: str = "default"
    node_id: str = ""
    instance_id: str = ""
    activation_id: str = ""
    out_dir: Path | None = None

    def remaining_budget_ms(self) -> int | None:
        deadline = self.run.get("deadline_ms")
        return None if deadline is None else max(0, deadline - time.time_ns() // 1_000_000)


current_context: ContextVar[AgentContext | None] = ContextVar("agent_context", default=None)


def in_graph_execution() -> bool:
    ctx = current_context.get()
    return os.getenv("SOTABAND_GRAPH_NODE") == "1" or bool(
        ctx and ctx.run.get("execution_profile") == "v2_graph"
    )


@dataclass
class AgentSpec:
    """从 MD 规范文档解析出的结构化规格"""

    id: str
    name: str
    version: str = "0.1.0"
    role: AgentRole = AgentRole.TASK
    description: str = ""
    inputs: dict = field(default_factory=dict)
    outputs: dict = field(default_factory=dict)
    required_tools: list = field(default_factory=list)
    optional_tools: list = field(default_factory=list)
    config: dict = field(default_factory=dict)
    communication: dict = field(default_factory=dict)
    raw_md: str = ""

    # ── 任务式（task）专有：既定流程 ──
    # 形如 [{"step": 1, "tool": "<tool-id>", "params": {...}, "output_bind": "step1"}]
    flow: list = field(default_factory=list)

    # ── Web 服务式（web-service）专有 ──
    # server: {"host": "127.0.0.1", "port": null}（port 为空则运行时动态分配）
    server: dict = field(default_factory=dict)
    # apis: [{"name": "...", "method": "POST", "path": "/...", "params": [...], "flow": [...], "response": [...]}]
    apis: list = field(default_factory=list)

    lifecycle: Literal["resident", "on_demand"] = "on_demand"
    access_mode: Literal["bus", "http"] = "bus"
    decision_mode: Literal["rule", "llm", "hybrid"] = "rule"
    state_isolation: Literal["stateless_shared", "per_run", "stateful_resident"] = "per_run"
    allowed_http: bool = False

    def parse_structured_fields(self) -> None:
        """从 raw_md 中解析 task 的 flow / web-service 的 server+apis。

        约定：MD 中使用带标记的 fenced code block 声明结构化配置：
            ```flow        （任务式：步骤列表，JSON 数组）
            ```server      （Web 服务式：服务配置，JSON 对象）
            ```apis        （Web 服务式：API 列表，JSON 数组）

        解析失败时保持原值不变（不抛异常），保证 Agent 仍可加载。

        解析后会把 `flow[].tool` / `apis[].flow[].tool` 里的工具引用统一
        解析为真实工具 id —— MD 里常写【【显示名】】，而实现目录是按 id
        命名的，直接用显示名会报「工具代码不存在: .../问候程序/tool.py」。
        """
        if not self.raw_md:
            return
        flow = _extract_fenced_json(self.raw_md, "flow")
        if isinstance(flow, list):
            self.flow = _resolve_flow_tools(flow)
        server = _extract_fenced_json(self.raw_md, "server")
        if isinstance(server, dict):
            self.server = server
        apis = _extract_fenced_json(self.raw_md, "apis")
        if isinstance(apis, list):
            self.apis = _resolve_api_tools(apis)


class BaseAgent(ABC):
    """Agent 基类 — 所有 Agent 必须继承"""

    def __init__(self, spec: AgentSpec, config: dict | None = None):
        self.spec = spec
        self.config = config or spec.config
        self._running = False
        # 工具常驻运行时（懒加载；Web 服务式 Agent 用它把依赖工具常驻化）
        self._tool_runtime = None
        # Agent 间通信客户端（entrypoint 启动时绑定；见 core/agent/bus.py）
        # 用法：await self._bus.subscribe([...]) / publish(ch, msg) /
        #       await self._bus.call_agent(target, method, params)
        self._bus = None
        self._activity = None

    @property
    def current_context(self) -> AgentContext | None:
        """订阅回调和派生工作也通过此属性取得当前调用上下文。"""
        return current_context.get()

    def spawn_task(self, coro, *, name: str | None = None, ctx: AgentContext | None = None):
        """继承当前任务的取消范围，启动钩子派生的常驻工作属于进程范围。"""
        if self._activity is None:
            return asyncio.create_task(coro, name=name)
        return self._activity.spawn(coro, ctx or self.current_context, name=name)

    async def on_run_reset(self, run_id: str):
        """框架清理任务及订阅。子类在此清除自己的缓存，失败时抛出异常。"""


    @property
    def agent_id(self) -> str:
        return self.spec.id

    @property
    def role(self) -> AgentRole:
        return self.spec.role

    @property
    def owner_uid(self) -> str:
        """本 Agent 的产物归属用户（服务所有者）。

        Web 服务式 Agent 的常驻工具产物统一落这里：HTTP 调用方可能没有平台
        身份，也可能成百上千，按调用方分池不现实。owner 由平台在启动时通过
        ``SOTABAND_OWNER_UID`` 注入（取注册条目 owner）；系统 Agent 缺省 100。
        """
        import os

        from core.user_paths import SYSTEM_UID, current_uid, is_onboard_mode

        if is_onboard_mode():
            return current_uid()

        return os.environ.get("SOTABAND_OWNER_UID", "").strip() or SYSTEM_UID

    # ── 工具调用辅助（任务式 / Web 服务式 Agent 共用） ──

    def get_tool_runtime(self):
        """获取本 Agent 的工具常驻运行时（懒加载）。"""
        if self._tool_runtime is None:
            from pathlib import Path

            from core.agent.tool_runtime import ToolRuntime

            project_root = Path(__file__).resolve().parent.parent.parent
            self._tool_runtime = ToolRuntime(project_root, owner_uid=self.owner_uid)
        return self._tool_runtime

    def resident_tool_ids(self) -> list[str]:
        """返回需要常驻化的工具 id 列表。

        默认：Web 服务式 Agent 将其**声明的工具集全部常驻化**
        （依据 MD 规范中的 【【工具名】】 引用，或在 registry 的 tools 字段）。
        子类可覆写以自定义常驻范围。
        """
        if self.role != AgentRole.WEB_SERVICE:
            return []
        try:
            from core.resource.registry.tool_registry import ToolRegistry

            reg = ToolRegistry()
            all_tools = reg._read()
            by_name = {t.get("name", ""): t.get("id", "") for t in all_tools}
            by_id = {t.get("id", ""): t.get("id", "") for t in all_tools}

            ids: list[str] = []
            # 1) MD 规范中的 【【工具名】】 引用
            import re as _re

            raw = getattr(self.spec, "raw_md", "") or ""
            for nm in _re.findall(r"【【([^】]+)】】", raw):
                tid = by_name.get(nm.strip()) or by_id.get(nm.strip())
                if tid and tid not in ids:
                    ids.append(tid)
            # 2) 流程 / API 声明中引用的工具
            for step in (getattr(self.spec, "flow", None) or []):
                tid = step.get("tool")
                if tid and tid not in ids:
                    ids.append(tid)
            for api in (getattr(self.spec, "apis", None) or []):
                for step in (api.get("flow") or []):
                    tid = step.get("tool")
                    if tid and tid not in ids:
                        ids.append(tid)
            return ids
        except Exception:
            logging.getLogger(__name__).debug("解析常驻工具失败", exc_info=True)
            return []

    async def warmup_resident_tools(self) -> dict:
        """预热本 Agent 声明的常驻工具（Web 服务式 Agent 启动时调用）。"""
        import inspect

        from core.user_paths import is_onboard_mode

        if is_onboard_mode() or in_graph_execution() or self.config.get("use_tool_gateway"):
            return {}
        tool_ids = self.resident_tool_ids()
        if inspect.isawaitable(tool_ids):
            tool_ids = await tool_ids
        if not tool_ids:
            return {}
        return await self.get_tool_runtime().ensure_started(tool_ids)

    async def runtime_call(self, operation: str, params: dict, timeout: float = 10) -> dict:
        if self._bus is None:
            return {"ok": False, "error": "CHANNEL_CLOSED"}
        return await self._bus.runtime_call(operation, params, timeout)

    async def start_run(self, event_id, event_type, payload, timeout=10):
        return await self.runtime_call(
            "run.start", {"event_id": event_id, "event_type": event_type, "payload": payload}, timeout
        )

    async def cancel_run(self, run_id, reason="CANCELLED", timeout=10):
        return await self.runtime_call("run.cancel", {"run_id": run_id, "reason": reason}, timeout)

    async def run_status(self, run_id, timeout=10):
        return await self.runtime_call("run.status", {"run_id": run_id}, timeout)

    @staticmethod
    def emit_outputs(outputs: dict[str, dict]) -> dict:
        return {"event": "node_outputs", "data": outputs}

    def emit_output(self, port: str, data: dict) -> dict:
        return self.emit_outputs({port: data})

    async def call_tool(
        self, tool_id: str, params: dict | None = None, *, operation_id: str | None = None,
        entry_port: str | None = None,
    ) -> dict:
        """统一调用已注册工具。

        优先走本 Agent 的**常驻 Worker**（若该工具已常驻且就绪）——
        省去每次调用重复 import 重型库与加载模型的开销；
        只允许明确未派发且声明允许的调用回退。

        tool_id 必须是真实工具 id：MD 的 flow/apis 在解析阶段
        （`parse_structured_fields`）已把显示名归一化成 id。
        """
        params = dict(params or {})
        from core.resource.governance import ToolGovernanceMeta
        from core.resource.registry.tool_registry import find_tool_entry
        from core.user_paths import is_onboard_mode

        gateway = in_graph_execution() or is_onboard_mode() or self.config.get("use_tool_gateway") is True
        meta = (
            None
            if gateway
            else ToolGovernanceMeta.model_validate(
                (find_tool_entry(tool_id) or {}).get("governance", {})
            )
        )
        if gateway:
            from uuid import uuid4

            from core.executor.invocation import InvocationResult

            if operation_id is None:
                operation_id = uuid4().hex
            if self._bus is not None:
                options = {"entry_port": entry_port} if entry_port is not None else {}
                reply = await self._bus.tool_gateway_call(
                    tool_id, params, operation_id=operation_id, **options
                )
                if reply.get("ok"):
                    return reply["result"]
                error = reply.get("error") or "gateway unavailable"
            else:
                error = "ToolGateway required"
            sent = self._bus is not None
            return InvocationResult(operation_id=operation_id or uuid4().hex, request_id=uuid4().hex,
                dispatch_state="unknown" if sent else "not_dispatched",
                status="unknown" if sent else "rejected", message=error,
                code="UNKNOWN" if sent else "ACCESS_DENIED").model_dump()
        if entry_port is not None:
            from core.resource.contract import ResourceContract
            raw = (find_tool_entry(tool_id) or {}).get("contract")
            contract = ResourceContract.parse(raw, "tool")
            if contract.protocol_mode != "ports":
                raise ValueError("entry_port requires ports tool")
            params = contract.tool_params(entry_port, params)
        # 参数中的 file_id → 真实路径（常驻 Worker 绕过 ToolExecutor，转换
        # 要在这里也做一次；resolve_params 幂等，ToolExecutor 内再调无害）
        try:
            from core import user_files

            user_files.resolve_params(params)
        except Exception:
            logging.getLogger(__name__).debug("工具参数解析失败", exc_info=True)

        # 1) 尝试常驻路径
        runtime = self._tool_runtime
        worker = meta.execution_mode == "worker" and meta.trust_level == "standard"
        if worker and runtime is None and self.role == AgentRole.WEB_SERVICE:
            runtime = self.get_tool_runtime()
        result = None
        if worker and runtime is not None:
            try:
                result = await runtime.call(tool_id, params)
            except (TimeoutError, OSError) as exc:
                result = {"status": "failed", "message": str(exc), "_runtime_error": True}
            if result is not None and result.get("_runtime_error"):
                return {"status":"unknown","dispatch_state":"unknown","code":"UNKNOWN",
                        "message":result.get("message","常驻执行未确认")}
            if result is None and meta.retry_policy != "before_dispatch":
                return {"status":"failed","dispatch_state":"not_dispatched","code":"WORKER_UNAVAILABLE"}

        # 2) 回退：一次性子进程执行
        if result is None:
            from core.executor.tool_executor import ToolExecutor

            result = await ToolExecutor.execute(tool_id, params)

        # 产物登记：常驻 Worker 绕过了 ToolExecutor 出口的登记，在这里补齐
        # （register_result_paths 幂等：回退路径登记过的 id 复用不变）
        if isinstance(result, dict) and result.get("status") == "success":
            if entry_port is not None:
                contract.validate_outputs(entry_port, result.get("port_outputs"))
            try:
                from core import user_files

                recs = user_files.register_result_paths(result.get("data"), kind="tool")
                if recs:
                    result["fileIds"] = [r["file_id"] for r in recs]
            except Exception:
                logging.getLogger(__name__).debug("工具产物登记失败", exc_info=True)
        return result

    @staticmethod
    def resolve_refs(value, scope: dict):
        """解析参数中的引用（供流程步骤之间传递数据）。

        同时支持单花括号与双花括号两种写法（MD 规范文档中统一用双花括号
        ``{{...}}``，历史代码里也出现过单花括号）：

          - 整体引用："{{step1.data.model_path}}" → 直接取该值（保留原始类型）
          - 内嵌引用："prefix-{{input.name}}"      → 字符串插值
        """
        if isinstance(value, str):
            stripped = value.strip()
            # 整体引用（双花括号）→ 返回原始值，保留类型
            if stripped.startswith("{{") and stripped.endswith("}}") \
                    and stripped.count("{{") == 1 and stripped.count("}}") == 1:
                return BaseAgent._lookup(stripped[2:-2].strip(), scope)
            # 整体引用（单花括号）
            if stripped.startswith("{") and stripped.endswith("}") and stripped.count("{") == 1:
                ref = stripped[1:-1].strip()
                return BaseAgent._lookup(ref, scope)
            # 内嵌引用：逐个替换（双花括号优先匹配）
            import re as _re

            def _sub(m):
                ref = m.group(1) if m.group(1) is not None else m.group(2)
                return str(BaseAgent._lookup(ref.strip(), scope))

            return _re.sub(r"\{\{([^{}]+)\}\}|\{([^{}]+)\}", _sub, value)
        if isinstance(value, dict):
            return {k: BaseAgent.resolve_refs(v, scope) for k, v in value.items()}
        if isinstance(value, list):
            return [BaseAgent.resolve_refs(v, scope) for v in value]
        return value

    @staticmethod
    def _lookup(ref: str, scope: dict):
        """按点分路径在 scope 中取值，缺失时返回空字符串。

        委托给 :meth:`_lookup_diagnosed`（复用同一份取值逻辑，避免两处漂移）。
        """
        return BaseAgent._lookup_diagnosed(ref, scope)[0]

    @staticmethod
    def _lookup_diagnosed(ref: str, scope: dict):
        """按点分路径取值，并报告**第一个缺失的路径段**。

        与 :meth:`_lookup` 的区别：能区分「值本来就是空字符串」与
        「路径压根不存在」——后者才是引用写错（如多写了一层 ``data``）。

        返回 ``(值, 缺失路径)``；路径缺失时缺失路径非空。
        """
        cur = scope
        parts = [p.strip() for p in ref.split(".")]
        for i, part in enumerate(parts):
            if isinstance(cur, dict) and part in cur:
                cur = cur[part]
            else:
                return "", ".".join(parts[: i + 1])
        return cur, ""

    @staticmethod
    def resolve_refs_diagnosed(value, scope: dict):
        """解析引用，并额外报告「引用了但路径不存在」的引用路径。

        与 :meth:`resolve_refs` 同语义（同样的取值规则、同样的宽松匹配），
        区别只在于多返回一个未命中列表。

        为什么需要它：``_lookup`` 对缺失路径静默返回 ``""``（历史行为，不能改——
        会破坏既有 Agent 对可选参数的宽松匹配），于是「引用多写了一层 data」
        这类错误在运行期表现为「HTTP 200、响应字段全空」，从响应里完全看不出
        哪里错了。这个入口把未命中的路径显式交出去，由调用方告警。

        返回：``(解析结果, 未命中引用路径列表)``
        """
        missed: list[str] = []

        def _is_whole_ref(text: str) -> bool:
            t = text.strip()
            if t.startswith("{{") and t.endswith("}}"):
                return t.count("{{") == 1 and t.count("}}") == 1
            if t.startswith("{") and t.endswith("}"):
                return t.count("{") == 1 and t.count("}") == 1
            return False

        def _walk(v):
            if isinstance(v, str):
                t = v.strip()
                if _is_whole_ref(t):
                    ref = t[2:-2].strip() if t.startswith("{{") else t[1:-1].strip()
                    got, missing = BaseAgent._lookup_diagnosed(ref, scope)
                    if missing:
                        missed.append(ref)
                    return got
                # 内嵌引用：prefix-{{input.name}}
                import re as _re

                def _sub(m):
                    ref = (m.group(1) if m.group(1) is not None else m.group(2)).strip()
                    got, missing = BaseAgent._lookup_diagnosed(ref, scope)
                    if missing:
                        missed.append(ref)
                    return str(got)

                return _re.sub(r"\{\{([^{}]+)\}\}|\{([^{}]+)\}", _sub, v)
            if isinstance(v, dict):
                return {k: _walk(x) for k, x in v.items()}
            if isinstance(v, list):
                return [_walk(x) for x in v]
            return v

        return _walk(value), missed

    @abstractmethod
    async def execute(
        self, ctx: AgentContext, **kwargs
    ) -> AsyncGenerator[dict, None]:
        """
        执行 Agent 核心任务。

        Args:
            ctx: 执行上下文
            **kwargs: 输入参数（与 spec.inputs 对应）

        Yields:
            dict: 输出事件，格式 {"event": "content"|"card"|"done"|"error", "data": {...}}
        """
        ...

    async def on_start(self):
        """Agent 启动时的初始化（子类可覆盖）"""
        self._running = True

    async def on_stop(self):
        """Agent 停止时的清理。

        框架级行为：回收本 Agent 的常驻工具进程（若有）。
        常驻 Worker 退出后，其占用的 GPU 显存 / 主机内存会由操作系统自动释放，
        从而实现「Agent 退出 → 其加载的所有工具一并卸载」的通用能力。
        子类如需额外清理，可覆写并调用 super().on_stop()。
        """
        self._running = False
        # 回收常驻工具运行时（停止所有为其启动的 Worker 进程）
        if self._tool_runtime is not None:
            try:
                await self._tool_runtime.stop_all()
            except Exception:
                logging.getLogger(__name__).debug("回收常驻工具失败", exc_info=True)
            self._tool_runtime = None

    async def health_check(self) -> bool:
        """健康检查（子类可覆盖）"""
        return self._running


def _resolve_flow_tools(flow):
    """把流程步骤里的工具引用（可能是【【显示名】】）解析为真实工具 id。

    解析不到时原样返回，交由执行层报明确错误（不在这里吞掉）。
    """
    try:
        from core.resource.registry.tool_registry import resolve_tool_id

        return [
            {**step, "tool": resolve_tool_id(step.get("tool"))}
            if isinstance(step, dict) and step.get("tool") else step
            for step in flow
        ]
    except Exception:
        logging.getLogger(__name__).debug("流程工具解析失败", exc_info=True)
        return flow


def _resolve_api_tools(apis):
    """把每个 API 的 flow 里的工具引用解析为真实工具 id。"""
    try:
        return [
            {**api, "flow": _resolve_flow_tools(api.get("flow"))}
            if isinstance(api, dict) and isinstance(api.get("flow"), list) else api
            for api in apis
        ]
    except Exception:
        logging.getLogger(__name__).debug("API 工具解析失败", exc_info=True)
        return apis


def _extract_fenced_json(md: str, tag: str):
    """从 markdown 中提取 ```<tag> ... ``` 代码块并解析为 JSON。

    支持 ```flow / ```server / ```apis 三种标记。解析失败返回 None。
    """
    import json as _json
    import re as _re

    # 匹配 ```tag 后到下一个 ``` 之间的内容（tag 大小写不敏感，允许尾随空白）
    pattern = _re.compile(r"```" + _re.escape(tag) + r"\s*\n(.*?)```", _re.DOTALL | _re.IGNORECASE)
    m = pattern.search(md)
    if not m:
        return None
    body = m.group(1).strip()
    if not body:
        return None
    try:
        return _json.loads(body)
    except (TypeError, ValueError):
        # 容忍 YAML 风格的注释与单引号：尝试用 yaml 兜底解析
        try:
            import yaml as _yaml

            return _yaml.safe_load(body)
        except Exception:
            logging.getLogger(__name__).debug("解析 YAML 失败", exc_info=True)
            return None
