"""用独立解释器验证加载配置和不可撤销的进程审计钩子。"""

import json
import os
import subprocess
import sys

import pytest

from config.settings import RuntimeConfig, settings
from core.api import get_api, policy
from core.user_paths import runtime_env


@pytest.mark.parametrize("mode", ["workbench", "onboard"])
def test_child_env(mode, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "runtime", RuntimeConfig(mode=mode, runtime_dir=tmp_path / "run"))
    private = {"SOTABAND_OPS_TOKEN": "test", "SOTABAND_ONBOARD_CONFIG": "test.env"}
    child = runtime_env(private)
    assert child["SOTABAND_CHILD_PROCESS"] == "1"
    assert all(child[k] == "" for k in private)
    assert child["SOTABAND_RUN_ID"] == ""
    (tmp_path / ".env").write_text(
        "LLM_API_KEY=business\nSOTABAND_OPS_TOKEN=test\nSOTABAND_ONBOARD_CONFIG=test.env\n"
    )
    env = {**os.environ, **child, "SOTABAND_MODE": mode}
    # 即使启动器移除了空键，也不应通过工作台 .env 补回凭据。
    for key in (*private, "LLM_API_KEY"):
        env.pop(key, None)
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import os, sys
from pathlib import Path
import importlib
cfg = importlib.import_module('config.settings')
cfg._ROOT = Path(sys.argv[1])
cfg._load_dotenv()
assert not cfg.RuntimeConfig().ops_token
assert not os.getenv('SOTABAND_ONBOARD_CONFIG')
assert os.getenv('LLM_API_KEY') == ('business' if cfg._mode() == 'workbench' else None)
""",
            str(tmp_path),
        ],
        env=env,
        check=True,
        timeout=15,
    )


@pytest.mark.parametrize(
    "ctx",
    [
        None,
        "invalid",
        "[]",
        "{}",
        '{"tool_id":"dev","caller_agent_id":"other","caller_role":"test"}',
    ],
)
def test_broken_context_fails_closed(ctx, monkeypatch):
    monkeypatch.setattr(settings, "runtime", RuntimeConfig(mode="onboard"))
    monkeypatch.setenv("SOTABAND_AGENT_ID", "agent")
    monkeypatch.setenv("TOOL_DIR", "test")
    if ctx is None:
        monkeypatch.delenv("SOTABAND_TOOL_CONTEXT", raising=False)
    else:
        monkeypatch.setenv("SOTABAND_TOOL_CONTEXT", ctx)
    with pytest.raises(PermissionError):
        policy.bind_child("agent", "dev")
    for api in ("api-data-list", "api-tool-list"):
        with pytest.raises(PermissionError):
            get_api(api).call()


def test_bound_child_guard():
    ctx = json.dumps({"caller_agent_id": "agent", "caller_role": "worker", "tool_id": "dev"})
    env = {
        **os.environ,
        "SOTABAND_MODE": "onboard",
        "SOTABAND_AGENT_ID": "agent",
        "SOTABAND_TOOL_CONTEXT": ctx,
        "SOTABAND_CHILD_PROCESS": "1",
        "SOTABAND_RESOURCE_SCOPE": "{}",
    }
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
import os
from core.api import policy
policy.bind_child('agent','dev')
for key in ('SOTABAND_AGENT_ID','SOTABAND_MODE','SOTABAND_TOOL_CONTEXT','SOTABAND_RESOURCE_SCOPE'):
    for fn in (lambda: os.putenv(key,'x'),lambda: os.unsetenv(key)):
        try:
            fn()
        except PermissionError:
            continue
        raise AssertionError(key)
try:
    policy.bind_host(True)
except PermissionError:
    pass
else:
    raise AssertionError('child became host')
""",
        ],
        env=env,
        check=True,
        timeout=15,
    )
