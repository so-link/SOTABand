"""工具规格的前置澄清（多轮）与对话式纠偏。

覆盖此前无人触碰的三条路由：
- ``GET  /api/tool/clarify-config``          后端澄清超时配置
- ``POST /api/tool/clarify-spec``            多轮问答；第 2 轮必须带回第 1 轮答案
- ``POST /api/tool/{tool_id}/refine-spec-chat`` 按对话整篇更新，done 后才应用

同时回归本轮本地改动：文档编辑后要点概览按防抖刷新（而不是丢弃/收起），
以及节点精化请求携带当前文档全文（见 test_18 的端到端链路）。
"""

from __future__ import annotations

import os
import re
from uuid import uuid4

import pytest

from tests.e2e.helpers.selectors import S
from tests.e2e.helpers.wait import wait_until

pytestmark = pytest.mark.e2e


def _suffix() -> str:
    raw = os.environ.get("E2E_RUN_ID", "local")
    return "".join(ch for ch in raw if ch.isalnum())[-10:].lower()


def _spec() -> str:
    return """# E2E 澄清与纠偏工具

## 功能概述

返回固定值。

## 输入规范
| 参数名 | 类型 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- | --- |
| x | float | 否 | 1 | 输入值 |

## 输出规范

返回固定值。

## 依赖环境

无第三方依赖。

## 运行机制

直接返回。
"""


def _code() -> str:
    return (
        "def execute(**kwargs):\n"
        "    return {'status': 'success', 'data': {'x': kwargs.get('x', 0)}}\n"
    )


def _register(api, tool_id: str, name: str) -> None:
    created = api.post(
        "/api/tool/register",
        json_body={
            "specMd": _spec(),
            "code": _code(),
            "toolId": tool_id,
            "toolName": name,
            "version": "0.1.0",
            "tags": ["E2E"],
        },
    )
    assert created.status == 200, created.text


def _open_tool_detail(page, tool_id: str) -> None:
    page.get_by_test_id(S.left_tab_resources).click()
    page.get_by_test_id(S.resource_root).wait_for(state="visible", timeout=15_000)
    entry = page.get_by_text("工具仓库另有")
    entry.first.wait_for(state="visible", timeout=15_000)
    entry.first.click()
    page.get_by_test_id(S.repository_root).wait_for(state="visible", timeout=15_000)
    page.get_by_test_id("tool-repository-search").fill(tool_id)
    card = page.get_by_test_id(f"tool-repository-card-{tool_id}")
    card.wait_for(state="visible", timeout=15_000)
    card.click()
    page.get_by_test_id(S.tool_detail_root).wait_for(state="visible", timeout=15_000)


def _open_editor_step2(page, tool_id: str) -> None:
    _open_tool_detail(page, tool_id)
    page.get_by_role("button", name=re.compile("^编辑$")).click()
    page.get_by_text(re.compile("Step 2: 审阅")).wait_for(
        state="visible", timeout=15_000
    )


def test_tool_settings_edit_only_changed_fields(page, api):
    tool_id = "e2e_config_" + uuid4().hex[:10]
    _register(api, tool_id, "工具配置测试")
    path = f"/api/tool/{tool_id}"
    try:
        policy = {"side_effect": "none", "max_debug_rounds": 3, "concurrency_limit": 2}
        assert api.post(path + "/save-spec", json_body={
            "spec_md": _spec(), "resync_params": False, "governance": policy,
        }).ok
        _open_editor_step2(page, tool_id)
        assert "governance:" not in page.get_by_test_id(S.tool_editor_md).input_value()
        page.locator("summary").filter(has_text="执行配置").click()
        note = page.get_by_role("button", name="会使用", exact=True)
        note.hover()
        page.get_by_role("tooltip").filter(has_text="仅供查看").wait_for(timeout=3000)
        note.click()
        with page.expect_response(lambda r: r.url.endswith(path + "/save-spec")) as saved:
            page.get_by_role("button", name="保存文档", exact=True).click()
        assert saved.value.status == 200
        assert saved.value.request.post_data_json["governance"] == {"uses_llm": True}
        meta = api.get(path).json()["governance"]
        assert meta["uses_llm"] is True and policy.items() <= meta.items()
        page.get_by_role("button", name=re.compile("核验")).first.click()
        assert page.get_by_label("此工具的调试上限").input_value() == "3"
        page.get_by_role("button", name="重复会叠加", exact=True).click()
        assert page.get_by_role("button", name="自动调试", exact=True).is_disabled()
        assert page.get_by_role("button", name="运行测试", exact=True).is_disabled()
    finally:
        api.delete(path)


def test_clarify_config_contract(api):
    """澄清超时配置是「秒」，且不低于后端下限（10s）。"""
    res = api.get("/api/tool/clarify-config")
    assert res.status == 200, res.text
    payload = res.json()
    assert isinstance(payload, dict), payload
    timeout = payload.get("timeout_seconds")
    assert isinstance(timeout, (int, float)), payload
    assert timeout >= 10, payload


def test_clarify_json_endpoint_contract(api):
    """非流式端点保留（前端主路径已改用 SSE）：载荷契约仍然可用。"""
    res = api.post(
        "/api/tool/clarify-spec",
        json_body={
            "description": "E2E_CLARIFY_PROBE 需要一个把输入参数 n 转成文本的工具",
            "reference_code": "",
            "clarifications": [],
            "round": 1,
        },
    )
    assert res.status == 200, res.text
    payload = res.json()
    assert payload["round"] == 1, payload
    assert payload["max_rounds"] == 3, payload
    questions = payload.get("questions") or []
    assert any("E2E_CLARIFY_Q1" in q["question"] for q in questions), payload


def test_clarify_multi_round_ui(page, api):
    """第 1 轮问题 → 选答案 → 第 2 轮请求必须带回该答案。"""
    tool_id = f"e2e_clarify_{_suffix()}"
    _register(api, tool_id, "E2E 澄清工具")
    try:
        _open_editor_step2(page, tool_id)

        # Step1 挂载时读取澄清超时配置：顺带断言 UI 真的消费了该接口。
        with page.expect_response(
            lambda r: r.url.endswith("/api/tool/clarify-config")
            and r.request.method == "GET"
        ) as config_info:
            page.get_by_role("button", name=re.compile("返回修改需求")).click()
        config = config_info.value
        assert config.status == 200, config.status
        assert config.json()["timeout_seconds"] >= 10, config.json()

        page.get_by_text(re.compile("Step 1: 描述工具需求")).wait_for(
            state="visible", timeout=15_000
        )
        description = page.get_by_placeholder(re.compile("EEG带通滤波器"))
        description.fill("E2E_CLARIFY_PROBE 需要一个把输入参数 n 转成文本的工具")

        page.get_by_role("button", name=re.compile("生成 MD 文档")).click()

        page.get_by_text(re.compile("第 1 轮确认")).wait_for(
            state="visible", timeout=20_000
        )
        page.get_by_text(re.compile("E2E_CLARIFY_Q1")).wait_for(
            state="visible", timeout=20_000
        )

        # 澄清阶段也有思考流：结束后折叠为「模型思考过程（N 字）」，展开可见内容
        thinking = page.get_by_text(re.compile("模型思考过程"))
        thinking.wait_for(state="visible", timeout=15_000)
        thinking.click()
        page.get_by_text(re.compile("E2E_CLARIFY_THINK")).wait_for(
            state="visible", timeout=5_000
        )

        page.get_by_role("button", name="表格", exact=True).click()

        with page.expect_request(
            lambda r: "/api/tool/clarify-spec" in r.url and r.method == "POST"
        ) as request_info:
            page.get_by_role("button", name=re.compile("确认，继续检查")).click()

        body = request_info.value.post_data_json
        assert body["round"] == 2, body
        assert "E2E_CLARIFY_PROBE" in body["description"], body
        clarifications = body.get("clarifications") or []
        assert len(clarifications) == 1, body
        assert clarifications[0]["answer"] == "表格", body
        assert "E2E_CLARIFY_Q1" in clarifications[0]["question"], body

        page.get_by_text(re.compile("第 2 轮确认")).wait_for(
            state="visible", timeout=20_000
        )
        page.get_by_text(re.compile("E2E_CLARIFY_Q2")).wait_for(
            state="visible", timeout=20_000
        )
        page.get_by_text(re.compile("第 1 轮已确认 1 项")).wait_for(
            state="visible", timeout=15_000
        )
    finally:
        api.delete(f"/api/tool/{tool_id}")


def test_spec_chat_applies_updated_document(page, api):
    """对话式纠偏：done 后整篇写回编辑框，改动说明不入文档。"""
    tool_id = f"e2e_specchat_{_suffix()}"
    _register(api, tool_id, "E2E 对话纠偏工具")
    try:
        _open_editor_step2(page, tool_id)

        page.get_by_text("和 AI 对话修改文档").wait_for(
            state="visible", timeout=15_000
        )
        chat_input = page.get_by_placeholder(re.compile("描述要改哪里"))
        chat_input.fill("E2E_SPEC_CHAT_PROBE：把功能概述改成返回固定值 42")

        with page.expect_request(
            lambda r: r.url.endswith("/refine-spec-chat") and r.method == "POST"
        ) as request_info:
            page.get_by_role("button", name="发送", exact=True).click()

        body = request_info.value.post_data_json
        assert "E2E_SPEC_CHAT_PROBE" in body["messages"][-1]["content"], body
        # 请求里带的是屏幕上的当前文档，而不是只带一个 tool id
        assert "返回固定值。" in body["specMd"], body
        assert "E2E_SPEC_CHAT_PROBE" not in body["specMd"], body

        page.get_by_text(re.compile("已修改：功能概述")).wait_for(
            state="visible", timeout=30_000
        )
        md = page.get_by_test_id(S.tool_editor_md)
        wait_until(
            lambda: "返回固定值 42。" in md.input_value(),
            timeout=10,
            description="对话纠偏结果应写回文档编辑框",
        )
        assert "改动说明" not in md.input_value()
        assert "流意外结束" not in page.locator("body").inner_text()
    finally:
        api.delete(f"/api/tool/{tool_id}")


def _paragraph_count(page) -> int:
    header = page.locator("span").filter(
        has_text=re.compile(r"^\d+ 个段落$")
    )
    if not header.count():
        return 0
    matched = re.search(r"(\d+)", header.first.inner_text())
    return int(matched.group(1)) if matched else 0


def test_outline_refreshes_after_doc_edit(page, api):
    """改文档后要点概览就地刷新（500ms 防抖），而不是保持旧节点树。"""
    tool_id = f"e2e_outline_{_suffix()}"
    _register(api, tool_id, "E2E 概览刷新工具")
    try:
        _open_editor_step2(page, tool_id)
        page.get_by_role("button", name=re.compile("文档要点概览")).click()

        page.get_by_text(re.compile(r"\d+ 个段落")).wait_for(
            state="visible", timeout=15_000
        )
        before = _paragraph_count(page)
        assert before >= 5, before

        md = page.get_by_test_id(S.tool_editor_md)
        current = md.input_value()
        md.fill(current.rstrip() + "\n\n## E2E 新增章节\n\nE2E 内容。\n")

        wait_until(
            lambda: _paragraph_count(page) > before,
            timeout=15,
            description="文档编辑后要点概览应按防抖刷新出新章节",
        )
    finally:
        api.delete(f"/api/tool/{tool_id}")


def _step1_textarea(page):
    return page.get_by_placeholder(re.compile("EEG带通滤波器"))


def test_step1_os_drop_ref_file_injects_content_into_clarify(page, api):
    """Step1 拖入 OS 文件 → 上传并插入引用标记 → 澄清请求注入文件内容。

    假 LLM 规则只在「文件内容」命中（E2E_REF_SHEET_MARKER），因此问题
    卡片出现即证明文件内容真的被后端提取并送入模型。
    """
    tool_id = f"e2e_refdrop_{_suffix()}"
    _register(api, tool_id, "E2E 引用文件拖拽工具")
    file_id = ""
    try:
        _open_editor_step2(page, tool_id)
        page.get_by_role("button", name=re.compile("返回修改需求")).click()
        ta = _step1_textarea(page)
        ta.wait_for(state="visible", timeout=15_000)
        ta.fill("E2E 引用文件澄清：按拖入的表格设计评估工具")

        with page.expect_response(
            lambda r: r.url.endswith("/api/file/upload")
            and r.request.method == "POST",
            timeout=30_000,
        ) as upload_info:
            page.evaluate(
                """() => {
                    const dt = new DataTransfer();
                    dt.items.add(new File(
                        ['指标,权重\\nE2E_REF_SHEET_MARKER,0.4\\n'],
                        'e2e-ref.csv',
                        { type: 'text/csv' },
                    ));
                    const ta = document.querySelector('textarea[placeholder*="EEG带通滤波器"]');
                    if (!ta) throw new Error('description textarea missing');
                    ta.dispatchEvent(new DragEvent('drop', {
                        bubbles: true, cancelable: true, dataTransfer: dt,
                    }));
                }"""
            )
        assert upload_info.value.status == 200, upload_info.value.status

        wait_until(
            lambda: re.search(
                r"\[文件: e2e-ref\.csv \(f_[0-9a-f]{12}\)\]", ta.input_value()
            )
            is not None,
            timeout=15,
            description="OS 拖入文件应上传并插入引用标记",
        )
        value = ta.input_value()
        match = re.search(r"\[文件: e2e-ref\.csv \((f_[0-9a-f]{12})\)\]", value)
        assert match, value
        file_id = match.group(1)
        assert "E2E 引用文件澄清" in value

        with page.expect_request(
            lambda r: "/api/tool/clarify-spec-stream" in r.url
            and r.method == "POST"
        ) as req_info:
            page.get_by_role("button", name=re.compile("生成 MD 文档")).click()
        body = req_info.value.post_data_json
        assert file_id in body["description"], body

        page.get_by_text(re.compile("E2E_CLARIFY_REF_Q1")).wait_for(
            state="visible", timeout=20_000
        )
        thinking = page.get_by_text(re.compile("模型思考过程"))
        thinking.wait_for(state="visible", timeout=15_000)
        thinking.click()
        page.get_by_text(re.compile("E2E_CLARIFY_REF_THINK")).wait_for(
            state="visible", timeout=5_000
        )
    finally:
        api.delete(f"/api/tool/{tool_id}")
        if file_id:
            api.delete(f"/api/file/{file_id}")


def test_step1_tree_drag_inserts_ref_marker(page, api):
    """Step1 拖入「我的文件」树节点：插入可读引用标记（不发上传请求）。"""
    tool_id = f"e2e_treedrag_{_suffix()}"
    token = "f_0123456789ab"
    _register(api, tool_id, "E2E 树拖拽引用工具")
    try:
        _open_editor_step2(page, tool_id)
        page.get_by_role("button", name=re.compile("返回修改需求")).click()
        ta = _step1_textarea(page)
        ta.wait_for(state="visible", timeout=15_000)
        page.evaluate(
            """(token) => {
                const dt = new DataTransfer();
                const node = {
                    id: token, name: 'ref-note.md', type: 'file',
                    category: 'upload', fileId: token,
                };
                dt.setData('application/json', JSON.stringify(node));
                dt.setData('text/plain', token);
                const ta = document.querySelector('textarea[placeholder*="EEG带通滤波器"]');
                if (!ta) throw new Error('description textarea missing');
                ta.dispatchEvent(new DragEvent('drop', {
                    bubbles: true, cancelable: true, dataTransfer: dt,
                }));
            }""",
            token,
        )
        wait_until(
            lambda: "[文件: ref-note.md (f_0123456789ab)]" in ta.input_value(),
            timeout=10,
            description="树内拖入文件应插入可读引用标记",
        )
    finally:
        api.delete(f"/api/tool/{tool_id}")
