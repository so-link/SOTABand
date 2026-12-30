"""消息总线 — 提供 Agent 间 Pub/Sub 和 RPC 通信

拓扑（todo 4.5 本地通信）：所有 Agent 运行在独立子进程中，**主进程是唯一的
路由中枢**。子进程之间没有直连通道，跨 Agent 消息都经主进程转发：

    子进程A ──stdout 帧──▶ 主进程（订阅表/路由） ──stdin 帧──▶ 子进程B

两种模式：
- Pub/Sub：publish 尽力而为，目标未启动/未订阅时丢弃不重投；订阅表在
  主进程，进程退出即自然失效。
- RPC：call_agent 发起请求，被调方以 execute 语义执行（事件流聚合为一次性
  响应）；目标未运行/超时/崩溃均回结构化错误，不抛异常。

帧格式与分发见 core/agent/protocol.py；子进程侧挂接见
core/agent/base.py（AgentBusClient）与 core/agent/entrypoint.py。
"""

import asyncio
import logging
from collections import defaultdict
from collections.abc import Awaitable, Callable

from core.agent.base import current_context, in_graph_execution
from core.agent.protocol import (
    FRAME_BUS_MESSAGE,
    FRAME_RUNTIME_CALL,
    FRAME_TOOL_GATEWAY_CALL,
    make_frame,
)


class AgentBusClient:
    """子进程侧总线客户端 — 经 entrypoint 的 stdin/stdout 通道与主进程通信。

    由 entrypoint 在协议通道建立后调用 bind() 挂接。Agent 代码在
    execute() 运行期间即可 await publish/call_agent：
    - publish 是写侧动作，立即返回（尽力而为）。
    - call_agent 挂起等待响应帧；entrypoint 的 stdin 读循环收到
      agent_call_response 帧后调用 resolve() 唤醒。
    """

    def __init__(self, agent_id: str):
        self.agent_id = agent_id
        self._writer = None                       # entrypoint 的 stdout StreamWriter
        self._write_lock = asyncio.Lock()
        self._pending: dict[str, asyncio.Future] = {}
        self._handlers: dict[str, Callable[[dict], Awaitable[None]]] = {}
        self._seq = 0
        self._subscriptions: dict[str, set[str]] = {}
        self._resident_handlers = {}

    def save_resident_handlers(self):
        self._resident_handlers = self._handlers.copy()

    async def reset_run(self, run_id):
        channels = self._subscriptions.pop(run_id, set())
        retained = set().union(*self._subscriptions.values())
        for ch in channels - retained:
            self._handlers.pop(ch, None)
        self._handlers.update(self._resident_handlers)
        if channels - retained:
            await self._send(make_frame("o", "bus_unsubscribe", channels=list(channels - retained)))

    @staticmethod
    def _run():
        ctx = current_context.get()
        return dict(ctx.run) if ctx else {}

    def bind(self, writer, handlers: dict[str, Callable[[dict], Awaitable[None]]] | None = None):
        """绑定 stdout writer 与消息处理回调（{channel: async fn(message)}）。"""
        self._writer = writer
        if handlers:
            self._handlers.update(handlers)

    def add_handler(self, channel: str, handler: Callable[[dict], Awaitable[None]]):
        self._handlers[channel] = handler

    def _next_req(self) -> str:
        self._seq += 1
        return f"{self.agent_id}#{self._seq}"

    async def _send(self, frame: dict) -> bool:
        ctx = current_context.get()
        if ctx and ctx.cancel_event.is_set():
            raise asyncio.CancelledError
        if self._writer is None:
            return False
        import json
        line = json.dumps(frame, ensure_ascii=False) + "\n"
        async with self._write_lock:
            try:
                self._writer.write(line.encode("utf-8"))
                await self._writer.drain()
                return True
            except (OSError, RuntimeError, ValueError):
                return False

    async def subscribe(self, channels: list[str]) -> bool:
        """向主进程登记订阅（订阅表在主进程，进程退出自动失效）。"""
        if in_graph_execution():
            raise PermissionError("V2_BUS_DISABLED")
        run_id = self._run().get("run_id", "")
        self._subscriptions.setdefault(run_id, set()).update(channels)
        return await self._send(make_frame(
            "o", "bus_subscribe", channels=list(channels)))

    async def publish(self, channel: str, message: dict | None = None) -> bool:
        """发布消息到频道（尽力而为，不保证有人接收）。"""
        if in_graph_execution():
            raise PermissionError("V2_BUS_DISABLED")
        return await self._send(make_frame(
            "o", "bus_publish", channel=channel, message=message or {},
            src=self.agent_id, run=self._run()))

    async def call_agent(self, target: str, method: str,
                         params: dict | None = None,
                         timeout: float = 60) -> dict:
        """RPC 调用另一个 Agent，返回 {"ok": bool, "result"|"error": ...}。

        user_id 携带本轮执行身份：取 ``current_uid()``（contextvar 优先，
        非 Agent 代码自报）——与 platform_call 同一信任模型，被调侧据此
        覆写身份，杜绝沿用上一轮残留 uid。不能读 os.environ：那是进程级
        快照，并发 RPC 与 execute 会互相覆盖。
        """
        if in_graph_execution():
            raise PermissionError("V2_BUS_DISABLED")
        import os

        from core.user_paths import current_uid, exec_uid, is_onboard_mode

        uid = current_uid()
        if not is_onboard_mode() and uid == "0" and not exec_uid() and not os.getenv("SOTABAND_USER_ID"):
            from core.auth.session import current_identity
            if not current_identity():
                uid = None  # 未绑定身份的旧客户端；接收侧保留原有回退语义。
        return await self._request("agent_call", timeout, to=target, method=method,
                                   params=params or {}, user_id=uid)

    async def tool_gateway_call(
        self, tool_id: str, params: dict, timeout: float | None = None, *, operation_id: str | None = None,
        entry_port: str | None = None,
    ) -> dict:
        ctx = current_context.get()
        budget = ctx.remaining_budget_ms() if ctx else None
        if budget is not None:
            if budget <= 0:
                return {"ok": False, "error": "DEADLINE"}
            timeout = budget / 1000
        fields = {"tool_id": tool_id, "params": params, "operation_id": operation_id}
        if entry_port is not None:
            fields["entry_port"] = entry_port
        try:
            async with asyncio.timeout(timeout if budget is not None else None):
                return await self._request(FRAME_TOOL_GATEWAY_CALL, timeout, **fields)
        except TimeoutError:
            return {"ok": False, "error": "DEADLINE"}

    async def runtime_call(self, operation: str, params: dict, timeout: float = 10) -> dict:
        """Use the service control channel. The host supplies the caller identity."""
        return await self._request(FRAME_RUNTIME_CALL, timeout, operation=operation, params=params)

    async def start_run(self, event_id, event_type, payload, timeout=10):
        return await self.runtime_call(
            "run.start", {"event_id": event_id, "event_type": event_type, "payload": payload}, timeout
        )

    async def cancel_run(self, run_id, reason="CANCELLED", timeout=10):
        return await self.runtime_call("run.cancel", {"run_id": run_id, "reason": reason}, timeout)

    async def run_status(self, run_id, timeout=10):
        return await self.runtime_call("run.status", {"run_id": run_id}, timeout)

    async def _request(self, kind: str, timeout: float | None, **fields):
        req = self._next_req()
        fut = asyncio.get_running_loop().create_future()
        self._pending[req] = fut
        try:
            if kind == FRAME_RUNTIME_CALL:
                async with asyncio.timeout(timeout):
                    if not await self._send(make_frame("o", kind, req=req, **fields)):
                        return {"ok": False, "error": "CHANNEL_CLOSED"}
                    return await fut
            sent = await self._send(make_frame(
                "o", kind, req=req, src=self.agent_id, timeout=timeout,
                run=self._run(), **fields))
            if not sent:
                return {"ok": False, "error": "通信通道不可用（stdout 已关闭）"}
            if timeout is None:
                return await fut
            return await asyncio.wait_for(fut, timeout=timeout + 5)
        except TimeoutError:
            return {"ok": False, "error": f"调用超时（{timeout}s）"}
        finally:
            self._pending.pop(req, None)

    async def platform_call(self, tool: str, args: dict | None = None, *,
                            session_id: str = "default", user_id: str = "default",
                            timeout: float = 300) -> dict:
        """请求主进程执行一次平台工具调用（对话内控制系统）。

        子进程**不直接访问数据库/文件系统/registry**：一切平台能力都经主进程
        的 core.chat_control 网关执行，由它做身份注入、参数校验、风险分级与审计。
        返回网关的结构化结果：{"status": "ok"|"pending"|"error", ...}；
        通道故障也回结构化 error，不抛异常。
        """
        req = self._next_req()
        loop = asyncio.get_event_loop()
        fut = loop.create_future()
        self._pending[req] = fut
        sent = await self._send(make_frame(
            "o", "platform_call", req=req, run=self._run(), tool=tool, args=args or {},
            session_id=session_id, user_id=user_id, src=self.agent_id))
        if not sent:
            self._pending.pop(req, None)
            return {"status": "error", "tool": tool,
                    "error": "与引擎的通信通道不可用，平台操作未执行"}
        try:
            # 网关侧全链路硬超时 300s，这里留 30s 余量
            return await asyncio.wait_for(fut, timeout=timeout + 30)
        except TimeoutError:
            return {"status": "error", "tool": tool,
                    "error": f"平台调用超时（{timeout}s），操作结果以引擎审计记录为准"}
        finally:
            self._pending.pop(req, None)

    async def cancel_platform_op(self, op_id: str, *, timeout: float = 15) -> dict:
        """请求主进程取消网关里的一个待确认操作（复用 platform_call 帧 + action=cancel_op）。

        主进程 _handle_platform_call 按 action 分流到 gateway.cancel_op（非工具注册表调用），
        owner 取主进程登记的本轮执行身份（此处 user_id 传占位值，身份交叉校验照常生效），
        返回 gateway.cancel_op 的 dict（{"status": "ok"|"error", ...}）。
        """
        return await self._request(
            "platform_call", timeout,
            tool="cancel_platform_op", action="cancel_op", op_id=op_id, user_id="default",
        )

    async def workspace_audit(self, *, op_id: str, session_id: str, owner: str,
                              tool: str, args: dict, risk: str, status: str,
                              result: dict | None = None, error: str = "",
                              duration_ms: int | None = None) -> bool:
        """把工作空间工具生命周期事件交主进程写 chat_ops 审计（单向，不等回执）。

        审计唯一入口在主进程 core.chat_control.audit——子进程不直接写用户的
        platform.db，经帧交主进程落库，与 platform_call 同一信任模型。
        owner 取 ``current_uid()``（contextvar 实时身份，非 Agent 代码自报），
        防止伪造归属。不能读 os.environ：那是进程级快照。
        """
        from core.agent.protocol import FRAME_WORKSPACE_AUDIT, make_frame
        from core.user_paths import current_uid

        return await self._send(make_frame(
            "o", FRAME_WORKSPACE_AUDIT, run=self._run(), session_id=session_id,
            op_id=op_id,
            owner=current_uid(),
            tool=tool, args=args or {}, risk=risk,
            status=status, result=result, error=error, duration_ms=duration_ms,
            src=self.agent_id))

    # ── entrypoint 内部：接收主进程帧 ──

    def disconnect(self):
        self._writer = None
        for fut in self._pending.values():
            if not fut.done():
                fut.set_result({"ok": False, "error": "CHANNEL_CLOSED"})

    def resolve(self, frame: dict) -> None:
        """唤醒 call_agent 的等待（收到 agent_call_response 帧时调用）。"""
        fut = self._pending.get(frame.get("req"))
        if fut is not None and not fut.done():
            fut.set_result({
                "ok": bool(frame.get("ok")),
                "result": frame.get("result"),
                **({"confirm": frame["confirm"]} if "confirm" in frame else {}),
                "error": frame.get("error"),
            })

    def resolve_platform(self, frame: dict) -> None:
        """唤醒 platform_call 的等待（收到 platform_call_response 帧时调用）。"""
        fut = self._pending.get(frame.get("req"))
        if fut is not None and not fut.done():
            fut.set_result(frame.get("result") or {
                "status": "error", "error": "网关未返回结果"})

    async def deliver(self, frame: dict) -> None:
        """投递订阅消息 / 被调 RPC。RPC 被调侧经 handle_call 回调执行。"""
        t = frame.get("type")
        if t == FRAME_BUS_MESSAGE:
            handler = self._handlers.get(frame.get("channel", ""))
            if handler is None or frame.get("channel") == "__call__":
                return
            try:
                await handler(frame.get("message") or {})
            except Exception:
                logging.getLogger(__name__).exception("订阅回调失败")
        elif t == "agent_call":
            result: dict
            try:
                handler = self._handlers.get("__call__")
                if handler is None:
                    result = {"ok": False, "error": f"{self.agent_id} 未实现 RPC 处理"}
                else:
                    # 第 4 参 user_id 为主进程注入的受信身份（调用者 uid）；
                    # 旧帧缺该字段时为 None，由处理侧回退，绝不取 from。
                    result = await handler(
                        frame.get("from", ""), frame.get("method", ""),
                        frame.get("params") or {}, frame.get("user_id"))
            except Exception as e:
                logging.getLogger(__name__).debug("RPC handler failed", exc_info=True)
                result = {"ok": False, "error": f"{type(e).__name__}: {e}"}
            ctx = current_context.get()
            if ctx and ctx.cancel_event.is_set():
                raise asyncio.CancelledError
            await self._send(make_frame(
                "o", "agent_reply", req=frame.get("req"), **result))


class InProcessMessageBus:
    """进程内消息总线（开发/单机模式，基于内存订阅表，无 RPC 路由能力）。

    保留旧 API（publish/subscribe/unsubscribe），供主进程内部与测试使用；
    Agent 子进程间通信请使用 AgentFactory 的总线路由。
    """

    def __init__(self):
        self._subscribers: dict[str, list[Callable]] = defaultdict(list)

    async def publish(self, channel: str, message: dict) -> None:
        handlers = self._subscribers.get(channel, [])
        for handler in handlers:
            try:
                await handler(message)
            except Exception:
                logging.getLogger(__name__).exception("订阅回调失败")

    async def subscribe(
        self, channel: str, handler: Callable[[dict], Awaitable[None]]
    ) -> None:
        self._subscribers[channel].append(handler)

    async def unsubscribe(self, channel: str) -> None:
        self._subscribers.pop(channel, None)
