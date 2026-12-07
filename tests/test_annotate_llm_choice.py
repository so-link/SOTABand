"""视觉批量标框工具的 LLM 选择逻辑。

覆盖三件事：
1. provider 归一化——用户在追问里回的「默认」「豆包」「DS4.1f」要能落到
   deepseek / doubao，认不出的不报错、走默认；
2. 默认模型按 provider 取，不能把豆包型号配到 DeepSeek 端点上；
3. 关闭思考的请求参数按 provider 分键存放，两家互不污染。
"""

import importlib.util
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

TOOL_PY = (Path(__file__).resolve().parents[1]
           / "resources" / "tools" / "implementations"
           / "batch-ai-bbox-labeling" / "tool.py")


@pytest.fixture(scope="module")
def tool():
    spec = importlib.util.spec_from_file_location("annotate_tool_under_test", TOOL_PY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_default_is_deepseek_flash(tool):
    assert tool._resolve_llm({}) == ("deepseek", "deepseek-flash")


def test_spoken_default_maps_to_deepseek(tool):
    for word in ("默认", "默认的", "随便", "都行", "default", "DS", "DS4.1f"):
        assert tool._resolve_llm({"provider": word})[0] == "deepseek", word


def test_doubao_uses_its_own_default_model(tool):
    assert tool._resolve_llm({"provider": "豆包"}) == (
        "doubao", "doubao-seed-2-1-lite-260915")


def test_model_only_infers_provider(tool):
    provider, model = tool._resolve_llm({"model": "doubao-seed-2-1-lite-260915"})
    assert provider == "doubao" and model == "doubao-seed-2-1-lite-260915"


def test_explicit_model_overrides_default(tool):
    assert tool._resolve_llm({"provider": "deepseek", "model": "deepseek-v4-pro"}) == (
        "deepseek", "deepseek-v4-pro")


def test_unknown_provider_falls_back_to_default(tool):
    assert tool._resolve_llm({"provider": "gpt-5"})[0] == "deepseek"


def test_thinking_off_kwargs_per_provider(tool):
    disabled = {"extra_body": {"thinking": {"type": "disabled"}}}
    assert tool._no_thinking_kwargs("deepseek") == disabled
    assert tool._no_thinking_kwargs("doubao") == disabled
    assert tool._no_thinking_kwargs("openai") == {}


def test_thinking_kwargs_do_not_share_state(tool):
    """两家分键存放：就地改一份返回值不能污染另一家。"""
    deep = tool._no_thinking_kwargs("deepseek")
    deep["extra_body"]["thinking"]["type"] = "auto"
    assert tool._no_thinking_kwargs("doubao")["extra_body"]["thinking"]["type"] == "disabled"
    assert tool._no_thinking_kwargs("deepseek")["extra_body"]["thinking"]["type"] == "disabled"
