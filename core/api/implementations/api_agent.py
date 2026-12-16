"""Agent 启停只交由宿主工厂处理。"""

import asyncio
import threading

from core.agent.factory import agent_factory

_loop_lock = threading.Lock()


def run_lifecycle_sync(fn, kwargs):
    """独立同步脚本也要保持 reader 所在循环存活，不能用一次性的 asyncio.run。"""
    try:
        current = asyncio.get_running_loop()
    except RuntimeError:
        current = None
    with _loop_lock:
        loop = agent_factory.owner_loop
        if loop is not None and loop is current:
            raise RuntimeError("宿主事件循环内请使用 await api.acall(...)")
        if loop is None or not loop.is_running():
            loop = agent_factory.owner_loop = asyncio.new_event_loop()
            started = threading.Event()
            loop.call_soon(started.set)
            threading.Thread(target=loop.run_forever, name="agent-host", daemon=True).start()
            started.wait()
    return asyncio.run_coroutine_threadsafe(fn(**kwargs), loop).result(timeout=60)


class ApiAgentStart:
    @staticmethod
    async def call(**kwargs) -> dict:
        return await agent_factory.start(
            kwargs.get("agent_id", ""), kwargs.get("impl_path") or None
        )


class ApiAgentStop:
    @staticmethod
    async def call(**kwargs) -> dict:
        return await agent_factory.stop(kwargs.get("agent_id", ""))
