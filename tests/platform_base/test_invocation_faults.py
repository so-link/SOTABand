"""Count external executions, independently of the runtime's operation records."""

import asyncio
import json
import runpy
import sys
from pathlib import Path

import pytest

from config.settings import RuntimeConfig, settings
from core.agent.base import AgentContext, AgentSpec
from core.agent.tool_runtime import ToolRuntime
from core.executor.tool_executor import ToolExecutor
from core.resource.builder.agent_builder import (
    CLASS_SKELETON,
    HEADER_TEMPLATE,
    TOOL_HELPER_TEMPLATE,
    AgentCodeBuilder,
)
from core.resource.builder.tool_builder import ToolCodeBuilder
from core.resource.registry import tool_registry

pytestmark = pytest.mark.unit


@pytest.fixture
def generated(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "runtime", RuntimeConfig(mode="workbench", release_root=tmp_path))
    meta = {"execution_mode": "worker", "side_effect": "none", "retry_policy": "before_dispatch"}
    monkeypatch.setattr(tool_registry, "find_tool_entry", lambda tid: {"governance": meta})
    monkeypatch.setattr(ToolExecutor, "_resolve_impl_dir", lambda tid: tmp_path)
    monkeypatch.setattr(ToolExecutor, "_bump_usage", lambda *args: None)
    code = HEADER_TEMPLATE.format(agent_name="probe", agent_id="probe") + CLASS_SKELETON.format(
        cls_name="Probe",
        description="probe",
        helper_methods=TOOL_HELPER_TEMPLATE.format(
            tool_id_safe="compute", tool_name="compute", tool_id="compute"
        ),
        execute_body=AgentCodeBuilder()._build_task_body([]),
    )
    path = tmp_path / "agent.py"
    path.write_text(code, encoding="utf-8")
    cls = runpy.run_path(str(path))["Probe"]
    spec = AgentSpec("probe", "probe")
    spec.flow = [{"tool": "compute", "params": {}}]
    agent = cls(spec)
    agent._tool_runtime = ToolRuntime(Path.cwd())
    monkeypatch.setattr(agent, "_log_step", lambda *args, **kw: None)
    return agent


def counter_tool(path, outcome):
    return f"""def execute():
    with open({str(path)!r},"a") as stream:
        stream.write("1")
    {outcome}
"""


async def test_k08_worker_pipe_lost_after_external_write(generated, tmp_path):
    count = tmp_path / "calls"
    # A fallback subprocess executes this second implementation if the worker
    # loses a reply and the caller incorrectly treats that as a non-send.
    (tmp_path / "tool.py").write_text(counter_tool(count, "return {'status':'success'}"))
    script = """import sys
if sys.stdin.readline():
    with open(sys.argv[1],"a") as stream:
        stream.write("1")
"""
    worker = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        script,
        str(count),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    generated._tool_runtime._workers["compute"] = {"proc": worker, "ready": True}
    try:
        reply = await asyncio.wait_for(generated.call_tool("compute"), 5)
        assert reply["status"] == reply["dispatch_state"] == "unknown"
        assert count.read_text() == "1"
        assert not generated._tool_runtime.status()
    finally:
        if worker.returncode is None:
            worker.kill()
            await worker.wait()


async def test_k08_auto_debug_no_retry_on_lost_reply(generated, tmp_path):
    count = tmp_path / "calls"
    code = counter_tool(count, "raise SystemExit(7)")
    events = [e async for e in ToolCodeBuilder().auto_debug_stream("", code, {}, "compute", 5)]
    assert events[-1]["event"] == "stopped" and "未知" in events[-1]["message"]
    assert [e["round"] for e in events if e["event"] == "round_start"] == [1]
    assert count.read_text() == "1"


async def test_k12_restricted_template_worker_and_debug(generated, tmp_path):
    count = tmp_path / "calls"
    code = counter_tool(count, "return {'status':'success'}")
    (tmp_path / "tool.py").write_text(code)
    policy = {
        "services": [{"service_id": "svc", "agent_id": "other"}],
        "tool_acl": [{"tool_id": "compute", "allowed_services": ["svc"]}],
    }
    (tmp_path / "deployment.json").write_text(json.dumps(policy))
    assert generated._call_tool_compute()["code"] == "ACCESS_DENIED"
    assert (await generated._tool_runtime.call("compute", {}))["code"] == "ACCESS_DENIED"
    assert (await ToolExecutor.execute("compute", {}))["code"] == "ACCESS_DENIED"
    result = await ToolCodeBuilder().sandbox_execute(code, {}, "compute")
    assert not result["success"] and "ACCESS_DENIED" in result["stdout"]
    events = [e async for e in generated.execute(AgentContext("probe", "session"))]
    assert any(e["event"] == "error" for e in events)
    assert not count.exists()
