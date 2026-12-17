"""工具规范生成的前置澄清与对话式纠偏（进程内 API 测试）。

覆盖两段新增链路：
- clarify-spec：短模糊需求不能被静默跳过；覆盖度证据必须是原文子串。
- refine-spec-chat：SSE 事件序列、结构校验、frontmatter 保护、改动段落统计。
"""

from __future__ import annotations

import asyncio
import json
import time

import pytest

from tests.api import _stream_support as S

pytestmark = pytest.mark.api


def _tool_routes():
    from app.api.routes import tool_routes
    return tool_routes


OLD_SPEC = """---
id: square-tool
name: 平方计算器
version: 0.1.0
---

# 平方计算器

## 功能概述

计算输入数字的平方。

## 输入规范

| 参数 | 类型 | 必填 |
|---|---|---|
| n | int | 是 |

## 输出规范

| 字段 | 类型 |
|---|---|
| square | int |

## 依赖环境

无

## 运行机制

返回 n 的平方。
"""

NEW_SPEC = OLD_SPEC.replace(
    "计算输入数字的平方。", "计算输入数字的平方，并返回平方值。"
).replace("| square | int |", "| square | int |\n| n | int |")


def _coverage_all_covered(evidence_text: str) -> dict:
    """构造一份“模型声称全部覆盖”的覆盖度，evidence 用给定原文。"""
    return {
        "input_source": {"covered": True, "evidence": evidence_text},
        "parameters": {"covered": True, "evidence": evidence_text},
        "output": {"covered": True, "evidence": evidence_text},
        "domain": {"covered": True, "na": True, "reason": "纯计算工具"},
        "modes": {"covered": True, "na": True, "reason": "单模式"},
    }


def _clarify_payload(coverage: dict, questions: list[dict] | None = None) -> str:
    return json.dumps(
        {"coverage": coverage, "questions": questions or []}, ensure_ascii=False)


# ────────────────────────── clarify-spec ──────────────────────────

def test_clarify_rejects_empty_description(client):
    res = client.post("/api/tool/clarify-spec", json={"description": "   "})
    assert res.status_code == 400, res.text


def test_clarify_parses_fenced_questions_and_caps_at_four(client, monkeypatch):
    questions = [
        {"id": f"q{i}", "question": f"问题{i}？", "options": ["A", "B"]}
        for i in range(1, 7)
    ]
    reply = "```json\n" + _clarify_payload(
        _coverage_all_covered("我需要一个粉剂的制作工艺流程"), questions) + "\n```"
    llm = S.FakeLLM(reply=reply, async_chat=True)
    S.patch_llm(monkeypatch, _tool_routes(), llm)

    res = client.post("/api/tool/clarify-spec", json={
        "description": "我需要一个粉剂的制作工艺流程",
    })
    assert res.status_code == 200, res.text
    data = res.json()
    assert len(data["questions"]) == 4
    assert data["enough"] is False


def test_clarify_vague_one_liner_never_silently_skips(client, monkeypatch):
    """模型把一句话需求全标 covered 时，仍必须兜底提问。"""
    desc = "我需要一个粉剂的制作工艺流程"
    llm = S.FakeLLM(
        reply=_clarify_payload(_coverage_all_covered(desc)), async_chat=True)
    S.patch_llm(monkeypatch, _tool_routes(), llm)

    res = client.post("/api/tool/clarify-spec", json={"description": desc})
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["enough"] is False, data
    assert len(data["questions"]) >= 2, data


def test_clarify_generic_long_description_still_asks(client, monkeypatch):
    """用户实际遇到的长描述：看似完整，但没有具体输入/参数/输出线索。"""
    desc = "通过实验数据，分析不同的实验条件下对口服液沉降速率的影响分析工具"
    llm = S.FakeLLM(
        reply=_clarify_payload(_coverage_all_covered(desc)), async_chat=True)
    S.patch_llm(monkeypatch, _tool_routes(), llm)

    res = client.post("/api/tool/clarify-spec", json={"description": desc})
    data = res.json()
    assert data["enough"] is False, data
    dims = {q["dimension"] for q in data["questions"]}
    assert dims & {"input_source", "parameters", "output"}, data


def test_clarify_short_oral_liquid_description_asks(client, monkeypatch):
    desc = "我需要一个口服液的沉降速率分析工具"
    llm = S.FakeLLM(
        reply=_clarify_payload(_coverage_all_covered(desc)), async_chat=True)
    S.patch_llm(monkeypatch, _tool_routes(), llm)

    res = client.post("/api/tool/clarify-spec", json={"description": desc})
    data = res.json()
    assert data["enough"] is False, data
    assert data["questions"], data


def test_clarify_fabricated_evidence_is_downgraded(client, monkeypatch):
    desc = "我需要一个粉剂的制作工艺流程"
    coverage = _coverage_all_covered("从数据库读取用户表")
    llm = S.FakeLLM(reply=_clarify_payload(coverage), async_chat=True)
    S.patch_llm(monkeypatch, _tool_routes(), llm)

    res = client.post("/api/tool/clarify-spec", json={"description": desc})
    data = res.json()
    assert data["enough"] is False, data
    assert data["questions"], data


def test_clarify_na_cannot_skip_hard_dimensions(client, monkeypatch):
    """input_source/parameters/output 不允许用 na 绕过提问。"""
    coverage = {
        "input_source": {"covered": True, "na": True, "reason": "跳过"},
        "parameters": {"covered": True, "na": True, "reason": "跳过"},
        "output": {"covered": True, "na": True, "reason": "跳过"},
        "domain": {"covered": True, "na": True, "reason": "跳过"},
        "modes": {"covered": True, "na": True, "reason": "跳过"},
    }
    llm = S.FakeLLM(
        reply=_clarify_payload(coverage), async_chat=True)
    S.patch_llm(monkeypatch, _tool_routes(), llm)

    res = client.post("/api/tool/clarify-spec", json={
        "description": "我需要一个粉剂的制作工艺流程",
    })
    data = res.json()
    assert data["enough"] is False, data
    assert data["questions"], data


def test_clarify_allows_complete_description(client, monkeypatch):
    desc = "从数据空间注册的数据集中读取 CSV 文件，输入参数 n 为整数，输出平方值到表格。"
    coverage = {
        "input_source": {"covered": True, "evidence": "从数据空间注册的数据集"},
        "parameters": {"covered": True, "evidence": "输入参数 n 为整数"},
        "output": {"covered": True, "evidence": "输出平方值到表格"},
        "domain": {"covered": True, "na": True, "reason": "纯计算工具"},
        "modes": {"covered": True, "na": True, "reason": "单模式"},
    }
    llm = S.FakeLLM(reply=_clarify_payload(coverage), async_chat=True)
    S.patch_llm(monkeypatch, _tool_routes(), llm)

    res = client.post("/api/tool/clarify-spec", json={"description": desc})
    data = res.json()
    assert data["enough"] is True, data
    assert data["questions"] == [], data


def test_clarify_short_but_complete_still_asks_once(client, monkeypatch):
    """少于阈值的一句话即使模型说全覆盖，也至少兜底问一个（可跳过）。"""
    desc = "输入 a 和 b，输出两数之和"
    llm = S.FakeLLM(
        reply=_clarify_payload(_coverage_all_covered(desc)), async_chat=True)
    S.patch_llm(monkeypatch, _tool_routes(), llm)

    res = client.post("/api/tool/clarify-spec", json={"description": desc})
    data = res.json()
    assert data["enough"] is False, data
    assert len(data["questions"]) >= 1, data


def test_clarify_reference_code_allows_skip(client, monkeypatch):
    desc = "按参考代码实现"
    code = "def execute(**kwargs):\n    return {'square': kwargs['n'] ** 2}\n"
    llm = S.FakeLLM(
        reply=_clarify_payload(_coverage_all_covered(code)), async_chat=True)
    S.patch_llm(monkeypatch, _tool_routes(), llm)

    res = client.post("/api/tool/clarify-spec", json={
        "description": desc, "reference_code": code,
    })
    data = res.json()
    assert data["enough"] is True, data


def test_clarify_malformed_short_description_returns_explicit_failure(
        client, monkeypatch):
    llm = S.FakeLLM(reply="我不是 JSON", async_chat=True)
    S.patch_llm(monkeypatch, _tool_routes(), llm)

    res = client.post("/api/tool/clarify-spec", json={
        "description": "我需要一个粉剂的制作工艺流程",
    })
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["clarify_failed"] is True, data
    assert data["degraded"] is True
    assert data["questions"] == [], data
    assert data["enough"] is False, data


def test_clarify_malformed_long_description_returns_explicit_failure(
        client, monkeypatch):
    llm = S.FakeLLM(reply="我不是 JSON", async_chat=True)
    S.patch_llm(monkeypatch, _tool_routes(), llm)

    desc = "从数据空间注册的数据集中读取 CSV 文件，输入参数 n 为整数，" \
           "输出平方值到表格，依赖 pandas。"
    res = client.post("/api/tool/clarify-spec", json={"description": desc})
    data = res.json()
    assert data["clarify_failed"] is True, data
    assert data["questions"] == [], data
    assert data["enough"] is False, data
    assert data["degraded"] is True


class KwargsRecordingLLM(S.FakeLLM):
    """记录 clarify 的调用参数（含 timeout）。"""

    def __init__(self, reply: str):
        super().__init__(reply=reply)
        self.chat_kwargs: list[dict] = []

    async def chat(self, messages, **kwargs):
        self.chat_kwargs.append(kwargs)
        return self.reply


class SlowClarifyLLM(S.FakeLLM):
    """模拟慢模型；被取消时置标记，用于验证服务端取消。"""

    def __init__(self):
        super().__init__(reply="{}")
        self.cancelled = False

    async def chat(self, messages, **kwargs):
        try:
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        return "{}"


class _FakeRequest:
    def __init__(self, disconnect_after: float):
        self._started = time.monotonic()
        self._after = disconnect_after

    async def is_disconnected(self) -> bool:
        return time.monotonic() - self._started >= self._after


async def test_clarify_stream_emits_begin_before_ref_extraction(monkeypatch):
    """引用提取/转写前先发 begin/status，且提取预算受澄清总时限约束。"""
    routes = _tool_routes()
    seen: dict = {}

    async def _slow_ctx(description, *, timeout=0.0, **kwargs):
        seen["timeout"] = timeout
        await asyncio.sleep(0.05)
        return {
            "tokens": ["f_a2e7d7637df8"],
            "text_block": "【用户引用的文件 1】x.csv（f_a2e7d7637df8）\n指标",
            "text_corpus": "【用户引用的文件 1】x.csv（f_a2e7d7637df8）\n指标",
            "image_urls": [], "has_refs": True, "has_material": True,
        }

    monkeypatch.setattr(routes, "build_file_ref_context", _slow_ctx)
    monkeypatch.setattr(routes, "_tool_clarify_timeout", lambda: 2.0)
    from app.api.schemas.tool_schemas import ClarifyToolSpecRequest

    req = ClarifyToolSpecRequest(
        description="按 [文件: x.csv (f_a2e7d7637df8)] 设计工具"
    )
    gen = routes._clarify_spec_events(_FakeRequest(999), req, stream=True)
    started = time.perf_counter()
    first = await gen.__anext__()
    elapsed = time.perf_counter() - started
    assert first["event"] == "begin"
    assert elapsed < 0.1, f"begin 不应等待引用提取: {elapsed}"

    second = await gen.__anext__()
    assert second["event"] == "status"
    assert "正在读取引用文件内容" in second["data"]["message"]

    third = await gen.__anext__()
    assert third["event"] == "status"
    assert "已读取引用文件内容" in third["data"]["message"]
    await gen.aclose()
    assert 0 < seen["timeout"] <= 0.65, seen


def test_clarify_config_endpoint(client, monkeypatch):
    monkeypatch.setenv("TOOL_CLARIFY_TIMEOUT", "42")
    res = client.get("/api/tool/clarify-config")
    assert res.status_code == 200, res.text
    assert res.json()["timeout_seconds"] == 42


def test_clarify_timeout_returns_timed_out(client, monkeypatch):
    # 生产下限是 10s；测试里直接替换 helper，避免等 10 秒
    monkeypatch.setattr(_tool_routes(), "_tool_clarify_timeout", lambda: 1.0)
    llm = SlowClarifyLLM()
    S.patch_llm(monkeypatch, _tool_routes(), llm)

    res = client.post("/api/tool/clarify-spec", json={
        "description": "我需要一个粉剂的制作工艺流程",
    })
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["timed_out"] is True, data
    assert data["clarify_failed"] is True, data
    assert data["enough"] is False, data
    assert data["questions"] == [], data
    assert llm.cancelled is True


def test_clarify_passes_remaining_timeout(client, monkeypatch):
    monkeypatch.setenv("TOOL_CLARIFY_TIMEOUT", "42")
    desc = "从数据空间注册的数据集中读取 CSV 文件，输入参数 n 为整数，输出表格，列为时间与数值。"
    llm = KwargsRecordingLLM(_clarify_payload(_coverage_all_covered(desc)))
    S.patch_llm(monkeypatch, _tool_routes(), llm)

    res = client.post("/api/tool/clarify-spec", json={"description": desc})
    assert res.status_code == 200, res.text
    assert llm.chat_kwargs, "clarify 未调用 LLM"
    timeout = llm.chat_kwargs[0].get("timeout")
    assert isinstance(timeout, (int, float)), llm.chat_kwargs[0]
    assert 0 < timeout <= 42, timeout


def test_run_llm_cancellable_cancels_on_disconnect():
    from app.api.routes.tool_routes import _ClientDisconnected, _run_llm_cancellable

    cancelled = {"value": False}

    async def slow():
        try:
            await asyncio.sleep(10)
        finally:
            cancelled["value"] = True

    with pytest.raises(_ClientDisconnected):
        asyncio.run(_run_llm_cancellable(_FakeRequest(0.1), slow(), 5))
    assert cancelled["value"] is True


class RecordingChatLLM(S.FakeLLM):
    """记录 clarify 每次请求的 messages，并固定返回同一份 JSON。"""

    def __init__(self, reply: str):
        super().__init__(reply=reply)
        self.chat_calls: list[list[dict]] = []

    async def chat(self, messages, **kwargs):
        self.chat_calls.append(messages)
        return self.reply


class SequenceChatLLM(S.FakeLLM):
    """按顺序返回多次 chat 结果，用于模拟“首次非 JSON、重试成功”。"""

    def __init__(self, replies: list[str]):
        super().__init__(reply=replies[0] if replies else "")
        self.replies = list(replies)
        self.calls: list[list[dict]] = []
        self.chat_kwargs: list[dict] = []

    async def chat(self, messages, **kwargs):
        self.calls.append(messages)
        self.chat_kwargs.append(kwargs)
        idx = min(len(self.calls) - 1, len(self.replies) - 1)
        return self.replies[idx]


def test_clarify_retries_after_unparseable_json(client, monkeypatch):
    desc = "输入参数 a 和 b，输出表格"
    valid = _clarify_payload(
        _coverage_all_covered(desc),
        [{"question": "表格列有哪些？", "dimension": "output"}],
    )
    llm = SequenceChatLLM(["这不是 JSON", valid])
    S.patch_llm(monkeypatch, _tool_routes(), llm)

    res = client.post("/api/tool/clarify-spec", json={"description": desc})
    data = res.json()
    assert data["degraded"] is False, data
    assert len(data["questions"]) == 1, data
    assert len(llm.calls) == 2, data


def test_clarify_reports_degraded_when_json_retry_also_fails(
        client, monkeypatch):
    llm = SequenceChatLLM(["不是 JSON", "仍然不是 JSON"])
    S.patch_llm(monkeypatch, _tool_routes(), llm)

    res = client.post("/api/tool/clarify-spec", json={
        "description": "我需要一个粉剂的制作工艺流程",
    })
    data = res.json()
    assert data["clarify_failed"] is True, data
    assert data["degraded"] is True, data
    assert data["questions"] == [], data
    assert data["enough"] is False, data
    assert len(llm.calls) == 2, data


def test_clarify_total_failure_returns_explicit_failure(
        client, monkeypatch):
    warning = "\n\n# [WARNING] Response truncated due to max_tokens limit"
    llm = SequenceChatLLM([warning, warning])
    S.patch_llm(monkeypatch, _tool_routes(), llm)

    desc = "从数据空间注册的数据集中读取 CSV 文件，输入参数 n 为整数，输出表格，列为时间与数值。"
    res = client.post("/api/tool/clarify-spec", json={"description": desc})
    data = res.json()
    assert data["clarify_failed"] is True, data
    assert data["questions"] == [], data
    assert data["enough"] is False, data
    assert len(llm.calls) == 2, data


def test_extract_json_object_tolerances():
    from app.api.routes.tool_routes import _extract_json_object

    trailing = _extract_json_object(
        '说明：{"coverage": {}, "questions": [],} 以上。')
    assert trailing == {"coverage": {}, "questions": []}, trailing

    array = _extract_json_object(
        '[{"question": "输出形态？", "dimension": "output"}]')
    assert array == {"questions": [
        {"question": "输出形态？", "dimension": "output"},
    ]}, array

    raw_newline = _extract_json_object(
        '{"coverage": {}, "questions": [{"question": "第一行\n第二行"}]}')
    assert raw_newline is not None, raw_newline
    assert "第一行" in raw_newline["questions"][0]["question"]


class _DeepSeekConfig:
    provider = "deepseek"
    model = "deepseek-v4-pro"


class DeepSeekSequenceLLM(SequenceChatLLM):
    config = _DeepSeekConfig()


def test_clarify_only_disables_thinking_on_retry(client, monkeypatch):
    desc = "从数据空间注册的数据集中读取 CSV 文件，输入参数 n 为整数，输出表格，列为时间与数值。"
    warning = "\n\n# [WARNING] Response truncated due to max_tokens limit"
    valid = _clarify_payload(_coverage_all_covered(desc))
    llm = DeepSeekSequenceLLM([warning, valid])
    S.patch_llm(monkeypatch, _tool_routes(), llm)

    res = client.post("/api/tool/clarify-spec", json={"description": desc})
    assert res.status_code == 200, res.text
    assert len(llm.chat_kwargs) == 2, llm.chat_kwargs
    # 主调用保留思考，给足预算
    assert llm.chat_kwargs[0].get("extra_body") is None
    assert llm.chat_kwargs[0].get("max_tokens") == 16000
    # 解析失败后的重试才关闭思考
    assert llm.chat_kwargs[1].get("extra_body") == {
        "thinking": {"type": "disabled"},
    }
    assert llm.chat_kwargs[1].get("max_tokens") == 32000


def test_clarify_retries_after_max_tokens_warning(client, monkeypatch):
    desc = "输入参数 a 和 b，输出表格"
    warning = "\n\n# [WARNING] Response truncated due to max_tokens limit"
    valid = _clarify_payload(
        _coverage_all_covered(desc),
        [{"question": "表格列有哪些？", "dimension": "output"}],
    )
    llm = SequenceChatLLM([warning, valid])
    S.patch_llm(monkeypatch, _tool_routes(), llm)

    res = client.post("/api/tool/clarify-spec", json={"description": desc})
    data = res.json()
    assert data["degraded"] is False, data
    assert len(data["questions"]) == 1, data
    assert len(llm.calls) == 2, data


def test_clarify_round2_includes_history(client, monkeypatch):
    desc = "我需要一个粉剂的制作工艺流程"
    answer = "药品/药用粉剂"
    coverage = _coverage_all_covered(answer)
    llm = RecordingChatLLM(reply=_clarify_payload(coverage))
    S.patch_llm(monkeypatch, _tool_routes(), llm)

    res = client.post("/api/tool/clarify-spec", json={
        "description": desc,
        "round": 2,
        "clarifications": [{
            "question": "要做的是哪类粉剂？",
            "answer": answer,
            "dimension": "domain",
        }],
    })
    assert res.status_code == 200, res.text
    prompt = llm.chat_calls[0][1]["content"]
    assert answer in prompt
    assert "第 2 轮" in prompt


def test_clarify_round2_dedupes_previous_question(client, monkeypatch):
    desc = "输入参数 a 和 b，输出表格"
    coverage = _coverage_all_covered(desc)
    llm = S.FakeLLM(
        reply=_clarify_payload(coverage, [{
            "question": "有哪些关键输入参数？",
            "dimension": "parameters",
            "options": ["a 和 b"],
        }]),
        async_chat=True,
    )
    S.patch_llm(monkeypatch, _tool_routes(), llm)

    res = client.post("/api/tool/clarify-spec", json={
        "description": desc,
        "round": 2,
        "clarifications": [{
            "question": "有哪些关键输入参数？",
            "answer": "a 和 b，都是整数",
            "dimension": "parameters",
        }],
    })
    data = res.json()
    assert data["enough"] is True, data
    assert data["questions"] == [], data


def test_clarify_round2_accepts_history_answer_as_evidence(
        client, monkeypatch):
    desc = "按已确认信息生成"
    answer = "从数据集读取 CSV，参数为 n，输出表格"
    coverage = {
        "input_source": {"covered": True, "evidence": answer},
        "parameters": {"covered": True, "evidence": answer},
        "output": {"covered": True, "evidence": answer},
        "domain": {"covered": True, "na": True, "reason": "通用"},
        "modes": {"covered": True, "na": True, "reason": "单模式"},
    }
    llm = S.FakeLLM(reply=_clarify_payload(coverage), async_chat=True)
    S.patch_llm(monkeypatch, _tool_routes(), llm)

    res = client.post("/api/tool/clarify-spec", json={
        "description": desc,
        "round": 2,
        "clarifications": [{
            "question": "输入从哪来？",
            "answer": answer,
            "dimension": "input_source",
        }],
    })
    data = res.json()
    assert data["enough"] is True, data


def test_clarify_round2_does_not_apply_terse_floor(client, monkeypatch):
    desc = "输入参数 a 和 b，输出表格"
    coverage = _coverage_all_covered(desc)
    llm = S.FakeLLM(reply=_clarify_payload(coverage), async_chat=True)
    S.patch_llm(monkeypatch, _tool_routes(), llm)

    res = client.post("/api/tool/clarify-spec", json={
        "description": desc,
        "round": 2,
        "clarifications": [{
            "question": "输出形态？",
            "answer": "表格",
            "dimension": "output",
        }],
    })
    data = res.json()
    assert data["enough"] is True, data
    assert data["questions"] == [], data


class ExplodingLLM(S.FakeLLM):
    async def chat(self, messages, **kwargs):
        raise AssertionError("超出轮数上限时不应调用模型")


def test_clarify_round_over_limit_is_capped(client, monkeypatch):
    llm = ExplodingLLM(async_chat=True)
    S.patch_llm(monkeypatch, _tool_routes(), llm)

    res = client.post("/api/tool/clarify-spec", json={
        "description": "我需要一个粉剂的制作工艺流程",
        "round": 4,
    })
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["capped"] is True, data
    assert data["enough"] is True, data
    assert data["questions"] == [], data


def test_clarify_round2_contradiction_passthrough(client, monkeypatch):
    desc = "做一个食品级粉剂的制作工艺流程"
    coverage = _coverage_all_covered(desc)
    question = {
        "question": "描述写食品级，但你选择了药品级，按哪个标准生成？",
        "dimension": "contradiction",
        "options": ["食品级", "药品级"],
    }
    llm = S.FakeLLM(
        reply=_clarify_payload(coverage, [question]), async_chat=True)
    S.patch_llm(monkeypatch, _tool_routes(), llm)

    res = client.post("/api/tool/clarify-spec", json={
        "description": desc,
        "round": 2,
        "clarifications": [{
            "question": "要做的是哪类粉剂？",
            "answer": "药品/药用粉剂",
            "dimension": "domain",
        }],
    })
    data = res.json()
    assert len(data["questions"]) == 1, data
    assert data["questions"][0]["dimension"] == "contradiction"
    assert "食品级" in data["questions"][0]["question"]


def test_clarify_round2_fallback_skips_asked_dimension(client, monkeypatch):
    desc = "我需要一个粉剂的制作工艺流程"
    coverage = {
        "input_source": {"covered": True, "evidence": "从数据集读取"},
        "parameters": {"covered": False, "evidence": ""},
        "output": {"covered": False, "evidence": ""},
        "domain": {"covered": True, "na": True, "reason": "通用"},
        "modes": {"covered": True, "na": True, "reason": "单模式"},
    }
    llm = S.FakeLLM(reply=_clarify_payload(coverage), async_chat=True)
    S.patch_llm(monkeypatch, _tool_routes(), llm)

    res = client.post("/api/tool/clarify-spec", json={
        "description": desc,
        "round": 2,
        "clarifications": [{
            "question": "希望得到什么形态的结果？",
            "answer": "输出工艺参数表，输入从数据集读取",
            "dimension": "output",
        }],
    })
    data = res.json()
    assert len(data["questions"]) == 1, data
    assert data["questions"][0]["dimension"] == "parameters"


# ──────────────────── clarify-spec-stream（SSE） ────────────────────
#
# 澄清的主体逻辑两个端点共用（_clarify_spec_events）；这里只验证「流式传输」
# 这一层：思考/正文增量是否真的下发、终态是否仍以 done 收尾、以及解析只看正文
# 不看思考内容。

_STREAM_DESC = "我需要一个工具：读取 CSV 文件，按列生成表格并输出到新的 CSV 文件"


def _question_payload(question: str = "结果应该以什么形态输出？") -> str:
    return json.dumps({
        "coverage": {},
        "questions": [{
            "id": "q1", "dimension": "output", "question": question,
            "why": "决定输出规范怎么写", "options": ["表格", "文本"],
            "allow_custom": True,
        }],
    }, ensure_ascii=False)


class ClarifyStreamLLM(S.FakeLLM):
    """流式澄清假客户端：先吐 reasoning，再按块吐正文；第 2 次调用可换内容。"""

    def __init__(self, content: str, reasoning: str = "",
                 retry_content: str | None = None):
        super().__init__(reply=content)
        self.content = content
        self.reasoning = reasoning
        self.retry_content = retry_content
        self.stream_calls = 0
        self.stream_kwargs: list[dict] = []

    async def chat_stream_events(self, messages, **kwargs):
        self.stream_calls += 1
        self.stream_kwargs.append(kwargs)
        if self.reasoning:
            yield ("reasoning", self.reasoning)
        body = (
            self.content if self.stream_calls == 1
            else (self.retry_content or self.content)
        )
        for i in range(0, len(body), 40):
            yield ("content", body[i:i + 40])
            await asyncio.sleep(0)
        yield ("done", "")


def _clarify_stream_events(client, payload: dict) -> list[tuple[str, dict]]:
    return S.read_sse(client, "POST", "/api/tool/clarify-spec-stream", json=payload)


def test_clarify_stream_emits_reasoning_then_done(client, monkeypatch):
    content = _question_payload()
    llm = ClarifyStreamLLM(content, reasoning="先看描述里已经确认了什么")
    S.patch_llm(monkeypatch, _tool_routes(), llm)

    events = _clarify_stream_events(client, {"description": _STREAM_DESC})
    flow = S.names(events)
    assert flow[0] == "begin", events
    assert "error" not in flow, events
    assert flow[-1] == "done", events
    reasoning = "".join(p["token"] for n, p in events if n == "reasoning")
    assert reasoning == "先看描述里已经确认了什么", events
    delta = "".join(p["token"] for n, p in events if n == "delta")
    assert delta == content, delta
    done = dict(events)["done"]
    assert done["round"] == 1 and done["max_rounds"] == 3, done
    assert done["enough"] is False and done["capped"] is False, done
    assert len(done["questions"]) == 1, done
    question = done["questions"][0]
    assert question["id"] == "r1-q1", question
    assert question["dimension"] == "output", question
    assert question["options"] == ["表格", "文本"], question
    assert question["allow_custom"] is True, question


def test_clarify_stream_reasoning_does_not_leak_into_parse(client, monkeypatch):
    real = _question_payload("正文里的真问题？")
    fake = json.dumps({
        "coverage": {},
        "questions": [{"question": "思考里的假问题？"}],
    }, ensure_ascii=False)
    llm = ClarifyStreamLLM(real, reasoning=fake)
    S.patch_llm(monkeypatch, _tool_routes(), llm)

    events = _clarify_stream_events(client, {"description": _STREAM_DESC})
    done = dict(events)["done"]
    assert len(done["questions"]) == 1, done
    assert done["questions"][0]["question"] == "正文里的真问题？", done
    assert llm.stream_calls == 1, llm.stream_calls


def test_clarify_stream_reports_failure_in_done(client, monkeypatch):
    llm = ClarifyStreamLLM("我不是 JSON")
    S.patch_llm(monkeypatch, _tool_routes(), llm)

    events = _clarify_stream_events(client, {"description": _STREAM_DESC})
    flow = S.names(events)
    assert "error" not in flow, events
    # 主调用解析失败后重试，阶段提示必须下发（否则又变回只有一个转圈）
    assert "status" in flow, events
    done = dict(events)["done"]
    assert done["clarify_failed"] is True, done
    assert done["questions"] == [] and done["degraded"] is True, done
    assert llm.stream_calls == 2, llm.stream_calls


def test_clarify_stream_strict_retry_emits_status(client, monkeypatch):
    first = json.dumps({"coverage": {}, "questions": []}, ensure_ascii=False)
    llm = ClarifyStreamLLM(first, retry_content=_question_payload("补齐后的维度问题？"))
    S.patch_llm(monkeypatch, _tool_routes(), llm)

    events = _clarify_stream_events(client, {"description": _STREAM_DESC})
    statuses = [p["message"] for n, p in events if n == "status"]
    assert any("补齐提问" in m for m in statuses), events
    done = dict(events)["done"]
    assert done["questions"][0]["question"] == "补齐后的维度问题？", done
    assert llm.stream_calls == 2, llm.stream_calls


def test_clarify_stream_timeout_ends_with_done(client, monkeypatch):
    """块间静默也要被总时限截断：不能等上游下一块来了才检查 deadline。"""
    cancelled = {"value": False}

    class SlowStreamLLM(S.FakeLLM):
        async def chat_stream_events(self, messages, **kwargs):
            try:
                yield ("reasoning", "慢思考")
                await asyncio.sleep(5.0)
                yield ("content", "{}")
            finally:
                cancelled["value"] = True

    monkeypatch.setattr(_tool_routes(), "_tool_clarify_timeout", lambda: 0.2)
    S.patch_llm(monkeypatch, _tool_routes(), SlowStreamLLM())

    started = time.perf_counter()
    events = _clarify_stream_events(client, {"description": _STREAM_DESC})
    elapsed = time.perf_counter() - started
    flow = S.names(events)
    # 超时也必须以 done 收尾：半截流会让前端的「生成 MD 文档」永远等待
    assert "error" not in flow, events
    assert flow[-1] == "done", events
    assert dict(events)["done"]["timed_out"] is True
    # 旧实现只在拿到下一块后才检查 deadline，这里要等满 sleep（5s）才收尾
    assert elapsed < 0.8, elapsed
    assert cancelled["value"] is True, "超时必须取消底层流，不能遗弃生成器"


def test_clarify_stream_timeout_bounds_wait_for_first_chunk(client, monkeypatch):
    """排队 / 上游无响应：首块到达前的等待同样受总时限约束。"""
    class SilentStartLLM(S.FakeLLM):
        async def chat_stream_events(self, messages, **kwargs):
            await asyncio.sleep(5.0)
            yield ("content", "{}")

    monkeypatch.setattr(_tool_routes(), "_tool_clarify_timeout", lambda: 0.2)
    S.patch_llm(monkeypatch, _tool_routes(), SilentStartLLM())

    started = time.perf_counter()
    events = _clarify_stream_events(client, {"description": _STREAM_DESC})
    elapsed = time.perf_counter() - started
    flow = S.names(events)
    assert "error" not in flow, events
    assert flow[-1] == "done", events
    done = dict(events)["done"]
    assert done["timed_out"] is True and done["clarify_failed"] is True, done
    assert elapsed < 0.8, elapsed


def test_chat_stream_events_forwards_extra_body(monkeypatch):
    """流式客户端要把 extra_body 透传下去（澄清的 JSON 重试靠它关思考）。"""
    from types import SimpleNamespace

    from core.llm.client import OpenAICompatibleClient

    captured: dict = {}

    class _EmptyStream:
        def __aiter__(self):
            return self

        async def __anext__(self):
            raise StopAsyncIteration

    class _Completions:
        @staticmethod
        async def create(**kwargs):
            captured.clear()
            captured.update(kwargs)
            return _EmptyStream()

    class _Chat:
        completions = _Completions()

    class _FakeClient:
        chat = _Chat()

    client = OpenAICompatibleClient(
        config=SimpleNamespace(
            model="m", max_tokens=8, temperature=0.0, timeout=5,
            base_url="http://127.0.0.1:1/v1", api_key="k",
        ),
        pool="gen",
    )
    monkeypatch.setattr(client, "_build_client", lambda: _FakeClient())
    monkeypatch.setattr(client, "_pool_semaphore", lambda: asyncio.Semaphore(1))

    async def run(extra):
        async for _ in client.chat_stream_events(
            [{"role": "user", "content": "x"}], extra_body=extra,
        ):
            pass

    asyncio.run(run({"thinking": {"type": "disabled"}}))
    assert captured["extra_body"] == {"thinking": {"type": "disabled"}}
    # 不传时不得出现该字段，保持既有调用方请求体不变
    asyncio.run(run(None))
    assert "extra_body" not in captured


def test_chat_stream_events_releases_pool_on_cancel(monkeypatch):
    """等待下一块被取消（澄清超时 / 客户端断开）时必须归还生成池信号量。"""
    from types import SimpleNamespace

    from core.llm.client import OpenAICompatibleClient

    class _HangingStream:
        def __aiter__(self):
            return self

        async def __anext__(self):
            await asyncio.sleep(60)
            raise StopAsyncIteration

    class _Completions:
        @staticmethod
        async def create(**kwargs):
            return _HangingStream()

    class _Chat:
        completions = _Completions()

    class _FakeClient:
        chat = _Chat()

    sem = asyncio.Semaphore(1)
    client = OpenAICompatibleClient(
        config=SimpleNamespace(
            model="m", max_tokens=8, temperature=0.0, timeout=5,
            base_url="http://127.0.0.1:1/v1", api_key="k",
        ),
        pool="gen",
    )
    monkeypatch.setattr(client, "_build_client", lambda: _FakeClient())
    monkeypatch.setattr(client, "_pool_semaphore", lambda: sem)

    async def run():
        agen = client.chat_stream_events([{"role": "user", "content": "x"}])
        task = asyncio.ensure_future(agen.__anext__())
        await asyncio.sleep(0.05)
        assert sem.locked(), "等待分块期间应持有生成池信号量"
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        # 取消后必须归还，否则后续生成请求会被全部堵住
        await asyncio.wait_for(sem.acquire(), timeout=0.2)

    asyncio.run(run())


# ────────────────────────── refine-spec-chat ──────────────────────────

class RecordingLLM(S.FakeLLM):
    """记录每次请求的 messages，用于断言历史截断。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.seen: list[list[dict]] = []

    async def chat_stream_events(self, messages, **kwargs):
        self.seen.append(messages)
        async for item in super().chat_stream_events(messages, **kwargs):
            yield item


def test_refine_spec_chat_streams_updated_doc(client, monkeypatch):
    llm = S.FakeLLM(spec=NEW_SPEC)
    S.patch_llm(monkeypatch, _tool_routes(), llm)

    events = S.read_sse(client, "POST", "/api/tool/_draft_/refine-spec-chat", json={
        "specMd": OLD_SPEC,
        "messages": [{"role": "user", "content": "把输出改成表格"}],
    })
    flow = S.names(events)
    assert "error" not in flow, events
    assert "delta" in flow, events
    assert flow[-1] == "done", events
    done = dict(events)["done"]
    # 端点会统一去掉首尾空白（与其它生成端点一致）
    assert done["updated_md"].rstrip() == NEW_SPEC.rstrip()
    assert done["changed"] is True
    assert "功能概述" in done["changed_nodes"], done


def test_refine_spec_chat_restores_frontmatter(client, monkeypatch):
    tampered = NEW_SPEC.replace("id: square-tool", "id: hacked-tool")
    llm = S.FakeLLM(spec=tampered)
    S.patch_llm(monkeypatch, _tool_routes(), llm)

    events = S.read_sse(client, "POST", "/api/tool/_draft_/refine-spec-chat", json={
        "specMd": OLD_SPEC,
        "messages": [{"role": "user", "content": "改一下概述"}],
    })
    done = dict(events)["done"]
    assert "id: square-tool" in done["updated_md"]
    assert "id: hacked-tool" not in done["updated_md"]


def test_refine_spec_chat_rejects_broken_structure(client, monkeypatch):
    llm = S.FakeLLM(spec="# 只剩一句话")
    S.patch_llm(monkeypatch, _tool_routes(), llm)

    events = S.read_sse(client, "POST", "/api/tool/_draft_/refine-spec-chat", json={
        "specMd": OLD_SPEC,
        "messages": [{"role": "user", "content": "随便改"}],
    })
    flow = S.names(events)
    assert "retry" in flow, events
    assert "error" in flow, events
    assert "done" not in flow, events


def test_refine_spec_chat_requires_user_message(client):
    res = client.post("/api/tool/_draft_/refine-spec-chat", json={
        "specMd": OLD_SPEC,
        "messages": [{"role": "assistant", "content": "我只是说一句"}],
    })
    assert res.status_code == 400, res.text


def test_refine_spec_chat_keeps_last_twelve_messages(client, monkeypatch):
    llm = RecordingLLM(spec=NEW_SPEC)
    S.patch_llm(monkeypatch, _tool_routes(), llm)
    messages = [
        {"role": "user" if i % 2 == 0 else "assistant", "content": f"msg-{i}"}
        for i in range(20)
    ]

    events = S.read_sse(client, "POST", "/api/tool/_draft_/refine-spec-chat", json={
        "specMd": OLD_SPEC, "messages": messages,
    })
    assert "error" not in S.names(events), events
    prompt = llm.seen[0][1]["content"]
    assert "msg-0" not in prompt
    assert "msg-19" in prompt
