"""Worker and IPC regressions exercise real subprocesses with temporary resources."""

import asyncio
import json
import os
import subprocess
import sys
from contextlib import ExitStack
from unittest.mock import AsyncMock, Mock

import pytest

from config.settings import settings
from core import user_paths
from core.agent.base import AgentRole, AgentSpec, BaseAgent
from core.agent.bus import AgentBusClient
from core.agent.tool_runtime import ToolRuntime
from core.executor.tool_executor import ToolExecutor
from core.resource.registry import tool_registry
from tests.platform_base.mocks.release import AGENT, Workspace
from tests.platform_base.test_p0_runtime_closure import running

pytestmark = pytest.mark.unit


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(user_paths, "USER_HOME_ROOT", tmp_path)
    monkeypatch.setenv("SOTABAND_HOME", str(tmp_path))
    monkeypatch.setattr(settings.runtime, "mode", "workbench")
    monkeypatch.setattr(settings.runtime, "release_root", tmp_path / "release")
    return tmp_path


async def test_both_tool_paths_isolate_stdin(home, monkeypatch):
    launch = asyncio.create_subprocess_exec
    run = subprocess.run
    calls = []

    async def capture(*args, **kwargs):
        calls.append(kwargs["stdin"])
        return await launch(*args, **kwargs)

    def capture_sync(*args, **kwargs):
        calls.append(kwargs["stdin"])
        return run(*args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", capture)
    monkeypatch.setattr(subprocess, "run", capture_sync)
    code = "import sys\ndef execute(): return {'status':'success','data':sys.stdin.read()}"
    for _ in range(2):
        assert (await ToolExecutor.execute("test", {}, code=code, timeout=5))["data"] == ""
        assert ToolExecutor.execute_sync("test", {}, code=code, timeout=5)["data"] == ""
    assert calls == [subprocess.DEVNULL] * 4


@pytest.mark.parametrize("cancel", [False, True])
async def test_service_pending_without_deadline(monkeypatch, cancel):
    bus = AgentBusClient("listener")
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(bus, "_send", send)
    task = asyncio.create_task(bus.tool_gateway_call("compute", {}))
    await asyncio.sleep(0)
    assert send.await_args.args[0].get("timeout") is None
    assert bus._pending
    if cancel:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        bus.disconnect()
        assert (await task)["error"] == "CHANNEL_CLOSED"
    assert not bus._pending


@pytest.mark.parametrize("cap", ["0", "1"])
async def test_service_tool_cap(tmp_path, monkeypatch, cap):
    # Set SOTABAND_TEST_SERVICE_DELAY=66 to cross both old hard-coded cutoffs.
    delay = float(os.getenv("SOTABAND_TEST_SERVICE_DELAY", "0.05")) if cap == "0" else 4
    monkeypatch.setenv("TOOL_EXEC_TIMEOUT", cap)
    w = Workspace(tmp_path, monkeypatch)
    w.service(
        AGENT
        + """
    async def on_start(self):
        self.spawn_task(self.background())

    async def background(self):
        await asyncio.sleep(.2)
        result = await self.call_tool("compute", {"x": 1}, operation_id="slow")
        await self.call_tool("compute", {"x": 0}, operation_id="ack-" + result["status"])
"""
    )
    w.add(
        "tool",
        "compute",
        f"""import time
def execute(x):
    if x:
        time.sleep({delay})
    return {{"status":"success","data":x}}
""",
    )
    w.scheme["roles"]["start"]["allowed_tools"] = []
    w.config["services"][0]["allowed_tools"] = ["compute"]
    async with running(w) as host:
        expected = "succeeded" if cap == "0" else "unknown"
        async with asyncio.timeout(delay + 12):
            while not host.store.operation("ack-" + expected):
                await asyncio.sleep(0.05)
        assert host.store.operation("slow").status == expected


class WebAgent(BaseAgent):
    async def execute(self, ctx, **kwargs):
        yield {}


@pytest.mark.parametrize("asynchronous", [True, False])
async def test_warmup_sync_and_async(home, monkeypatch, asynchronous):
    agent = WebAgent(AgentSpec("svc", "service", role=AgentRole.WEB_SERVICE))
    ids = ["test"]
    agent.resident_tool_ids = AsyncMock(return_value=ids) if asynchronous else lambda: ids
    meta = {}
    monkeypatch.setattr(tool_registry, "find_tool_entry", lambda _: {"governance": meta})
    result = await agent.warmup_resident_tools()
    assert result["test"]["status"] == "skipped"
    runtime = agent.get_tool_runtime()
    assert not runtime._workers
    meta.update(execution_mode="worker")
    runtime._start_one = AsyncMock(return_value={"status": "started"})
    assert (await agent.warmup_resident_tools())["test"]["status"] == "started"
    runtime._start_one.assert_awaited_once_with("test")
    agent.config["use_tool_gateway"] = True
    assert await agent.warmup_resident_tools() == {}


@pytest.fixture
def web_worker(home, monkeypatch):
    def create(code):
        tool = user_paths.user_home() / "tools"
        folder = tool / "implementations" / "count"
        folder.mkdir(parents=True)
        (folder / "tool.py").write_text(code, encoding="utf-8")
        (tool / "registry.json").write_text(
            json.dumps([{"id": "count", "governance": {"execution_mode": "worker"}}]),
            encoding="utf-8",
        )
        monkeypatch.setattr(ToolRuntime, "_python_exe", lambda self, tid: sys.executable)
        return WebAgent(AgentSpec("svc", "service", role=AgentRole.WEB_SERVICE))

    return create


async def test_web_dynamic_worker_reused_and_closed(web_worker):
    agent = web_worker("""
import os
def execute():
    return {"status": "success", "data": os.getpid(), "ppid": os.getppid()}
""")
    with ExitStack() as handles:
        try:
            first = await agent.call_tool("count")
            assert first["status"] == "success"
            proc = agent.get_tool_runtime()._workers["count"]["proc"]
            second = await agent.call_tool("count")
            assert second["status"] == "success"
            proc2 = agent.get_tool_runtime()._workers["count"]["proc"]
            assert proc2 is proc and proc.returncode is None
            if sys.platform == "win32":
                import _winapi

                pid = first["data"]
                assert pid == second["data"] and pid != os.getpid()
                # Windows may launch Python directly or via the venv redirector.
                if pid != proc.pid:
                    assert first["ppid"] == second["ppid"] == proc.pid
                handle = _winapi.OpenProcess(_winapi.SYNCHRONIZE, False, pid)
                handles.callback(_winapi.CloseHandle, handle)
                assert _winapi.WaitForSingleObject(handle, 0) == _winapi.WAIT_TIMEOUT
            else:
                assert first["data"] == second["data"] == proc.pid
        finally:
            await agent.on_stop()
        assert proc.returncode is not None
        if sys.platform == "win32":
            assert _winapi.WaitForSingleObject(handle, 5000) == _winapi.WAIT_OBJECT_0


@pytest.mark.parametrize("override_encoding", [False, True])
async def test_worker_utf8_input_and_independent_output(web_worker, monkeypatch, override_encoding):
    monkeypatch.setenv("PYTHONIOENCODING", "cp936")
    launch = asyncio.create_subprocess_exec

    async def simulate_legacy_streams(*args, **kwargs):
        assert kwargs["env"]["PYTHONIOENCODING"] == "utf-8"
        # Exercise the script safeguard even if the launcher overrides the environment.
        if override_encoding:
            kwargs["env"]["PYTHONIOENCODING"] = "cp936"
        return await launch(*args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", simulate_legacy_streams)
    agent = web_worker("""
def execute(text):
    return {"status": "success", "data": {"recognized": text == "中文", "reply": "处理完成 ✅🚀"}}
""")
    try:
        result = await agent.call_tool("count", {"text": "中文"})
        assert result["status"] == "success", result
        assert result["data"] == {"recognized": True, "reply": "处理完成 ✅🚀"}
    finally:
        await agent.on_stop()


async def test_worker_kill_waits_for_exit(home):
    runtime = ToolRuntime(home)
    proc = Mock(returncode=None)
    proc.stdin.drain = AsyncMock()
    proc.wait = AsyncMock(side_effect=[TimeoutError, TimeoutError, -9])
    runtime._workers["busy"] = {"proc": proc}
    await runtime.stop_all()
    proc.terminate.assert_called_once()
    proc.kill.assert_called_once()
    assert proc.wait.await_count == 3
    assert not runtime._workers
