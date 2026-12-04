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
