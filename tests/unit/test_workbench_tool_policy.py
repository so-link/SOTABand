"""工作台调试必须保留签审、静态扫描与一次执行语义。"""

import hashlib
import json
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from config.settings import RuntimeConfig, settings
from core.agent.base import AgentSpec, BaseAgent
from core.agent.tool_runtime import ToolRuntime
from core.executor.tool_executor import ToolExecutor
from core.resource.builder.tool_builder import ToolCodeBuilder, debug_round_limit
from core.resource.governance import ToolGovernanceMeta
from core.resource.registry import tool_registry


class DebugAgent(BaseAgent):
    async def execute(self, ctx, **kw):
        yield {}


@pytest.fixture
def debug(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "runtime", RuntimeConfig(mode="workbench", release_root=tmp_path))
    meta = {"side_effect": "unknown"}
    monkeypatch.setattr(tool_registry, "find_tool_entry", lambda tid: {"governance": meta})
    monkeypatch.setattr(ToolExecutor, "_resolve_impl_dir", lambda tid: tmp_path)
    monkeypatch.setattr(ToolExecutor, "_bump_usage", lambda *args: None)
    agent = DebugAgent(AgentSpec("dev", "dev"))
    agent._tool_runtime = ToolRuntime(Path.cwd())
    return agent, meta


async def test_first_attempt_once(debug, tmp_path):
    agent, _ = debug
    code = """def execute(path):
    with open(path, "a") as f:
        f.write("1")
    return {"status":"failed","message":"attempted"}
"""
    (tmp_path / "tool.py").write_text(code, encoding="utf8")
    count = tmp_path / "count"
    assert (await agent._tool_runtime._start_one("dev"))["status"] == "skipped"
    agent._tool_runtime.call = AsyncMock()
    result = await agent.call_tool("dev", {"path": str(count)})
    assert result["message"] == "attempted"
    assert count.read_text() == "1"
    agent._tool_runtime.call.assert_not_awaited()
    agent.config["use_tool_gateway"] = True
    assert (await agent.call_tool("dev"))["code"] == "ACCESS_DENIED"
    assert count.read_text() == "1"


async def test_worker_dispatch_boundary(debug, monkeypatch):
    agent, meta = debug
    meta.clear()
    meta.update(execution_mode="worker", side_effect="none", retry_policy="before_dispatch")
    execute = AsyncMock(return_value={"status": "success"})
    monkeypatch.setattr(ToolExecutor, "execute", execute)
    agent._tool_runtime.call = AsyncMock(return_value=None)
    assert (await agent.call_tool("dev"))["status"] == "success"
    execute.assert_awaited_once()
    execute.reset_mock()
    agent._tool_runtime.call.return_value = {"_runtime_error": True}
    assert (await agent.call_tool("dev"))["status"] == "unknown"
    execute.assert_not_awaited()
    meta["retry_policy"] = "never"
    agent._tool_runtime.call.return_value = None
    assert (await agent.call_tool("dev"))["dispatch_state"] == "not_dispatched"
    execute.assert_not_awaited()


async def test_registered_code_debug_signature(debug, tmp_path):
    agent, meta = debug
    code = "import socket\ndef execute(): return {'status':'success','data':1}"
    assert (await ToolExecutor.execute("dev", {}, code=code))["security_scan"]
    meta["trust_level"] = "trusted_boundary"
    manifest = {
        "resource_kind": "tool",
        "resource_id": "dev",
        "sha256": hashlib.sha256(code.encode()).hexdigest(),
        "allowed_imports": ["socket"],
    }
    (tmp_path / "trusted_boundaries.json").write_text(json.dumps([manifest]))
    assert (await ToolExecutor.execute("dev", {}, code=code))["data"] == 1
    assert ToolExecutor.execute_sync("dev", {}, code=code)["data"] == 1
    builder = ToolCodeBuilder()
    assert (await builder.sandbox_execute(code, {}, "dev"))["success"]
    changed = code + "\n"
    assert not (await builder.sandbox_execute(changed, {}, "dev"))["success"]
    assert (await ToolExecutor.execute("dev", {}, code=changed))["status"] == "failed"
    assert ToolExecutor.execute_sync("dev", {}, code=changed)["status"] == "failed"
    meta["execution_mode"] = "worker"
    assert (await agent._tool_runtime._start_one("dev"))["status"] == "skipped"


@pytest.mark.parametrize(
    ("meta", "limit"),
    [
        ({}, 1),
        ({"side_effect": "none"}, 10),
        ({"side_effect": "idempotent", "max_debug_rounds": 5}, 1),
        ({"side_effect": "none", "max_debug_rounds": 3}, 3),
    ],
)
async def test_debug_limit(debug, monkeypatch, meta, limit):
    _, current = debug
    current.clear()
    current.update(meta)
    assert debug_round_limit({"governance": meta}, 50) == (50 if limit == 10 else limit)
    builder = ToolCodeBuilder()

    async def rounds(spec, code, inputs, tid, maximum, stop):
        yield maximum

    monkeypatch.setattr(builder, "_auto_debug_loop", rounds)
    assert [n async for n in builder.auto_debug_stream("", "", {}, "dev", 10)] == [limit]


def test_draft_debug_cannot_raise_existing_limit():
    draft = ToolGovernanceMeta(side_effect="none", max_debug_rounds=5)
    assert debug_round_limit(None, 9) == 1
    assert debug_round_limit(None, 9, draft=draft) == 5
    assert debug_round_limit(None, 3, draft=draft) == 3
    assert debug_round_limit({"governance": {}}, 9, draft=draft) == 1
    entry = {"governance": {"side_effect": "none", "max_debug_rounds": 2}}
    assert debug_round_limit(entry, 9, draft=draft) == 2
    assert debug_round_limit(entry, 9, draft=ToolGovernanceMeta(side_effect="idempotent")) == 1


@pytest.mark.parametrize("stage", ["before_write", "drain", "bad_result"])
async def test_worker_reports_dispatch_state(debug, monkeypatch, stage):
    agent, meta = debug
    meta.clear()
    meta.update(execution_mode="worker", side_effect="none", retry_policy="before_dispatch")
    proc = Mock(returncode=None)
    proc.stdin.drain = AsyncMock()
    proc.stdout.readline = AsyncMock(return_value=b'{"event":"result","result":null}\n')
    if stage == "before_write":
        proc.stdin.write.side_effect = BrokenPipeError
    if stage == "drain":
        proc.stdin.drain.side_effect = BrokenPipeError
    runtime = agent._tool_runtime
    runtime._workers["dev"] = {"proc": proc, "ready": True}
    monkeypatch.setattr(ToolExecutor, "_reap", AsyncMock())
    run = AsyncMock(return_value={"status": "success"})
    monkeypatch.setattr(ToolExecutor, "execute", run)
    result = await agent.call_tool("dev")
    assert not runtime.status()
    if stage == "before_write":
        run.assert_awaited_once()
        assert result["status"] == "success"
    else:
        run.assert_not_awaited()
        assert result["status"] == "unknown"


async def test_debug_timeout_never_repeats(debug, monkeypatch):
    _, meta = debug
    meta.update(side_effect="none", max_debug_rounds=5)
    execute = AsyncMock(return_value={"status": "failed", "code": "TIMEOUT"})
    monkeypatch.setattr(ToolExecutor, "execute", execute)
    events = [
        e
        async for e in ToolCodeBuilder().auto_debug_stream(
            "", "def execute(): return {}", {}, "dev", 10
        )
    ]
    execute.assert_awaited_once()
    assert events[-1]["event"] == "stopped" and "未知" in events[-1]["message"]


@pytest.mark.parametrize("declared", [True, False])
async def test_no_direct_restricted_debug_or_worker(debug, declared, tmp_path):
    agent, meta = debug
    meta.update(execution_mode="worker")
    if declared:
        meta.update(allowed_callers=["dev"])
    else:
        policy = {
            "services": [{"service_id": "s", "agent_id": "dev"}],
            "tool_acl": [{"tool_id": "dev", "allowed_services": ["s"]}],
        }
        (tmp_path / "deployment.json").write_text(json.dumps(policy))
    code = "def execute(): return {'status':'success'}"
    assert (await ToolExecutor.execute("dev", {}, code=code))["code"] == "ACCESS_DENIED"
    assert ToolExecutor.execute_sync("dev", {}, code=code)["code"] == "ACCESS_DENIED"
    assert (await agent.call_tool("dev"))["code"] == "ACCESS_DENIED"
