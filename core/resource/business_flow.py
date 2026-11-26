"""业务流程图：从规范文档与代码业务标记提取“人能读懂”的步骤。

与 ``flowchart.py`` 的分工：
- ``flowchart.py``：AST 函数调用图（代码结构，保留但前端不再展示）；
- 本模块：业务视角——主流程步骤、输入/输出、异常分支、工具/API/LLM 调用。

提取原则（确定性、零模型成本）：
- 工具：优先规范文档「执行流程 / 运行机制」的编号步骤；
- Agent：优先代码 ``_step(...)`` / ``yield {"event": "step", ...}`` 的顺序；
- 错误处理：``- 场景 → 处理`` 或 ``| 异常场景 | 处理方式 |`` 表格；
- 输入/输出：规范里的表格（兼容工具/Agent 两种列头）。

任何解析失败都降级为 ``available=False``，绝不影响代码查看。
"""

from __future__ import annotations

import ast
import hashlib
import re
import threading

_MAX_STEPS = 30
_MAX_SIDE = 60
_CACHE_LIMIT = 128

_cache: dict[str, dict] = {}
_lock = threading.Lock()

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_NUM_RE = re.compile(r"^\s{0,3}(\d+)[.、)．]\s+(.+)$")
_BULLET_RE = re.compile(r"^\s{0,3}[-*+]\s+(.+)$")
_ARROW_RE = re.compile(r"\s*(?:→|->|➜|⇒)\s*")
_TITLE_NOISE_RE = re.compile(r"^[\d一二三四五六七八九十]+(?:\.\d+)*[.、)．]?\s*")
_FENCE_RE = re.compile(r"^```")
_TOOL_REF_RE = re.compile(r"【【\s*([^】]+?)\s*】】")


# ── 通用文本工具 ──────────────────────────────────────────────

def _clean(text: str, limit: int = 120) -> str:
    text = text.strip().strip("`*_ ")
    text = re.sub(r"\s+", " ", text)
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return text


def _norm_title(title: str) -> str:
    title = re.sub(r"[`*_]", "", title).strip()
    title = _TITLE_NOISE_RE.sub("", title).strip()
    return title


def _sections(md: str) -> list[dict]:
    """按 Markdown 标题切片：每节 text 到下一个同级或更高级标题为止。"""
    lines = md.splitlines()
    heads: list[tuple[int, int, str]] = []
    in_fence = False
    for i, line in enumerate(lines):
        if _FENCE_RE.match(line.strip()):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        m = _HEADING_RE.match(line)
        if m:
            heads.append((len(m.group(1)), i, _norm_title(m.group(2))))
    out: list[dict] = []
    for idx, (level, start, title) in enumerate(heads):
        end = len(lines)
        for j in range(idx + 1, len(heads)):
            if heads[j][0] <= level:
                end = heads[j][1]
                break
        out.append({
            "title": title,
            "level": level,
            "line": start + 1,
            "text": "\n".join(lines[start + 1:end]),
        })
    return out


def _sections_by(sections: list[dict], names: set[str]) -> list[dict]:
    return [s for s in sections if s["title"] in names]


def _first_section(sections: list[dict], names: set[str]) -> str:
    for s in sections:
        if s["title"] in names:
            return s["text"]
    return ""


# ── 规范文档解析 ──────────────────────────────────────────────

def extract_steps(text: str) -> list[str]:
    """从流程章节提取步骤：编号列表 > 箭头链 > 项目符号。"""
    if not text.strip():
        return []
    lines = [ln for ln in text.splitlines() if not _FENCE_RE.match(ln.strip())]

    numbered: list[str] = []
    for line in lines:
        m = _NUM_RE.match(line)
        if m:
            numbered.append(_clean(m.group(2)))
        elif numbered and line.startswith((" ", "\t")) and line.strip() \
                and not _BULLET_RE.match(line) and not line.strip().startswith("|"):
            numbered[-1] = _clean(f"{numbered[-1]} {line.strip()}", 160)
    if len(numbered) >= 2:
        return numbered[:_MAX_STEPS]

    for line in lines:
        if len(_ARROW_RE.split(line)) >= 2:
            parts = [_clean(p) for p in _ARROW_RE.split(line) if _clean(p)]
            if len(parts) >= 2:
                return parts[:_MAX_STEPS]

    bullets: list[str] = []
    for line in lines:
        m = _BULLET_RE.match(line)
        if m and not line.strip().startswith("- **"):
            bullets.append(_clean(m.group(1)))
    if len(bullets) >= 2:
        return bullets[:_MAX_STEPS]

    plain = _clean(" ".join(ln.strip() for ln in lines if ln.strip()), 200)
    return [plain] if plain else []


def extract_errors(text: str) -> list[dict]:
    """错误处理：表格 ``| 异常场景 | 处理方式 |`` 或 ``- 场景 → 处理``。"""
    out: list[dict] = []
    if not text.strip():
        return out

    rows = _tables(text)
    for table in rows:
        headers = table["headers"]
        if not any(("场景" in h or "异常" in h or "错误" in h) for h in headers):
            continue
        try:
            i_label = next(i for i, h in enumerate(headers)
                           if "场景" in h or "异常" in h or "错误" in h)
            i_detail = next(i for i, h in enumerate(headers)
                            if "处理" in h or "方式" in h or "说明" in h)
        except StopIteration:
            continue
        for cells in table["rows"]:
            if len(cells) <= max(i_label, i_detail):
                continue
            label = _clean(cells[i_label])
            if label and label not in {"-", "—"}:
                out.append({"label": label, "detail": _clean(cells[i_detail], 100)})
        if out:
            return out[:_MAX_SIDE]

    for line in text.splitlines():
        m = _BULLET_RE.match(line)
        if not m:
            continue
        raw = m.group(1).strip()
        parts = _ARROW_RE.split(raw, maxsplit=1)
        if len(parts) == 2:
            out.append({"label": _clean(parts[0]), "detail": _clean(parts[1], 100)})
        elif "：" in raw or ":" in raw:
            sep = "：" if "：" in raw else ":"
            a, b = raw.split(sep, 1)
            out.append({"label": _clean(a), "detail": _clean(b, 100)})
    return out[:_MAX_SIDE]


def _tables(text: str) -> list[dict]:
    """解析 Markdown 表格，返回 [{headers, rows}]。"""
    lines = text.splitlines()
    out: list[dict] = []
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        if not line.startswith("|") or i + 1 >= len(lines):
            i += 1
            continue
        sep = lines[i + 1].strip()
        if not re.match(r"^\|[\s:|-]+\|?$", sep):
            i += 1
            continue
        headers = [c.strip() for c in line.strip("|").split("|")]
        rows: list[list[str]] = []
        j = i + 2
        while j < len(lines) and lines[j].strip().startswith("|"):
            rows.append([c.strip() for c in lines[j].strip().strip("|").split("|")])
            j += 1
        out.append({"headers": headers, "rows": rows})
        i = j
    return out


def extract_io(text: str, mode: str) -> list[dict]:
    """输入/输出表格：兼容 参数名/字段/事件类型 三种首列。"""
    keys = ("参数名", "字段", "事件类型", "名称") if mode == "input" else ("字段", "事件类型", "名称")
    for table in _tables(text):
        headers = table["headers"]
        if not any(k in h for h in headers for k in keys):
            continue
        idx = {}
        for i, h in enumerate(headers):
            if "参数名" in h or "字段" in h or "事件类型" in h or h == "名称":
                idx.setdefault("name", i)
            elif "类型" in h:
                idx.setdefault("type", i)
            elif "必填" in h:
                idx.setdefault("required", i)
            elif "说明" in h:
                idx.setdefault("desc", i)
        if "name" not in idx:
            continue
        out: list[dict] = []
        for cells in table["rows"]:
            name = cells[idx["name"]].strip("`* ") if idx["name"] < len(cells) else ""
            if not name or name in {"-", "—"}:
                continue
            out.append({
                "name": name,
                "type": _cell(cells, idx.get("type")),
                "required": _cell(cells, idx.get("required")),
                "desc": _clean(_cell(cells, idx.get("desc")), 90),
            })
            if len(out) >= 4:
                break
        if out:
            return out
    return []


def _cell(cells: list[str], i: int | None) -> str:
    if i is None or i >= len(cells):
        return ""
    return cells[i].strip("`* ")


def extract_spec_tools(sections: list[dict]) -> list[dict]:
    """Agent 规范里的工具调用：``### 6.1 【【工具】】`` + 调用时机，或表格。"""
    text = _first_section(sections, {"工具调用", "工具使用", "依赖工具"})
    if not text.strip():
        return []
    out: list[dict] = []

    # 子节形态
    blocks = re.split(r"\n(?=#{3,4}\s)", text)
    for block in blocks:
        head = block.splitlines()[0] if block.strip() else ""
        m = _TOOL_REF_RE.search(head) or _TOOL_REF_RE.search(block)
        name = m.group(1) if m else _norm_title(head.replace("#", ""))
        if not name or name in {"工具调用", "工具使用"}:
            continue
        timing = ""
        tm = re.search(r"(?:调用时机|触发条件)\**\s*[:：]\s*(.+)", block)
        if tm:
            timing = _clean(tm.group(1))
        out.append({"label": _clean(name), "kind": "tool", "detail": timing})

    # 表格形态：工具ID / 工具名称 / 触发条件
    for table in _tables(text):
        headers = table["headers"]
        if not any("工具" in h or "名称" in h or "ID" in h for h in headers):
            continue
        try:
            i_name = next(i for i, h in enumerate(headers) if "名称" in h)
        except StopIteration:
            i_name = next((i for i, h in enumerate(headers) if "工具" in h or "ID" in h), 0)
        i_cond = next((i for i, h in enumerate(headers) if "条件" in h or "时机" in h), None)
        for cells in table["rows"]:
            if i_name >= len(cells):
                continue
            name = _cell(cells, i_name)
            if not name:
                continue
            out.append({
                "label": _clean(name), "kind": "tool",
                "detail": _clean(_cell(cells, i_cond), 80) if i_cond is not None else "",
            })

    seen: set[str] = set()
    uniq = []
    for x in out:
        if x["label"] in seen:
            continue
        seen.add(x["label"])
        uniq.append(x)
    return uniq[:_MAX_SIDE]


# ── 代码业务标记 ──────────────────────────────────────────────

def _dotted(node: ast.AST) -> str:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    return ".".join(reversed(parts))


def _const(node: ast.AST | None) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return ""


def extract_code_steps(code: str) -> list[dict]:
    """Agent 代码步骤：``_step`` / ``_log_step`` / 原生 ``event:step`` 事件。"""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []

    found: list[tuple[int, str, str, str]] = []  # (line, id, label, status)

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            base = _dotted(node.func).split(".")[-1]
            if base in {"_step", "_log_step"}:
                args = node.args
                if base == "_log_step":
                    label = _const(args[0]) if args else ""
                    sid = label
                    status = ""
                else:
                    sid = _const(args[0]) if args else ""
                    label = _const(args[1]) if len(args) > 1 else sid
                    status = _const(args[2]) if len(args) > 2 else ""
                if label:
                    found.append(
                        (node.lineno or 0, sid or f"step_{len(found)}", label, status))
        elif isinstance(node, ast.Yield) and isinstance(node.value, ast.Dict):
            try:
                payload = ast.literal_eval(node.value)
            except Exception:
                continue
            if isinstance(payload, dict) and payload.get("event") == "step":
                data = payload.get("data") or {}
                if isinstance(data, dict):
                    label = str(data.get("text") or "")
                    sid = str(data.get("id") or "")
                    status = str(data.get("status") or "")
                    if label:
                        found.append(
                            (node.lineno or 0, sid or f"step_{len(found)}", label, status))

    # 同一 id 的 running/done 只保留一条：用首次（运行态）的文案。
    # 原生 step 事件的 done 文案常是执行结果（如「未匹配到 Agent」），
    # 不适合当步骤名；运行态「正在匹配 Agent」去掉前缀才是动作描述。
    order: list[str] = []
    chosen: dict[str, tuple[int, str]] = {}
    for line, sid, label, _status in sorted(found, key=lambda x: x[0]):
        if sid not in chosen:
            order.append(sid)
            chosen[sid] = (line, label)

    out: list[dict] = []
    for sid in order:
        line, label = chosen[sid]
        label = re.sub(r"^正在", "", _clean(label)).strip()
        out.append({"id": sid, "label": label or sid, "line": line})
        if len(out) >= _MAX_STEPS:
            break
    return out


def extract_code_calls(code: str) -> list[dict]:
    """代码里的工具/API/LLM/落盘调用（去重，保留首次行号）。"""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []

    out: list[dict] = []
    seen: set[tuple[str, str]] = set()

    def add(kind: str, label: str, line: int) -> None:
        key = (kind, label)
        if key in seen:
            return
        seen.add(key)
        out.append({"kind": kind, "label": _clean(label), "line": line})

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        dotted = _dotted(node.func)
        base = dotted.split(".")[-1]
        line = node.lineno or 0
        if base == "_call_tool":
            name = _const(node.args[0]) if node.args else ""
            add("tool", name or "工具调用", line)
        elif base == "_call_api":
            name = _const(node.args[0]) if node.args else ""
            add("api", name or "系统 API", line)
        elif base == "_llm_chat":
            add("llm", "调用大模型", line)
        elif base == "imwrite":
            add("file", "保存结果图片", line)
        elif base == "open" and len(node.args) > 1:
            mode = _const(node.args[1])
            if any(c in mode for c in "wax+"):
                add("file", "写入结果文件", line)
    return out[:_MAX_SIDE]


# ── 图组装 ────────────────────────────────────────────────────

def _nearest_step(steps: list[dict], line: int) -> dict:
    chosen = steps[0]
    for s in steps:
        if s.get("line") and s["line"] <= line:
            chosen = s
        elif s.get("line") and s["line"] > line:
            break
    return chosen


def _title_of(sections: list[dict], kind: str) -> str:
    """业务简介：完整返回「功能概述」段落，不再截到 60 字。

    概览是整张图的阅读入口，截断后反而看不懂；前端按段落换行展示，
    长度由规范文档自身约束。
    """
    for s in sections:
        if s["title"] in {"功能概述", "简介", "概述"}:
            return _clean(s["text"], 5000)
    return "业务流程"


def business_flow_for(kind: str, spec_md: str, code: str) -> dict:
    """构建业务流程图。kind: ``tool`` | ``agent``。"""
    if not spec_md.strip() and not code.strip():
        return {"available": False, "reason": "规范与代码均为空"}

    sections = _sections(spec_md or "")
    spec_steps = extract_steps(_first_section(sections, {"执行流程", "处理流程", "工作流程"}))
    code_steps = extract_code_steps(code or "") if kind == "agent" else []

    # Agent 以 _step 为准；工具以规范为准
    if kind == "agent":
        steps = code_steps or [
            {"id": f"s{i + 1}", "label": s, "line": 0} for i, s in enumerate(spec_steps)
        ]
    else:
        steps = [{"id": f"s{i + 1}", "label": s, "line": 0} for i, s in enumerate(spec_steps)]
        if len(steps) < 2:
            derived = [
                {"id": f"c{i + 1}", "label": c["label"], "line": c["line"]}
                for i, c in enumerate(extract_code_calls(code or ""))
            ]
            if len(derived) >= 2:
                steps = derived

    # 统一成 s1..sn：代码里的 step id 可能是中文/带空格，不能直接当 Mermaid 节点 id
    steps = [
        {"id": f"s{i + 1}", "label": s["label"], "detail": s.get("detail", ""),
         "line": int(s.get("line") or 0)}
        for i, s in enumerate(steps)
    ]

    if not steps:
        return {"available": False, "reason": "规范中没有执行流程，代码中也没有可识别的业务步骤"}
    if len(steps) == 1 and not extract_code_calls(code or ""):
        return {"available": False, "reason": "只识别到 1 个步骤，无法形成业务流程"}

    inputs = extract_io(_first_section(sections, {"输入规范", "输入"}), "input")
    outputs = extract_io(_first_section(sections, {"输出规范", "输出"}), "output")
    errors = extract_errors(_first_section(sections, {"错误处理", "异常处理", "超时与重试"}))

    calls = extract_code_calls(code or "")
    if kind == "agent":
        calls = calls + extract_spec_tools(sections)

    # 去重调用（规范与代码可能同名）
    call_seen: set[tuple[str, str]] = set()
    uniq_calls: list[dict] = []
    for c in calls:
        key = (c.get("kind", "tool"), c.get("label", ""))
        if key in call_seen:
            continue
        call_seen.add(key)
        uniq_calls.append(c)

    nodes: list[dict] = []
    edges: list[dict] = []
    nodes.append({"id": "in", "label": "输入", "kind": "start"})
    for s in steps:
        nodes.append({"id": s["id"], "label": s["label"], "kind": "step",
                      "detail": s.get("detail", "")})
    nodes.append({"id": "out", "label": "输出", "kind": "end"})

    for i in range(len(steps) - 1):
        edges.append({"from": steps[i]["id"], "to": steps[i + 1]["id"], "label": "", "dashed": False})
    edges.insert(0, {"from": "in", "to": steps[0]["id"], "label": "", "dashed": False})
    edges.append({"from": steps[-1]["id"], "to": "out", "label": "", "dashed": False})

    # 调用侧挂：Agent 按行号就近，工具挂到最后一步
    for i, c in enumerate(uniq_calls[:_MAX_SIDE]):
        cid = f"c{i + 1}"
        step = _nearest_step(steps, int(c.get("line") or 0)) if kind == "agent" else steps[-1]
        c["step_id"] = step["id"]
        nodes.append({"id": cid, "label": c["label"], "kind": c.get("kind", "tool"),
                      "detail": c.get("detail", "")})
        edges.append({"from": step["id"], "to": cid, "label": "调用", "dashed": True})

    # 异常侧挂：按关键词匹配步骤，匹配不到挂最后一步
    for i, e in enumerate(errors[:_MAX_SIDE]):
        eid = f"e{i + 1}"
        step = steps[-1]
        for s in steps:
            if e["label"] and e["label"][:2] in s["label"]:
                step = s
                break
        e["step_id"] = step["id"]
        nodes.append({"id": eid, "label": e["label"], "kind": "error",
                      "detail": e.get("detail", "")})
        edges.append({"from": step["id"], "to": eid, "label": "异常", "dashed": True})

    lines = ["flowchart TD"]
    lines.append('  in["输入"]')
    for s in steps:
        label = s["label"].replace('"', "'")
        lines.append(f'  {s["id"]}["{label}"]')
    lines.append('  out["输出"]')
    for c in nodes:
        if c["id"] in {"in", "out"} or c["kind"] == "step":
            continue
        label = c["label"].replace('"', "'")
        lines.append(f'  {c["id"]}["{label}"]')
    for e in edges:
        arrow = "-.->" if e.get("dashed") else "-->"
        lines.append(f'  {e["from"]} {arrow} {e["to"]}')

    return {
        "available": True,
        "kind": kind,
        "title": _title_of(sections, kind),
        "inputs": inputs,
        "outputs": outputs,
        "steps": [{k: s.get(k, "") for k in ("id", "label", "detail")} for s in steps],
        "calls": uniq_calls[:_MAX_SIDE],
        "errors": errors[:_MAX_SIDE],
        "nodes": nodes,
        "edges": edges,
        "mermaid": "\n".join(lines),
        "truncated": len(uniq_calls) > _MAX_SIDE or len(errors) > _MAX_SIDE,
    }


def business_flow_cached(kind: str, spec_md: str, code: str) -> dict:
    """按「类型 + 规范 + 代码」哈希缓存。"""
    key = hashlib.sha256(
        f"{kind}\0{spec_md}\0{code}".encode("utf-8")).hexdigest()
    with _lock:
        hit = _cache.get(key)
        if hit is not None:
            return {**hit, "cached": True}
    result = business_flow_for(kind, spec_md, code)
    with _lock:
        _cache[key] = result
        if len(_cache) > _CACHE_LIMIT:
            _cache.pop(next(iter(_cache)))
    return {**result, "cached": False}
