"""D1-01 回归测试：Agent 沙箱调试必须继承发起者真实身份并保持多用户隔离。

覆盖范围（全部使用 tmp_path 隔离，不触碰真实用户目录与 A01 实训数据）：
- 任务式（task）：私有工具、同名私有副本优先于系统公共版、公共工具兜底、
  跨用户私有工具隔离、防参数伪造 user_id、不生成 spurious debug/ 目录；
- 交互式（interactive）：经模板同步辅助方法（ToolExecutor.execute_sync）调用
  私有/公共工具的身份与隔离；
- Web 服务式（web-service）：SOTABAND_OWNER_UID 注入，WebServiceHost 与
  ToolRuntime 使用发起者身份而非回退系统用户 "100"；
- 文件凭证（file_id）与数据集凭证（dataset:... / ApiDataGet）：私有隔离与公共共享；
- HTTP 路由端到端（POST /api/agent/auto-debug）：多用户 Bearer 令牌经 SSE
  后台任务传递身份，不丢上下文、不跨账号串号；
- 无头（onboard）模式：仍强制 device_uid 与 release_root 边界，不被工作台调试绕过。
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from pathlib import Path

import pytest

from core import user_files, user_paths
from core.auth.session import AuthUser, reset_current_user, set_current_user
from core.resource.builder.agent_builder import AgentCodeBuilder

pytestmark = pytest.mark.unit


# ────────────────────────── 隔离夹具与辅助函数 ──────────────────────────


def _write_tool(root: Path, uid: str, tool_id: str, code: str, *, name: str = "") -> None:
    """在隔离用户目录下创建一个最小工具（含 registry 条目与 tool.py）。"""
    tools_dir = root / uid / "tools"
    impl_dir = tools_dir / "implementations" / tool_id
    impl_dir.mkdir(parents=True, exist_ok=True)
    (impl_dir / "tool.py").write_text(code, encoding="utf-8")

    reg_file = tools_dir / "registry.json"
    entries = json.loads(reg_file.read_text(encoding="utf-8")) if reg_file.exists() else []
    entries = [e for e in entries if e.get("id") != tool_id]
    entries.append(
        {
            "id": tool_id,
            "name": name or tool_id,
            "owner": uid,
            "visibility": "public" if uid == user_paths.SYSTEM_UID else "private",
            "status": "active",
            "governance": {
                "execution_mode": "one_shot",
                "side_effect": "none",
                "retry_policy": "never",
                "trust_level": "standard",
            },
        }
    )
    reg_file.write_text(json.dumps(entries, ensure_ascii=False, indent=2), encoding="utf-8")


def _write_dataset(
    root: Path,
    uid: str,
    ds_id: str,
    filename: str,
    content: str,
    *,
    visibility: str = "private",
) -> None:
    """在隔离用户目录下创建一个最小数据集（含 registry 条目与样本文件）。"""
    data_dir = root / uid / "data"
    ds_dir = data_dir / "datasets" / ds_id
    ds_dir.mkdir(parents=True, exist_ok=True)
    (ds_dir / filename).write_text(content, encoding="utf-8")

    reg_file = data_dir / "registry.json"
    entries = json.loads(reg_file.read_text(encoding="utf-8")) if reg_file.exists() else []
    entries = [e for e in entries if e.get("id") != ds_id]
    entries.append(
        {
            "id": ds_id,
            "name": ds_id,
            "owner": uid,
            "visibility": visibility,
            "status": "active",
            "data_path": f"datasets/{ds_id}",
        }
    )
    reg_file.write_text(json.dumps(entries, ensure_ascii=False, indent=2), encoding="utf-8")


@contextmanager
def _as_user(uid: str, username: str = "u", role: str = "user"):
    token = set_current_user(AuthUser(id=uid, username=username, role=role))
    try:
        yield
    finally:
        reset_current_user(token)


def _parse_stdout_events(stdout: str) -> list[dict]:
    events: list[dict] = []
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return events


@pytest.fixture()
def isolated_env(tmp_path, monkeypatch):
    """隔离 USER_HOME_ROOT、SOTABAND_HOME、认证目录与连接池。"""
    from core import auth as auth_mod
    from core.resource.registry import data_registry

    root = tmp_path / "SB-USER"
    for uid in ("0", "100", "1000", "1001"):
        (root / uid).mkdir(parents=True)

    monkeypatch.setattr(user_paths, "USER_HOME_ROOT", root)
    monkeypatch.setenv("SOTABAND_HOME", str(root))
    for key in (
        "SOTABAND_USER_ID",
        "SOTABAND_USER_HOME",
        "SOTABAND_OWNER_UID",
        "http_proxy",
        "https_proxy",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "all_proxy",
        "ALL_PROXY",
    ):
        monkeypatch.delenv(key, raising=False)

    monkeypatch.setattr(auth_mod, "USERS_DIR", tmp_path / "auth")
    monkeypatch.setattr(auth_mod, "USERS_FILE", tmp_path / "auth" / "users.json")
    monkeypatch.setattr(auth_mod, "SECRET_FILE", tmp_path / "auth" / "secret.key")
    monkeypatch.delenv("SOTABAND_AUTH_SECRET", raising=False)
    monkeypatch.delenv("SOTABAND_ROOT_PASSWORD", raising=False)

    user_files._pool.reset()
    data_registry._claimed_uids.clear()

    # 1) 用户 0（超管 / 单用户）私有工具：复现 D1-01 核价器
    _write_tool(
        root,
        "0",
        "shop-net-price",
        (
            "from decimal import Decimal, ROUND_HALF_UP\n"
            "def execute(amount, rate):\n"
            "    a = Decimal(str(amount))\n"
            "    r = Decimal(str(rate))\n"
            "    final = (a * r).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)\n"
            "    saved = (a - final).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)\n"
            "    return {'status': 'success', 'data': {\n"
            "        'final_price': float(final), 'saved': float(saved), 'currency': 'CNY',\n"
            "    }}\n"
        ),
        name="订单核价器",
    )

    # 2) 系统用户 100 公共工具：纯公共工具 + 被用户 1000 fork 覆盖的同名工具
    _write_tool(
        root,
        "100",
        "pub-calc",
        "def execute(x=1):\n    return {'status': 'success', 'data': {'origin': 'system', 'x': x}}\n",
        name="公共计算器",
    )
    _write_tool(
        root,
        "100",
        "shared-fork",
        "def execute():\n    return {'status': 'success', 'data': {'origin': 'system'}}\n",
        name="可覆写公共工具",
    )

    # 3) 普通用户 1000（alice）：私有工具 + 同名私有副本
    _write_tool(
        root,
        "1000",
        "alice-priv",
        (
            "import os\n"
            "def execute():\n"
            "    return {'status': 'success', 'data': {\n"
            "        'origin': 'alice',\n"
            "        'env_uid': os.environ.get('SOTABAND_USER_ID'),\n"
            "    }}\n"
        ),
        name="Alice私有工具",
    )
    _write_tool(
        root,
        "1000",
        "shared-fork",
        "def execute():\n    return {'status': 'success', 'data': {'origin': 'alice-fork'}}\n",
        name="可覆写公共工具",
    )

    # 4) 普通用户 1001（bob）：私有工具（无 shared-fork 副本）
    _write_tool(
        root,
        "1001",
        "bob-priv",
        "def execute():\n    return {'status': 'success', 'data': {'origin': 'bob'}}\n",
        name="Bob私有工具",
    )

    # 5) 公共读文件工具：用于验证 file_id 与 dataset:... 凭证解析
    _write_tool(
        root,
        "100",
        "read-text-file",
        (
            "from pathlib import Path\n"
            "def execute(file_path):\n"
            "    p = Path(str(file_path))\n"
            "    if not p.is_file():\n"
            "        return {'status': 'failed', 'message': f'file_not_found:{file_path}'}\n"
            "    return {'status': 'success', 'data': {\n"
            "        'text': p.read_text(encoding='utf-8'),\n"
            "        'resolved': str(p),\n"
            "    }}\n"
        ),
        name="读文本工具",
    )

    yield root
    user_files._pool.reset()
    data_registry._claimed_uids.clear()


# ────────────────────────── 任务式（task）沙箱调试 ──────────────────────────

_TASK_TOOL_CALL_AGENT = """
import json
import os
from pathlib import Path
from core.agent.base import BaseAgent
from core.user_paths import current_uid, user_home


class TaskDebugProbe(BaseAgent):
    async def execute(self, ctx, **kwargs):
        tool_id = kwargs["tool_id"]
        tool_params = kwargs.get("tool_params") or {}
        log_dir = user_home() / "agent_logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        (log_dir / f"{self.agent_id}.log").write_text(ctx.user_id, encoding="utf-8")
        res = await self.call_tool(tool_id, tool_params)
        if res.get("status") != "success":
            yield {"event": "error", "data": {"message": res.get("message", "failed")}}
            yield {"event": "done", "data": {"messageId": ctx.session_id}}
            return
        payload = {
            "ctx_uid": ctx.user_id,
            "ctx_session": ctx.session_id,
            "current_uid": current_uid(),
            "cwd": str(Path.cwd()),
            "home_root": os.environ["SOTABAND_HOME"],
            "user_home": os.environ["SOTABAND_USER_HOME"],
            "tool_data": res.get("data"),
        }
        yield {"event": "content", "data": {"text": json.dumps(payload, ensure_ascii=False)}}
        yield {"event": "done", "data": {"messageId": ctx.session_id}}
"""


@pytest.mark.asyncio
async def test_task_debug_root_calls_private_tool_and_no_debug_dir(isolated_env):
    """复现 D1-01：用户 0 沙箱调试任务式 Agent 能调用私有 shop-net-price，且不生成 debug/ 目录。"""
    builder = AgentCodeBuilder()
    with _as_user("0", "root", "admin"):
        res = await builder._run_agent_once(
            code=_TASK_TOOL_CALL_AGENT,
            spec_md="role: task\n",
            role="task",
            test_input={
                "tool_id": "shop-net-price",
                "tool_params": {"amount": "200", "rate": "0.8"},
            },
            agent_id="shop-price-checker",
            round_timeout=30,
        )

    assert res["success"] is True, res
    events = _parse_stdout_events(res["stdout"])
    content = next(e["data"]["text"] for e in events if e.get("event") == "content")
    data = json.loads(content)
    assert data["ctx_uid"] == "0"
    assert data["current_uid"] == "0"
    assert data["ctx_session"].startswith("debug:_debug-shop-price-checker-")
    assert data["tool_data"] == {"final_price": 160.0, "saved": 40.0, "currency": "CNY"}

    # 不再凭空生成 <HOME>/debug/ 目录；步骤日志落入发起者 0 的目录；临时沙箱已清理
    assert not (isolated_env / "debug").exists()
    logs = list((isolated_env / "0" / "agent_logs").glob("_debug-shop-price-checker-*.log"))
    assert len(logs) == 1
    assert logs[0].read_text(encoding="utf-8") == "0"
    assert not list((isolated_env / "0" / "agents" / "implementations").glob("_debug-*"))


@pytest.mark.asyncio
async def test_task_debug_relative_home_survives_cwd_change(isolated_env, monkeypatch):
    """相对 SOTABAND_HOME 以启动工作台的目录为基准，子进程切换 cwd 后仍能找到两层资源。"""
    monkeypatch.chdir(isolated_env.parent)
    relative_root = Path(isolated_env.name)
    monkeypatch.setattr(user_paths, "USER_HOME_ROOT", relative_root)
    monkeypatch.setenv("SOTABAND_HOME", str(relative_root))
    home = isolated_env / "1000"
    builder = AgentCodeBuilder()

    with _as_user("1000", "alice"):
        for tool_id, origin in (("alice-priv", "alice"), ("pub-calc", "system")):
            res = await builder._run_agent_once(
                _TASK_TOOL_CALL_AGENT, "role: task\n", "task",
                {"tool_id": tool_id}, "relative-root", round_timeout=30,
            )
            assert res["success"] is True, res
            events = _parse_stdout_events(res["stdout"])
            data = json.loads(next(e["data"]["text"] for e in events if e.get("event") == "content"))
            assert data["tool_data"]["origin"] == origin
            assert Path(data["home_root"]) == isolated_env
            assert Path(data["user_home"]) == home
            assert Path(data["cwd"]) == home.resolve()

    assert len(list((home / "agent_logs").glob("_debug-relative-root-*.log"))) == 2
    assert not (home / relative_root).exists()
    assert not list((home / "agents" / "implementations").glob("_debug-*"))


@pytest.mark.asyncio
async def test_task_debug_multiuser_isolation_fork_and_public(isolated_env):
    """普通用户私有工具、同名私有副本优先、公共工具兜底、跨用户隔离与系统代管边界。"""
    builder = AgentCodeBuilder()

    # Alice(1000): 私有工具成功
    with _as_user("1000", "alice", "user"):
        r_priv = await builder._run_agent_once(
            _TASK_TOOL_CALL_AGENT, "role: task\n", "task",
            {"tool_id": "alice-priv", "tool_params": {}}, "probe", round_timeout=30,
        )
    assert r_priv["success"] is True, r_priv
    d_priv = json.loads(
        next(e["data"]["text"] for e in _parse_stdout_events(r_priv["stdout"]) if e.get("event") == "content")
    )
    assert d_priv["ctx_uid"] == "1000"
    assert d_priv["tool_data"] == {"origin": "alice", "env_uid": "1000"}

    # Alice(1000): 同名私有副本覆盖系统公共工具
    with _as_user("1000", "alice", "user"):
        r_fork = await builder._run_agent_once(
            _TASK_TOOL_CALL_AGENT, "role: task\n", "task",
            {"tool_id": "shared-fork", "tool_params": {}}, "probe", round_timeout=30,
        )
    assert r_fork["success"] is True, r_fork
    d_fork = json.loads(
        next(e["data"]["text"] for e in _parse_stdout_events(r_fork["stdout"]) if e.get("event") == "content")
    )
    assert d_fork["tool_data"] == {"origin": "alice-fork"}

    # Alice(1000): 公共工具兜底可用
    with _as_user("1000", "alice", "user"):
        r_pub = await builder._run_agent_once(
            _TASK_TOOL_CALL_AGENT, "role: task\n", "task",
            {"tool_id": "pub-calc", "tool_params": {"x": 7}}, "probe", round_timeout=30,
        )
    assert r_pub["success"] is True, r_pub
    d_pub = json.loads(
        next(e["data"]["text"] for e in _parse_stdout_events(r_pub["stdout"]) if e.get("event") == "content")
    )
    assert d_pub["tool_data"] == {"origin": "system", "x": 7}

    # Alice(1000) 不能访问 Bob(1001) 或 root(0) 的私有工具，且参数里的 user_id 不能提权伪造
    with _as_user("1000", "alice", "user"):
        r_cross = await builder._run_agent_once(
            _TASK_TOOL_CALL_AGENT, "role: task\n", "task",
            {"tool_id": "bob-priv", "tool_params": {}, "user_id": "1001"}, "probe", round_timeout=30,
        )
    assert r_cross["success"] is False
    assert "1001" not in r_cross["stderr"]

    # Bob(1001): 同名工具走系统公共原版（不串到 Alice 的私有副本），能调用自己的私有工具
    with _as_user("1001", "bob", "user"):
        r_bob_fork = await builder._run_agent_once(
            _TASK_TOOL_CALL_AGENT, "role: task\n", "task",
            {"tool_id": "shared-fork", "tool_params": {}}, "probe", round_timeout=30,
        )
        r_bob_cross = await builder._run_agent_once(
            _TASK_TOOL_CALL_AGENT, "role: task\n", "task",
            {"tool_id": "alice-priv", "tool_params": {}}, "probe", round_timeout=30,
        )
    assert r_bob_fork["success"] is True, r_bob_fork
    d_bob = json.loads(
        next(e["data"]["text"] for e in _parse_stdout_events(r_bob_fork["stdout"]) if e.get("event") == "content")
    )
    assert d_bob["ctx_uid"] == "1001"
    assert d_bob["tool_data"] == {"origin": "system"}
    assert r_bob_cross["success"] is False

    # 系统代管（uid=100）：只见公共资源，不见用户 0/1000 私有工具
    with _as_user("100", "system", "system"):
        r_sys_ok = await builder._run_agent_once(
            _TASK_TOOL_CALL_AGENT, "role: task\n", "task",
            {"tool_id": "shared-fork", "tool_params": {}}, "probe", round_timeout=30,
        )
        r_sys_priv = await builder._run_agent_once(
            _TASK_TOOL_CALL_AGENT, "role: task\n", "task",
            {"tool_id": "shop-net-price", "tool_params": {"amount": 200, "rate": 0.8}},
            "probe", round_timeout=30,
        )
    assert r_sys_ok["success"] is True, r_sys_ok
    assert r_sys_priv["success"] is False
    assert not (isolated_env / "debug").exists()


# ────────────────────────── 交互式（interactive）沙箱调试 ──────────────────────────

_INTERACTIVE_AGENT = """
import json
from core.agent.base import BaseAgent
from core.executor.tool_executor import ToolExecutor


class InteractiveProbe(BaseAgent):
    def _call_tool_target(self, tool_id: str) -> dict:
        return ToolExecutor.execute_sync(tool_id, {})

    async def execute(self, ctx, **kwargs):
        tool_id = kwargs.get("content", "").strip()
        res = self._call_tool_target(tool_id)
        if res.get("status") != "success":
            yield {"event": "error", "data": {"message": res.get("message", "failed")}}
            yield {"event": "done", "data": {"messageId": ctx.session_id}}
            return
        yield {
            "event": "content",
            "data": {"text": json.dumps({
                "ctx_uid": ctx.user_id,
                "ctx_session": ctx.session_id,
                "tool_data": res.get("data"),
            }, ensure_ascii=False)},
        }
        yield {"event": "done", "data": {"messageId": ctx.session_id}}
"""


@pytest.mark.asyncio
async def test_interactive_debug_identity_and_isolation(isolated_env):
    """交互式 Agent 经 ToolExecutor.execute_sync 调用私有/副本工具，严格按发起者隔离。"""
    builder = AgentCodeBuilder()
    with _as_user("1000", "alice", "user"):
        ok = await builder._run_agent_once(
            _INTERACTIVE_AGENT, "role: interactive\n", "interactive",
            {"content": "alice-priv"}, "chat-probe", round_timeout=30,
        )
        denied = await builder._run_agent_once(
            _INTERACTIVE_AGENT, "role: interactive\n", "interactive",
            {"content": "bob-priv"}, "chat-probe", round_timeout=30,
        )

    assert ok["success"] is True, ok
    payload = json.loads(
        next(e["data"]["text"] for e in _parse_stdout_events(ok["stdout"]) if e.get("event") == "content")
    )
    assert payload["ctx_uid"] == "1000"
    assert payload["ctx_session"].startswith("debug:_debug-chat-probe-")
    assert payload["tool_data"] == {"origin": "alice", "env_uid": "1000"}
    assert denied["success"] is False
    assert not (isolated_env / "debug").exists()


# ────────────────────────── Web 服务式（web-service）沙箱调试 ──────────────────────────

_WEB_SERVICE_SPEC = """# 核价服务
role: web-service

```server
{"host": "127.0.0.1", "port": 18999}
```

```apis
[
  {
    "name": "check",
    "method": "POST",
    "path": "/check",
    "params": [
      {"name": "tool_id", "type": "string", "required": true},
      {"name": "tool_params", "type": "object", "required": false}
    ]
  }
]
```
"""

_WEB_SERVICE_AGENT = """
from core.agent.base import BaseAgent
from core.user_paths import current_uid


class WebProbe(BaseAgent):
    async def execute(self, ctx, **kwargs):
        req = kwargs.get("params") or {}
        tool_id = req.get("tool_id", "")
        tool_params = req.get("tool_params") or {}
        res = await self.call_tool(tool_id, tool_params)
        if res.get("status") != "success":
            yield {"event": "error", "data": {"message": res.get("message", "failed")}}
            return
        yield {
            "event": "result",
            "data": {
                "response": {
                    "ctx_uid": ctx.user_id,
                    "owner_uid": self.owner_uid,
                    "current_uid": current_uid(),
                    "tool_data": res.get("data"),
                }
            },
        }
"""


@pytest.mark.asyncio
async def test_web_service_debug_inherits_initiator_owner_uid(isolated_env):
    """Web 服务式 Agent 沙箱调试注入 SOTABAND_OWNER_UID，不再回退系统用户 100。"""
    builder = AgentCodeBuilder()

    # Alice(1000)：可调用自己的私有工具，且同名副本优先于系统公共版
    with _as_user("1000", "alice", "user"):
        r_priv = await builder._run_agent_once(
            _WEB_SERVICE_AGENT, _WEB_SERVICE_SPEC, "web-service",
            {"tool_id": "alice-priv"}, "svc-probe", round_timeout=30,
        )
        r_fork = await builder._run_agent_once(
            _WEB_SERVICE_AGENT, _WEB_SERVICE_SPEC, "web-service",
            {"tool_id": "shared-fork"}, "svc-probe", round_timeout=30,
        )
        r_cross = await builder._run_agent_once(
            _WEB_SERVICE_AGENT, _WEB_SERVICE_SPEC, "web-service",
            {"tool_id": "bob-priv"}, "svc-probe", round_timeout=30,
        )

    assert r_priv["success"] is True, r_priv
    body_priv = json.loads(r_priv["stdout"].splitlines()[-1])
    assert body_priv["ctx_uid"] == "1000"
    assert body_priv["owner_uid"] == "1000"
    assert body_priv["current_uid"] == "1000"
    assert body_priv["tool_data"] == {"origin": "alice", "env_uid": "1000"}

    assert r_fork["success"] is True, r_fork
    body_fork = json.loads(r_fork["stdout"].splitlines()[-1])
    assert body_fork["tool_data"] == {"origin": "alice-fork"}

    assert r_cross["success"] is False

    # Bob(1001)：同名工具命中系统公共原版，不可见 Alice 私有工具
    with _as_user("1001", "bob", "user"):
        r_bob_fork = await builder._run_agent_once(
            _WEB_SERVICE_AGENT, _WEB_SERVICE_SPEC, "web-service",
            {"tool_id": "shared-fork"}, "svc-probe", round_timeout=30,
        )
        r_bob_cross = await builder._run_agent_once(
            _WEB_SERVICE_AGENT, _WEB_SERVICE_SPEC, "web-service",
            {"tool_id": "alice-priv"}, "svc-probe", round_timeout=30,
        )
    assert r_bob_fork["success"] is True, r_bob_fork
    assert json.loads(r_bob_fork["stdout"].splitlines()[-1])["tool_data"] == {"origin": "system"}
    assert r_bob_cross["success"] is False


# ────────────────────────── 文件与数据集引用隔离 ──────────────────────────

_FILE_AND_DATASET_AGENT = """
import json
from core.agent.base import BaseAgent
from core.api.implementations.api_data import ApiDataGet


class ResourceProbe(BaseAgent):
    async def execute(self, ctx, **kwargs):
        file_ref = kwargs["file_ref"]
        ds_name = kwargs["ds_name"]
        file_res = await self.call_tool("read-text-file", {"file_path": file_ref})
        ds_res = ApiDataGet.call(name=ds_name)
        yield {
            "event": "content",
            "data": {"text": json.dumps({
                "ctx_uid": ctx.user_id,
                "file_res": file_res,
                "ds_found": ds_res.get("dataset") is not None,
                "ds_id": (ds_res.get("dataset") or {}).get("id"),
            }, ensure_ascii=False)},
        }
        yield {"event": "done", "data": {"messageId": ctx.session_id}}
"""


@pytest.mark.asyncio
async def test_debug_file_id_and_dataset_isolation(isolated_env):
    """沙箱调试中 file_id、dataset:<id>/<rel> 与 ApiDataGet 严格按发起者身份解析与隔离。"""
    # 注册 Alice(1000) 的私有文件与私有数据集，以及系统 100 的公共数据集
    with _as_user("1000", "alice", "user"):
        up = user_paths.user_home() / "uploads"
        up.mkdir(parents=True, exist_ok=True)
        alice_file = up / "alice_secret.txt"
        alice_file.write_text("ALICE_SECRET_DATA", encoding="utf-8")
        alice_fid = user_files.register(alice_file)["file_id"]

    _write_dataset(isolated_env, "1000", "ds-alice", "note.txt", "ALICE_DS_TEXT", visibility="private")
    _write_dataset(isolated_env, "1001", "ds-bob", "bob.txt", "BOB_DS_TEXT", visibility="private")
    _write_dataset(isolated_env, "100", "ds-pub", "pub.txt", "PUBLIC_DS_TEXT", visibility="public")

    builder = AgentCodeBuilder()

    # Alice(1000)：可解析自己的 file_id、自己的私有数据集、公共数据集，不可见 Bob 私有数据集
    with _as_user("1000", "alice", "user"):
        r_a1 = await builder._run_agent_once(
            _FILE_AND_DATASET_AGENT, "role: task\n", "task",
            {"file_ref": alice_fid, "ds_name": "ds-alice"}, "res-probe", round_timeout=30,
        )
        r_a2 = await builder._run_agent_once(
            _FILE_AND_DATASET_AGENT, "role: task\n", "task",
            {"file_ref": "dataset:ds-alice/note.txt", "ds_name": "ds-bob"},
            "res-probe", round_timeout=30,
        )
        r_a3 = await builder._run_agent_once(
            _FILE_AND_DATASET_AGENT, "role: task\n", "task",
            {"file_ref": "dataset:ds-pub/pub.txt", "ds_name": "ds-alice"},
            "res-probe", round_timeout=30,
        )
    assert r_a1["success"] is True, r_a1
    p_a1 = json.loads(
        next(e["data"]["text"] for e in _parse_stdout_events(r_a1["stdout"]) if e.get("event") == "content")
    )
    assert p_a1["ctx_uid"] == "1000"
    assert p_a1["file_res"]["status"] == "success"
    assert p_a1["file_res"]["data"]["text"] == "ALICE_SECRET_DATA"
    assert p_a1["ds_found"] is True and p_a1["ds_id"] == "ds-alice"

    assert r_a2["success"] is True, r_a2
    p_a2 = json.loads(
        next(e["data"]["text"] for e in _parse_stdout_events(r_a2["stdout"]) if e.get("event") == "content")
    )
    assert p_a2["file_res"]["status"] == "success"
    assert p_a2["file_res"]["data"]["text"] == "ALICE_DS_TEXT"
    assert p_a2["ds_found"] is False

    assert r_a3["success"] is True, r_a3
    p_a3 = json.loads(
        next(e["data"]["text"] for e in _parse_stdout_events(r_a3["stdout"]) if e.get("event") == "content")
    )
    assert p_a3["file_res"]["status"] == "success"
    assert p_a3["file_res"]["data"]["text"] == "PUBLIC_DS_TEXT"

    # Bob(1001)：无法解析 Alice 的 file_id / 私有数据集，但可见自己的数据集与公共数据集
    with _as_user("1001", "bob", "user"):
        r_b1 = await builder._run_agent_once(
            _FILE_AND_DATASET_AGENT, "role: task\n", "task",
            {"file_ref": alice_fid, "ds_name": "ds-alice"}, "res-probe", round_timeout=30,
        )
        r_b2 = await builder._run_agent_once(
            _FILE_AND_DATASET_AGENT, "role: task\n", "task",
            {"file_ref": "dataset:ds-pub/pub.txt", "ds_name": "ds-bob"},
            "res-probe", round_timeout=30,
        )
    assert r_b1["success"] is True, r_b1
    p_b1 = json.loads(
        next(e["data"]["text"] for e in _parse_stdout_events(r_b1["stdout"]) if e.get("event") == "content")
    )
    assert p_b1["ctx_uid"] == "1001"
    assert p_b1["file_res"]["status"] == "failed"
    assert p_b1["ds_found"] is False

    assert r_b2["success"] is True, r_b2
    p_b2 = json.loads(
        next(e["data"]["text"] for e in _parse_stdout_events(r_b2["stdout"]) if e.get("event") == "content")
    )
    assert p_b2["file_res"]["status"] == "success"
    assert p_b2["file_res"]["data"]["text"] == "PUBLIC_DS_TEXT"
    assert p_b2["ds_found"] is True and p_b2["ds_id"] == "ds-bob"

    # Web 服务式同样遵循 file_id 隔离
    with _as_user("1000", "alice", "user"):
        r_ws_ok = await builder._run_agent_once(
            _WEB_SERVICE_AGENT, _WEB_SERVICE_SPEC, "web-service",
            {"tool_id": "read-text-file", "tool_params": {"file_path": alice_fid}},
            "ws-file", round_timeout=30,
        )
    with _as_user("1001", "bob", "user"):
        r_ws_deny = await builder._run_agent_once(
            _WEB_SERVICE_AGENT, _WEB_SERVICE_SPEC, "web-service",
            {"tool_id": "read-text-file", "tool_params": {"file_path": alice_fid}},
            "ws-file", round_timeout=30,
        )
    assert r_ws_ok["success"] is True, r_ws_ok
    assert json.loads(r_ws_ok["stdout"].splitlines()[-1])["tool_data"]["text"] == "ALICE_SECRET_DATA"
    assert r_ws_deny["success"] is False


# ────────────────────────── HTTP 路由端到端（SSE + 多用户令牌）──────────────────────────

def test_http_auto_debug_propagates_authenticated_user_through_sse(isolated_env, monkeypatch):
    """POST /api/agent/auto-debug 经 auth 中间件与 SSE 异步生产者真实传递多用户身份。"""
    from fastapi.testclient import TestClient

    from app.main import app
    from core.auth import create_user, issue_token
    from tests.api import _stream_support as S

    monkeypatch.setenv("SOTABAND_ROOT_PASSWORD", "test-root-pw")
    alice = create_user("alice", "alice-password")
    bob = create_user("bob", "bob-password")
    alice_uid = str(alice["id"])
    bob_uid = str(bob["id"])
    _write_tool(
        isolated_env,
        alice_uid,
        "alice-http-priv",
        (
            "import os\n"
            "def execute():\n"
            "    return {'status': 'success', 'data': {'env_uid': os.environ.get('SOTABAND_USER_ID')}}\n"
        ),
        name="AliceHTTP私有工具",
    )
    alice_token = issue_token(alice)
    bob_token = issue_token(bob)

    # 限制 1 轮避免失败分支触发外部 LLM 请求
    monkeypatch.setattr(
        "core.resource.builder.agent_builder.get_debug_max_rounds", lambda: 1
    )

    with TestClient(app, base_url="http://127.0.0.1") as client:
        # Alice 调用自己的私有工具：真实子进程一次通过
        ev_alice = S.read_sse(
            client,
            "POST",
            "/api/agent/auto-debug",
            headers={"Authorization": f"Bearer {alice_token}"},
            data={
                "spec_md": "role: task\n",
                "agent_id": "http-probe",
                "agent_name": "HTTP探测",
                "role": "task",
                "code": _TASK_TOOL_CALL_AGENT,
                "test_input_json": json.dumps({"tool_id": "alice-http-priv", "tool_params": {}}),
            },
        )
        alice_done = dict(ev_alice).get("done")
        assert alice_done and alice_done.get("success") is True, ev_alice
        exec_ev = dict(ev_alice).get("exec_result") or {}
        content = next(
            e["data"]["text"]
            for e in _parse_stdout_events(exec_ev.get("stdout", ""))
            if e.get("event") == "content"
        )
        parsed = json.loads(content)
        assert parsed["ctx_uid"] == alice_uid
        assert parsed["tool_data"] == {"env_uid": alice_uid}
        assert list((isolated_env / alice_uid / "logs").glob("agent_http-probe_*.md"))
        assert not (isolated_env / "debug").exists()

        # Bob 用自己的令牌调用 Alice 的私有工具（即使参数夹带 Alice 的 user_id）：被隔离拒绝
        ev_bob = S.read_sse(
            client,
            "POST",
            "/api/agent/auto-debug",
            headers={"Authorization": f"Bearer {bob_token}"},
            data={
                "spec_md": "role: task\n",
                "agent_id": "http-probe",
                "agent_name": "HTTP探测",
                "role": "task",
                "code": _TASK_TOOL_CALL_AGENT,
                "test_input_json": json.dumps(
                    {"tool_id": "alice-http-priv", "tool_params": {}, "user_id": alice_uid}
                ),
            },
        )
        bob_done = dict(ev_bob).get("done")
        assert bob_done and bob_done.get("success") is False, ev_bob
        assert list((isolated_env / bob_uid / "logs").glob("agent_http-probe_*.md"))


# ────────────────────────── 无头（onboard）边界保持 ──────────────────────────

@pytest.mark.asyncio
async def test_onboard_mode_preserves_release_boundary(tmp_path, monkeypatch):
    """无头模式下 _run_agent_once 仍受 release_root 边界约束，不能加载未发布调试代码。"""
    from config.settings import RuntimeConfig, settings

    release_root = tmp_path / "release"
    runtime_dir = tmp_path / "runtime"
    release_root.mkdir()
    runtime_dir.mkdir()
    monkeypatch.setattr(
        settings,
        "runtime",
        RuntimeConfig(
            mode="onboard",
            device_uid="device-01",
            runtime_dir=runtime_dir,
            release_root=release_root,
        ),
    )

    builder = AgentCodeBuilder()
    res = await builder._run_agent_once(
        code=_TASK_TOOL_CALL_AGENT,
        spec_md="role: task\n",
        role="task",
        test_input={"tool_id": "pub-calc", "tool_params": {}},
        agent_id="onboard-probe",
        round_timeout=20,
    )
    assert res["success"] is False
    assert "无头模式禁止加载该 Agent" in res["stdout"] or "无头模式禁止加载该 Agent" in res["stderr"]
