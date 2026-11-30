"""V6 业务流程图与代码流程图：接口结构、404 分支、详情页页签互斥。

业务流程图（business-flow）是详情页「业务流程图」页签的真实数据源；
代码流程图（flowchart）目前只提供 API，前端保留未展示，因此按 api 模式覆盖。
"""

from __future__ import annotations

import os

import pytest

from tests.e2e.helpers.selectors import S
from tests.e2e.helpers.wait import wait_until

pytestmark = pytest.mark.e2e


def _suffix() -> str:
    raw = os.environ.get("E2E_RUN_ID", "local")
    return "".join(ch for ch in raw if ch.isalnum())[-10:].lower()


def _flow_spec() -> str:
    return """# E2E 流程工具

## 功能概述
验证业务流程图解析，不参与其它用例。

## 执行流程
1. 读取参数 x
2. 计算平方
3. 返回结果

## 输入规范
| 参数名 | 类型 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- | --- |
| x | float | 是 | 2 | 输入值 |

## 输出规范
| 字段名 | 类型 | 说明 |
| --- | --- | --- |
| value | float | 平方结果 |

## 错误处理
| 异常场景 | 处理方式 |
| --- | --- |
| 参数缺失 | 返回 status=error |

## 依赖环境
无第三方依赖。
"""


def _flow_code() -> str:
    return (
        "def execute(**kwargs):\n"
        "    x = float(kwargs.get('x', 0))\n"
        "    try:\n"
        "        self._call_api('system.ping', {})\n"
        "    except Exception:\n"
        "        pass\n"
        "    return {'status': 'success', 'data': {'value': x * x}}\n"
    )


def _flat_code() -> str:
    """没有任何函数调用：flowchart 应降级为 available=False。"""
    return "def execute(**kwargs):\n    return {'status': 'success', 'data': {}}\n"


def _register_tool(api, tool_id: str, name: str, code: str, spec: str) -> None:
    response = api.post(
        "/api/tool/register",
        json_body={
            "specMd": spec,
            "code": code,
            "toolId": tool_id,
            "toolName": name,
            "version": "0.1.0",
            "tags": ["E2E"],
        },
    )
    assert response.status == 200, response.text


def _open_repository(page) -> None:
    page.get_by_test_id(S.left_tab_resources).click()
    page.get_by_test_id(S.resource_root).wait_for(state="visible", timeout=15_000)
    entry = page.get_by_text("工具仓库另有")
    entry.first.wait_for(state="visible", timeout=15_000)
    entry.first.click()
    page.get_by_test_id(S.repository_root).wait_for(state="visible", timeout=15_000)


def _open_tool_detail(page, tool_id: str) -> None:
    _open_repository(page)
    page.get_by_test_id("tool-repository-search").fill(tool_id)
    card = page.get_by_test_id(f"tool-repository-card-{tool_id}")
    card.wait_for(state="visible", timeout=15_000)
    card.click()
    page.get_by_test_id(S.tool_detail_root).wait_for(state="visible", timeout=15_000)


def test_tool_business_flow_api(api):
    tool_id = f"e2e_flow_{_suffix()}"
    _register_tool(api, tool_id, "E2E 流程工具", _flow_code(), _flow_spec())
    try:
        response = api.get(f"/api/tool/{tool_id}/business-flow")
        assert response.status == 200, response.text
        graph = response.json() or {}

        assert graph.get("available") is True, graph
        assert graph.get("kind") == "tool"
        labels = [str(step.get("label") or "") for step in graph.get("steps") or []]
        assert labels[:3] == ["读取参数 x", "计算平方", "返回结果"], labels
        assert [str(step.get("id")) for step in graph.get("steps") or []][:2] == ["s1", "s2"]

        errors = graph.get("errors") or []
        assert any(item.get("label") == "参数缺失" for item in errors), errors
        assert errors[0].get("detail") == "返回 status=error"

        assert [item.get("name") for item in graph.get("inputs") or []] == ["x"]
        assert graph.get("outputs") and graph["outputs"][0].get("name") == "value"

        calls = graph.get("calls") or []
        assert any(
            call.get("kind") == "api" and "system.ping" in str(call.get("label"))
            for call in calls
        ), calls

        assert str(graph.get("mermaid") or "").startswith("flowchart TD")

        missing = api.get("/api/tool/no-such-tool/business-flow")
        assert missing.status == 404, missing.text
    finally:
        api.delete(f"/api/tool/{tool_id}")


def test_agent_business_flow_api(api, fixtures):
    agent = (fixtures.get("agents") or [{}])[0]
    agent_id = str(agent.get("id") or "")
    assert agent_id

    response = api.get(f"/api/agent/{agent_id}/business-flow")
    assert response.status == 200, response.text
    graph = response.json() or {}
    assert isinstance(graph, dict) and "available" in graph, graph
    if graph.get("available"):
        assert graph.get("steps"), graph
        assert graph.get("kind") == "agent"
    else:
        assert graph.get("reason"), graph

    missing = api.get("/api/agent/no-such-agent/business-flow")
    assert missing.status == 404, missing.text


def test_tool_flowchart_api(api):
    suffix = _suffix()
    tool_id = f"e2e_chart_{suffix}"
    flat_id = f"e2e_chart_flat_{suffix}"
    _register_tool(api, tool_id, "E2E 流程图工具", _flow_code(), _flow_spec())
    _register_tool(api, flat_id, "E2E 无调用工具", _flat_code(), _flow_spec())
    try:
        response = api.get(f"/api/tool/{tool_id}/flowchart")
        assert response.status == 200, response.text
        graph = response.json() or {}
        assert graph.get("available") is True, graph
        assert "execute" in str(graph.get("entry") or ""), graph
        assert len(graph.get("nodes") or []) >= 2, graph
        assert len(graph.get("edges") or []) >= 1, graph
        assert str(graph.get("mermaid") or "").startswith("flowchart TD")

        flat = api.get(f"/api/tool/{flat_id}/flowchart")
        assert flat.status == 200, flat.text
        flat_graph = flat.json() or {}
        assert flat_graph.get("available") is False, flat_graph
        assert flat_graph.get("reason"), flat_graph

        missing = api.get("/api/tool/no-such-tool/flowchart")
        assert missing.status == 404, missing.text
    finally:
        api.delete(f"/api/tool/{tool_id}")
        api.delete(f"/api/tool/{flat_id}")


def test_agent_flowchart_api(api, fixtures):
    agent = (fixtures.get("agents") or [{}])[0]
    agent_id = str(agent.get("id") or "")
    assert agent_id

    response = api.get(f"/api/agent/{agent_id}/flowchart")
    assert response.status == 200, response.text
    graph = response.json() or {}
    assert isinstance(graph, dict) and "available" in graph, graph
    if graph.get("available"):
        assert graph.get("nodes") and graph.get("edges"), graph
    else:
        assert graph.get("reason"), graph

    missing = api.get("/api/agent/no-such-agent/flowchart")
    assert missing.status == 404, missing.text


def test_tool_detail_flowchart_tab_is_exclusive(page, api):
    tool_id = f"e2e_flow_ui_{_suffix()}"
    _register_tool(api, tool_id, "E2E 流程工具 UI", _flow_code(), _flow_spec())
    try:
        _open_tool_detail(page, tool_id)

        page.get_by_test_id(S.tool_flowchart_toggle).click()
        panel = page.get_by_test_id(S.tool_flowchart_panel)
        panel.wait_for(state="visible", timeout=15_000)
        wait_until(
            lambda: "计算平方" in panel.inner_text(),
            timeout=15,
            description="业务流程图应渲染出规范步骤",
        )
        assert "业务流程图" in panel.inner_text()
        assert page.get_by_test_id(S.tool_versions_panel).count() == 0

        # 再次点击同一页签应收起（互斥开关的关闭分支）
        page.get_by_test_id(S.tool_flowchart_toggle).click()
        wait_until(
            lambda: page.get_by_test_id(S.tool_flowchart_panel).count() == 0,
            timeout=10,
            description="再次点击业务流程图页签应收起面板",
        )

        # 代码页签与流程图页签互斥：任一时刻只渲染一个内容面板
        page.get_by_test_id(S.tool_code_toggle).click()
        page.get_by_text("工具代码", exact=True).wait_for(state="visible", timeout=15_000)
        assert page.get_by_test_id(S.tool_flowchart_panel).count() == 0

        page.get_by_test_id(S.tool_flowchart_toggle).click()
        page.get_by_test_id(S.tool_flowchart_panel).wait_for(state="visible", timeout=15_000)
        assert page.get_by_text("工具代码", exact=True).count() == 0
    finally:
        api.delete(f"/api/tool/{tool_id}")


def test_agent_detail_flowchart_tab(page, api, fixtures):
    agent = (fixtures.get("agents") or [{}])[0]
    agent_id = str(agent.get("id") or "")
    assert agent_id

    page.get_by_test_id(S.left_tab_resources).click()
    row = page.get_by_test_id(S.resource_row("agent", agent_id))
    row.wait_for(state="visible", timeout=15_000)
    row.click()
    page.get_by_test_id(S.agent_detail_root).wait_for(state="visible", timeout=15_000)

    page.get_by_test_id(S.agent_flowchart_toggle).click()
    panel = page.get_by_test_id(S.agent_flowchart_panel)
    panel.wait_for(state="visible", timeout=15_000)
    wait_until(
        lambda: ("业务流程图" in panel.inner_text())
        and (panel.inner_text().strip() != "业务流程图"),
        timeout=15,
        description="Agent 业务流程图面板应渲染步骤或明确的不可用原因",
    )

    page.get_by_test_id(S.agent_code_toggle).click()
    page.get_by_text("Agent 源代码", exact=True).wait_for(state="visible", timeout=15_000)
    assert page.get_by_test_id(S.agent_flowchart_panel).count() == 0

    page.get_by_test_id(S.agent_flowchart_toggle).click()
    page.get_by_test_id(S.agent_flowchart_panel).wait_for(state="visible", timeout=15_000)
    assert page.get_by_text("Agent 源代码", exact=True).count() == 0
