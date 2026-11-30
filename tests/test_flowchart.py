"""V6 代码流程图：AST 调用图、缓存与失败降级。"""

from __future__ import annotations

from core.resource.flowchart import build_flowchart, flowchart_for

CODE = '''
def _load(path):
    with open(path) as f:
        return f.read()

def _call_tool(name, **kwargs):
    return {}

def execute(**kwargs):
    data = _load(kwargs["path"])
    if not data:
        raise ValueError("empty")
    _call_tool("demo", value=data)
    return {"status": "success"}
'''


def test_build_flowchart_extracts_call_graph():
    graph = build_flowchart(CODE)

    assert graph["available"] is True
    labels = {n["label"] for n in graph["nodes"]}
    assert {"execute", "_load", "_call_tool"} <= labels
    assert "open" in labels  # 关键外部调用也要画出来

    ids = {n["label"]: n["id"] for n in graph["nodes"]}
    pairs = {(e["from"], e["to"]) for e in graph["edges"]}
    assert (ids["execute"], ids["_load"]) in pairs
    assert (ids["execute"], ids["_call_tool"]) in pairs
    assert (ids["_load"], ids["open"]) in pairs
    assert graph["mermaid"].startswith("flowchart TD")


def test_flowchart_cache_by_code_hash():
    first = flowchart_for(CODE)
    second = flowchart_for(CODE)

    assert first["cached"] is False
    assert second["cached"] is True
    assert second["nodes"] == first["nodes"]

    third = flowchart_for(CODE + "\n# changed\n")
    assert third["cached"] is False


def test_syntax_error_degrades():
    graph = build_flowchart("def execute(:\n    pass")

    assert graph["available"] is False
    assert "语法错误" in graph["reason"]


def test_empty_code_degrades():
    assert build_flowchart("")["available"] is False


def test_no_edges_degrades():
    graph = build_flowchart("def execute(**kwargs):\n    return {'status': 'success'}\n")

    assert graph["available"] is False
    assert "调用关系" in graph["reason"]
