"""需求描述中的文件引用解析 / prompt 注入 / 澄清校验测试。"""

from __future__ import annotations

import asyncio

import pytest

from core import user_files, user_paths

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    root = tmp_path / "SB-USER"
    for uid in ("0", "1000"):
        (root / uid).mkdir(parents=True)
    monkeypatch.setattr(user_paths, "USER_HOME_ROOT", root)
    monkeypatch.delenv("SOTABAND_USER_ID", raising=False)
    user_files._pool.reset()
    from app.api.routes import tool_routes

    tool_routes._clear_file_ref_cache()
    yield
    tool_routes._clear_file_ref_cache()
    user_files._pool.reset()


def _tr():
    from app.api.routes import tool_routes
    return tool_routes


def _register(name: str, content: bytes) -> dict:
    d = user_paths.user_home() / "uploads"
    d.mkdir(parents=True, exist_ok=True)
    p = d / name
    p.write_bytes(content)
    return user_files.register(p)


def test_extract_file_ref_tokens_dedup_and_boundaries():
    tr = _tr()
    tokens = tr._extract_file_ref_tokens(
        "参考 [文件: a.xlsx (f_a2e7d7637df8)] 和 f_a2e7d7637df8；"
        "数据集 [文件: b.csv (dataset:ds_001/sub/b.csv)] 以及 dataset:ds_001；"
        "不是凭证 x_f_a2e7d7637df8"
    )
    assert tokens == [
        "f_a2e7d7637df8",
        "dataset:ds_001/sub/b.csv",
        "dataset:ds_001",
    ]
    assert tr._extract_file_ref_tokens("没有引用") == []


def test_vision_model_helpers():
    from core.llm import providers as provider_catalog

    assert provider_catalog.model_supports_vision("deepseek", "deepseek-v4-pro") is False
    assert provider_catalog.model_supports_vision("deepseek", "deepseek-flash") is True
    assert provider_catalog.model_supports_vision("openai", "gpt-4o") is True
    assert provider_catalog.pick_vision_model("deepseek") == "deepseek-flash"
    assert provider_catalog.pick_vision_model("moonshot") is None
    assert provider_catalog.pick_vision_model("unknown") is None


async def test_build_file_ref_context_with_files_and_missing():
    tr = _tr()
    rec = _register("bench.csv", "指标,权重\n质检得分,0.4\n".encode())
    missing = "f_000000000000"
    desc = f"按 [文件: bench.csv ({rec['file_id']})] 和 {missing} 设计工具"
    ctx = await tr.build_file_ref_context(desc)
    assert ctx["has_refs"] is True
    assert ctx["has_material"] is True
    assert ctx["image_urls"] == []
    assert "bench.csv" in ctx["text_block"]
    assert "质检得分,0.4" in ctx["text_block"]
    assert "质检得分,0.4" in ctx["text_corpus"]
    assert "不可用" in ctx["text_block"]
    assert ctx["tokens"] == [rec["file_id"], missing]


async def test_build_file_ref_context_budget_for_multiple_files():
    tr = _tr()
    a = _register("a.txt", ("A" * 200).encode())
    b = _register("b.txt", ("B" * 200).encode())
    ctx = await tr.build_file_ref_context(
        f"用 {a['file_id']} 和 {b['file_id']}", budget_chars=50
    )
    assert "a.txt" in ctx["text_block"] and "b.txt" in ctx["text_block"]
    assert "预算" in ctx["text_block"] or "已截断" in ctx["text_block"]


async def test_build_file_ref_context_image_direct_and_fallback(monkeypatch):
    tr = _tr()
    rec = _register("shot.png", b"\x89PNG\r\n\x1a\n" + b"x" * 16)
    desc = f"参考截图 [文件: shot.png ({rec['file_id']})]"

    monkeypatch.setattr(tr, "_resolve_vision_route", lambda: {
        "provider": "deepseek", "model": "deepseek-flash",
        "direct": True, "vision_model": "deepseek-flash",
    })
    ctx = await tr.build_file_ref_context(desc)
    assert len(ctx["image_urls"]) == 1
    assert ctx["image_urls"][0].startswith("data:image/png;base64,")
    assert "shot.png" in ctx["text_corpus"]
    assert "图片已随消息附上" in ctx["text_corpus"]
    assert ctx["has_material"] is True
    assert "图片已随消息附上" in ctx["text_block"]

    captured: dict = {}

    async def _fake_call(**kwargs):
        captured.update(kwargs)
        return {"content": "表格表头: 指标 权重"}

    monkeypatch.setattr(
        "core.api.implementations.api_llm.ApiLlmChatWithConfig.call", _fake_call
    )
    monkeypatch.setattr(tr, "_resolve_vision_route", lambda: {
        "provider": "deepseek", "model": "deepseek-v4-pro",
        "direct": False, "vision_model": "deepseek-flash",
    })
    ctx2 = await tr.build_file_ref_context(desc)
    assert ctx2["image_urls"] == []
    assert "表格表头: 指标 权重" in ctx2["text_block"]
    assert "表格表头: 指标 权重" in ctx2["text_corpus"]
    assert ctx2["has_material"] is True
    assert captured["provider"] == "deepseek"
    assert captured["model"] == "deepseek-flash"
    content = captured["messages"][0]["content"]
    assert any(part.get("type") == "image_url" for part in content)


async def test_build_file_ref_context_vision_failure_degrades(monkeypatch):
    tr = _tr()
    rec = _register("shot2.png", b"\x89PNG\r\n\x1a\n" + b"y" * 16)
    desc = f"参考截图 [文件: shot2.png ({rec['file_id']})]"

    async def _fail_call(**kwargs):
        return {"error": "no access"}

    monkeypatch.setattr(
        "core.api.implementations.api_llm.ApiLlmChatWithConfig.call", _fail_call
    )
    monkeypatch.setattr(tr, "_resolve_vision_route", lambda: {
        "provider": "deepseek", "model": "deepseek-v4-pro",
        "direct": False, "vision_model": "deepseek-flash",
    })
    ctx = await tr.build_file_ref_context(desc)
    assert "转写失败" in ctx["text_block"]
    assert ctx["image_urls"] == []
    assert ctx["has_material"] is False


def test_build_spec_user_content_sections():
    tr = _tr()
    ref_ctx = {"text_block": "【用户引用的文件 1】bench.xlsx（f_a2e7d7637df8，XLSX，2KB）\n指标 | 权重"}
    content = tr.build_spec_user_content("按参考文件设计工具", "print(1)", ref_ctx)
    assert "按参考文件设计工具" in content
    assert "参考代码" in content and "print(1)" in content
    assert "用户引用的文件内容" in content
    assert "指标 | 权重" in content
    assert content.index("参考代码") < content.index("用户引用的文件内容")

    plain = tr.build_spec_user_content("简单需求", "", None)
    assert plain == "简单需求"


def test_user_message_content_shape():
    tr = _tr()
    assert tr._user_message_content("hello", []) == "hello"
    parts = tr._user_message_content("see image", ["data:image/png;base64,xx"])
    assert isinstance(parts, list)
    assert parts[0] == {"type": "text", "text": "see image"}
    assert parts[1] == {"type": "image_url", "image_url": {"url": "data:image/png;base64,xx"}}


def test_clarify_coverage_with_ref_text_and_direct_image():
    tr = _tr()
    raw = {
        dim: {"covered": True, "evidence": "质检得分 | 0.4"}
        for dim in tr._CLARIFY_ALL_DIMS
    }
    desc = "按参考文件做一个评估工具"
    ref_text = "工作表: 指标表\n指标 | 权重\n质检得分 | 0.4"
    cov = tr._normalize_clarify_coverage(raw, desc, "", [], ref_text, False)
    assert all(cov[d]["covered"] for d in tr._CLARIFY_HARD_DIMS)

    # 没有引用内容时，同样的证据不在语料中 → 降级为未覆盖
    cov_plain = tr._normalize_clarify_coverage(raw, desc, "", [], "", False)
    assert cov_plain["input_source"]["covered"] is False

    # 直接多模态图片：无文本语料时放宽 evidence 子串校验
    raw_img = {
        dim: {"covered": True, "evidence": "图片中表格显示权重分配"}
        for dim in tr._CLARIFY_ALL_DIMS
    }
    cov_img = tr._normalize_clarify_coverage(raw_img, desc, "", [], "", True)
    assert cov_img["parameters"]["covered"] is True


def test_is_terse_description_with_ref_material():
    tr = _tr()
    assert tr._is_terse_description("做一个工具", "") is True
    assert tr._is_terse_description("做一个工具", "", has_ref_material=True) is False


def test_clarify_user_content_includes_ref_block():
    tr = _tr()
    content = tr._clarify_user_content(
        "按参考文件做工具", "", None, 1,
        "【用户引用的文件 1】bench.xlsx（f_a2e7d7637df8）\n指标 | 权重",
    )
    assert "【用户需求描述】" in content
    assert "【用户引用的文件内容】" in content
    assert "指标 | 权重" in content
    assert tr._clarify_user_content("按需求做工具", "", None, 1) == (
        "【本轮】第 1 轮 / 最多 3 轮\n\n【用户需求描述】\n按需求做工具"
    )


async def test_vision_transcribe_uses_generation_credentials(monkeypatch):
    """生成模型独立 Key/端点必须透传到视觉转写（LLM_GEN_* 不被 API 自动回退）。"""
    tr = _tr()
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setenv("LLM_API_KEY", "sk-chat")
    monkeypatch.setenv("LLM_GEN_PROVIDER", "deepseek")
    monkeypatch.setenv("LLM_GEN_MODEL", "deepseek-v4-pro")
    monkeypatch.setenv("LLM_GEN_API_KEY", "sk-gen")
    monkeypatch.setenv("LLM_GEN_BASE_URL", "https://gen.example/v1")
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)

    route = tr._resolve_vision_route()
    assert route["provider"] == "deepseek"
    assert route["vision_model"] == "deepseek-flash"
    assert route["direct"] is False
    assert route["api_key"] == "sk-gen"
    assert route["base_url"] == "https://gen.example/v1"

    captured: dict = {}

    class _FakeClient:
        async def chat(self, messages, **kwargs):
            return "表格表头: 指标 权重"

        async def aclose(self):
            return None

    def _fake_create_llm_client(cfg):
        captured["cfg"] = cfg
        return _FakeClient()

    import core.api.implementations.api_llm as api_llm_mod

    monkeypatch.setattr(api_llm_mod, "create_llm_client", _fake_create_llm_client)
    text, ok = await tr._transcribe_image(
        "data:image/png;base64,xx", "shot.png",
        route["provider"], route["vision_model"],
        api_key=route["api_key"], base_url=route["base_url"],
    )
    assert ok is True
    assert text == "表格表头: 指标 权重"
    cfg = captured["cfg"]
    assert cfg.provider == "deepseek"
    assert cfg.model == "deepseek-flash"
    assert cfg.api_key == "sk-gen"
    assert cfg.base_url == "https://gen.example/v1"


async def test_bare_id_filename_evidence_accepted():
    """裸 ID 描述下文件内容只在引用块标题里出现文件名，evidence 引用它不应被降级。"""
    tr = _tr()
    rec = _register("bench.csv", "指标,权重\n质检得分,0.4\n".encode())
    desc = f"按 {rec['file_id']} 做一个评估工具"
    ctx = await tr.build_file_ref_context(desc)
    assert ctx["has_material"] is True
    assert "bench.csv" in ctx["text_corpus"]
    raw = {dim: {"covered": True, "evidence": "bench.csv"} for dim in tr._CLARIFY_ALL_DIMS}
    cov = tr._normalize_clarify_coverage(
        raw, desc, "", [], ctx["text_corpus"], False,
        has_ref_material=ctx["has_material"],
    )
    assert cov["input_source"]["covered"] is True


async def test_missing_file_does_not_count_as_material():
    tr = _tr()
    ctx = await tr.build_file_ref_context("按 f_000000000000 做工具")
    assert ctx["has_material"] is False
    assert ctx["text_corpus"].strip()
    assert "不可用" in ctx["text_corpus"]
    assert tr._is_terse_description("做一个工具", "", has_ref_material=ctx["has_material"]) is True


async def test_file_ref_context_cache_hit_and_file_change(monkeypatch):
    tr = _tr()
    rec = _register("cache.txt", b"hello-cache")
    calls = {"n": 0}
    orig = user_files.extract_ref_content

    def _counted(token, **kwargs):
        calls["n"] += 1
        return orig(token, **kwargs)

    monkeypatch.setattr(user_files, "extract_ref_content", _counted)
    desc = f"参考 {rec['file_id']}"
    ctx1 = await tr.build_file_ref_context(desc)
    ctx2 = await tr.build_file_ref_context(desc)
    assert calls["n"] == 1
    assert ctx1["text_block"] == ctx2["text_block"]

    # 覆盖文件后 mtime/size 指纹变化 → 缓存失效并重新提取
    p = user_paths.user_home() / "uploads" / "cache.txt"
    p.write_bytes(b"hello-cache-updated")
    st = p.stat()
    import os

    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    ctx3 = await tr.build_file_ref_context(desc)
    assert calls["n"] == 2
    assert "updated" in ctx3["text_block"]


async def test_image_transcription_runs_concurrently(monkeypatch):
    tr = _tr()
    r1 = _register("a.png", b"\x89PNG\r\n\x1a\n" + b"a" * 16)
    r2 = _register("b.png", b"\x89PNG\r\n\x1a\n" + b"b" * 16)
    monkeypatch.setattr(tr, "_resolve_vision_route", lambda: {
        "provider": "deepseek", "model": "deepseek-v4-pro", "direct": False,
        "vision_model": "deepseek-flash", "api_key": "sk-test", "base_url": "",
    })
    state = {"active": 0, "max": 0}

    async def _fake_transcribe(data_url, name, provider, vision_model, **kwargs):
        state["active"] += 1
        state["max"] = max(state["max"], state["active"])
        await asyncio.sleep(0.05)
        state["active"] -= 1
        return (f"转写:{name}", True)

    monkeypatch.setattr(tr, "_transcribe_image", _fake_transcribe)
    ctx = await tr.build_file_ref_context(f"参考 {r1['file_id']} 和 {r2['file_id']}")
    assert state["max"] >= 2
    assert "转写:a.png" in ctx["text_block"]
    assert "转写:b.png" in ctx["text_block"]
    assert ctx["has_material"] is True
