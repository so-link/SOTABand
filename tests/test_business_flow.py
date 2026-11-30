"""V6 业务流程图：规范流程、Agent 代码步骤、异常与降级。"""

from __future__ import annotations

from core.resource.business_flow import business_flow_cached, business_flow_for

TOOL_SPEC = """# 图片黑白转换

## 1. 功能概述

将输入图片转换为灰度图，返回结果路径。

## 2. 输入规范

| 参数名 | 类型 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- | --- |
| file | string | 是 | 无 | 输入图片路径 |

## 3. 输出规范

### 3.1 标准输出字段

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| status | string | success / failed |
| data | dict | 返回图片路径 |

## 5. 运行机制

### 5.1 执行流程

1. 检查输入文件是否存在
2. 使用 PIL 读取图片
3. 转换为灰度图
4. 保存结果图片
5. 返回图片路径

### 5.2 错误处理

- 文件不存在 → 返回 failed
- 参数无效 → 返回 failed
"""

TOOL_CODE = '''
def execute(**kwargs):
    info = _call_tool("image-info", path=kwargs["file"])
    import cv2
    cv2.imwrite("out.png", None)
    return {"status": "success", "data": {"image_path": "out.png"}}
'''

AGENT_SPEC = """# 城市查询

## 1. 功能概述

根据用户输入查询城市信息。

## 3. 输入规范

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| city | string | 是 | 城市名 |

## 6. 工具调用

### 6.1 【【城市天气预报】】

- **调用时机**: 用户询问天气且城市明确后
- **输入参数**: city

## 8. 错误处理

| 异常场景 | 处理方式 |
| --- | --- |
| 工具调用失败 | 告知用户稍后重试 |
| 城市为空 | 追问城市名 |
"""

AGENT_CODE = '''
class Demo:
    async def execute(self, ctx, **kwargs):
        yield self._step("parse", "解析用户需求", "running")
        yield self._step("parse", "解析用户需求", "done")
        yield self._step("tool", "调用天气工具", "running")
        data = await self._call_tool("city-weather", city=kwargs.get("city"))
        yield self._step("reply", "汇总结果并回复", "done")
        return {"status": "success"}
'''

AGENT_NATIVE_CODE = '''
def gen():
    yield {"event": "step", "data": {"id": "match_agent", "text": "匹配可用 Agent", "status": "running"}}
    yield {"event": "step", "data": {"id": "reply", "text": "生成最终回复", "status": "done"}}
'''


def test_tool_flow_from_spec():
    graph = business_flow_for("tool", TOOL_SPEC, TOOL_CODE)

    assert graph["available"] is True
    assert [s["label"] for s in graph["steps"]] == [
        "检查输入文件是否存在", "使用 PIL 读取图片", "转换为灰度图",
        "保存结果图片", "返回图片路径",
    ]
    assert graph["inputs"][0]["name"] == "file"
    assert {o["name"] for o in graph["outputs"]} == {"status", "data"}
    assert {e["label"] for e in graph["errors"]} == {"文件不存在", "参数无效"}
    kinds = {c["kind"] for c in graph["calls"]}
    assert {"tool", "file"} <= kinds
    assert graph["mermaid"].startswith("flowchart TD")
    assert "-.->" in graph["mermaid"]


def test_agent_steps_from_code_take_priority():
    graph = business_flow_for("agent", AGENT_SPEC, AGENT_CODE)

    assert graph["available"] is True
    assert [s["label"] for s in graph["steps"]] == [
        "解析用户需求", "调用天气工具", "汇总结果并回复",
    ]
    # _step 的 running/done 两条只保留一条
    assert sum(1 for s in graph["steps"] if s["label"] == "解析用户需求") == 1
    labels = {c["label"] for c in graph["calls"]}
    assert "city-weather" in labels
    assert "城市天气预报" in labels
    assert {e["label"] for e in graph["errors"]} == {"工具调用失败", "城市为空"}


def test_agent_native_step_events():
    graph = business_flow_for("agent", "## 1. 功能概述\n测试", AGENT_NATIVE_CODE)

    assert graph["available"] is True
    assert [s["label"] for s in graph["steps"]] == ["匹配可用 Agent", "生成最终回复"]


def test_arrow_chain_flow():
    spec = "## 7. 执行流程\n\n接收输入 → 意图识别 → 调用工具 → 汇总回复\n"

    graph = business_flow_for("agent", spec, "")

    assert graph["available"] is True
    assert [s["label"] for s in graph["steps"]] == [
        "接收输入", "意图识别", "调用工具", "汇总回复",
    ]


def test_missing_flow_degrades():
    graph = business_flow_for("tool", "# 空文档\n", "def execute():\n    return 1\n")

    assert graph["available"] is False
    assert graph["reason"]


def test_cache_by_spec_and_code():
    first = business_flow_cached("tool", TOOL_SPEC, TOOL_CODE)
    second = business_flow_cached("tool", TOOL_SPEC, TOOL_CODE)

    assert first["cached"] is False
    assert second["cached"] is True
    assert second["steps"] == first["steps"]

    third = business_flow_cached("tool", TOOL_SPEC, TOOL_CODE + "\n# changed\n")
    assert third["cached"] is False


def test_business_flow_routes_registered():
    from app.api.routes import agent_routes, tool_routes

    assert any(r.path.endswith("/{tool_id}/business-flow") for r in tool_routes.router.routes)
    assert any(r.path.endswith("/{agent_id}/business-flow") for r in agent_routes.router.routes)
