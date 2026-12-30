"""真实执行器和临时用户资源。观测仅访问回环假网关，PTZ 仅生成计划。"""

import json
import shutil

from config.settings import settings
from core import user_paths
from core.executor.tool_executor import ToolExecutor
from tests.test_robot_tools import TOKEN, TOOLS_DIR, FakeGatewayServer


async def test_robot_executor_offline(tmp_path, monkeypatch):
    monkeypatch.setattr(settings.runtime, "mode", "workbench")
    monkeypatch.setattr(settings.runtime, "release_root", tmp_path / "release")
    monkeypatch.setattr(user_paths, "USER_HOME_ROOT", tmp_path / "users")
    monkeypatch.setattr(user_paths, "PROJECT_ROOT", tmp_path)
    tools = user_paths.user_home() / "tools"
    tools.mkdir(parents=True)
    shutil.copyfile(TOOLS_DIR / "registry.json", tools / "registry.json")
    for tool in ("robot-observe", "ptz-closed-loop-control"):
        impl = tools / "implementations" / tool
        impl.mkdir(parents=True)
        for name in ("tool.py", "spec.md"):
            shutil.copyfile(TOOLS_DIR / "implementations" / tool / name, impl / name)
    with FakeGatewayServer() as server:
        (tmp_path / ".env.robot.local").write_text(
            f"ROBOT_GATEWAY_URL={server.base_url}\nROBOT_TOKEN={TOKEN}\n", encoding="utf-8"
        )
        result = await ToolExecutor.execute("robot-observe", {"mode": "capabilities"}, timeout=20)
        assert result["status"] == "success", result
        assert json.loads(result["data"]["text"])["data"]["sn"] == "FAKE-ASTRALL-001"
    result = await ToolExecutor.execute(
        "ptz-closed-loop-control", {"mode": "test", "dry_run": True}, timeout=20
    )
    assert result["status"] == "success", result
    plan = json.loads(result["data"]["text"])
    assert plan["planned_only"] and plan["steps"]
    assert all(step["dispatched"] is False for step in plan["steps"])
