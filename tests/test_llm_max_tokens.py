"""LLM 最大输出 tokens 上限回归。

覆盖：
- LLM_MAX_TOKENS / LLM_GEN_MAX_TOKENS 环境变量解析与非法值回退
- OpenAICompatibleClient 四个请求入口统一钳制 max_tokens
- 钳制告警日志按 (model, requested, effective) 去重
- /api/config/llm 读写上限并同步内存环境
"""

from __future__ import annotations

import logging
import os
from types import SimpleNamespace

import pytest

from tests.conftest import run_coro

pytestmark = pytest.mark.unit

_ENV_KEYS = (
    "LLM_MAX_TOKENS",
    "LLM_GEN_MAX_TOKENS",
    "LLM_GEN_PROVIDER",
    "LLM_GEN_MODEL",
    "LLM_GEN_API_KEY",
    "LLM_GEN_BASE_URL",
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for k in _ENV_KEYS:
        monkeypatch.delenv(k, raising=False)


def test_llm_config_max_tokens_from_env(monkeypatch):
    from config.settings import LLMConfig

    assert LLMConfig(provider="deepseek", api_key="sk-a").max_tokens == 100000

    monkeypatch.setenv("LLM_MAX_TOKENS", "8192")
    assert LLMConfig(provider="deepseek", api_key="sk-a").max_tokens == 8192
    # 显式构造参数优先
    assert LLMConfig(
        provider="deepseek", api_key="sk-a", max_tokens=4096
    ).max_tokens == 4096

    for bad in ("0", "-5", "abc", ""):
        monkeypatch.setenv("LLM_MAX_TOKENS", bad)
        assert LLMConfig(provider="deepseek", api_key="sk-a").max_tokens == 100000


def test_gen_config_max_tokens_override_and_fallback(monkeypatch):
    from config.settings import resolve_gen_llm_config

    monkeypatch.setenv("LLM_GEN_PROVIDER", "mimo")
    monkeypatch.setenv("LLM_GEN_MODEL", "mimo-v2.5-pro")
    monkeypatch.setenv("LLM_GEN_API_KEY", "tp-gen-key")
    monkeypatch.setenv("LLM_MAX_TOKENS", "8192")

    assert resolve_gen_llm_config().max_tokens == 8192

    monkeypatch.setenv("LLM_GEN_MAX_TOKENS", "4096")
    assert resolve_gen_llm_config().max_tokens == 4096


def test_effective_max_tokens_clamps_and_logs_once(caplog):
    from config.settings import LLMConfig
    from core.llm import client as m

    cfg = LLMConfig(
        provider="custom", api_key="k", base_url="http://x/v1",
        model="local-model", max_tokens=8192,
    )
    m._LOGGED_CLAMPS.clear()

    with caplog.at_level(logging.WARNING, logger="core.llm.client"):
        assert m._effective_max_tokens(cfg, {"max_tokens": 32000}) == 8192
        assert m._effective_max_tokens(cfg, {"max_tokens": 100000}) == 8192
        # 第二次相同组合不再重复打日志
        assert m._effective_max_tokens(cfg, {"max_tokens": 32000}) == 8192

    # 小于上限的请求保持原值；缺省走上限
    assert m._effective_max_tokens(cfg, {"max_tokens": 300}) == 300
    assert m._effective_max_tokens(cfg, {}) == 8192

    warnings = [r for r in caplog.records if "超过配置上限" in r.getMessage()]
    assert len(warnings) == 2  # 32000 与 100000 各一次


class _FakeCompletions:
    def __init__(self):
        self.calls: list[dict] = []

    async def create(self, **params):
        self.calls.append(params)
        if params.get("stream"):
            async def _gen():
                delta = SimpleNamespace(
                    content="hi", reasoning_content=None, model_extra={}, tool_calls=[]
                )
                choice = SimpleNamespace(delta=delta, finish_reason="stop")
                yield SimpleNamespace(choices=[choice])

            return _gen()

        msg = SimpleNamespace(content="hi", tool_calls=None)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=msg, finish_reason="stop")]
        )


def test_client_clamps_all_request_entries(monkeypatch):
    from config.settings import LLMConfig
    from core.llm.client import OpenAICompatibleClient

    completions = _FakeCompletions()
    fake = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    monkeypatch.setattr(OpenAICompatibleClient, "_build_client", lambda self: fake)

    cfg = LLMConfig(
        provider="custom", api_key="k", base_url="http://x/v1",
        model="local-model", max_tokens=8192,
    )
    client = OpenAICompatibleClient(config=cfg, pool="aux")

    async def scenario():
        await client.chat([{"role": "user", "content": "hi"}], max_tokens=100000)
        await client.chat([{"role": "user", "content": "hi"}], max_tokens=300)
        await client.chat_full([{"role": "user", "content": "hi"}], max_tokens=32000)
        async for _ in client.chat_stream_events(
            [{"role": "user", "content": "hi"}], max_tokens=100000
        ):
            pass
        async for _ in client.chat_stream_with_tools(
            [{"role": "user", "content": "hi"}], max_tokens=32000
        ):
            pass

    run_coro(scenario())
    assert [c["max_tokens"] for c in completions.calls] == [8192, 300, 8192, 8192, 8192]


def test_config_route_save_and_read_max_tokens(tmp_path, monkeypatch):
    from app.api.routes import config_routes as cr
    from config.settings import LLMConfig, settings

    env_file = tmp_path / ".env"
    env_file.write_text(
        "LLM_PROVIDER=deepseek\nLLM_API_KEY=sk-chat\nDEEPSEEK_API_KEY=sk-chat\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(cr, "ENV_FILE", env_file)
    monkeypatch.setattr(settings, "llm", LLMConfig(provider="deepseek", api_key="sk-chat"))
    for k, v in (
        ("LLM_PROVIDER", "deepseek"), ("LLM_MODEL", "deepseek-v4-pro"),
        ("LLM_API_KEY", "sk-chat"), ("LLM_BASE_URL", ""),
    ):
        monkeypatch.setenv(k, v)

    resp = run_coro(cr.update_llm_config(cr.LLMConfigUpdate(
        model="deepseek:deepseek-v4-pro",
        max_tokens=8192,
        gen_max_tokens=4096,
    )))
    assert resp["max_tokens"] == 8192
    assert settings.llm.max_tokens == 8192
    assert os.environ["LLM_MAX_TOKENS"] == "8192"
    assert os.environ["LLM_GEN_MAX_TOKENS"] == "4096"
    text = env_file.read_text(encoding="utf-8")
    assert "LLM_MAX_TOKENS=8192" in text
    assert "LLM_GEN_MAX_TOKENS=4096" in text

    cfg = run_coro(cr.get_llm_config())
    assert cfg["max_tokens"] == 8192
    assert cfg["gen"]["max_tokens_override"] == 4096

    # gen_max_tokens=0 清除覆盖，回退跟随全局
    resp = run_coro(cr.update_llm_config(cr.LLMConfigUpdate(
        model="deepseek:deepseek-v4-pro", gen_max_tokens=0,
    )))
    assert "LLM_GEN_MAX_TOKENS" not in os.environ
    assert "LLM_GEN_MAX_TOKENS" not in env_file.read_text(encoding="utf-8")
    assert resp["gen"]["max_tokens_override"] == 0
