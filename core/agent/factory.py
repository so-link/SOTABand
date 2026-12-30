"""Agent 工厂 — 异步子进程生命周期管理"""

from __future__ import annotations

import ast
import asyncio
import inspect
import json
import logging
import os
import re
import sys
import time
from collections.abc import AsyncGenerator
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path

from config.settings import settings
from core.agent.protocol import (
    FRAME_NODE_EXECUTE,
    FRAME_NODE_REPLY,
    FRAME_RUNTIME_CALL,
    FRAME_RUNTIME_CALL_RESPONSE,
    make_frame,
)
from core.user_paths import current_uid, is_onboard_mode

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent

# 子进程槽位被残留轮次占用时回的错误前缀（与 core/agent/entrypoint.py 一致，
# 用精确前缀匹配，避免把工具输出里恰好含「正忙」的普通错误误判成卡死）
BUSY_MESSAGE_PREFIX = "Agent 正忙（上一轮 execute 尚未结束）"


def _runtime_limit(name: str, default: int) -> int:
    """读取运行时限流配置（每次现读环境变量，改配置后无需重启即生效）。

    非法值回退默认值；返回 0 表示不限制。
    """
    try:
        return max(0, int(os.getenv(name, str(default)) or default))
    except (TypeError, ValueError):
        return default


def _role_from_spec(impl_dir: Path | None, agent_id: str) -> str | None:
    """从规范文档读取 Agent 角色（与 entrypoint 同源），读不到返回 None。

    ## 为什么必须读 MD 而不是猜代码

    entrypoint 真正决定"要不要起 HTTP 服务"时，读的就是这份文档的 ``role:``
    字段（``core/agent/entrypoint.py:62``）。而 factory 原先按 ``agent.py`` 里的
    关键字（"web-service" / "AgentRole.WEB_SERVICE"）猜角色 —— 用户自建的
    Agent 通常把 role 写在 MD、代码里一个相关字面量都没有，于是：

        entrypoint: 起了 HTTP 服务，发了 service_ready
        factory   : 判定"不是 web-service"，从不去等这个事件
        ⇒ _services 永远为空，进程在但界面永远显示"启动中"

    文档检索顺序与 entrypoint 一致：``<impl>/spec.md`` → 各资源根的
    ``agents/definitions/<id>.md``（私有根优先）。
    """
    import re as _re

    candidates: list[Path] = []
    if impl_dir is not None:
        candidates.append(impl_dir / "spec.md")
        # 同根定义目录：<root>/agents/implementations/<id>/ → <root>/agents/definitions/<id>.md
        # 这比全局扫 resource_roots() 更可靠：多用户部署下私有根是按用户隔离的
        # （/root/SB-USER/<uid>），主进程当前用户未必是 Agent 的归属者。
        candidates.append(impl_dir.parent.parent / "definitions" / f"{agent_id}.md")
    from core.resource import paths as _paths

    candidates.extend(
        r / "agents" / "definitions" / f"{agent_id}.md"
        for r in _paths.resource_roots()
    )

    for f in candidates:
        try:
            if not f.is_file():
                continue
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            logger.debug("Cannot read %s", f, exc_info=True)
            continue

        m = _re.search(r"^\s*role\s*:\s*([a-zA-Z_\-]+)", text, _re.MULTILINE)
        if not m:
            m = _re.search(r"[-*]\s*role\s*[:：]\s*([a-zA-Z_\-]+)", text)
        if m:
            return m.group(1).strip().lower().replace("_", "-")
    return None


def _role_from_code(agent_file: Path) -> str | None:
    """从 Agent 类构造里的 ``role=AgentRole.XXX`` 读取角色（内置 Agent 的权威来源）。

    内置 Agent（`interactive_agent`、`city-info-query-agent` 等）不依赖 MD：
    它们在 `__init__` 里自己构造 ``AgentSpec(role=AgentRole.INTERACTIVE)``，
    运行时 ``agent.role`` 就取自这里。

    **只匹配赋值形态**（`role=AgentRole.X` / `role = AgentRole.X`），
    不会把 ``if role == "web-service":`` 这类比较语句误判成声明 ——
    interactive_agent 代码里正好有这句，靠关键字匹配就会把它错认成 Web 服务式。
    """
    try:
        code = agent_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None

    m = re.search(r"role\s*=\s*AgentRole\.([A-Za-z_]+)", code)
    if not m:
        return None
    mapping = {
        "WEB_SERVICE": "web-service",
        "INTERACTIVE": "interactive",
        "TASK": "task",
    }
    return mapping.get(m.group(1).upper())


logger = logging.getLogger("sotaband.core.agent")


@dataclass(eq=False)
class AgentInstanceRecord:
    """路由持有本代记录本身。相同 instance_id 的下一代绝不复用其可变状态。"""

    instance_id: str
    agent_id: str
    role_id: str
    generation: int
    proc: asyncio.subprocess.Process
    impl_path: str
    allowed_http: bool = False
    owner_uid: str = ""
    state: str = "starting"
    output_queue: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(512))
    deliveries: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(64))
    ready_event: asyncio.Event = field(default_factory=asyncio.Event)
    exec_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    reader_task: asyncio.Task | None = None
    stderr_task: asyncio.Task | None = None
    delivery_task: asyncio.Task | None = None
    delivering: dict | None = None
    queued: dict[str, dict] = field(default_factory=dict)
    routes: dict[asyncio.Task, dict] = field(default_factory=dict)
    service_routes: set[asyncio.Task] = field(default_factory=set)
    caller_uids: dict[str, str] = field(default_factory=dict)
    caller_sessions: dict[str, str] = field(default_factory=dict)
    execute_session: str = ""
    chat_entry: bool = False
    subscriptions: set[str] = field(default_factory=set)
    # 每个控制请求有独立的应答通道，绝不与普通事件争抢或共用丢弃策略。
    controls: dict[str, asyncio.Queue] = field(default_factory=dict)
    stderr_tail: str = ""
    error: str = ""
    execute_req: str | None = None
    dropped: int = 0
    graph_node: bool = False
    node_handlers: dict = field(default_factory=dict)

    @property
    def key(self):
        return self.instance_id, self.generation

    def emit(self, event):
        if self.output_queue.full():
            self.output_queue.get_nowait()
            self.dropped += 1
        self.output_queue.put_nowait(event)


class AgentFactory:
    def __init__(self):
        self.owner_loop = None
        self._instances: dict[str, AgentInstanceRecord] = {}
        self._generations: dict[str, int] = {}
        self._lifecycle: dict[str, asyncio.Lock] = {}
        # workbench 的当前代索引。只有安装和摘除当前记录时才更换。
        self._processes = {}
        self._outputs = {}
        self._services = {}
        self._startup_errors = {}
        self._service_probe_tasks = {}
        self._subscribers: dict[str, set[str]] = {}
        self._bus_pending = {}
        self._exec_uid = {}
        self._pong_events = {}
        self._interrupt_tasks = {}
        self._req_seq = 0
        self._delivery_guard = None
        self._rpc_interceptor = None
        self._publish_interceptor = None
        self._tool_handler = None
        self._runtime_handler = None
        self._api_denial_handler = None

    def set_api_denial_handler(self, callback):
        self._api_denial_handler = callback

    def set_rpc_interceptor(self, callback):
        """callback(frame) 可异步，返回 False 或抛出异常拒绝，允许时可补全 run。"""
        self._rpc_interceptor = callback

    def set_publish_interceptor(self, callback):
        """逐目标校验，frame 含可信 from、run 与实际 to。"""
        self._publish_interceptor = callback

    def set_runtime_call_handler(self, callback, *, access=None, resolve_target=None):
        """resolve_target(record, op, params) returns host-bound (service_id, scheme_id).

        All three components are required for execution. Installation is host-only.
        """
        self._runtime_handler = (callback, access, resolve_target) if callback else None

    def set_tool_gateway_handler(self, callback):
        """callback(frame) 返回工具结果字典。未挂接时默认拒绝。"""
        self._tool_handler = callback

    @staticmethod
    async def _invoke(callback, frame):
        result = callback(frame)
        if inspect.isawaitable(result):
            result = await result
        if result is False:
            raise PermissionError("policy denied")
        return result

    def _next_req(self):
        self._req_seq += 1
        return f"main#{self._req_seq}"

    def _current(self, rec):
        return self._instances.get(rec.instance_id) is rec and rec.state in ("starting", "ready")

    def _launch_route(self, rec, coro, frame, *, service=False):
        task = asyncio.create_task(coro)
        if service:
            rec.service_routes.add(task)
        elif rec:
            rec.routes[task] = frame

        def finished(done):
            if service:
                rec.service_routes.discard(done)
            elif rec:
                rec.routes.pop(done, None)
            if not done.cancelled() and (exc := done.exception()):
                logger.error("Agent route failed", exc_info=exc)

        task.add_done_callback(finished)

    async def _drain_stderr(self, rec):
        while chunk := await rec.proc.stderr.read(8192):
            line = chunk.decode(errors="replace")
            rec.stderr_tail = (rec.stderr_tail + line)[-2048:]
            logger.warning("agent_stderr instance=%s generation=%d message=%r",
                           *rec.key, line.rstrip())

    async def _route_reader(self, rec):
        from core.agent.protocol import is_frame

        aid = rec.instance_id
        try:
            while line := await rec.proc.stdout.readline():
                if not self._current(rec):
                    continue
                try:
                    obj = json.loads(line)
                    if not isinstance(obj, dict):
                        continue
                    if is_frame(obj):
                        if obj.get("dir") == "o":
                            await self._route_frame(aid, obj)
                        continue
                    name = obj.get("event")
                    data = obj.get("data") or {}
                    if name == "pong":
                        if pong := self._pong_events.get(aid):
                            pong.set()
                    elif name == "service_ready":
                        self._services[aid] = {"host": "127.0.0.1", "port": data.get("port"),
                                               "apis": data.get("apis", [])}
                    elif name == "error" and rec.state == "starting":
                        rec.error = data.get("message") or "启动失败"
                        rec.ready_event.set()
                    else:
                        rec.emit(obj)
                except (ValueError, TypeError, KeyError, AttributeError):
                    logger.debug("Invalid stdout from %s", rec.key, exc_info=True)
        except (ValueError, OSError) as exc:
            rec.error = str(exc)
        finally:
            if self._current(rec):
                # 通道关闭即失去路由资格。即便只关 stdout 未退出，也不能遗留失控进程。
                if rec.proc.returncode is None:
                    with suppress(ProcessLookupError):
                        rec.proc.kill()
                    await rec.proc.wait()
                self._cleanup_agent_routes(rec)

    def _cleanup_agent_routes(self, rec):
        aid = rec.instance_id
        rec.state = "closed"
        rec.ready_event.set()
        rec.emit(None)
        for queue in rec.controls.values():
            queue.put_nowait({"ok": False, "error": "通信通道已关闭"})
        for task in [*rec.routes, *rec.service_routes]:
            task.cancel()
        for task in (rec.delivery_task, rec.reader_task):
            if task and task is not asyncio.current_task():
                task.cancel()
        for req, (target, fut) in list(self._bus_pending.items()):
            if target is rec:
                self._bus_pending.pop(req, None)
                if not fut.done():
                    fut.set_result({"ok": False, "error": "通信通道已关闭"})
        if self._instances.get(aid) is not rec:
            return
        for ch in list(rec.subscriptions):
            self._unsubscribe(rec, ch)
        for index in (self._instances, self._processes, self._outputs, self._services,
                      self._startup_errors, self._exec_uid, self._interrupt_tasks):
            index.pop(aid, None)
        if pong := self._pong_events.pop(aid, None):
            pong.set()
        self._cancel_service_probe(aid)

    def _unsubscribe(self, rec, ch):
        rec.subscriptions.discard(ch)
        subs = self._subscribers.get(ch)
        if subs is not None:
            subs.discard(rec.instance_id)
            if not subs:
                self._subscribers.pop(ch)

    async def _route_frame(self, src: str, frame: dict):
        rec = self._instances.get(src)
        kind, req = frame.get("type"), frame.get("req")
        if kind in ("platform_call", "workspace_audit") and rec and (rec.graph_node or rec.node_handlers):
            if kind == "platform_call":
                await self._platform_error(rec, req, "V2_BUS_DISABLED")
            return
        if (rec and kind in ("bus_subscribe", "bus_publish", "agent_call")
                and (rec.graph_node or (frame.get("run") or {}).get("req_id") in rec.node_handlers)):
            if kind == "agent_call":
                await self._deliver(src, make_frame("i", "agent_call_response", req=req,
                                                   ok=False, error="V2_BUS_DISABLED"))
            return
        if kind == "agent_ready" and rec and rec.state == "starting" and not rec.error:
            rec.state = "ready"
            rec.ready_event.set()
        elif kind in ("cancel_ack", "run_reset_ack", FRAME_NODE_REPLY) and rec:
            if queue := rec.controls.get(req):
                queue.put_nowait(frame)
        elif kind == "agent_reply":
            entry = self._bus_pending.get(req)
            if entry:
                target, fut = entry
                if target is (rec or self._processes.get(src)) and not fut.done():
                    fut.set_result({"ok": bool(frame.get("ok")), "result": frame.get("result"),
                                    "error": frame.get("error")})
        elif kind in ("bus_subscribe", "bus_unsubscribe") and rec:
            for channel in frame.get("channels") or []:
                ch = str(channel)
                if kind == "bus_subscribe":
                    rec.subscriptions.add(ch)
                    self._subscribers.setdefault(ch, set()).add(src)
                else:
                    self._unsubscribe(rec, ch)
        elif kind == "bus_publish" and rec:
            if len(rec.routes) < 512:
                self._launch_route(rec, self.bus_publish(
                    str(frame.get("channel", "")), frame.get("message"), src,
                    run=frame.get("run"), source=rec), frame)
            else:
                rec.dropped += 1
        elif kind == "agent_call":
            self._launch_route(rec, self._proxy_call(src, frame, rec), frame)
        elif kind == "tool_gateway_call" and rec:
            self._launch_route(rec, self._gateway_call(rec, frame), frame)
        elif kind == FRAME_RUNTIME_CALL and rec:
            # Keep process teardown ownership, without inheriting any Run route.
            if len(rec.service_routes) >= 64:
                await self._deliver(src, make_frame(
                    "i", FRAME_RUNTIME_CALL_RESPONSE, req=req, ok=False, error="BUSY"
                ))
            else:
                self._launch_route(rec, self._runtime_call(rec, frame), frame, service=True)
        elif kind == "platform_call" and rec:
            self._launch_route(rec, self._handle_platform_call(src, frame, rec), frame)
        elif kind == "api_denied" and rec and self._api_denial_handler:
            self._api_denial_handler(rec.agent_id, frame)
        elif kind == "workspace_audit" and not is_onboard_mode():
            self._handle_workspace_audit(frame, src)

    async def _runtime_call(self, rec, frame):
        from core.agent.protocol import validate_runtime_request
        from core.runtime.access_control import Principal

        req = frame.get("req")
        operation = frame.get("operation")
        params = frame.get("params")
        response = make_frame("i", FRAME_RUNTIME_CALL_RESPONSE, req=req, ok=False)
        try:
            if (not self._current(rec) or rec.state != "ready" or rec.proc.returncode is not None
                    or not self._runtime_handler):
                raise PermissionError
            handler, access, resolve = self._runtime_handler
            if access is None or resolve is None:
                raise PermissionError
            validate_runtime_request(req, operation, params)
            service_id, scheme_id = resolve(rec, operation, params)
            principal = Principal(rec.agent_id, rec.instance_id, rec.generation, service_id)
            if not access.authorize_runtime_call(principal, operation, scheme_id).allowed:
                raise PermissionError
            request = {
                "operation": operation, "params": params, "scope": "service",
                "caller_agent_id": rec.agent_id, "caller_instance_id": rec.instance_id,
                "instance_generation": rec.generation, "service_id": service_id,
                "scheme_id": scheme_id, "request_id": self._next_req(),
            }
            async with asyncio.timeout(10):
                result = await self._invoke(handler, request)
            response.update(ok=True, result=result)
        except PermissionError:
            response["error"] = "ACCESS_DENIED"
        except (TypeError, ValueError, KeyError):
            response["error"] = "INVALID_REQUEST"
        except TimeoutError:
            response["error"] = "TIMEOUT"
        except Exception:
            logger.exception("runtime call failed")
            response["error"] = "INTERNAL_ERROR"
        if self._current(rec):
            await self._deliver(rec.instance_id, response)

    def _platform_identity(self, rec, frame):
        """主进程登记的 (用户, 会话, 是否为聊天入口)。RPC 与直接执行不能借用彼此的身份。"""
        if (not rec or not self._current(rec) or rec.state != "ready"
                or rec.proc.returncode is not None or rec.graph_node or rec.node_handlers):
            return None
        run = frame.get("run")
        parent = run.get("req_id") if isinstance(run, dict) else None
        if not isinstance(parent, str) or not parent:
            return None
        if parent in rec.caller_uids:
            uid = rec.caller_uids[parent]
            session = rec.caller_sessions.get(parent)
            if uid and session and parent != rec.execute_req:
                return uid, session, False
        elif parent == rec.execute_req:
            uid = self._exec_uid.get(rec.instance_id)
            if uid and rec.execute_session:
                return uid, rec.execute_session, rec.chat_entry
        return None

    async def _platform_error(self, rec, req, error):
        from core.agent.protocol import FRAME_PLATFORM_CALL_RESPONSE

        if self._current(rec):
            await self._deliver(rec.instance_id, make_frame(
                "i", FRAME_PLATFORM_CALL_RESPONSE, req=req, result={"status": "error", "error": error}))

    def _handle_workspace_audit(self, frame: dict, src: str = ""):
        """按活动轮次归属审计，标注与主进程身份不符的自报字段。"""
        identity = self._platform_identity(self._instances.get(src), frame)
        if not identity or is_onboard_mode():
            return
        bound, session_id, _ = identity
        try:
            from core.chat_control import audit
            claimed = str(frame.get("owner") or "default")
            owner = bound
            forged = ""
            if bound and claimed and claimed != bound:
                forged = f"[身份告警] 帧内 owner={claimed} 与执行身份 {bound} 不符（疑似伪造）"
                print(f"[agent_factory] workspace_audit {forged}")
            audit.record(
                op_id=str(frame.get("op_id") or ""),
                session_id=session_id,
                owner=owner,
                tool=str(frame.get("tool") or ""),
                args=frame.get("args") or {},
                risk=str(frame.get("risk") or "write"),
                status=str(frame.get("status") or ""),
                result=frame.get("result"),
                error="; ".join(x for x in (str(frame.get("error") or ""), forged) if x),
                duration_ms=frame.get("duration_ms"),
                uid=owner,
            )
        except Exception:
            logger.exception("workspace_audit 落库失败")

    async def _handle_platform_call(self, src: str, frame: dict, source=None):
        """把子进程的 platform_call 帧交给 core.chat_control 网关并回执结果。

        身份以主进程登记表（execute 投递时写入的本轮 user_id）为准，由
        网关注入 contextvar，因此对话内的权限边界与手工操作一致。帧内
        user_id 仅作交叉校验：与登记不符即判定伪造并拒绝。异常一律转成
        结构化错误回给子进程，绝不让读循环侧的异常逃逸。
        """
        from core.agent.protocol import FRAME_PLATFORM_CALL_RESPONSE, make_frame
        req = frame.get("req")
        source = source or self._instances.get(src)
        if not source or source.instance_id != src or not self._current(source):
            return
        if is_onboard_mode():
            return await self._platform_error(source, req, "onboard 禁止平台操作")
        if source.graph_node or source.node_handlers:
            return await self._platform_error(source, req, "V2_BUS_DISABLED")
        identity = self._platform_identity(source, frame)
        if not identity:
            return await self._platform_error(source, req, "缺少有效的执行轮次身份")
        bound, session_id, chat_entry = identity
        try:
            from core.chat_control import gateway
            claimed = str(frame.get("user_id") or "").strip()
            # 身份交叉校验与下面计算 owner 的规则对普通 platform_call 与 cancel_op 完全一致
            if bound and claimed and claimed not in gateway.PLACEHOLDER_IDENTITIES and claimed != bound:
                print(f"[agent_factory] platform_call 身份伪造: {src} 自报 uid={claimed}，"
                      f"实际执行 uid={bound}，已拒绝")
                result = {"status": "error", "tool": frame.get("tool"),
                          "error": "平台调用身份与当前执行轮次不符，已拒绝"}
            else:
                owner = bound
                if frame.get("action") == "cancel_op":
                    # 会话内取消待办时联动取消网关 pending 单：owner 用上一步校验后的执行身份，
                    # gateway.cancel_op 内部再核 op.owner，跨用户取消会被网关拒绝。
                    op_id = str(frame.get("op_id") or "")
                    result = (gateway.cancel_op(op_id, owner=owner) if op_id
                              else {"status": "error", "error": "缺少 op_id"})
                else:
                    result = await gateway.platform_call(
                        str(frame.get("tool", "")), frame.get("args") or {},
                        owner=owner,
                        session_id=session_id,
                        allow_pre_confirmed=chat_entry and frame.get("tool") == "run_tool",
                    )
        except Exception as e:
            logger.debug("platform_call failed", exc_info=True)
            result = {"status": "error", "tool": frame.get("tool"),
                      "error": f"网关异常: {type(e).__name__}: {e}"}
        if self._platform_identity(source, frame) != identity:
            return
        await self._deliver(src, make_frame(
            "i", FRAME_PLATFORM_CALL_RESPONSE, req=req, result=result))

    async def _deliver(self, agent_id: str, frame: dict) -> bool:
        proc = self._processes.get(agent_id)
        if proc is None or proc.returncode is not None or proc.stdin is None:
            return False
        try:
            proc.stdin.write((json.dumps(frame, ensure_ascii=False) + "\n").encode())
            await proc.stdin.drain()
            return True
        except (OSError, ValueError, RuntimeError):
            return False

    def set_delivery_guard(self, guard):
        self._delivery_guard = guard

    async def _deliver_messages(self, rec):
        """每个消费者最多一笔写入在途，背压只影响其自身的有界通知队列。"""
        while self._current(rec):
            frame = await rec.deliveries.get()
            rec.delivering = frame
            try:
                if self._delivery_guard and not self._delivery_guard(rec, frame):
                    continue
                if not await self._deliver(rec.instance_id, frame):
                    return
            finally:
                rec.delivering = None
                rec.deliveries.task_done()

    def _envelope(self, src, run, source, req):
        env = dict(run or {})
        if source:
            env = {k:env[k] for k in ("run_id","req_id") if k in env}
            env["instance_generation"] = source.generation
            env["parent_call_id"] = env.get("req_id")
        env.update(caller_agent_id=source.agent_id if source else src,
                   caller_instance_id=src, role_id=source.role_id if source else "",
                   req_id=req, request_id=req)
        return env

    async def _gateway_call(self, rec, frame):
        req = frame.get("req")
        try:
            run = frame.get("run") or {}
            handler = rec.node_handlers.get(run.get("req_id"))
            if not rec.graph_node and run.get("execution_profile") != "v2_graph":
                handler = self._tool_handler
            if not handler:
                raise PermissionError("ToolGateway 未挂载或激活已结束")
            env = self._envelope(rec.instance_id, frame.get("run"), rec, self._next_req())
            step = frame.get("operation_id")
            if step is not None and (not isinstance(step, str) or not 1 <= len(step) <= 128):
                raise ValueError("invalid operation_id")
            env["operation_id"] = step
            request = make_frame(
                "o",
                "tool_gateway_call",
                req=env["req_id"],
                run=env,
                tool_id=frame.get("tool_id"),
                params=frame.get("params") or {},
            )
            request["from"] = rec.agent_id
            if "entry_port" in frame:
                request["entry_port"] = frame["entry_port"]
            result = await self._invoke(handler, request)
            reply = {"ok": True, "result": result}
        except Exception as exc:
            logger.debug("Tool gateway failed", exc_info=True)
            reply = {"ok": False, "error": str(exc)}
        if self._current(rec):
            await self._deliver(
                rec.instance_id, make_frame("i", "tool_gateway_response", req, **reply)
            )

    async def _proxy_call(self, src: str, frame: dict, source=None):
        to = str(frame.get("to", ""))
        if not source or not self._current(source):
            return
        if to == src:
            result = {"ok": False, "error": "不能调用自身"}
        else:
            identity = self._platform_identity(source, frame)
            uid = identity[0] if identity else source.owner_uid
            result = await self.call_agent(src, to, frame.get("method"), frame.get("params"),
                                           frame.get("timeout") or 60, uid,
                                           run=frame.get("run"), source=source)
            payload = result.get("result")
            if identity and identity[2] and isinstance(payload, dict) and "pending_op_id" in payload:
                from core.chat_control import gateway

                pending = gateway.pending_op(identity[1], owner=identity[0])
                if (self._platform_identity(source, frame) == identity and pending
                        and pending["op_id"] == payload["pending_op_id"]):
                    result = {"ok": True, "confirm": pending}
                else:
                    result = {"ok": False, "error": "委派操作的确认已失效"}
        if self._current(source):
            await self._deliver(src, make_frame("i", "agent_call_response", frame.get("req"), **result))

    async def call_agent(self, from_agent: str, to: str, method: str,
                         params: dict | None = None, timeout: float | None = 60,
                         caller_uid: str | None = None, *, run=None, source=None) -> dict:
        # Only the host's Run entry is cancelled by the Run deadline monitor.
        if timeout is None and not (
            self._rpc_interceptor is not None
            and source is None
            and from_agent == "host"
            and method == "run"
            and run and run.get("run_id")
        ):
            return {"ok": False, "error": "RPC 调用必须设置超时"}
        if not self.is_running(to):
            return {"ok": False, "error": f"目标 Agent '{to}' 未运行"}
        target = self._instances.get(to) or self._processes[to]
        # 宿主分配线上的唯一请求号，两个实例可同时使用相同的子进程本地序号。
        req = self._next_req()
        env = self._envelope(from_agent, run, source, req)
        if not source and run and run.get("req_id"):
            env["req_id"] = run["req_id"]
        fwd = make_frame("i", "agent_call", req=req, method=method, params=dict(params or {}),
                         user_id=current_uid() if is_onboard_mode() else caller_uid,
                         run=env, to=to)
        fwd["from"] = env["caller_agent_id"]
        parent_identity = self._platform_identity(source, {"run": run})
        session_id = parent_identity[1] if parent_identity else f"rpc:{from_agent}"
        if parent_identity:
            fwd["context"] = {"session_id": session_id}
        fut = asyncio.get_running_loop().create_future()
        self._bus_pending[req] = target, fut
        waiting = {"run": env}
        if isinstance(target, AgentInstanceRecord):
            target.queued[req] = waiting
        dispatched = False
        try:
            limit = None if timeout is None else min(max(float(timeout), 0.01), 300.0)
            async with asyncio.timeout(limit):
                if self._rpc_interceptor:
                    await self._invoke(self._rpc_interceptor, fwd)
                if fut.done():
                    return fut.result()
                if waiting.get("cancelled"):
                    return {"ok": False, "error": "cancelled"}
                if source and not self._current(source):
                    return {"ok": False, "error": "调用方已退出"}
                if isinstance(target, AgentInstanceRecord):
                    if not self._current(target):
                        return {"ok": False, "error": "目标已退出"}
                    target.queued.pop(req, None)
                    if env["req_id"] in target.caller_uids or env["req_id"] == target.execute_req:
                        return {"ok": False, "error": "重复的执行请求"}
                    if parent_identity and self._platform_identity(source, {"run": run}) != parent_identity:
                        return {"ok": False, "error": "调用轮次已失效"}
                    if fwd["user_id"] and (not source or parent_identity):
                        target.caller_uids[env["req_id"]] = str(fwd["user_id"])
                        target.caller_sessions[env["req_id"]] = session_id
                dispatched = True
                if not await self._deliver(to, fwd):
                    return {"ok": False, "error": f"目标 Agent '{to}' 通道不可用"}
                return await fut
        except (TimeoutError, asyncio.CancelledError) as exc:
            # 转发任务被上游取消时，用宿主分配的下游请求号继续撤销，不能只丢 Future。
            if dispatched and isinstance(target, AgentInstanceRecord) and self._current(target):
                cancel = self.cancel_scope(to, req_id=env["req_id"], expected=target)
                if isinstance(exc, TimeoutError):
                    self._launch_route(target, cancel, {})
                else:
                    await cancel
            if isinstance(exc, asyncio.CancelledError):
                raise
            return {"ok": False, "error": f"调用 {to} 超时"}
        except Exception as exc:
            logger.debug("RPC failed", exc_info=True)
            return {"ok": False, "error": str(exc)}
        finally:
            if isinstance(target, AgentInstanceRecord):
                target.queued.pop(req, None)
                if dispatched:
                    target.caller_uids.pop(env["req_id"], None)
                    target.caller_sessions.pop(env["req_id"], None)
            self._bus_pending.pop(req, None)

    async def bus_publish(self, channel: str, message: dict | None = None,
                          src: str = "main", can_deliver=None, *, run=None, source=None) -> dict:
        """delivered 指进入目标队列。通知为尽力而为，满队列直接报告 failed。"""
        delivered, failed = [], []
        targets = [(aid, self._instances.get(aid)) for aid in self._subscribers.get(channel, ())]
        for aid, rec in targets:
            if source and aid == src:
                continue
            if can_deliver and not await can_deliver(aid):
                continue
            req = self._next_req()
            env = self._envelope(src, run, source, req)
            if not source and run and run.get("req_id"):
                env["req_id"] = run["req_id"]
            frame = make_frame("i", "bus_message", req=req, channel=channel, to=aid,
                               message=message or {}, run=env)
            frame["from"] = env["caller_agent_id"]
            waiting = {"run": env}
            if rec:
                rec.queued[req] = waiting
            try:
                if self._publish_interceptor:
                    await self._invoke(self._publish_interceptor, frame)
                if source and not self._current(source):
                    break
                if waiting.get("cancelled"):
                    ok = False
                elif rec is None:
                    ok = await self._deliver(aid, frame)
                elif self._current(rec) and channel in rec.subscriptions:
                    rec.deliveries.put_nowait(frame)
                    ok = True
                else:
                    ok = False
            except asyncio.QueueFull:
                rec.dropped += 1
                ok = False
            except Exception:
                logger.warning("publish rejected: %s -> %s", src, aid, exc_info=True)
                ok = False
            finally:
                if rec:
                    rec.queued.pop(req, None)
            (delivered if ok else failed).append(aid)
        return {"channel": channel, "delivered": delivered, "failed": failed}

    async def execute_node(self, instance_id, *, run, entry_port, params, exit_ports,
                           tool_handler=None, expected=None):
        """Use a dedicated request channel. Regular output_queue is deliberately lossy."""
        from core.run.models import now_ms

        rec = self._instances.get(instance_id)
        if not rec or rec.state != "ready" or (expected and expected is not rec):
            raise RuntimeError("AGENT_NOT_READY")
        budget = (run["deadline_ms"] - now_ms()) / 1000
        if budget <= 0:
            raise TimeoutError("DEADLINE")
        fields = {
            "params": params, "exit_ports": list(exit_ports),
            "run": {**run, "execution_profile": "v2_graph"},
            "context": {"user_id": current_uid(), "instance_id": instance_id,
                        "entry_port": entry_port, "session_id": run["run_id"]},
        }
        async with asyncio.timeout(budget), rec.exec_lock:
            if not self._current(rec):
                raise RuntimeError("AGENT_NOT_READY")
            reply = await self._control(rec, FRAME_NODE_EXECUTE, budget, fields,
                                        node_handler=tool_handler)
            if not reply.get("ok"):
                raise RuntimeError(reply.get("error") or "NODE_FAILED")
            return reply["port_outputs"]

    async def stop_graph_node(self, instance_id):
        # Graph IDs are unique per Run and never re-used after the scheduler drains.
        rec = self._instances.get(instance_id)
        if rec and not rec.graph_node:
            raise RuntimeError("NOT_GRAPH_NODE")
        await self.stop(instance_id, graceful_timeout=1, expected=rec)
        if instance_id not in self._instances:
            self._generations.pop(instance_id, None)
            self._lifecycle.pop(instance_id, None)

    async def _control(self, rec, kind, timeout, fields, on_ack=None, *, node_handler=None):
        req = self._next_req()
        queue = rec.controls[req] = asyncio.Queue()
        if kind == FRAME_NODE_EXECUTE:
            fields["run"]["req_id"] = req
            rec.node_handlers[req] = node_handler
        try:
            async with asyncio.timeout(timeout):
                if not await self._deliver(rec.instance_id, make_frame("i", kind, req, **fields)):
                    return {"ok": False, "error": "通信通道不可用"}
                while True:
                    reply = await queue.get()
                    if on_ack and reply.get("stage") == "accepted":
                        on_ack(reply)
                    if reply.get("stage") != "accepted":
                        return reply
        finally:
            rec.controls.pop(req, None)
            rec.node_handlers.pop(req, None)

    async def cancel_scope(self, agent_id, *, run_id=None, req_id=None, timeout=10,
                           on_ack=None, expected=None):
        """缺省范围为本实例全部工作。超时抛 TimeoutError，绝不合成 stopped。"""
        rec = self._instances.get(agent_id)
        if not rec or (expected and expected is not rec) or not self._current(rec):
            return {"ok": False, "error": "目标已退出"}

        def matches(frame):
            env = frame.get("run") or {}
            return ((not run_id or env.get("run_id") == run_id)
                    and (not req_id or env.get("req_id") == req_id))

        # 先撤掉尚未交给子进程的普通通知以及该实例发起的在途路由。
        if rec.delivering and matches(rec.delivering):
            # 可能正在等待慢消费者的 drain。已写入管道的帧排在 cancel 之前。
            rec.delivery_task.cancel()
            rec.delivery_task = asyncio.create_task(self._deliver_messages(rec))
        for queued in rec.queued.values():
            if matches(queued):
                queued["cancelled"] = True
        for _ in range(rec.deliveries.qsize()):
            frame = rec.deliveries.get_nowait()
            rec.deliveries.task_done()
            if not matches(frame):
                rec.deliveries.put_nowait(frame)
        routes = [task for task, frame in rec.routes.items()
                  if frame and matches(frame) and task is not asyncio.current_task()]
        for task in routes:
            if not task.cancelling():
                task.cancel()
        fields = {"scope": "run" if run_id else "request" if req_id else "all",
                  "run_id": run_id, "req_id": req_id}
        async with asyncio.timeout(timeout):
            reply = await self._control(rec, "cancel_scope", timeout, fields, on_ack)
            if routes:
                await asyncio.wait(routes)
                for task in routes:
                    if not task.cancelled() and (exc := task.exception()):
                        raise exc
            if on_ack and reply.get("stage") == "stopped":
                on_ack(reply)
            return reply

    async def run_reset(self, agent_id, run_id, timeout=10, *, on_ack=None):
        rec = self._instances[agent_id]
        if not run_id:
            raise ValueError("run_id 不能为空")
        try:
            cancelled = await self.cancel_scope(
                agent_id, run_id=run_id, timeout=timeout, on_ack=on_ack
            )
            if cancelled.get("stage") != "stopped" or not self._current(rec):
                return {"ok": False, "error": "任务未停止或实例已更换"}
            result = await self._control(rec, "run_reset", timeout, {"run_id": run_id})
            if result.get("ok") is True:
                return result
        except TimeoutError:
            result = {"ok": False, "error": "run_reset 超时"}
        if self._current(rec):
            if is_onboard_mode():
                await self.stop(agent_id, graceful_timeout=1, expected=rec)
            else:
                await self.restart(agent_id, graceful_timeout=1, expected=rec)
        return result

    def bus_status(self) -> dict:
        """订阅表快照（调试/可观测用）。"""
        return {"channels": {c: sorted(s) for c, s in self._subscribers.items()},
                "pending": len(self._bus_pending)}

    @staticmethod
    def _resolve_impl_path(agent_id: str) -> str | None:
        """在「私有 + 共享 + 内置」资源根中定位 Agent 实现目录（相对 PROJECT_ROOT 的路径）。

        返回第一个含 agent.py 的实现目录；均不存在时返回 None。
        """
        from core.resource import paths as _paths

        for root in _paths.resource_roots():
            impl_dir = root / "agents" / "implementations" / agent_id
            if (impl_dir / "agent.py").exists():
                try:
                    return str(impl_dir.relative_to(PROJECT_ROOT))
                except ValueError:
                    # 私有根在项目之外时，返回绝对路径
                    return str(impl_dir)
        return None

    @staticmethod
    def _agent_owner_uid(agent_id: str) -> str:
        """Agent 的产物归属用户：注册条目 owner，查不到归系统用户。

        Agent 子进程常驻后会被多个用户复用，启动时注入的 env 不能取「谁点的
        启动」——否则第一个启动者（可能是超管 0）会成为所有用户的产物目录。
        注册 owner 是稳定语义：公共 Agent 一律 100，用户私有 Agent 是其创建者。
        """
        if is_onboard_mode():
            return current_uid()
        from core.user_paths import SYSTEM_UID

        try:
            from core.resource.registry.agent_registry import AgentRegistry

            for entry in AgentRegistry()._read():
                if entry.get("id") == agent_id:
                    return str(entry.get("owner") or SYSTEM_UID)
        except Exception:
            logger.debug("Agent owner resolution failed", exc_info=True)
        return SYSTEM_UID

    async def start(self, agent_id: str, impl_path: str | None = None, *,
                    instance_id: str | None = None, role_id: str = "",
                    ready_timeout: float = 30, allowed_http: bool = False, graph_node=False) -> dict:
        loop = asyncio.get_running_loop()
        if self._instances and self.owner_loop is not loop:
            raise RuntimeError("Agent 生命周期必须在宿主事件循环内执行")
        self.owner_loop = loop
        aid = instance_id or agent_id
        async with self._lifecycle.setdefault(aid, asyncio.Lock()):
            return await self._start(agent_id, impl_path, aid, role_id, ready_timeout, allowed_http, graph_node)

    async def _start(self, agent_id, impl_path, aid, role_id, ready_timeout, allowed_http, graph_node=False):
        result = {"agent_id": agent_id, "instance_id": aid, "status": "failed", "running": False}
        if rec := self._instances.get(aid):
            if self.is_running(aid):
                if rec.agent_id != agent_id or rec.role_id != role_id or rec.graph_node != graph_node:
                    return {**result, "error": "instance_id 已被占用"}
                return {
                    **result,
                    "status": "already_running",
                    "running": True,
                    "generation": rec.generation,
                }
            await self._stop(aid, 1)

        runtime = settings.runtime
        approved_hash = None
        if not impl_path:
            impl_path = self._resolve_impl_path(agent_id)
        if is_onboard_mode():
            if (
                not re.fullmatch(r"[A-Za-z0-9_-]+", agent_id)
                or not impl_path
                or agent_id in ("interactive_agent", "interactive-agent")
            ):
                return {**result, "error": "无头模式未提供该 Agent 实现"}
            path = (PROJECT_ROOT / impl_path / "agent.py").resolve()
            if not path.is_relative_to(runtime.release_root) or not path.is_file():
                return {**result, "error": "Agent 代码不在发布根目录内或不存在"}
        else:
            impl_path = impl_path or f"resources/agents/implementations/{agent_id}"
            path = PROJECT_ROOT / impl_path / "agent.py"
            if not path.exists():
                if graph_node or not runtime.allow_auto_rebuild or not await self._try_rebuild(agent_id):
                    return {**result, "error": f"Agent 代码不存在: {path}"}
                impl_path = self._resolve_impl_path(agent_id) or impl_path
                path = PROJECT_ROOT / impl_path / "agent.py"
            from core.resource.registry.agent_registry import AgentRegistry

            entry = await AgentRegistry().get(agent_id)
            from core.resource.legacy_governance import MigrationRequired, execution_meta

            try:
                governance = execution_meta("agent", agent_id, entry).model_dump()
            except MigrationRequired as exc:
                return {**result, "error": str(exc)}
            code = path.read_bytes().decode("utf8")
            if governance.get("trust_level") == "trusted_boundary":
                import hashlib

                from core.security.trusted_boundary import scan_registered

                scan = scan_registered(code, agent_id, governance, resource_kind="agent")
                if not scan.ok:
                    return {**result, "error": "; ".join(scan.errors)}
                approved_hash = hashlib.sha256(code.encode("utf8")).hexdigest()
            issues = [] if approved_hash else self._check_agent_code(code, handwritten=graph_node)
            if issues and not graph_node and runtime.allow_auto_rebuild:
                fixed = self._auto_fix_code(code)
                if fixed != code:
                    path.write_text(fixed, encoding="utf-8")
                    issues = self._check_agent_code(fixed)
            if issues:
                return {**result, "error": f"Agent 代码错误: {'; '.join(issues)}"}

        from core.user_paths import runtime_env, user_home

        owner = current_uid() if graph_node else self._agent_owner_uid(agent_id)
        home = user_home(owner)
        home.mkdir(parents=True, exist_ok=True)
        env = {
            **os.environ,
            **runtime_env(
                {
                    "SOTABAND_AGENT_ID": agent_id,
                    "SOTABAND_OWNER_UID": owner,
                    "SOTABAND_USER_HOME": str(home),
                    "SOTABAND_USER_ID": owner,
                }
            ),
        }
        if graph_node:
            env["SOTABAND_GRAPH_NODE"] = "1"
        env.pop("SOTABAND_AGENT_HASH", None)
        if approved_hash:
            env["SOTABAND_AGENT_HASH"] = approved_hash
        if is_onboard_mode():
            from core.resource.governance import active_release

            release = active_release()
            if release:
                if agent_id not in release.agents or path != release.code_path("agent", agent_id):
                    return {**result, "error": "Agent 不在发布白名单"}
                env["SOTABAND_RESOURCE_SCOPE"] = json.dumps(release.scope)
                env["SOTABAND_API_PERMISSIONS"] = json.dumps(release.api_ids(agent_id))
                service = next((s for s in release.services if s.agent_id == agent_id), None)
                allowed_http = bool(service and service.allowed_http and allowed_http
                                    and release.agents[agent_id].allowed_http)
                env["SOTABAND_AGENT_HASH"] = release.hashes["agent", agent_id]
                env["SOTABAND_AGENT_META"] = release.agents[agent_id].model_dump_json()
            env.pop("SOTABAND_OPS_TOKEN", None)
            env.pop("SOTABAND_ONBOARD_CONFIG", None)
        args = [
            sys.executable,
            str(PROJECT_ROOT / "core/agent/entrypoint.py"),
            "--agent-id",
            agent_id,
            "--impl-path",
            str(path.parent),
        ]
        if allowed_http is True and runtime.allow_agent_http:
            args.append("--allowed-http")
        try:
            proc = await asyncio.create_subprocess_exec(
                *args, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, cwd=str(home), env=env, limit=8 * 1024 * 1024)
        except OSError as exc:
            return {**result, "error": str(exc)}

        gen = self._generations[aid] = self._generations.get(aid, 0) + 1
        rec = AgentInstanceRecord(aid, agent_id, role_id, gen, proc, str(impl_path), allowed_http, owner)
        self.owner_loop = asyncio.get_running_loop()
        rec.graph_node = graph_node
        self._instances[aid] = rec
        self._processes[aid] = proc
        self._outputs[aid] = rec.output_queue
        rec.reader_task = asyncio.create_task(self._route_reader(rec))
        rec.stderr_task = asyncio.create_task(self._drain_stderr(rec))
        rec.delivery_task = asyncio.create_task(self._deliver_messages(rec))
        result["generation"] = gen
        try:
            await asyncio.wait_for(rec.ready_event.wait(), ready_timeout)
        except TimeoutError:
            rec.error = f"等待 agent_ready 超时 ({ready_timeout}s)"
        except asyncio.CancelledError:
            await self._stop(aid, 1)
            raise
        if rec.error or rec.state != "ready" or proc.returncode is not None:
            await self._stop(aid, 1)
            return {**result, "error": rec.error or rec.stderr_tail or "agent_ready 前进程已退出"}
        result.update(status="started", running=True)
        if aid in self._services:
            result["service"] = self._services[aid]
        return result

    def _is_web_service(self, agent_id: str, impl_path: str | None = None) -> bool:
        """判断该 Agent 是否为 web-service 类型。

        判定必须与 entrypoint **同源**：先读规范文档的 ``role:``（见
        :func:`_role_from_spec`），读不到才退回"代码里有没有关键字"的老办法。
        否则用户自建 Agent（role 只在 MD 里）会被判成非 web-service，factory
        就不去等 ``service_ready``，界面会永远停在"启动中"。
        """
        try:
            if impl_path is None:
                impl_path = self._resolve_impl_path(agent_id) or f"resources/agents/implementations/{agent_id}"
            impl_dir = PROJECT_ROOT / impl_path
            agent_file = impl_dir / "agent.py"

            # 1) 规范文档（用户自建 Agent 的权威来源，与 entrypoint 一致）
            role = _role_from_spec(impl_dir, agent_id)
            # 2) 构造函数里的 role=AgentRole.XXX（内置 Agent 的权威来源）
            if role is None:
                role = _role_from_code(agent_file)
            if role is not None:
                return role == "web-service"

            # 3) 兜底：既没有规范文档也没有显式 role 时，才按关键字猜
            if not agent_file.exists():
                return False
            code = agent_file.read_text(encoding="utf-8")
            return "AgentRole.WEB_SERVICE" in code or "web-service" in code or "web_service" in code
        except (OSError, ValueError):
            return False

    async def _wait_service_ready(self, agent_id: str, timeout: float = 15.0) -> dict | None:
        """限时轮询 ``service_ready``，返回服务信息；超时 / 进程退出返回 None。

        ## 为什么必须轮询而不是"读一次"

        web-service Agent 的 ``on_start`` 里常要 import torch、加载 RKNN/ONNX
        模型，``service_ready`` 往往 3~15s 才上报。旧实现只等 2s+1s 就判空，
        于是 ``_services`` 永远为空 —— 表现为「进程已经起来了，界面却一直显示
        未运行」，刷新页面也没用（后端从未记录过）。这段逻辑此前在
        ``f7ee390`` 上修过，但没合入 main，属于合并丢失。

        ## 契约（改这里前务必读）

        - **非 service_ready 事件按原顺序回队**：它们是 execute_stream 的输入，
          吞掉会表现为"每一步输入都要等很久"或消息丢失；
        - ``error`` 事件记入 ``_startup_errors``，由 ``start()`` 带回响应；
        - ``host`` 一律收敛为回环地址 —— 子进程自报的 host 不可信，否则
          ``/test-api`` 的代理会变成任意 host:port 的 SSRF；
        - 收到 ``None`` 哨兵（EOF）或进程已退出立即返回，不空等。
        """
        if agent_id in self._services:
            return self._services[agent_id]

        q = self._outputs.get(agent_id)
        if q is None:
            return None

        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, timeout)
        buffered: list = []
        try:
            while True:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    return None
                try:
                    ev = await asyncio.wait_for(q.get(), timeout=min(remaining, 1.0))
                except TimeoutError:
                    proc = self._processes.get(agent_id)
                    if proc is not None and proc.returncode is not None:
                        return None          # 进程已退出，再等也没有事件了
                    continue

                if ev is None:               # EOF 哨兵
                    return None

                name = ev.get("event")
                if name == "service_ready":
                    data = ev.get("data") or {}
                    svc = {
                        "host": "127.0.0.1",
                        "port": data.get("port"),
                        "apis": data.get("apis", []),
                    }
                    self._services[agent_id] = svc
                    return svc

                if name == "error":
                    message = str((ev.get("data") or {}).get("message") or "").strip()
                    if message:
                        self._startup_errors[agent_id] = message

                buffered.append(ev)
        except asyncio.CancelledError:
            raise
        except (ValueError, TypeError, AttributeError):
            return None
        finally:
            # 无论正常返回、超时还是取消，都要把读过的事件放回去
            for item in buffered:
                q.put_nowait(item)

    def _cancel_service_probe(self, agent_id: str) -> None:
        """取消该 Agent 的后台补探任务（stop / 重启 / 进程退出时调用）。"""
        task = self._service_probe_tasks.pop(agent_id, None)
        if task is not None and not task.done():
            task.cancel()

    def is_process_alive(self, agent_id: str) -> bool:
        """子进程是否仍在运行。

        用于区分「启动中」与「未运行」：web-service Agent 起来但还没上报
        service_ready 时，进程在、服务未就绪 —— 界面应显示"启动中"。
        """
        proc = self._processes.get(agent_id)
        return proc is not None and proc.returncode is None

    def get_service(self, agent_id: str) -> dict | None:
        """返回 web-service Agent 的 HTTP 服务信息（未启动或非 web-service 时为 None）。"""
        return self._services.get(agent_id)

    @staticmethod
    def _check_agent_code(code: str, *, handwritten=False) -> list[str]:
        """启动前验证 agent 代码的常见错误"""
        issues = []
        # 错误的 import
        if re.search(r'from base_agent import|import base_agent', code):
            issues.append("错误的导入: 应使用 'from core.agent.base import BaseAgent, AgentContext'")
        # 缺失必需的 import
        if not handwritten and 'from pathlib import Path' not in code:
            issues.append("缺少 'from pathlib import Path'")
        if not handwritten and 'import json' not in code:
            issues.append("缺少 'import json'")
        if not handwritten and 'import sys' not in code:
            issues.append("缺少 'import sys'")
        # 错误的方法调用
        if 'ctx.get_input(' in code:
            issues.append("不存在的方法 ctx.get_input()，应用 kwargs.get()")
        # ctx.session / ctx.metadata_id 不存在
        if 'ctx.session[' in code or 'ctx.session.' in code:
            issues.append("不存在的属性 ctx.session，多轮状态应存储在 self._state 中")
        if 'ctx.metadata_id' in code:
            issues.append("不存在的属性 ctx.metadata_id，应为 ctx.session_id")
        # __import__ hack
        if "__import__" in code and 'importlib' not in code:
            issues.append("不应使用 __import__()，应使用 import 语句")
        # 语法错误
        try:
            ast.parse(code)
        except SyntaxError:
            issues.append("Python 语法错误")
        return issues

    @staticmethod
    def _auto_fix_code(code: str) -> str:
        """自动修复常见的 agent 代码问题"""
        if is_onboard_mode() or not settings.runtime.allow_auto_rebuild:
            return code
        fixed = code

        # 修复错误的 import
        fixed = re.sub(r'^from base_agent import.*$', 'from core.agent.base import BaseAgent, AgentContext', fixed, flags=re.MULTILINE)
        fixed = re.sub(r'^import base_agent.*$', 'from core.agent.base import BaseAgent, AgentContext', fixed, flags=re.MULTILINE)

        # 修复 ctx.get_input
        fixed = fixed.replace('ctx.get_input(', 'kwargs.get(')

        # 修复 ctx.session → self._state（应使用实例变量存储多轮状态）
        fixed = fixed.replace('ctx.session[', 'self._state[')
        fixed = fixed.replace('ctx.session.', 'self._state.')
        # 修复 ctx.metadata_id → ctx.session_id
        fixed = fixed.replace('ctx.metadata_id', 'ctx.session_id')

        # 修复 __import__ hack
        fixed = re.sub(r"__import__\('sys'\)\.executable", 'sys.executable', fixed)
        fixed = re.sub(r'__import__\("sys"\)\.executable', 'sys.executable', fixed)

        # 确保标准导入存在（在 docstring 之后插入）
        required_imports = [
            'import json',
            'import os',
            'import subprocess',
            'import sys',
            'import tempfile',
            'from pathlib import Path',
            'from typing import AsyncGenerator',
        ]
        for imp in required_imports:
            if imp not in fixed:
                # 在第一个 import 行之前插入
                lines = fixed.split('\n')
                inserted = False
                new_lines = []
                for i, line in enumerate(lines):
                    new_lines.append(line)
                    if (not inserted and line.startswith(("import ", "from "))
                            and i + 1 < len(lines)
                            and not lines[i + 1].startswith(("import ", "from "))):
                        new_lines.append(imp)
                        inserted = True
                if not inserted:
                    # 没有导入 → 在 docstring 后插入
                    new_lines = []
                    for line in lines:
                        new_lines.append(line)
                        if line.strip().startswith('"""') and not inserted:
                            new_lines.append('')
                            new_lines.append(imp)
                            inserted = True
                fixed = '\n'.join(new_lines)

        return fixed

    async def _try_rebuild(self, agent_id: str) -> bool:
        """尝试从 MD 规范文档重新生成 agent 代码，返回是否成功"""
        if is_onboard_mode() or not settings.runtime.allow_auto_rebuild:
            return False
        # 在内置 + 私有资源根中查找规范文档
        from core.resource import paths as _paths

        spec_file = None
        for root in _paths.resource_roots():
            cand = root / "agents" / "definitions" / f"{agent_id}.md"
            if cand.exists():
                spec_file = cand
                break
        if spec_file is None:
            return False

        try:
            from core.resource.builder.agent_builder import AgentCodeBuilder
            builder = AgentCodeBuilder()
            spec = {"id": agent_id, "raw_md": spec_file.read_text(encoding='utf-8')}
            if not await builder.validate_spec(spec):
                return False

            code = await builder.build(spec)
            # 重建的代码写入「私有」实现目录（与新建资源策略一致）
            from core.resource import paths as _paths

            impl_dir = _paths.ensure_private_dirs("agents") / "implementations" / agent_id
            impl_dir.mkdir(parents=True, exist_ok=True)
            (impl_dir / "agent.py").write_text(code, encoding='utf-8')
            (impl_dir / "spec.md").write_text(spec_file.read_text(encoding='utf-8'), encoding='utf-8')
            return True
        except Exception:
            logger.exception("Agent rebuild failed")
            return False

    async def stop(self, agent_id: str, graceful_timeout: float = 20, *, expected=None) -> dict:
        async with self._lifecycle.setdefault(agent_id, asyncio.Lock()):
            if expected is not None and expected is not self._instances.get(agent_id):
                return {"agent_id":agent_id,"status":"superseded"}
            return await self._stop(agent_id, graceful_timeout)

    async def _stop(self, agent_id, graceful_timeout):
        rec = self._instances.get(agent_id)
        if not rec:
            return {"agent_id": agent_id, "status": "not_running"}
        rec.state = "stopping"
        proc = rec.proc
        try:
            if proc.returncode is None:
                # 关闭 stdin 会冲刷 stop。不可在满管道上无限等待 drain。
                with suppress(OSError, RuntimeError):
                    proc.stdin.write(b'{"action":"stop"}\n')
                    proc.stdin.close()
                try:
                    await asyncio.wait_for(proc.wait(), graceful_timeout)
                except TimeoutError:
                    with suppress(ProcessLookupError):
                        proc.terminate()
                    try:
                        await asyncio.wait_for(proc.wait(), 5)
                    except TimeoutError:
                        with suppress(ProcessLookupError):
                            proc.kill()
                        await proc.wait()
        finally:
            if proc.returncode is None:
                with suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()
            routes = [t for t in (*rec.routes, *rec.service_routes) if t is not asyncio.current_task()]
            self._cleanup_agent_routes(rec)
            if routes:
                await asyncio.gather(*routes, return_exceptions=True)
            rec.stderr_task.cancel()
            await asyncio.gather(rec.reader_task, rec.stderr_task, rec.delivery_task,
                                 return_exceptions=True)
        return {"agent_id": rec.agent_id, "instance_id": agent_id,
                "generation": rec.generation, "status": "stopped"}

    async def restart(self, agent_id: str, graceful_timeout: float = 20, *, expected=None) -> dict:
        async with self._lifecycle.setdefault(agent_id, asyncio.Lock()):
            rec = self._instances.get(agent_id)
            if expected is not None and rec is not expected:
                return {"agent_id": agent_id, "status": "superseded"}
            if rec is None:
                return await self._start(agent_id, None, agent_id, "", 30, False)
            await self._stop(agent_id, graceful_timeout)
            result = await self._start(rec.agent_id, rec.impl_path, agent_id, rec.role_id,
                                       30, rec.allowed_http)
            if result["status"] == "failed" and not is_onboard_mode():
                fallback = self._resolve_impl_path(rec.agent_id)
                if fallback and fallback != rec.impl_path:
                    return await self._start(rec.agent_id, fallback, agent_id, rec.role_id,
                                             30, rec.allowed_http)
            return result

    def _ensure_interrupt_task(
        self, agent_id: str, reason: str, restart: bool, force: bool = False
    ) -> asyncio.Task | None:
        """返回该 Agent 的中断任务；已有进行中的则复用，避免多路并发重复重启。

        任务保存在字典里持有强引用：调用点常在生成器被取消（客户端断开）
        时的 finally 中，那里不能 await（会立刻被 CancelledError 打断），
        只能投递后立刻返回。

        force=True 跳过温和取消直接强制重启——用于探活已判定事件循环卡死、
        取消指令根本读不到的场景，省掉一个取消等待窗口。
        """
        running = self._interrupt_tasks.get(agent_id)
        if running is not None and not running.done():
            return running
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None
        rec = self._instances.get(agent_id)
        task = loop.create_task(
            self._interrupt_round_impl(agent_id, reason, restart, force, rec, rec.execute_req if rec else None))
        self._interrupt_tasks[agent_id] = task
        return task

    def start_interrupt(
        self, agent_id: str, reason: str = "", restart: bool = True
    ) -> asyncio.Task | None:
        """投递中断任务并立即返回该任务（不等待完成）。

        供 HTTP 接口使用：温和取消通常瞬时完成，但强制重启要等优雅退出，
        接口不该为此挂住，可自行 `wait_for(shield(task), 小超时)` 决定等多久。
        """
        return self._ensure_interrupt_task(agent_id, reason, restart)

    async def _probe_alive(self, agent_id: str, proc) -> bool:
        """心跳探活：子进程事件循环是否还能响应指令。

        区分两种「无输出」：
          - 循环活着、只是本轮在等长耗时工具 → 回 pong，可继续耐心等待；
          - 循环本身卡死（同步网络调用/阻塞线程占满循环，连指令都读不到）
            → 无 pong，此时温和取消也必然无效，只能立即强制重启。
        没有这一步，后者要等到空闲上限（默认 1 小时）才被发现。
        """
        if self._processes.get(agent_id) is not proc:
            return False
        ev: asyncio.Event = asyncio.Event()
        self._pong_events[agent_id] = ev
        try:
            async with asyncio.timeout(10):
                if not await self._deliver(agent_id, {"action": "ping"}):
                    return False
                await ev.wait()
                return self._processes.get(agent_id) is proc
        except TimeoutError:
            return False
        finally:
            if self._pong_events.get(agent_id) is ev:
                self._pong_events.pop(agent_id, None)

    async def _await_interrupt_idle(self, agent_id: str, timeout: float = 20.0):
        """等待该 Agent 正在进行的后台中断收尾。

        中断未结束时子进程仍在往外吐事件（补发的 done、取消后的尾部输出），
        此时投递新轮次会让这些迟到的事件污染本轮事件流。
        """
        task = self._interrupt_tasks.get(agent_id)
        if task is None or task.done():
            return
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
        except TimeoutError:
            logger.warning("Agent %s interrupt still pending", agent_id)

    async def interrupt_round(
        self, agent_id: str, reason: str = "", restart: bool = True
    ) -> dict:
        """中断该 Agent 正在进行的 execute 轮次（防卡死统一入口）。

        两级手段：
          1. 温和：发 ``{"action":"cancel"}`` 让子进程 cancel 当前任务——
             Agent 代码里的 ``await`` 点（LLM 流、子进程通信）会立刻抛
             CancelledError 释放，正常轮次几毫秒即回。
          2. 强制：cancel 回执超时未到，说明该轮卡在**不可取消**的位置
             （阻塞在 OS 调用、线程、无超时的第三方 SDK），温和手段无效，
             只能终止并重启子进程，否则它永远报「Agent 正忙」。

        返回 ``{"ok": bool, "mode": "cancel"|"restart"|...}``。
        """
        task = self._ensure_interrupt_task(agent_id, reason, restart)
        if task is None:
            return {"agent_id": agent_id, "ok": False, "mode": "no_loop"}
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.exception("Interrupt failed")
            return {"agent_id": agent_id, "ok": False, "mode": "error",
                    "reason": str(e)}

    async def _interrupt_round_impl(self, agent_id, reason, restart, force, rec, execute_req):
        try:
            if not rec or not self._current(rec):
                return {"agent_id": agent_id, "ok": True, "mode": "not_running"}
            if not force:
                try:
                    ack = await self.cancel_scope(
                        agent_id, req_id=execute_req, expected=rec, timeout=max(1, _runtime_limit("AGENT_CANCEL_GRACE", 10)))
                    if ack.get("stage") == "stopped":
                        return {"agent_id": agent_id, "ok": True, "mode": "cancel", "reason": reason}
                except TimeoutError:
                    pass
            if not restart:
                return {"agent_id": agent_id, "ok": False, "mode": "stuck", "reason": reason}
            result = await self.restart(agent_id, graceful_timeout=3 if force else 20, expected=rec)
            return {"agent_id": agent_id, "ok": result["status"] == "started",
                    "mode": "restart", "reason": reason}
        finally:
            if self._interrupt_tasks.get(agent_id) is asyncio.current_task():
                self._interrupt_tasks.pop(agent_id, None)

    async def execute(
        self, agent_id: str, content: str, context: dict | None = None
    ) -> AsyncGenerator[dict, None]:
        """向 Agent 子进程发送任务，流式读取响应（总超时 120s）。

        兼容旧调用：仅传 content。``context`` 用于指定执行身份
        （``user_id``），不传则落到 ``"default"``——调用方应显式传入
        当前登录用户，否则工具产物会写进默认目录而非用户自己的目录。
        """
        async for event in self.execute_stream(
            agent_id, params={"content": content}, context=context
        ):
            yield event

    async def execute_stream(
        self,
        agent_id: str,
        params: dict | None = None,
        context: dict | None = None,
        timeout: float = 120,
        *, chat_entry: bool = False,
    ) -> AsyncGenerator[dict, None]:
        """向 Agent 子进程发送任务（支持任意参数），流式读取响应。

        Args:
            agent_id: Agent ID
            params: 传给 agent.execute(**params) 的参数（如 content / attachments / workspace_tool_ids）
            context: 执行上下文覆盖（session_id / user_id / metadata）
            timeout: 总超时（秒）
        """
        proc = self._processes.get(agent_id)
        q = self._outputs.get(agent_id)
        if proc is None or proc.returncode is not None or q is None:
            # 可能正处于防卡死的强制重启过程中（stop 与 start 之间的空档）。
            # 等它收尾再判定，否则紧随其后的一条消息会莫名吃到「未运行」。
            await self._await_interrupt_idle(agent_id)
            proc = self._processes.get(agent_id)
            q = self._outputs.get(agent_id)
        if proc is None or proc.returncode is not None or q is None:
            yield {"event": "error", "data": {"message": f"Agent '{agent_id}' 未运行"}}
            return

        # 同一 Agent 的子进程一次只跑一个 execute 轮次：并发请求排队执行，
        # 避免两路调用的事件流互相穿插（与旧 readline 独占读的行为等价）。
        rec = self._instances[agent_id]
        lock = rec.exec_lock
        ticket = self._next_req()
        waiting = rec.queued[ticket] = {"run": dict((context or {}).get("run") or {})}
        try:
            if lock.locked():
                yield {"event": "notice", "data": {"message": "该 Agent 正在执行其他任务，已排队等待"}}
            await lock.acquire()
        except BaseException:
            rec.queued.pop(ticket, None)
            raise
        try:
            await self._await_interrupt_idle(agent_id)
            rec.queued.pop(ticket, None)
            if waiting.get("cancelled"):
                yield {"event": "done", "data": {"cancelled": True}}
                return
            if not self._current(rec) or rec.state != "ready":
                yield {"event": "error", "data": {"message": f"Agent '{agent_id}' 已停止或未就绪"}}
                return

            ctx = {"session_id": "default", "user_id": "default", "agent_id": agent_id}
            if context:
                ctx.update(context)
            if is_onboard_mode():
                ctx["user_id"] = current_uid()
            ctx["run"] = dict(ctx.get("run") or {})
            expected_path = PROJECT_ROOT / "resources/agents/implementations/interactive_agent/agent.py"
            if chat_entry and (is_onboard_mode() or rec.agent_id != "interactive-agent"
                               or rec.instance_id != rec.agent_id
                               or (PROJECT_ROOT / rec.impl_path / "agent.py").resolve() != expected_path):
                yield {"event": "error", "data": {"message": "默认交互 Agent 实现不匹配"}}
                return
            execute_req = ctx["run"].setdefault("req_id", self._next_req())
            rec.execute_req = execute_req
            rec.execute_session = str(ctx.get("session_id") or "default")
            rec.chat_entry = chat_entry
            # 投递前登记本轮执行身份：后续 platform_call / workspace_audit /
            # agent_call 帧的身份一律以此为准（帧内自报字段不可信）。
            self._exec_uid[agent_id] = str(ctx.get("user_id") or "default")

            # 防卡死重试：子进程里若残留一个未结束的轮次（历史上的「Agent 正忙」
            # 死锁），先中断清理一次再重发，用户无需手工重启 Agent。
            # outcome["why"] 初值 interrupted：客户端断开时生成器在 yield 处收到
            # GeneratorExit，循环后的代码不会执行，收尾判断必须放在 finally 里。
            outcome: dict = {"why": "interrupted"}
            try:
                for attempt in (1, 2):
                    # 每轮投递前清空残留事件（迟到的 done / 半截输出）
                    while not q.empty():
                        try:
                            q.get_nowait()
                        except asyncio.QueueEmpty:
                            break
                    if not self._current(rec) or not await self._send_execute(proc, ctx, params):
                        outcome["why"] = "exit"
                        yield {"event": "error", "data": {"message": "Agent 进程已断开"}}
                        return

                    async for ev in self._read_round(agent_id, proc, q, timeout, outcome):
                        yield ev
                    if outcome["why"] != "busy" or attempt == 2:
                        if outcome["why"] == "busy":
                            # 清理后仍报正忙（极端情况）：显式报错，
                            # 不能让前端只看到「流结束、无内容」
                            outcome["why"] = "busy_final"
                            yield {"event": "error", "data": {
                                "message": "Agent 仍被上一轮任务占用且无法自动清理，"
                                           "请在 Agent 详情页手动重启"}}
                        break
                    yield {"event": "notice", "data": {
                        "message": "检测到上一轮任务残留，正在自动清理后重试"}}
                    if not self._current(rec):
                        return
                    task = self._ensure_interrupt_task(
                        agent_id, "残留轮次自动清理", True)
                    if task is not None:
                        await asyncio.shield(task)
                    proc = self._processes.get(agent_id)
                    q = self._outputs.get(agent_id)
                    if proc is None or proc.returncode is not None or q is None:
                        outcome["why"] = "exit"
                        yield {"event": "error",
                               "data": {"message": f"Agent '{agent_id}' 已重启，请重新发送"}}
                        return
            finally:
                # done / 进程已退出之外的所有结束方式（超时、空闲、客户端断开、
                # 异常）都必须回收子进程里的 execute 槽位——否则它会永久报
                # 「Agent 正忙」。用独立任务执行：此处可能正处在被取消的生成器里。
                if self._current(rec) and outcome["why"] not in ("done", "exit"):
                    self._schedule_interrupt(
                        agent_id, f"轮次结束于 {outcome['why']}",
                        force=outcome["why"] == "dead")
                if self._current(rec) and rec.execute_req == execute_req:
                    self._exec_uid.pop(agent_id, None)
                    rec.execute_req = None
                    rec.execute_session = ""
                    rec.chat_entry = False
        finally:
            rec.queued.pop(ticket, None)
            lock.release()

    async def _send_execute(self, proc, ctx: dict, params: dict | None) -> bool:
        """向子进程投递一轮 execute。管道已断返回 False。"""
        task = {"action": "execute", "context": ctx, "params": dict(params or {})}
        try:
            proc.stdin.write((json.dumps(task) + "\n").encode())
            await proc.stdin.drain()
            return True
        except (OSError, ValueError, TypeError, RuntimeError):
            return False

    async def _read_round(
        self, agent_id: str, proc, q: asyncio.Queue,
        timeout: float | None, outcome: dict,
    ) -> AsyncGenerator[dict, None]:
        """读取一轮 execute 的事件流，结束原因写入 ``outcome["why"]``。

        why 取值：
          done      正常收到 done
          busy      子进程回「Agent 正忙」（槽位被残留轮次占用）
          exit      子进程退出
          timeout   达到轮次硬超时
          dead      长时间无输出且心跳探活失败（事件循环卡死）

        超时语义（均可在系统设置/`.env` 调整，0 表示不限制）：
          - 调用方显式传 timeout → 总时长上限，空闲检查取同一量级；
          - timeout=None（对话链路）→ 用 AGENT_ROUND_TIMEOUT 兜底硬超时；
            每 AGENT_IDLE_TIMEOUT 无输出做一次心跳探活，只有探活也失败
            才判定为卡死并强制重启（长耗时工具不会被误杀）。
        """
        cap = _runtime_limit("AGENT_ROUND_TIMEOUT", 7200)
        total = float(timeout) if timeout else float(cap)
        deadline = (time.time() + total) if total > 0 else None
        # 空闲到点只做「心跳探活」，不直接判死：循环活着就继续等（长耗时工具
        # 数分钟无输出属正常），因此这里可以放心设小，让真正卡死的循环尽快暴露。
        idle_limit = _runtime_limit("AGENT_IDLE_TIMEOUT", 300)
        idle_cap = float(idle_limit) if idle_limit > 0 else 0.0
        if timeout:
            # 调用方限时（如 RPC 60s）时，空闲容忍与总时长同量级
            idle_cap = max(60.0, float(timeout))

        while proc.returncode is None:
            wait = idle_cap
            due = "idle"
            if deadline is not None:
                left = deadline - time.time()
                if left <= 0:
                    outcome["why"] = "timeout"
                    yield {"event": "error", "data": {
                        "message": f"Agent 单轮执行超过 {int(total)} 秒，已自动中断"}}
                    return
                # 单次等待不能越过总时限，否则硬超时要等空闲超时才生效
                if wait <= 0 or left <= wait:
                    wait, due = left, "timeout"
            try:
                event = await asyncio.wait_for(q.get(), timeout=wait or None)
            except TimeoutError:
                if due == "timeout":
                    outcome["why"] = "timeout"
                    yield {"event": "error", "data": {
                        "message": f"Agent 单轮执行超过 {int(total)} 秒，已自动中断"}}
                    return
                # 空闲到点先探活，区分两种情况：
                #   循环活着 —— 本轮在等长耗时工具（模型训练等），继续等，
                #             总时限仍然兜底；
                #   循环卡死 —— 温和取消必然无效，立即强制重启，不再空等
                #             到空闲上限（默认 1 小时）。
                if await self._probe_alive(agent_id, proc):
                    continue
                outcome["why"] = "dead"
                yield {"event": "error", "data": {
                    "message": f"Agent 进程已无响应（{int(idle_cap)} 秒无输出且心跳超时），"
                               "正在强制重启"}}
                return
            except RuntimeError:
                outcome["why"] = "exit"
                return
            if event is None:  # 进程已退出（reader 哨兵）
                outcome["why"] = "exit"
                return
            if isinstance(event, dict):
                et = event.get("event")
                if et == "done":
                    outcome["why"] = "done"
                    yield event
                    return
                msg = str((event.get("data") or {}).get("message", ""))
                if et == "error" and msg.startswith(BUSY_MESSAGE_PREFIX):
                    # 不当作最终错误抛给调用方——上层会自动清理残留轮次后重试
                    outcome["why"] = "busy"
                    return
            yield event

    def _schedule_interrupt(self, agent_id: str, reason: str, force: bool = False):
        """投递后台中断任务（不 await）。

        调用点在生成器被取消时的 finally 里——那里 await 会立刻被
        CancelledError 打断，中断动作根本没机会执行。
        """
        self._ensure_interrupt_task(agent_id, reason, True, force)

    def is_running(self, agent_id: str) -> bool:
        if (rec := self._instances.get(agent_id)) and rec.state != "ready":
            return False
        proc = self._processes.get(agent_id)
        return proc is not None and proc.returncode is None

    def status(self, agent_id: str) -> dict:
        """返回 Agent 运行状态（供前端查询）。"""
        proc = self._processes.get(agent_id)
        if proc is None:
            return {"agent_id": agent_id, "running": False, "status": "stopped", "pid": None}
        rec = self._instances.get(agent_id)
        running = self.is_running(agent_id)
        return {
            "instance_id": agent_id,
            "generation": rec.generation if rec else None,
            "ready": running,
            "agent_id": agent_id,
            "running": running,
            "status": "running" if running else rec.state if rec else "stopped",
            "pid": proc.pid if running else None,
        }


# 全局单例
agent_factory = AgentFactory()
