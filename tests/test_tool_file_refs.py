"""需求描述中的文件引用解析 / prompt 注入 / 澄清校验测试。"""

from __future__ import annotations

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
    yield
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
    assert ctx["text_corpus"] == ""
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
