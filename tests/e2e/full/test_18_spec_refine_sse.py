"""文档节点精化 SSE：修复「前端收不到 done 事件」后的端到端回归。

后端事件序列是 begin → token × N → done；前端 ``_consumeSse`` 只有在
收到 done 时才认为成功并渲染「改前 / 改后」。因此「改后」出现即证明
CRLF 帧分隔的解析链路（85f3978）仍然成立。
"""

from __future__ import annotations

import os
import re

import pytest

from tests.e2e.helpers.selectors import S
from tests.e2e.helpers.wait import wait_until

pytestmark = pytest.mark.e2e


def _suffix() -> str:
    raw = os.environ.get("E2E_RUN_ID", "local")
    return "".join(ch for ch in raw if ch.isalnum())[-10:].lower()


def _spec() -> str:
    return """# E2E 精化工具

## 功能概述

返回固定值。

## 输入规范
| 参数名 | 类型 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- | --- |
| x | float | 否 | 1 | 输入值 |

## 执行流程
1. 读取参数
2. 返回结果

## 依赖环境
无第三方依赖。
"""


def _code() -> str:
    return (
        "def execute(**kwargs):\n"
        "    return {'status': 'success', 'data': {'x': kwargs.get('x', 0)}}\n"
    )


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


def test_spec_refine_stream_receives_done(page, api):
    tool_id = f"e2e_refine_{_suffix()}"
    created = api.post(
        "/api/tool/register",
        json_body={
            "specMd": _spec(),
            "code": _code(),
            "toolId": tool_id,
            "toolName": "E2E 精化工具",
            "version": "0.1.0",
            "tags": ["E2E"],
        },
    )
    assert created.status == 200, created.text
    try:
        _open_tool_detail(page, tool_id)

        # 详情页「编辑」会把当前文档与代码带入编辑器，并直接落在 Step 2（审阅）。
        page.get_by_role("button", name=re.compile("^编辑$")).click()
        page.get_by_text(re.compile("Step 2: 审阅")).wait_for(
            state="visible", timeout=15_000
        )

        page.get_by_role("button", name=re.compile("文档要点概览")).click()
        page.get_by_role("button", name="这段有问题").first.wait_for(
            state="visible", timeout=15_000
        )
        page.get_by_role("button", name="这段有问题").first.click()

        page.get_by_test_id(S.spec_refine_input).fill(
            "E2E_REFINE_PROBE：请保持这一段内容不变"
        )
        page.get_by_test_id(S.spec_refine_submit).click()

        result = page.get_by_test_id(S.spec_refine_result)
        result.wait_for(state="visible", timeout=30_000)
        text = result.inner_text()
        assert "改前" in text and "改后" in text, text
        assert "返回固定值。" in text, text

        # 错误分支一旦命中，说明 done 没被解析出来（85f3978 的原始故障现象）。
        editor_text = page.locator("body").inner_text()
        assert "流意外结束" not in editor_text
        assert "未收到 done 事件" not in editor_text
        wait_until(
            lambda: "生成中" not in page.get_by_test_id(S.spec_refine_submit).inner_text(),
            timeout=10,
            description="精化完成后提交按钮应退出生成中状态",
        )
    finally:
        api.delete(f"/api/tool/{tool_id}")
