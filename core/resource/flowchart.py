"""代码流程图：从 Python AST 提取函数调用图。

面向「预览页旁给开发者一张参考图」，不做控制流级精确建模：

- 节点 = 入口 ``execute`` / 文件内函数 / 关键外部调用（``_call_tool``、
  ``_llm_chat``、``cv2.imwrite`` 等）；
- 边 = 调用关系；
- 同时产出 Mermaid 文本，前端没有 mermaid 依赖时也能用结构化 nodes/edges
  自行渲染。

失败一律降级为 ``available=False``（语法错误 / 空代码），不影响代码查看。
结果按代码 sha256 缓存，重复打开同一版本不重复解析。
"""

from __future__ import annotations

import ast
import hashlib
import threading

_MAX_NODES = 40
_MAX_EDGES = 80
_CACHE_LIMIT = 128

_cache: dict[str, dict] = {}
_lock = threading.Lock()

# 生成代码里值得画出来的外部调用（其余库调用太多，画了反而成噪音）
_EXTERNAL_NAMES = {
    "_call_tool", "_call_api", "_llm_chat", "_out_dir", "_user_home",
    "_log_step", "_step", "_ensure_model", "open",
}
_EXTERNAL_PREFIXES = ("cv2.", "requests.", "subprocess.")


def _dotted(node: ast.AST) -> str:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    return ".".join(reversed(parts))


def _external_label(name: str) -> str | None:
    base = name.split(".")[-1]
    if name in _EXTERNAL_NAMES or base in _EXTERNAL_NAMES:
        return base if name.startswith("self.") else name
    if name.startswith(_EXTERNAL_PREFIXES):
        return name
    return None


def _safe_id(name: str) -> str:
    return "n_" + "".join(c if c.isalnum() else "_" for c in name)


def build_flowchart(code: str) -> dict:
    """解析代码并返回 ``{available, nodes, edges, mermaid, truncated}``。"""
    if not code or not code.strip():
        return {"available": False, "reason": "代码为空"}

    try:
        tree = ast.parse(code)
    except SyntaxError as e:
        return {"available": False, "reason": f"代码语法错误: {e.msg}"}

    funcs: dict[str, ast.AST] = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            funcs[node.name] = node
    if not funcs:
        return {"available": False, "reason": "未找到函数定义，无法生成流程图"}

    entry = "execute" if "execute" in funcs else next(iter(funcs))
    nodes: dict[str, dict] = {}
    edges: list[dict] = []
    seen_edges: set[tuple[str, str]] = set()
    truncated = False

    for fname, fn in funcs.items():
        if len(nodes) >= _MAX_NODES:
            truncated = True
            break
        branches = sum(
            1 for s in ast.walk(fn) if isinstance(s, (ast.If, ast.For, ast.While, ast.Try))
        )
        nodes[fname] = {
            "id": _safe_id(fname),
            "label": fname,
            "kind": "entry" if fname == entry else "function",
            "detail": f"{branches} 个分支" if branches else "",
        }

    for fname, fn in funcs.items():
        if fname not in nodes or len(edges) >= _MAX_EDGES:
            continue
        for sub in ast.walk(fn):
            if not isinstance(sub, ast.Call) or len(edges) >= _MAX_EDGES:
                continue
            name = _dotted(sub.func)
            target = name if name in funcs and name != fname else _external_label(name)
            if not target:
                continue
            if target not in nodes:
                if len(nodes) >= _MAX_NODES:
                    truncated = True
                    continue
                nodes[target] = {
                    "id": _safe_id(target),
                    "label": target,
                    "kind": "external",
                    "detail": "",
                }
            pair = (nodes[fname]["id"], nodes[target]["id"])
            if pair in seen_edges:
                continue
            seen_edges.add(pair)
            edges.append({"from": pair[0], "to": pair[1], "label": "call"})

    if not edges:
        return {"available": False, "reason": "未发现函数调用关系，流程图无内容"}

    lines = ["flowchart TD"]
    for node in nodes.values():
        label = str(node["label"]).replace('"', "'")
        lines.append(f'  {node["id"]}["{label}"]')
    for edge in edges:
        lines.append(f'  {edge["from"]} --> {edge["to"]}')

    return {
        "available": True,
        "entry": _safe_id(entry),
        "nodes": list(nodes.values()),
        "edges": edges,
        "mermaid": "\n".join(lines),
        "truncated": truncated,
    }


def flowchart_for(code: str) -> dict:
    """带缓存的入口：同一份代码只解析一次。"""
    key = hashlib.sha256(code.encode("utf-8")).hexdigest()
    with _lock:
        hit = _cache.get(key)
        if hit is not None:
            return {**hit, "cached": True}

    result = build_flowchart(code)
    with _lock:
        _cache[key] = result
        if len(_cache) > _CACHE_LIMIT:
            _cache.pop(next(iter(_cache)))
    return {**result, "cached": False}
