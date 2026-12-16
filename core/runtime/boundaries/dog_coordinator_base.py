"""狗端唯一动作队列。宿主持有队列，04 可扩展状态查询与设备适配。"""

import asyncio
import inspect
from typing import ClassVar
from uuid import uuid4

from core.agent.base import AgentSpec, BaseAgent
from core.executor.gateway import ToolResult

REVOKE_CODES = frozenset({"CONTROL_OCCUPIED", "LOCAL_PRIORITY", "ESTOP"})


class DogCoordinatorBase(BaseAgent):
    _handles: ClassVar[set[str]] = set()

    def __init__(self, spec=None, config=None, *, device_id="device", policy=None, revoke=None):
        super().__init__(spec or AgentSpec("dog_coordinator", "Dog Coordinator"), config)
        self.device_id = device_id
        self.policy = policy
        self.revoke = revoke
        self.fifo = asyncio.Lock()
        self.requests = {}
        self.steps = {}
        self.results = {}

    async def on_start(self):
        if self.device_id in self._handles:
            raise RuntimeError("CONTROL_OCCUPIED")
        self._handles.add(self.device_id)
        await super().on_start()

    async def on_stop(self):
        if self._running:
            self._handles.discard(self.device_id)
        await super().on_stop()

    async def report_signal(self, code):
        if code not in REVOKE_CODES:
            return
        if self.revoke:
            pending = self.revoke(code)
            if inspect.iscoroutine(pending):
                await pending
        elif self._bus:
            await self._bus.tool_gateway_call("__authority_signal__", {"code": code})

    async def report_local_release(self):
        """仅由协调边界在人工释放并确认设备安全后上报。"""
        return await self._bus.tool_gateway_call("__local_released__", {})

    async def report_capabilities(self, capabilities):
        return await self._bus.tool_gateway_call(
            "__capabilities__", {"capabilities": list(capabilities)}
        )

    def forget_mission(self, mid):
        # 宿主确认整条调用链停止后释放幂等表，旧任务信封在宿主处已失效。
        for key in list(self.steps):
            if key[0] == mid:
                rid = self.steps.pop(key)
                self.requests.pop(rid, None)
                self.results.pop(rid, None)

    async def query_status(self, request_id):
        """由设备适配器实现只读查单。未知保持未确认。"""
        return

    async def dispatch(self, tool_id, params, envelope, send, *, policy=None):
        policy = policy or self.policy
        if not policy or not self._running:
            raise RuntimeError("dog coordinator unavailable")
        env = dict(envelope)
        rid = env.get("request_id") or uuid4().hex
        step = env.get("step_id") or env.get("req_id") or rid
        key = (env["mission_id"], step)
        env.update(request_id=rid, step_id=step)

        def result(raw):
            return ToolResult.normalize(tool_id, env, raw, controlled=True)

        # asyncio.Lock 按等待顺序唤醒。调用随原 task 取消，无独立游离派发任务。
        async with self.fifo:
            if key in self.steps or rid in self.requests:
                original = self.steps.get(key, rid)
                if self.requests.get(original) != key:
                    return result({"phase": "REJECTED", "code": "DUPLICATE_REQUEST"})
                if original in self.results:
                    previous = self.results[original]
                    if previous.tool != tool_id:
                        return result({"phase": "REJECTED", "code": "DUPLICATE_REQUEST"})
                    return previous
                return result(
                    await self.query_status(original)
                    or {"phase": "DUPLICATE", "code": "DUPLICATE_REQUEST"}
                )
            decision = policy.authorize_action_dispatch(
                tool_id,
                params,
                env.get("authority_epoch"),
                mission_id=key[0],
                deadline_ms=env.get("deadline_ms"),
            )
            if not decision.allowed:
                return result({"phase": "REJECTED", "code": decision.code})
            self.requests[rid] = key
            self.steps[key] = rid
            try:
                raw = await send()
            except TimeoutError:
                raw = {"code": "TIMEOUT"}
            if not isinstance(raw, dict):
                raw = {"code": "INTERNAL_ERROR"}
            if raw.get("code") in REVOKE_CODES:
                await self.report_signal(raw["code"])
            if raw.get("phase") == "DUPLICATE" or raw.get("code") in {
                "DUPLICATE_REQUEST",
                "TIMEOUT",
            }:
                original = raw.get("original_request_id") or raw.get("request_id") or rid
                if raw.get("phase") == "DUPLICATE" and not raw.get("code"):
                    raw["code"] = "DUPLICATE_REQUEST"
                checked = await self.query_status(original)
                if checked:
                    raw = checked
                    await self.report_signal(raw.get("code"))
            reply = result(raw)
            self.results[rid] = reply
            return reply

    async def execute(self, ctx, **kwargs):
        """04 子类可在这里承接意图并使用 call_tool。默认拒绝未知 RPC。"""
        yield {"event": "error", "data": {"message": "ACTION_UNSUPPORTED"}}
