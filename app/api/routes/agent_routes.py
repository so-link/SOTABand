"""Agent 管理路由 — 规格生成、代码生成、注册、运行时管理"""

import asyncio
import json
import logging
import re
import time
from datetime import date
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Form, HTTPException
from pydantic import BaseModel
from sse_starlette.sse import EventSourceResponse

from app.api.deps import spec_validation
from app.api.schemas.agent_schemas import (
    AgentExecuteRequest,
    GenerateCodeRequest,
    GenerateSpecRequest,
    RegisterAgentRequest,
)
from core.agent.factory import agent_factory
from core.llm.client import create_gen_llm_client
from core.resource.builder.agent_builder import AgentCodeBuilder
from core.resource.governance import (
    AgentGovernanceMeta,
    frontmatter,
    registration,
    spec_text,
    spec_updates,
    with_contract,
)
from core.resource.registry.agent_registry import AgentRegistry
from core.user_context import get_current_user_id

logger = logging.getLogger(__name__)


router = APIRouter()
builder = AgentCodeBuilder()
registry = AgentRegistry()


async def _visible_agent(agent_id: str) -> dict:
    """按 id 取 Agent 并校验可见性。

    普通用户创建的 Agent 是私有的（仅属主可用），公共层 Agent
    （visibility=public，落系统用户目录）对所有人可见。
    跨用户访问一律 404，避免泄露条目是否存在。
    """
    entry = await registry.get(agent_id)
    if not entry or not registry.is_visible(entry, get_current_user_id()):
        raise HTTPException(404, f"Agent '{agent_id}' not found")
    return entry


async def _heal_legacy_fork(entry: dict, agent_id: str) -> dict:
    """补回 V5 早期丢失的私有 registry 条目。

    旧实现把 ``forked_from`` 写进公共层 registry，私有层始终没有条目，
    导致「有副本文件、但合并视图命中公共层」：save/sync 被判 403，徽章也不
    显示「我的副本」。以「物理上确有私有副本 + 命中的不是私有层」为信号
    补一条私有条目（``AgentRegistry.update`` 只写私有层，系统身份的私有根
    就是系统根，不会误写公共层）。写一次即收敛，重复调用不再产生写入。
    """
    from core.resource import fork as _fork

    if entry.get("source") == "private" or not _fork.has_private_copy("agents", agent_id):
        return entry
    await registry.update(agent_id, {})
    return await registry.get(agent_id) or entry


# 规格/代码生成走「生成模型」（LLM_GEN_*，未配置时回退全局对话模型）
llm = create_gen_llm_client()


def _remove_tree(path: Path) -> None:
    """递归删除目录，使用路径级 unlink / rmdir。

    不用 ``shutil.rmtree``：它在删除时走 dir_fd 版本的系统调用，
    在受限运行环境（沙箱）中会被拒绝，表现为 Permission denied。
    """
    if not path.exists():
        return
    for child in path.iterdir():
        if child.is_dir() and not child.is_symlink():
            _remove_tree(child)
        else:
            child.unlink()
    path.rmdir()


SPEC_GENERATION_PROMPT = """你是一个 Agent 规格文档生成器。根据用户的自然语言描述，生成标准化的 Agent MD 规范文档。

Agent 是工具和 API 的编排者——其核心职责是接收输入，按流程调用工具（【【工具名】】）和系统 API（【API名】），处理中间结果，最终汇总输出。

## 输出格式

严格按照以下 Markdown 模板输出：

---
id: {agent-id}
name: {Agent名称}
version: 0.1.0
role: {interactive|task|web-service}
status: active
created: {今天日期}
---

# {Agent名称}

## 1. 功能概述

{用 2-3 句话描述 Agent 做什么：接收什么输入，通过哪些关键步骤，输出什么结果}

## 2. 角色定位

- **角色类型**: {interactive|task|web-service}
- **在系统中的位置**: {描述在四层架构中的位置及与交互 Agent 的关系}
- **协作对象**: {列出协作的其他 Agent 或组件}

## 3. 输入规范

| 字段 | 类型 | 必填 | 说明 |
|------|------|------|------|
| content | string | 是 | 用户输入的原始文本，赋值给变量 {变量名} |

{如用户描述中有 "输入：{变量名}"，则列出该变量；如有多个变量，逐行列出；说明中注明变量用途}
{【重要】只有「用户每次运行都要现场提供、且不能给默认值」的参数才列为必填（如用户要自己填的查询词）。
 数据集 id、文件路径、列名、固定配置这类能在规范里写死的值，必须在 flow 的 params 里写固定值，
 不要提升为 Agent 的必填输入——否则每次运行都要用户手填一遍才能跑}

## 4. 输出规范

| 事件类型 | 说明 | 数据结构 |
|----------|------|---------|
| content | 文本输出（流式） | `{"text": "..."}` |
| card | 结构化卡片（结果摘要/数据预览等） | `{"type": "...", "title": "...", "data": {...}}` |
| done | 执行结束 | `{"messageId": "..."}` |
| error | 错误信息 | `{"code": "...", "message": "..."}` |

【输出内容要求】content 的事件结构是 `{"text": "..."}`，不要把整个 Markdown 文档包在 `{"text": ...}` 里当一坨塞进去；
文字开头直接用业务结论，禁止输出 "# 标题"、"## 小节" 这类文档式标题层级（对话气泡里层级标题会喧宾夺主）。
数据空/缺字段时说「未获取到 X」，不要用「无预警 / 一切正常 / 无异常」这类**看似肯定、实则未校验**的表述——
只有确实读取到对应字段（如 alerts 为空数组）时才可以说「无预警」。

## 5. API 调用

{如果用户描述中包含【xxx】标记，说明调用了系统 API。每个 API 独立一节}

### 5.1 【API名称】

- **调用时机**: {在处理流程的哪个阶段调用}
- **输入参数**:

| 参数名 | 来源 | 说明 |
|--------|------|------|
| {参数1} | {来自Agent输入 / 来自上一步输出} | {说明} |

- **输出**:

| 字段 | 类型 | 说明 |
|------|------|------|
| {字段1} | {类型} | {说明} |

- **异常处理**: {调用失败时的处理策略}

{如果有多个 API，重复以上结构}

## 6. 工具调用

{如果用户描述中包含【【xxx】】标记，说明调用了注册工具。每个工具独立一节}

### 6.1 【【工具名称】】

- **调用时机**: {在处理流程的哪个阶段调用}
- **输入参数**:

| 参数名 | 来源 | 说明 |
|--------|------|------|
| {参数1} | {来自Agent输入 / 来自上一步输出 / 固定值} | {说明} |

- **输出**:

| 字段 | 类型 | 说明 |
|------|------|------|
| status | string | 执行状态 (success/failed) |
| output_format | string | text / image / table / file |
| message | string | 结果说明 |
| data | dict | 输出数据 |

- **异常处理**: {工具返回 failed 时的处理策略}

{如果有多个工具，重复以上结构}

## 7. 执行流程

{用编号步骤描述完整的数据处理管线，明确每一步的输入←来源和输出→去向}

1. **接收输入**: 解析 Agent 输入中的 content，赋值给变量 {变量名}
2. **{步骤名称}**: 调用 {API/工具名}，传入 {变量名}，得到 {输出描述}，存入 {结果变量}
3. **{步骤名称}**: 将上一步的 {结果变量.字段} 作为输入，调用 {API/工具名}
4. **结果汇总**: 整合各步骤输出，生成最终响应

{如有分支逻辑用 if/else 描述}

## 8. 错误处理

| 异常场景 | 处理方式 |
|----------|---------|
| API 调用失败 | {重试/降级/返回错误} |
| 工具执行失败 | {检查 status=failed，返回错误信息} |
| 输入参数缺失 | {引导用户补充 / 使用默认值} |
| 超时 | {60s 超时，返回部分结果} |

## 9. 版本历史

| 版本 | 日期 | 变更 |
|------|------|------|
| 0.1.0 | {今天日期} | 初始版本 |

## 规则

1. agent-id 用英文小写+连字符，如 "eeg-analysis-agent"
2. role 根据用户描述推断：简单处理→task, 多步管线→task, 需要协调多个Agent→orchestrator
3. 【重要】用户描述中的【API名称】和【【工具名称】】标记必须原封不动保留
4. 【重要】用户描述中的 {变量名} 是变量引用，需在 MD 中保留变量名并在执行流程中体现数据传递
5. 【重要】"agent 输入：{变量名}" 或 "输入：{变量名}" 表示将用户输入的内容赋值给该变量；输入规范中应列出该变量，执行流程第一步应写 "解析 Agent 输入，赋值给 {变量名}"
6. API 调用参数的"来源"列必须明确：来自Agent输入变量 {变量名} / 来自第N步输出.字段名 / 固定值
7. 执行流程中每一步的输入和输出要可追溯，形成清晰的数据流，用 {变量名} 标注数据在步骤间的传递
7b. 【重要】任务式（task）Agent 的「## 7. 执行流程」必须额外给出一个 ```` ```flow ```` 代码块（JSON 数组，按顺序），
    每个元素形如 {"step": 1, "tool": "工具显示名称", "params": {"参数": "固定值或 {变量名}"}, "output_bind": "结果变量名"}。
    "tool" 填「## 6. 工具调用」标题里【【】】内的**工具名称原文**（不要改写成内部工具 id）；
    params 里的固定值直接写字面值（如 "dataset_id": "ett-h1_1794053389"、"column": "OT"），
    只有真正来自 Agent 输入的才写 {{变量名}}（双花括号，单花括号会被当成普通文字）；
    步骤按先后顺序排列，同一工具多次调用就写多条。
    【禁止】把「接收输入 / 校验结果 / 汇总点评 / 输出结果」这类非工具步骤写进 flow——
    flow 只列真实工具调用；汇总由系统在流程结束后按「汇总要求」自动生成。
    【禁止】同一工具 + 同一参数的重复步骤。
    执行流程的文字描述里必须有一条明确写出「汇总要求」
    （如「汇总成 2-4 句中文结论，指出…最高时段」），系统会据此生成面向用户的总结，
    而不是只回显最后一次工具调用结果。
7c. 步骤面向用户展示，名称必须是人能看懂的业务动作（如「统计油温各时段均值」），禁止出现 tool_id、函数名、文件路径等实现细节
8. 如果用户未描述完整的输入/输出/异常处理，根据上下文合理推断填充
9. 只输出 Markdown，不要额外解释
10. frontmatter 中的 created 使用实际日期"""


def build_spec_user_prompt(description: str) -> str:
    """解析描述中的【【工具名】】/【API名】引用，拼装成增强的 user prompt。

    generate-spec 端点与对话内 create_agent（chat_control 网关）共用，
    保证两条入口的规格生成完全一致。
    """
    tool_refs = AgentCodeBuilder._extract_tool_refs(description)
    api_refs = AgentCodeBuilder._extract_api_refs(description)

    context_parts = []

    if tool_refs:
        context_parts.append("## 引用的工具参数要求\n")
        for tr in tool_refs:
            params_desc = ""
            for p in tr.get("params", []):
                req_mark = "（必填）" if p.get("required") else "（可选）"
                default = f"，默认值: {p['default']}" if p.get("default") else ""
                params_desc += f"- {p['name']} ({p.get('type', 'string')}) {req_mark}: {p.get('desc', '')}{default}\n"
            if not params_desc:
                params_desc = "（无参数定义）\n"

            # 尝试从工具 MD spec 读取输出格式说明（内置 + 私有目录检索）
            from core.resource import paths as _paths
            spec_file = None
            for _root in _paths.resource_roots():
                _cand = _root / "tools" / "definitions" / f"{tr['id']}.md"
                if _cand.exists():
                    spec_file = _cand
                    break
            output_info = ""
            if spec_file is not None and spec_file.exists():
                spec_text = spec_file.read_text(encoding="utf-8")
                # 提取输出规范段落
                out_match = re.search(r'## 3\.\s*输出规范.*?(?=## \d\.|\Z)', spec_text, re.DOTALL)
                if out_match:
                    out_section = out_match.group(0)
                    # 提取 output_format
                    fmt_match = re.search(r'output_format\s*\|\s*(\w+)', out_section)
                    if fmt_match:
                        output_info = f"，输出格式: {fmt_match.group(1)}"

            context_parts.append(
                f"### 【【{tr['name']}】】（tool_id: {tr['id']}）\n"
                f"**输入参数**:\n{params_desc}"
                f"**工具返回**: dict，包含 status (success/failed), message (结果说明), data (输出数据){output_info}\n"
            )

    if api_refs:
        context_parts.append("\n## 引用的 API 参数要求\n")
        for ar in api_refs:
            params_desc = ""
            for k, v in ar.get("params", {}).items():
                params_desc += f"- {k}: {v}\n"
            if not params_desc:
                params_desc = "（无参数定义）\n"
            context_parts.append(
                f"### 【{ar['name']}】（api_id: {ar['id']}）\n"
                f"**输入参数**:\n{params_desc}\n"
            )

    tool_context = "\n".join(context_parts) if context_parts else ""
    user_prompt = description
    if tool_context:
        user_prompt += f"\n\n---\n## 系统提供的工具/API 参考信息（请据此填充 MD 中的参数和输出）\n\n{tool_context}"
    return user_prompt


@router.post("/generate-spec")
async def generate_spec(req: GenerateSpecRequest):
    """自然语言描述 → Agent MD 规范文档（含工具/API 参数参考）"""
    if not req.description.strip():
        raise HTTPException(400, "description 不能为空")

    async def event_stream():
        try:
            user_prompt = build_spec_user_prompt(req.description)

            # ── 按 Agent 类型注入专属结构约束（见 docs/agent-types-design.md） ──
            role_guidance = _role_spec_guidance(req.role)
            if role_guidance:
                user_prompt += f"\n\n---\n## Agent 类型约束（必须严格遵守）\n\n{role_guidance}"

            # 模板里的 {今天日期} 必须替换成真实日期：直接交给 LLM 会
            # 被当成普通占位符，模型自行编造日期（实测生成了 2025-01-07）。
            system_prompt = SPEC_GENERATION_PROMPT.replace("{今天日期}", date.today().isoformat())

            # ── 流式调用 LLM，区分思考过程与正文，逐片下发 ──
            full = ""
            async for kind, token in llm.chat_stream_events(
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                temperature=0.5,
                max_tokens=100000,
            ):
                if kind == "reasoning":
                    yield {"event": "reasoning", "data": json.dumps({"token": token}, ensure_ascii=False)}
                else:
                    full += token
                    yield {"event": "delta", "data": json.dumps({"token": token}, ensure_ascii=False)}

            # 边界归一化：把 flow/apis 里可能出现的「工具显示名」改写成真实工具 id，
            # 让落库的规范文档从一开始就是 id（历史问题：私有用具查不到 → 显示名入 MD）。
            # 注意：done 事件下发的是归一化后的全文，与前面 delta 增量可能不一致——
            # 前端以 done 的 spec_md 为准整体覆盖。
            spec_md = builder.normalize_tool_refs(full.strip())
            # 引用静态校验：引用根非法 / stepN 越界 → 随结果下发告警（不阻断生成）。
            # 「多写了一层 data」这类静态查不出，只能运行期告警。
            ref_warnings = builder.validate_spec_refs(spec_md)
            yield {"event": "done", "data": json.dumps(
                {"spec_md": spec_md, "ref_warnings": ref_warnings}, ensure_ascii=False)}

        except Exception as exc:
            logger.debug("event_stream 捕获异常", exc_info=True)
            if isinstance(exc, HTTPException):
                detail = exc.detail
            else:
                detail = f"{type(exc).__name__}: {exc}"
            yield {"event": "error", "data": json.dumps({"detail": detail}, ensure_ascii=False)}

    return EventSourceResponse(event_stream())


# 三类 Agent 的 MD 结构约束（role → 提示词片段）
_ROLE_SPEC_GUIDANCE = {
    "interactive": (
        "- role 字段必须为 `interactive`。\n"
        "- 该 Agent 通过多轮对话理解用户意图并调用合适的工具完成任务。\n"
        "- 输入规范应包含 `content`（用户消息）。\n"
        "- 无需声明执行流程或对外 API。"
    ),
    "task": (
        "- role 字段必须为 `task`。\n"
        "- 该 Agent 按**既定流程**依次调用工具完成任务（不由 LLM 动态决策）。\n"
        "- **必须在 MD 中包含名为「## 输入」的段落**，用 `- 参数名: 说明（类型，必填/可选）` 列出启动参数。\n"
        "- **必须包含一个 ```flow 代码块**（JSON 数组），逐步声明流程，格式：\n"
        "```flow\n"
        "[\n"
        "  {\"step\": 1, \"tool\": \"<tool-id>\", \"params\": {\"参数\": \"{{input.启动参数名}}\"}, \"output_bind\": \"step1\"},\n"
        "  {\"step\": 2, \"tool\": \"<tool-id>\", \"params\": {\"参数\": \"{{step1.data.字段}}\"}, \"output_bind\": \"step2\"}\n"
        "]\n"
        "```\n"
        "- 参数引用语法：`{{input.xxx}}` 引用启动参数；`{{stepN.data.xxx}}` 引用第 N 步输出。\n"
        "- tool 的值必须是**上文工具信息里给出的 tool_id**（英文标识）；"
        "**禁止**写中文显示名（如【【问候程序】】里的 \"问候程序\"），"
        "显示名只用于正文描述，执行层只认 id。"
    ),
    "web-service": (
        "- role 字段必须为 `web-service`。\n"
        "- 该 Agent 以 HTTP API 形式对外提供服务，对外暴露**一个或多个 API**。\n"
        "- **必须包含一个 ```server 代码块**（JSON 对象），如 `{\"host\": \"127.0.0.1\", \"port\": 0}`（port=0 表示自动分配）。\n"
        "- **必须包含一个 ```apis 代码块**（JSON 数组），每个 API 声明 name/method/path/params/flow/response，格式：\n"
        "```apis\n"
        "[\n"
        "  {\n"
        "    \"name\": \"api名称\", \"method\": \"POST\", \"path\": \"/路径\",\n"
        "    \"params\": [{\"name\": \"参数名\", \"type\": \"string\", \"required\": true, \"desc\": \"说明\"}],\n"
        "    \"flow\": [{\"tool\": \"<tool-id>\", \"params\": {\"参数\": \"{{param.参数名}}\"}}],\n"
        "    \"response\": [{\"name\": \"返回字段\", \"from\": \"{{step1.data.字段}}\"}]\n"
        "  }\n"
        "]\n"
        "```\n"
        "- 参数引用语法：`{{param.xxx}}` 引用请求参数；`{{stepN.data.xxx}}` 引用第 N 步输出。\n"
        "- flow 里 tool 的值必须是**上文工具信息里给出的 tool_id**（英文标识）；"
        "**禁止**写中文显示名（如【【问候程序】】里的 \"问候程序\"），"
        "显示名只用于正文描述，执行层只认 id。"
    ),
}


def _role_spec_guidance(role: str | None) -> str:
    """返回指定 Agent 类型的 MD 结构约束提示词片段。"""
    if not role:
        return ""
    key = (role or "").strip().lower()
    if key in ("web_service", "webservice"):
        key = "web-service"
    return _ROLE_SPEC_GUIDANCE.get(key, "")


@router.post("/generate-code")
async def generate_code(req: GenerateCodeRequest):
    """MD 规范文档 → Python Agent 代码（SSE 流式输出 execute 体）"""
    if not req.spec_md.strip():
        raise HTTPException(400, "specMd 不能为空")

    spec = {
        "raw_md": req.spec_md,
        "id": req.agent_id,
        "name": req.agent_name,
        "role": req.role,
    }

    event_q: asyncio.Queue = asyncio.Queue()

    def _emit(kind: str, token: str):
        event_q.put_nowait((kind, token))

    async def event_stream():
        build_task: asyncio.Task | None = None
        try:
            valid = await builder.validate_spec(spec)
            if not valid:
                raise HTTPException(400, "MD 规范文档不完整，缺少必需段落")

            # 并发：build 内部通过回调往队列塞 token，本协程消费队列下发事件
            build_task = asyncio.create_task(
                builder.build(
                    spec,
                    on_token=lambda t: _emit("delta", t),
                    on_reasoning=lambda t: _emit("reasoning", t),
                )
            )

            while not build_task.done() or not event_q.empty():
                try:
                    kind, token = await asyncio.wait_for(event_q.get(), timeout=0.5)
                    yield {"event": kind, "data": json.dumps({"token": token}, ensure_ascii=False)}
                except TimeoutError:
                    continue

            code = await build_task

            # 沙箱测试（role 与 build 实际采用的一致：MD frontmatter 优先，
            # 其次请求传值，保证契约校验对上的正是生成时用的角色）
            sandbox = await builder.dry_run(
                code, role=builder._normalize_role(builder._extract_role(req.spec_md) or req.role),
            )

            yield {"event": "done", "data": json.dumps({"code": code, "sandbox_results": sandbox}, ensure_ascii=False, default=str)}

        except Exception as exc:
            logger.debug("event_stream 捕获异常", exc_info=True)
            if isinstance(exc, HTTPException):
                detail = exc.detail
            else:
                detail = f"{type(exc).__name__}: {exc}"
            yield {"event": "error", "data": json.dumps({"detail": detail}, ensure_ascii=False)}
        finally:
            # 客户端断开（前端中止生成）时，取消仍在运行的 LLM 构建任务，
            # 避免在网关留下无主请求继续占用 token 配额。
            if build_task is not None and not build_task.done():
                build_task.cancel()

    return EventSourceResponse(event_stream())


# ── 自动调试（todo 4.3）──

@router.post("/auto-debug")
async def agent_auto_debug(
    spec_md: str = Form(""),
    agent_id: str = Form(""),
    agent_name: str = Form(""),
    role: str = Form("task"),
    code: str = Form(""),
    test_input_json: str = Form("{}"),
):
    """Agent 代码自动调试：SSE 流式返回每轮试运行结果和 LLM 分析。

    循环：沙箱试运行（entrypoint 子进程，按角色语义验证）→ LLM 分析错误 →
    整文件重写 → 每轮重写后重跑静态安全审查与试运行，最多 max_rounds 轮。
    用户关闭 SSE 连接（前端 AbortController.abort()）时自动停止。
    """
    import json as _json

    try:
        test_input = _json.loads(test_input_json or "{}")
    except _json.JSONDecodeError:
        raise HTTPException(400, "test_input_json 不是合法 JSON")
    if not isinstance(test_input, dict):
        raise HTTPException(400, "test_input_json 必须是 JSON 对象")

    agent_id = (agent_id or "").strip() or "custom-agent"
    from core.resource import paths as _paths

    if not _paths.is_valid_resource_id(agent_id):
        raise HTTPException(400, "agent_id 非法：只允许小写字母/数字开头，及小写字母、数字、-、_")
    role = (role or "task").strip().lower()
    if role in ("web_service", "webservice"):
        role = "web-service"

    if not code.strip():
        if not spec_md.strip():
            raise HTTPException(400, "code 与 spec_md 不能同时为空")
        spec = {"raw_md": spec_md, "id": agent_id, "name": agent_name, "role": role}
        code = await builder.build(spec)


    stop_event = asyncio.Event()
    queue: asyncio.Queue = asyncio.Queue()

    async def _producer():
        try:
            async for event in builder.auto_debug_stream(
                spec_md, code, test_input, agent_id, role=role, stop_event=stop_event
            ):
                await queue.put(event)
        except asyncio.CancelledError:
            stop_event.set()
        finally:
            await queue.put(None)

    producer_task = asyncio.create_task(_producer())

    async def event_stream():
        try:
            while True:
                event = await queue.get()
                if event is None:
                    break
                yield {"event": event["event"], "data": _json.dumps(event, ensure_ascii=False)}
        except asyncio.CancelledError:
            stop_event.set()
            producer_task.cancel()
            try:
                await asyncio.wait_for(producer_task, timeout=5.0)
            except (TimeoutError, asyncio.CancelledError):
                pass

    return EventSourceResponse(event_stream())


@router.post("/auto-debug/stop")
async def agent_stop_auto_debug(req: dict):
    """停止指定 Agent 的自动调试。

    前端点击停止按钮、页面关闭、网络断开时都应调用此端点；
    即使 SSE 连接已断开，也能通过全局标志可靠停止后台调试。
    """
    from core.resource.builder.agent_builder import stop_debug

    agent_id = (req.get("agent_id") or "").strip()
    if not agent_id:
        raise HTTPException(400, "缺少 agent_id")
    stop_debug(agent_id)
    return {"status": "ok", "message": f"已请求停止 Agent {agent_id} 的调试"}


# ═══════════════════════════════════════════════════════════════
#  Agent 间通信总线（todo 4.5）— 主进程路由中枢的对外入口
#  注意：必须注册在 /{agent_id}/... 动态路由之前（静态路径优先匹配）
# ═══════════════════════════════════════════════════════════════

@router.post("/bus/publish")
async def bus_publish(req: dict):
    """外部系统向总线频道发布消息，投递给所有订阅该频道的运行中 Agent。

    频道本身无归属，收口按**订阅方可见性**：只投递给调用者可见的
    Agent（public/内置 + 自己的私有），他人私有 Agent 静默过滤——
    与其余入口同一道 _visible_agent 闸门，且不泄露其存在。
    """
    channel = str(req.get("channel") or "").strip()
    if not channel:
        raise HTTPException(400, "缺少 channel")
    uid = get_current_user_id()

    async def _subscriber_visible(aid: str) -> bool:
        entry = await registry.get(aid)
        return bool(entry) and registry.is_visible(entry, uid)

    return await agent_factory.bus_publish(
        channel, req.get("message") if isinstance(req.get("message"), dict) else {},
        src=str(req.get("src") or "main"), can_deliver=_subscriber_visible)


@router.post("/bus/call")
async def bus_call(req: dict):
    """外部系统以 RPC 方式调用一个运行中的 Agent（被调方 execute 聚合返回）。

    目标必须对调用者可见（同 _visible_agent 闸门）；执行身份由服务端
    按当前登录用户注入帧的受信字段 caller_uid，请求体的 from 只是
    会话标签——客户端自报身份一律不信。
    """
    to = str(req.get("to") or "").strip()
    method = str(req.get("method") or "").strip()
    if not to or not method:
        raise HTTPException(400, "缺少 to 或 method")
    await _visible_agent(to)
    params = req.get("params") if isinstance(req.get("params"), dict) else {}
    try:
        timeout = float(req.get("timeout") or 60)
    except (TypeError, ValueError):
        timeout = 60.0
    result = await agent_factory.call_agent(
        str(req.get("from") or "main"), to, method, params,
        timeout=timeout, caller_uid=get_current_user_id())
    return result


@router.get("/bus/status")
async def bus_status():
    """总线可观测快照：各频道订阅者与悬挂 RPC 数。"""
    return agent_factory.bus_status()


@router.post("/register")
async def register_agent(req: RegisterAgentRequest):
    """注册 Agent 到资源空间"""
    if not req.spec_md.strip():
        raise HTTPException(400, "specMd 不能为空")

    agent_id = req.agent_id or "custom-agent"

    # 落库前归一化：flow/apis 里的工具显示名 → 真实工具 id，
    # 之后所有引用一律基于归一化后的 spec_md 落库
    with spec_validation():
        has_contract = req.contract is not None or "contract" in frontmatter(req.spec_md)
    # V2 uses declared tool IDs. V1 text substitution must not touch YAML defaults.
    spec_md = req.spec_md if has_contract else AgentCodeBuilder.normalize_tool_refs(req.spec_md)

    # 引用静态校验：引用根非法 / stepN 越界 → 落库前拦截。
    # 与上面的静态安全审查配套：那一条拦代码，这一条拦规范里的引用写错。
    # （「多写了一层 data」这类静态查不出——取决于工具实际返回结构，
    #   只能运行期由 resolve_refs_diagnosed 告警。）
    ref_problems = [] if has_contract else AgentCodeBuilder.validate_spec_refs(spec_md)
    if ref_problems:
        raise HTTPException(400, "规范中的引用存在问题：\n" + "\n".join(ref_problems))

    # 从 MD 中提取 agent-id
    for line in spec_md.split("\n"):
        if line.startswith("id:") and "---" not in line:
            agent_id = line.split(":", 1)[1].strip()
            break

    # agent_id 直接拼进 implementations/<id> 目录，必须拒绝 "../" 等路径穿越
    from core.resource import paths as _paths
    if not _paths.is_valid_resource_id(agent_id):
        raise HTTPException(400, "agent_id 非法：只允许小写字母/数字开头，及小写字母、数字、-、_")

    # 覆盖闸门：agent_id 若已命中公共/系统层，非系统身份的 register 会在私有根
    # 写一份影子副本遮蔽公共 Agent。要改公共 Agent 请先「复制为我的副本」（fork）。
    _prev = await registry.get(agent_id)
    if _prev is not None:
        from app.api.deps import ensure_can_touch_builtin
        ensure_can_touch_builtin(_prev.get("source"), action="覆盖")

    with spec_validation():
        data = registration(with_contract(spec_md, req.contract), req.governance, AgentGovernanceMeta, _prev)
        if data.get("contract") and req.role == "interactive":
            raise ValueError("interactive Agent 不能声明 V2 contract")
    spec_md = data["raw_md"]
    if req.code.strip():
        from core.security.trusted_boundary import scan_registered

        scan = scan_registered(req.code,agent_id,data.get("governance"), resource_kind="agent")
        if not scan.ok:
            raise HTTPException(400, "静态安全审查未通过：\n" + "\n".join(scan.errors))
        # core API 约束线（review）：按 review_mode 灰度；Agent 此前只接了
        # code_scan，导致写固定用户目录/工具目录的代码可直接落库。
        from core.security.review import gate as _review_gate
        _blocks, _ = _review_gate(req.code, agent_id)
        if _blocks:
            raise HTTPException(400, "代码安全审查未通过：\n" + "\n".join(
                f"- {v.message}（第 {v.line} 行）" for v in _blocks))

    # 从 MD 中的【【工具名】】引用解析依赖工具 ID。
    # 旧实现从未写入 required_tools，导致所有引用工具的 Agent 在界面上
    # 都显示为「通用任务」（tools 恒为空）。
    tool_ids: list[str] = []
    try:
        for tr in (() if has_contract else AgentCodeBuilder._extract_tool_refs(spec_md)):
            if tr.get("id") and tr["id"] not in tool_ids:
                tool_ids.append(tr["id"])
    except Exception:
        logger.debug("register_agent 捕获异常", exc_info=True)
        tool_ids = []

    # 可见性按创建者身份决定：系统身份（act-as 令牌）建的供全员使用，
    # 其他人建的仅自己可用。不接受客户端传值——否则任何人都能把自己的
    # Agent 开放给全部用户。超管想发公共 Agent，先 act-as-system 领令牌。
    from app.api.deps import is_system_identity
    from core.user_context import VISIBILITY_PRIVATE, VISIBILITY_PUBLIC

    visibility = VISIBILITY_PUBLIC if is_system_identity() else VISIBILITY_PRIVATE
    resource = {
        "governance": data.get("governance"),
        "id": agent_id,
        "name": req.agent_name,
        "version": req.version,
        "role": req.role,
        "raw_md": spec_md,
        "tags": req.tags,
        "required_tools": tool_ids,
        "visibility": visibility,
    }

    # Snapshot before register replaces the old spec.
    from core.resource.versioning import VersionStore
    impl_dir = registry._get_impl_dir(visibility) / agent_id
    VersionStore(
        impl_dir, "agent.py",
        based_on=str(((_prev or {}).get("forked_from") or {}).get("builtin_hash") or ""),
    ).snapshot("register", get_current_user_id())
    with spec_validation():
        registered_id = await registry.register(resource)
    entry = await registry.get(registered_id)
    if req.code.strip():
        (impl_dir / "agent.py").write_text(req.code, encoding="utf-8")
        (impl_dir / "config.yaml").write_text(
            f"# {req.agent_name} 运行时配置\n"
            f"role: {req.role}\n"
            f"version: {req.version}\n",
            encoding="utf-8",
        )

    # 保存用户需求描述（中文内容，Windows 默认 GBK，必须显式 utf-8）
    if req.demand_desc.strip():
        demand_path = registry._get_spec_dir(visibility) / f"{registered_id}-demand.md"
        demand_path.write_text(req.demand_desc, encoding="utf-8")

    # Web 服务式 Agent：生成 API 说明文档（api.md），随 Agent 一并产出
    _maybe_generate_api_doc(registered_id)

    return {"agent_id": registered_id, "entry": entry}


def _locate_agent_spec_path(agent_id: str) -> Path | None:
    """在「内置 + 私有」资源根中定位已有规范文档；不存在返回 None。"""
    from core.resource import paths as _paths

    for root in _paths.resource_roots():
        f = root / "agents" / "definitions" / f"{agent_id}.md"
        if f.exists():
            return f
    return None


def _locate_agent_impl_dir(agent_id: str) -> Path | None:
    """在「内置 + 私有」资源根中定位已有实现目录；不存在返回 None。"""
    from core.resource import paths as _paths

    for root in _paths.resource_roots():
        d = root / "agents" / "implementations" / agent_id
        if d.exists():
            return d
    return None


def _locate_agent_demand_path(agent_id: str) -> Path:
    """需求描述的写入路径：已有文件就地更新，否则落私有目录新建。

    读（get_agent）按「内置 + 私有」顺序检索 definitions/<id>-demand.md，
    写若固定落私有目录，编辑内置 Agent 的需求就会出现「保存成功但内容没变」
    ——与工具侧同样的读写根不一致问题。
    """
    from core.resource import paths as _paths

    for root in _paths.resource_roots():
        f = root / "agents" / "definitions" / f"{agent_id}-demand.md"
        if f.exists():
            return f
    return registry._get_spec_dir() / f"{agent_id}-demand.md"


def _maybe_generate_api_doc(agent_id: str) -> None:
    """若该 Agent 为 Web 服务式且声明了 API，则生成 api.md 说明文档。"""
    try:
        from core.agent.base import AgentSpec
        from core.agent.entrypoint import _parse_role_from_md
        from core.resource.builder.api_doc_builder import build_api_doc_markdown

        # 规范/实现可能落在私有根或共享根（超管发布的公共 Agent），
        # 固定查私有根会让共享 Agent 生成不出 api.md。
        spec_file = _locate_agent_spec_path(agent_id)
        if spec_file is None:
            return
        raw = spec_file.read_text(encoding="utf-8")
        spec = AgentSpec(id=agent_id, name=agent_id, role=_parse_role_from_md(raw), raw_md=raw)
        spec.parse_structured_fields()
        if not spec.apis:
            return
        md = build_api_doc_markdown(agent_id, spec.name or agent_id, spec)
        impl_dir = _locate_agent_impl_dir(agent_id) or (registry._get_impl_dir() / agent_id)
        impl_dir.mkdir(parents=True, exist_ok=True)
        (impl_dir / "api.md").write_text(md, encoding="utf-8")
    except Exception as e:
        logger.debug("_maybe_generate_api_doc 捕获异常", exc_info=True)
        import logging
        logging.getLogger("sotaband").warning(f"生成 API 文档失败 ({agent_id}): {e}")


@router.get("/list")
async def list_agents():
    """列出对当前用户可见的 Agent（内置 + 超管的 public + 自己的 private）"""
    agents = await registry.list_all(get_current_user_id())
    return {"agents": agents}


@router.get("/{agent_id}")
async def get_agent(agent_id: str):
    """Agent 详情（含 MD spec + 源代码 + 需求描述）"""
    entry = await _visible_agent(agent_id)

    # 在「内置 + 私有」资源根中检索规范 / 实现 / 需求文档
    from core.resource import paths as _paths

    spec_path = _locate_agent_spec_path(agent_id)
    spec_md = spec_path.read_text(encoding="utf-8") if spec_path else ""

    impl_dir = _locate_agent_impl_dir(agent_id)
    code = ""
    if impl_dir and (impl_dir / "agent.py").exists():
        code = (impl_dir / "agent.py").read_text(encoding="utf-8")

    demand_path = None
    for root in _paths.resource_roots():
        cand = root / "agents" / "definitions" / f"{agent_id}-demand.md"
        if cand.exists():
            demand_path = cand
            break
    has_demand = demand_path is not None
    demand_md = demand_path.read_text(encoding="utf-8") if has_demand else ""

    return {**entry, "spec_md": spec_md, "code": code, "has_demand": has_demand, "demand_md": demand_md}


class SaveSpecRequest(BaseModel):
    """保存 Agent MD 规范文档请求"""
    contract: dict | None = None
    governance: AgentGovernanceMeta | None = None
    spec_md: str = ""


@router.post("/{agent_id}/save-spec")
async def save_agent_spec(agent_id: str, req: SaveSpecRequest):
    """保存规范。空文档只接受显式治理更新，正文与文件保持不变。"""
    entry = await _visible_agent(agent_id)
    # 就地写回命中的层：内置版本仅超级管理员可改，普通用户先 fork
    from app.api.deps import ensure_can_touch_builtin
    ensure_can_touch_builtin(entry.get("source"), action="修改")
    with spec_validation():
        md = req.spec_md
        if not md.strip():
            if req.governance is None and req.contract is None:
                raise HTTPException(400, "文档内容不能为空")
            # Legacy governance-only updates leave disk documents untouched.
            if not entry.get("contract") and req.contract is None:
                updates = spec_updates(entry.get("raw_md"), req.governance, AgentGovernanceMeta,
                                       previous=entry.get("governance"))
                await registry.update(agent_id, updates)
                return {"saved": agent_id}
            md = spec_text(registry._get_impl_dir() / agent_id) or entry.get("raw_md", "")
        md = with_contract(md, req.contract, replace=not req.spec_md.strip())
        updates = spec_updates(md, req.governance, AgentGovernanceMeta,
                               previous=entry.get("governance"))
        await registry.update(agent_id, updates)
    return {"saved": agent_id}


class SaveCodeRequest(BaseModel):
    """保存 Agent 代码请求"""
    code: str


@router.post("/{agent_id}/save-code")
async def save_agent_code(agent_id: str, req: SaveCodeRequest):
    """保存手工微调后的 Agent 代码"""
    entry = await _visible_agent(agent_id)
    # 就地写回命中的层：内置版本仅超级管理员可改，普通用户先 fork
    from app.api.deps import ensure_can_touch_builtin
    ensure_can_touch_builtin(entry.get("source"), action="修改")
    if not req.code.strip():
        raise HTTPException(400, "代码不能为空")

    from core.security.trusted_boundary import scan_registered

    scan = scan_registered(req.code, agent_id, entry.get("governance"), resource_kind="agent")
    if not scan.ok:
        raise HTTPException(400, "静态安全审查未通过：\n" + "\n".join(scan.errors))
    from core.security.review import gate as _review_gate
    _blocks, _ = _review_gate(req.code, agent_id)
    if _blocks:
        raise HTTPException(400, "代码安全审查未通过：\n" + "\n".join(
            f"- {v.message}（第 {v.line} 行）" for v in _blocks))

    # 优先写回原位置（内置资源就地更新）；不存在则写私有目录
    impl_dir = _locate_agent_impl_dir(agent_id) or (registry._get_impl_dir() / agent_id)
    impl_dir.mkdir(parents=True, exist_ok=True)
    # 写前快照：把磁盘上的旧代码存成历史版本（内容未变时自动跳过）
    from core.resource.versioning import VersionStore
    from core.user_context import get_current_user_id
    VersionStore(
        impl_dir, "agent.py",
        based_on=str((entry.get("forked_from") or {}).get("builtin_hash") or ""),
    ).snapshot("save-code", get_current_user_id())
    with spec_validation():
        md = spec_text(impl_dir)
        if md is not None and (entry.get("contract") or "contract" in frontmatter(md)):
            await registry.update(agent_id, {"raw_md": md})
    (impl_dir / "agent.py").write_text(req.code, encoding="utf-8")
    return {"saved": agent_id}


# ── 代码历史版本（V4）────────────────────────────────────────────

def _agent_version_store(agent_id: str):
    """定位 Agent 实现目录对应的版本仓库；实现不存在时 404。"""
    from core.resource.versioning import VersionStore

    impl_dir = _locate_agent_impl_dir(agent_id)
    if impl_dir is None:
        raise HTTPException(404, f"Agent 实现不存在: {agent_id}")
    return VersionStore(impl_dir, "agent.py")


def _agent_version_diff(store, code: str, seq: int) -> str:
    """历史版本与当前代码的 unified diff（仅供前端展示）。"""
    import difflib

    current = ""
    try:
        current = store.code_path.read_text(encoding="utf-8")
    except Exception:
        logger.debug("_agent_version_diff 捕获异常", exc_info=True)
    return "".join(difflib.unified_diff(
        current.splitlines(keepends=True),
        code.splitlines(keepends=True),
        fromfile="current", tofile=f"v{int(seq):06d}",
    ))


@router.get("/{agent_id}/business-flow")
async def agent_business_flow(agent_id: str):
    """业务流程图：Agent 代码 _step 为主，规范补充工具调用与异常处理。"""
    if not await registry.get(agent_id):
        raise HTTPException(404, f"Agent '{agent_id}' not found")
    from core.resource.business_flow import business_flow_cached

    spec_md = ""
    spec_path = _locate_agent_spec_path(agent_id)
    if spec_path is not None:
        try:
            spec_md = spec_path.read_text(encoding="utf-8")
        except OSError:
            pass
    code = ""
    impl_dir = _locate_agent_impl_dir(agent_id)
    if impl_dir is not None:
        try:
            code = (impl_dir / "agent.py").read_text(encoding="utf-8", errors="replace")
        except OSError:
            pass
    return business_flow_cached("agent", spec_md, code)


@router.get("/{agent_id}/flowchart")
async def agent_flowchart(agent_id: str):
    """代码预览旁的流程图（AST 调用图）；失败时返回 available=False。"""
    if not await registry.get(agent_id):
        raise HTTPException(404, f"Agent '{agent_id}' not found")
    from core.resource.flowchart import flowchart_for

    impl_dir = _locate_agent_impl_dir(agent_id)
    if impl_dir is None:
        return {"available": False, "reason": "实现目录不存在"}
    try:
        code = (impl_dir / "agent.py").read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        return {"available": False, "reason": f"读取代码失败: {e}"}
    return flowchart_for(code)


@router.get("/{agent_id}/versions")
async def list_agent_versions(agent_id: str):
    """列出 Agent 代码的历史版本（按 seq 升序）。"""
    if not await registry.get(agent_id):
        raise HTTPException(404, f"Agent '{agent_id}' not found")
    return {"versions": _agent_version_store(agent_id).list_versions()}


@router.get("/{agent_id}/versions/{seq}")
async def get_agent_version(agent_id: str, seq: int):
    """读取某个历史版本的代码，并返回与当前代码的 unified diff。"""
    if not await registry.get(agent_id):
        raise HTTPException(404, f"Agent '{agent_id}' not found")
    store = _agent_version_store(agent_id)
    try:
        code = store.read(seq)
    except FileNotFoundError as e:
        raise HTTPException(404, str(e))
    return {"seq": seq, "code": code, "diff": _agent_version_diff(store, code, seq)}


@router.post("/{agent_id}/versions/{seq}/rollback")
async def rollback_agent_version(agent_id: str, seq: int):
    """回滚到指定版本：先快照当前代码，再写回目标版本。"""
    entry = await registry.get(agent_id)
    if not entry:
        raise HTTPException(404, f"Agent '{agent_id}' not found")
    from app.api.deps import ensure_can_touch_builtin
    ensure_can_touch_builtin(entry.get("source"), action="回滚")

    store = _agent_version_store(agent_id)
    try:
        code = store.read(seq)
    except FileNotFoundError as e:
        raise HTTPException(404, str(e))

    # 历史代码可能早于当前安全规则：回滚同样过两道闸门（enforce 下拒绝）
    from core.security.trusted_boundary import scan_registered

    scan = scan_registered(code, agent_id, entry.get("governance"), resource_kind="agent")
    if not scan.ok:
        raise HTTPException(400, "历史版本未通过静态安全审查：\n" + "\n".join(scan.errors))
    from core.security.review import gate as _review_gate
    _blocks, _ = _review_gate(code, agent_id)
    if _blocks:
        raise HTTPException(400, "历史版本未通过代码安全审查：\n" + "\n".join(
            f"- {v.message}（第 {v.line} 行）" for v in _blocks))

    from core.user_context import get_current_user_id
    # Read both parts before snapshot pruning can remove the selected version.
    md = store.read_spec(seq)
    store.snapshot("pre-rollback", get_current_user_id())
    if md is not None:
        with spec_validation():
            await registry.update(agent_id, {"raw_md": md})
    store.code_path.write_text(code, encoding="utf-8")
    return {"saved": agent_id, "rolled_back_to": seq}


@router.post("/{agent_id}/versions/{seq}/pin")
async def pin_agent_version(agent_id: str, seq: int, req: dict):
    """标记/取消标记版本；pinned 版本不会被保留策略淘汰。"""
    entry = await registry.get(agent_id)
    if not entry:
        raise HTTPException(404, f"Agent '{agent_id}' not found")
    # pin 写的是版本 meta.json，与 rollback 一样属于对命中层的写入
    from app.api.deps import ensure_can_touch_builtin
    ensure_can_touch_builtin(entry.get("source"), action="保留版本")
    pinned = bool((req or {}).get("pinned", True))
    if not _agent_version_store(agent_id).pin(seq, pinned):
        raise HTTPException(404, f"版本不存在: {seq}")
    return {"seq": seq, "pinned": pinned}


class SaveStep1Request(BaseModel):
    """Step1（需求描述）保存请求"""
    demand_md: str


@router.post("/{agent_id}/save-step1")
async def save_agent_step1(agent_id: str, req: SaveStep1Request):
    """单独保存 Step1 的需求描述，不动规范文档与代码。

    此前需求描述只在注册时落盘，编辑器里改了必须重新注册才留得下——
    而重新注册会连带覆盖文档与代码。这里提供独立落盘通道。
    """
    entry = await _visible_agent(agent_id)
    # demand 文件按「已存在就地更新」写，可能落在内置根：内置层仅超级管理员可改
    from app.api.deps import ensure_can_touch_builtin
    ensure_can_touch_builtin(entry.get("source"), action="修改")
    p = _locate_agent_demand_path(agent_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(req.demand_md, encoding="utf-8")
    return {"saved": agent_id, "written": ["demand"]}


# ── 显式 fork（覆盖层，方案 C，2026-11-04；与工具侧同款）──────────

@router.get("/{agent_id}/fork-status")
async def get_agent_fork_status(agent_id: str):
    """fork 状态：是否已复制为副本、内置是否存在、上游（内置）是否有更新。"""
    from core.resource import fork as _fork

    entry = await _visible_agent(agent_id)
    # 旧副本没有私有条目时先补回：否则下面按公共层算出的 has_copy/forked
    # 与后续写入口径不一致（详情页 mount 即完成一次收敛）。
    entry = await _heal_legacy_fork(entry, agent_id)
    in_builtin = _fork.exists_in_upstream("agents", agent_id)
    owner = _fork.owner_of(entry, "agents", agent_id)
    is_owner = _fork.is_owner(entry, "agents", agent_id)
    # 只有「私有实现目录与上游目录不是同一个物理路径」才算副本。
    # 系统用户（uid=100）两层重合，has_copy 必须为 False。
    has_copy = _fork.has_private_copy("agents", agent_id)
    forked_from = entry.get("forked_from") or {}
    upstream_changed = False
    base_available = False
    if in_builtin and has_copy:
        # 有 fork-base：文件级三方对比；旧副本退回聚合哈希
        try:
            diff = _fork.compare_line("agents", agent_id)
            base_available = bool(diff.get("base_available"))
            upstream_changed = any(f.get("upstream_changed") for f in diff["files"])
        except Exception:
            logger.debug("get_agent_fork_status 捕获异常", exc_info=True)
            up_root = _fork.upstream_root("agents", agent_id)
            if forked_from.get("builtin_hash") and up_root is not None:
                upstream_changed = (
                    _fork.content_hash(up_root, "agents", agent_id)
                    != forked_from["builtin_hash"]
                )
    return {
        "is_builtin": in_builtin,
        "owner": owner,
        "is_owner": is_owner,
        "has_copy": has_copy,
        "forked": bool(forked_from) and has_copy,
        "forked_from": forked_from or None,
        "upstream_changed": upstream_changed,
        "base_available": base_available,
    }


@router.post("/{agent_id}/fork")
async def fork_agent(agent_id: str):
    """把内置 Agent 复制为当前用户的私有副本（已存在则重新复制）。"""
    from core.resource import fork as _fork

    entry = await _visible_agent(agent_id)
    if not _fork.exists_in_upstream("agents", agent_id):
        raise HTTPException(400, "该 Agent 不是公共 Agent（本就是用户资源，直接编辑即可）")
    if _fork.is_owner(entry, "agents", agent_id):
        raise HTTPException(400, "当前身份已是该 Agent 的所有者，直接编辑即可，无需复制副本")

    with spec_validation():
        patch = _fork.spec_patch("agents", agent_id, root=_fork.upstream_root("agents", agent_id), previous=entry)
        n = _fork.fork_copy("agents", agent_id)
    # fork 基准快照：三方对比（base/upstream/local）的依据
    _fork.snapshot_fork_base("agents", agent_id)
    from datetime import datetime as _dt
    await registry.update(agent_id, {
        **patch,
        "forked_from": {
            "forked_at": _dt.now().isoformat(timespec="seconds"),
            "builtin_hash": _fork.content_hash(
                _fork.upstream_root("agents", agent_id), "agents", agent_id),
        }
    })
    return {"forked": agent_id, "files": n}


class AgentForkSyncRequest(BaseModel):
    """把上游选中的文件同步到私有副本。"""
    files: list[str] = []
    force: bool = False


@router.get("/{agent_id}/fork-diff")
async def agent_fork_diff(agent_id: str):
    """上游 vs 本地副本的三方差异（按文件，含 unified diff）。"""
    from core.resource import fork as _fork

    entry = await _visible_agent(agent_id)
    if not entry:
        raise HTTPException(404, f"Agent '{agent_id}' not found")
    if not _fork.has_private_copy("agents", agent_id):
        raise HTTPException(400, "该 Agent 没有私有副本，无法对比")
    try:
        return _fork.compare_line("agents", agent_id)
    except FileNotFoundError as e:
        raise HTTPException(404, str(e))


@router.post("/{agent_id}/fork-base")
async def rebuild_agent_fork_base(agent_id: str):
    """按当前上游重建 fork 基准快照（只写私有根，不覆盖本地文件）。

    用于 V5 之前创建、没有基准的旧副本：重建后 ``unknown`` 会收敛为
    「本地已改 / 内容一致」，可继续做按文件对比与同步。
    """
    from core.resource import fork as _fork

    entry = await _visible_agent(agent_id)
    if not entry:
        raise HTTPException(404, f"Agent '{agent_id}' not found")
    if not _fork.has_private_copy("agents", agent_id):
        raise HTTPException(400, "该 Agent 没有私有副本，无法重建基准")
    n = _fork.snapshot_fork_base("agents", agent_id)
    return {"files": n, "base_available": n > 0}


@router.post("/{agent_id}/fork-sync")
async def agent_fork_sync(agent_id: str, req: AgentForkSyncRequest):
    """把上游选中的文件同步到私有副本；本地改动默认受保护。"""
    from app.api.deps import ensure_can_touch_builtin
    from core.resource import fork as _fork

    entry = await _visible_agent(agent_id)
    if not entry:
        raise HTTPException(404, f"Agent '{agent_id}' not found")
    if not _fork.has_private_copy("agents", agent_id):
        raise HTTPException(400, "该 Agent 没有私有副本，无法同步")
    entry = await _heal_legacy_fork(entry, agent_id)
    ensure_can_touch_builtin(entry.get("source"), action="同步上游")
    if not req.files:
        raise HTTPException(400, "files 不能为空")

    impl_dir = _locate_agent_impl_dir(agent_id)
    if impl_dir is not None and (impl_dir / "agent.py").is_file():
        from core.resource.versioning import VersionStore
        from core.user_context import get_current_user_id
        VersionStore(impl_dir, "agent.py").snapshot(
            "pre-sync", get_current_user_id())
    try:
        with spec_validation():
            report = _fork.sync_files("agents", agent_id, req.files, force=req.force)
            if any(path.endswith(("/spec.md", f"/definitions/{agent_id}.md"))
                   for path in report["synced"]):
                patch = _fork.spec_patch("agents", agent_id, previous=entry)
                if patch:
                    await registry.update(agent_id, patch)
            return report
    except FileNotFoundError as e:
        raise HTTPException(404, str(e))


@router.delete("/{agent_id}/fork")
async def discard_agent_fork(agent_id: str):
    """丢弃私有副本：删除私有文件与私有条目，恢复为直接使用内置版本。"""
    from core.resource import fork as _fork

    entry = await _visible_agent(agent_id)
    if not entry:
        raise HTTPException(404, f"Agent '{agent_id}' not found")
    if not _fork.has_private_copy("agents", agent_id):
        raise HTTPException(
            400, "当前没有私有副本，不能丢弃；系统/公共资源请走删除 Agent")

    _fork.drop_copy("agents", agent_id)
    from core.resource.registry.agent_registry import _WRITE_LOCK
    with _WRITE_LOCK:
        data = registry._read_private()
        registry._write([e for e in data if e.get("id") != agent_id])
    return {"discarded": agent_id}


class SyncSpecRequest(BaseModel):
    """代码 → 文档反向同步请求"""
    agent_id: str
    code: str
    original_code: str = ""
    current_spec: str = ""


@router.post("/{agent_id}/sync-spec-from-code")
async def sync_spec_from_code(agent_id: str, req: SyncSpecRequest):
    """依据使用者微调后的代码，反向更新 Agent 的 MD 规范文档。

    打通「文档 → 代码 → 文档」的双向闭环，避免文档与代码脱节。
    """
    entry = await _visible_agent(agent_id)

    # 与 save-spec / save-code / save-step1 / delete 一致：内置资源不可改
    # （此前漏了这道闸门，普通用户可就地改写系统 Agent 的规范文档）
    from app.api.deps import ensure_can_touch_builtin
    ensure_can_touch_builtin(entry.get("source"), action="修改")

    code = req.code or ""
    if not code.strip():
        raise HTTPException(400, "代码不能为空")

    current_spec = req.current_spec or ""
    if not current_spec.strip():
        current_spec = f"# {entry.get('name', agent_id)}\n\n（暂无历史规范文档，以下由代码反推生成）\n"

    MAX_CHARS = 24000

    def _clip(text: str) -> str:
        if not text:
            return "(空)"
        return text if len(text) <= MAX_CHARS else (
            text[:MAX_CHARS] + f"\n...[内容过长已截断，共 {len(text)} 字符]..."
        )

    system_prompt = (
        "你是 SOTABand Agent 规范文档的维护专家。使用者手工修改了一个 Agent 的代码，"
        "请你据此更新该 Agent 的 MD 规范文档。\n\n"
        "【核心原则】\n"
        "1. 只更新受本次代码改动实际影响的段落。\n"
        "2. 未受影响的段落必须原样保留，不要改写。\n"
        "3. 严格保持原文档的 Markdown 结构、标题层级与表格格式，"
        "并保留 frontmatter（--- 之间的 id/name/version/role/status/created）。\n"
        "4. 若改动引入了新的输入参数或输出字段，必须同步对应表格。\n"
        "5. Agent 是工具与 API 的编排者：若改动了调用的工具（【【工具名】】）"
        "或系统 API（【API名】），必须在文档中同步更新。\n"
        "6. 只输出更新后的完整 MD 文档，不要任何解释性文字，不要 markdown 代码块包裹。"
    )

    user_prompt = f"""Agent 名称：{entry.get('name', agent_id)}

=== 当前 MD 规范文档 ===
{_clip(current_spec)}

=== 修改前的代码 ===
```python
{_clip(req.original_code)}
```

=== 修改后的代码（使用者手工微调的结果）===
```python
{_clip(code)}
```

请输出更新后的完整 MD 规范文档："""

    updated = await llm.chat(
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        temperature=0.2,
        max_tokens=100000,
    )

    cleaned = (updated or "").strip()
    for marker in ("```markdown", "```md", "```"):
        if cleaned.startswith(marker):
            cleaned = cleaned[len(marker):].strip()
            if cleaned.rstrip().endswith("```"):
                cleaned = cleaned.rstrip()[:-3].rstrip()
            break

    if not cleaned:
        raise HTTPException(500, "同步失败：模型未返回有效文档")

    # 落盘：更新 registry 的 raw_md 与 spec 目录下的两份文档。
    # 必须就地写回原位置：读按「内置 + 私有」顺序检索，写若固定落私有目录，
    # 内置 Agent 同步出来的新文档就会被内置那份遮蔽（表现为同步没生效）。
    with spec_validation():
        if entry.get("contract") and "contract" not in frontmatter(cleaned):
            cleaned = with_contract(cleaned, entry["contract"])
        updates = spec_updates(cleaned, entry.get("governance"), AgentGovernanceMeta)
        await registry.update(agent_id, updates)
    cleaned = updates["raw_md"]
    return {"spec_md": cleaned}


@router.get("/{agent_id}/status")
async def agent_status(agent_id: str):
    """查询 Agent 状态"""
    entry = await _visible_agent(agent_id)
    running = agent_factory.is_running(agent_id)
    return {**entry, "running": running}


# ═══════════════════════════════════════════════════════════════
# Agent 运行时管理 — 子进程启动 / 执行 / 停止 / 重启
# ═══════════════════════════════════════════════════════════════

@router.post("/{agent_id}/start")
async def start_agent(agent_id: str):
    """启动 Agent 子进程"""
    await _visible_agent(agent_id)

    # 实现路径交由 agent_factory 在「内置 + 私有」资源根中自动检索，
    # 不在此硬编码（否则私有目录中的 Agent 无法启动）。
    return await agent_factory.start(agent_id)


@router.post("/{agent_id}/execute")
async def execute_agent(agent_id: str, req: AgentExecuteRequest):
    """向 Agent 子进程发送输入，SSE 流式返回输出"""
    _entry = await _visible_agent(agent_id)
    if not agent_factory.is_running(agent_id):
        raise HTTPException(400, f"Agent '{agent_id}' 未启动，请先启动")

    import json as _json

    from core.observability import chat_store, task_history
    task_id = task_history.start(
        agent_id, req.content if isinstance(req.content, str) else str(req.content),
        agent_name=_entry.get("name", ""))
    task_finished = False

    # 对话落库：Agent 空间的对话此前只存浏览器 localStorage，换浏览器/清缓存即丢。
    # 前端传 session_id（agent-chat-{agentId}，跨标签固定）则用户消息进入流前
    # 落库、回复在流结束时落库（含卡片）；不传则跳过，脚本直连不受影响。
    persist_sid = req.session_id.strip() if req.session_id else ""
    user_text = req.content if isinstance(req.content, str) else str(req.content)
    if persist_sid and user_text:
        chat_store.append_message(persist_sid, agent_id, "user", user_text)

    # 透传调用方提供的全部参数（task 的启动参数名各不相同，不能只取 content）。
    # extra="allow" 已在 schema 中开启，这里只滤掉空值与 session_id（落库用，
    # 不属于 Agent 入参），保证「显式传空」与「没传」等价。
    params = {
        k: v for k, v in req.model_dump(exclude_unset=True).items()
        if v not in (None, "") and k != "session_id"
    }
    if not params:
        # 无参数时给一个空的 content，让 Agent 走自己的「未提供输入」提示分支
        params = {"content": ""}

    async def event_gen():
        nonlocal task_finished
        seen_done = False
        reply_parts: list[str] = []
        reply_cards: list[dict] = []
        persisted = False

        def _persist_reply() -> None:
            """回复落库（幂等：done 与断流 finally 各调一次，只生效一次）。"""
            nonlocal persisted
            if persisted or not persist_sid:
                return
            text = "".join(reply_parts).strip()
            if not text and not reply_cards:
                return
            persisted = True
            try:
                chat_store.append_message(persist_sid, agent_id, "agent", text, reply_cards)
            except Exception:
                logger.debug("_persist_reply 捕获异常", exc_info=True)

        try:
            # 执行身份取当前登录用户：子进程据此设 SOTABAND_USER_ID，
            # 决定工具产物与文件读写落在哪个用户目录（见 entrypoint）。
            async for event in agent_factory.execute_stream(
                agent_id, params=params,
                context={"user_id": get_current_user_id()},
            ):
                ev_type = event.get("event", "content")
                data = event.get("data", {})
                if ev_type == "done":
                    seen_done = True
                    task_history.finish(task_id, "success")
                    task_finished = True
                elif ev_type == "error":
                    msg = str(data.get("message", ""))[:200]
                    task_history.finish(task_id, "failed", msg)
                    task_finished = True
                elif ev_type in ("content", "delta"):
                    reply_parts.append(str(data.get("text", "")))
                elif ev_type == "card":
                    reply_cards.append(data if isinstance(data, dict) else {"data": data})
                yield {
                    "event": ev_type,
                    "data": _json.dumps(data, ensure_ascii=False),
                }
            _persist_reply()
        except Exception as e:
            import logging
            logging.getLogger("sotaband").exception("Agent %s 执行异常",agent_id)
            if not task_finished:
                task_history.finish(task_id, "failed", str(e)[:200])
                task_finished = True
            yield {
                "event": "error",
                "data": _json.dumps({"message": f"Agent 执行异常: {str(e)[:200]}"}, ensure_ascii=False),
            }
        finally:
            # 客户端中断/异常断流：已生成的半截回复也落库，刷新后不丢
            _persist_reply()
        # 仅在 Agent 未自行发送 done 时补发，避免前端收到两个 done 导致消息重复展示。
        if not seen_done:
            if not task_finished:
                task_history.finish(task_id, "success")
            yield {
                "event": "done",
                "data": _json.dumps({"messageId": f"msg-{int(time.time() * 1000)}"}, ensure_ascii=False),
            }

    return EventSourceResponse(event_gen())


@router.get("/{agent_id}/chat-history")
async def get_agent_chat_history(agent_id: str):
    """Agent 空间对话历史（SQLite chat_store，按时间正序）。"""
    await _visible_agent(agent_id)
    from core.observability import chat_store
    sid = f"agent-chat-{agent_id}"
    return {"session_id": sid, "messages": chat_store.get_messages(sid)}


@router.delete("/{agent_id}/chat-history")
async def delete_agent_chat_history(agent_id: str):
    """清空 Agent 空间对话历史。"""
    await _visible_agent(agent_id)
    from core.observability import chat_store
    sid = f"agent-chat-{agent_id}"
    return {"deleted": agent_id, "removed": chat_store.delete_session(sid)}


@router.post("/{agent_id}/chat-history/migrate")
async def migrate_agent_chat_history(agent_id: str, req: dict):
    """一次性迁移浏览器 localStorage 里的旧对话到 SQLite。

    仅当该 Agent 的后端历史为空时执行（防止重复导入），导入成功后
    前端删除本地 key。
    """
    await _visible_agent(agent_id)
    from core.observability import chat_store
    sid = f"agent-chat-{agent_id}"
    if chat_store.message_count(sid) > 0:
        return {"migrated": 0, "reason": "already_has_history"}
    msgs = req.get("messages") or []
    count = 0
    for m in msgs[:200]:
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or "")
        content = str(m.get("content") or "")
        if role not in ("user", "agent") or not content:
            continue
        cards = m.get("cards") if isinstance(m.get("cards"), list) else None
        chat_store.append_message(sid, agent_id, role, content, cards)
        count += 1
    return {"migrated": count}


@router.post("/{agent_id}/stop")
async def stop_agent(agent_id: str):
    """停止 Agent 子进程"""
    await _visible_agent(agent_id)
    return await agent_factory.stop(agent_id)


@router.post("/{agent_id}/restart")
async def restart_agent(agent_id: str):
    """重启 Agent 子进程"""
    await _visible_agent(agent_id)
    return await agent_factory.restart(agent_id)


@router.delete("/{agent_id}")
async def delete_agent(agent_id: str):
    """删除 Agent（按命中层生效，公共与个人定制版互不牵连）。

    规则：
    - 命中私有层（我的副本 / 我创建的 Agent）→ 删除私有文件与私有条目；
      fork 副本删除后合并视图回落到公共原样，公共条目与文件都不受影响；
    - 命中公共层（无个人副本的公共 Agent）→ **仅系统身份（act-as 令牌）
      可删**，删除文件与条目、对所有用户生效；恢复出厂 = 重跑种子脚本。
      普通用户要改公共版本请先复制为我的副本；
    - 文件删除失败时返回明确的 500 错误，前端可提示，而不是裸 traceback。
    """
    entry = await _visible_agent(agent_id)

    from app.api.deps import ensure_can_touch_builtin
    ensure_can_touch_builtin(entry.get("source"), action="删除")

    from core.resource import paths as resource_paths

    # 停止进程（两层的删除都需要先停，stop 对未运行进程是幂等的）
    await agent_factory.stop(agent_id)

    # 级联清理该 Agent 的对话历史与执行历史：Agent 删除后这些数据在界面上
    # 已不可见（会话按 agent_id 归属、任务按 Agent 归属），留在库里只会变成
    # 无法打开的孤儿数据。三层删除口径一致。
    # **必须放在文件删除成功之后**：文件删除失败会抛 500，那时 Agent 仍然
    # 存在，若先把历史删了就是「删除失败但数据已不可逆丢失」。
    def _purge_history() -> dict:
        from core.observability import chat_store, task_history
        return {
            "removed_sessions": chat_store.delete_sessions_by_agent(agent_id),
            "removed_tasks": task_history.delete_by_agent(agent_id),
        }

    if entry.get("source") != "private":
        # 公共层（系统用户目录）：删文件与条目，对所有用户生效。
        # 闸门已过（必须系统身份），删除是真删——恢复出厂 = 重跑种子脚本。
        sys_dir = resource_paths.system_space_dir("agents")
        try:
            _remove_tree(sys_dir / "implementations" / agent_id)
            for f in (sys_dir / "definitions" / f"{agent_id}.md",
                      sys_dir / "definitions" / f"{agent_id}-demand.md"):
                if f.exists():
                    f.unlink()
        except OSError as e:
            raise HTTPException(500, f"删除 Agent '{agent_id}' 的文件失败：{type(e).__name__}: {e}")
        await registry.unregister(agent_id, scope="system")
        return {"deleted": agent_id, "scope": "system", **_purge_history()}

    private_dir = resource_paths.private_space_dir("agents")
    private_spec = private_dir / "definitions" / f"{agent_id}.md"
    private_demand = private_dir / "definitions" / f"{agent_id}-demand.md"
    private_impl = private_dir / "implementations" / agent_id

    # 删除代码与规范（含生成期产生的 -demand.md）
    try:
        _remove_tree(private_impl)
        for f in (private_spec, private_demand):
            if f.exists():
                f.unlink()
    except OSError as e:
        raise HTTPException(500, f"删除 Agent '{agent_id}' 的文件失败：{type(e).__name__}: {e}")
    await registry.unregister(agent_id, scope="private")
    return {"deleted": agent_id, "scope": "private", **_purge_history()}

# ══════════════════════════════════════════════════════════════════════
#  Web 服务式 Agent 支持（见 docs/agent-types-design.md）
# ══════════════════════════════════════════════════════════════════════

@router.get("/{agent_id}/service")
async def get_agent_service(agent_id: str):
    """返回 web-service Agent 的 HTTP 服务信息（host / port / apis）。

    apis 始终返回**完整定义**（含 name/method/path/params），
    以便前端渲染参数输入框——无论服务是否已启动。

    三态字段（``running`` 语义保持不变，向后兼容）：
    - ``running``：服务已就绪，可以发起 API 测试；
    - ``process_running``：子进程还在；
    - ``starting``：进程在、服务未就绪 —— 前端显示"启动中"而不是"未运行"。
      慢启动 Agent（import torch / 加载 RKNN 模型）有几秒到十几秒处于这个状态。
    """
    await _visible_agent(agent_id)
    # 始终从 MD 规范解析完整 API 定义（含 params）
    spec = _load_agent_spec(agent_id)
    apis: list[dict] = []
    if spec is not None:
        apis = [
            {
                "name": a.get("name"),
                "method": a.get("method", "POST"),
                "path": a.get("path"),
                "description": a.get("description", "") or a.get("desc", ""),
                "params": a.get("params", []) or [],
            }
            for a in (spec.apis or [])
        ]

    svc = agent_factory.get_service(agent_id)
    process_running = agent_factory.is_process_alive(agent_id)
    if svc:
        return {
            "agent_id": agent_id,
            "running": True,
            "starting": False,
            "process_running": process_running,
            "host": svc.get("host"),
            "port": svc.get("port"),
            "apis": apis,
        }

    return {
        "agent_id": agent_id,
        "running": False,
        "starting": process_running,
        "process_running": process_running,
        "host": None,
        "port": None,
        "apis": apis,
    }


def _fill_path_params(path: str, params: dict) -> tuple[str, dict]:
    """用 params 填充声明 path 中的 ``{name}``，返回 (填充后的 path, 剩余参数)。

    - 值做 URL 编码（``safe=""``），避免含 ``/`` 的参数破坏路径结构；
    - 被消费的键从剩余参数中移除，避免重复放进 query/body；
    - 仍有未填充的 ``{name}`` 时抛 ``ValueError``，消息里列出缺失的占位符。
    """
    if "{" not in path:
        return path, dict(params)

    consumed: list[str] = []
    missing: list[str] = []

    def _sub(match):
        key = match.group(1)
        value = params.get(key)
        if value is not None and str(value) != "":
            consumed.append(key)
            return quote(str(value), safe="")
        missing.append(key)
        return match.group(0)

    filled = re.sub(r"\{([^{}]+)\}", _sub, path)
    if missing:
        names = ", ".join(dict.fromkeys(missing))
        raise ValueError(names)
    consumed_set = set(consumed)
    remaining = {key: value for key, value in params.items() if key not in consumed_set}
    return filled, remaining


class TestApiRequest(BaseModel):
    api_name: str
    params: dict = {}


@router.post("/{agent_id}/test-api")
async def test_agent_api(agent_id: str, req: TestApiRequest):
    """API 测试：由后端内部代理请求到该 Agent 的 HTTP 服务，返回响应结果。

    走本机回环（127.0.0.1），避免前端跨域与外部网络问题。
    """
    await _visible_agent(agent_id)
    try:
        import httpx
    except ModuleNotFoundError:  # 部分环境仅提供 httpx2（同 API 的延续包）
        import httpx2 as httpx

    svc = agent_factory.get_service(agent_id)
    if not svc or not svc.get("port"):
        raise HTTPException(400, f"Agent '{agent_id}' 的 HTTP 服务未运行，请先启动")

    # 在 API 定义中查找路径与方法（复用双根检索，内置 Agent 的规范同样可见）
    spec = _load_agent_spec(agent_id)
    api_def = None
    for a in (spec.apis or []) if spec else []:
        if a.get("name") == req.api_name:
            api_def = a
            break

    if api_def is None:
        raise HTTPException(404, f"未找到 API '{req.api_name}'")

    host = svc.get("host") or "127.0.0.1"
    port = svc["port"]
    path = api_def.get("path", "/")
    method = api_def.get("method", "POST").upper()

    # 路径参数（如 /tasks/{task_id}）：用 params 中的值填充，并从 query/body 中移除。
    # 宿主只按声明 path 匹配路由，字面量 {task_id} 会 404。
    try:
        filled_path, payload = _fill_path_params(str(path), dict(req.params))
    except ValueError as exc:
        raise HTTPException(400, f"缺少路径参数: {exc}") from exc
    url = f"http://{host}:{port}{filled_path}"

    try:
        async with httpx.AsyncClient(timeout=120) as client:
            if method == "GET":
                resp = await client.get(url, params=payload)
            else:
                resp = await client.request(method, url, json=payload)
        try:
            body = resp.json()
        except Exception:
            logger.debug("test_agent_api 捕获异常", exc_info=True)
            body = {"raw": resp.text}
        return {"status_code": resp.status_code, "result": body}
    except Exception as e:
        logger.debug("test_agent_api 捕获异常", exc_info=True)
        raise HTTPException(500, f"测试请求失败: {e}")


# ══════════════════════════════════════════════════════════════════════
#  Web 服务式 Agent —— API 说明文档（生成 / 浏览 / 下载）
# ══════════════════════════════════════════════════════════════════════

def _load_agent_spec(agent_id: str):
    """从注册表与 MD 规范加载 Agent 的 spec（含 server/apis 解析）。

    在「内置 + 私有」资源根中检索规范文档。
    """
    entry = _read_registry_entry(agent_id)
    spec_name = entry.get("spec_path") if entry else None
    agent_name = (entry or {}).get("name") or agent_id

    from core.resource import paths as _paths

    candidates = []
    for root in _paths.resource_roots():
        d = root / "agents" / "definitions"
        if spec_name:
            candidates.append(d / Path(spec_name).name)
        candidates.append(d / f"{agent_id}.md")

    for cand in candidates:
        if cand and cand.exists():
            from core.agent.base import AgentSpec
            from core.agent.entrypoint import _parse_role_from_md

            raw = cand.read_text(encoding="utf-8")
            spec = AgentSpec(id=agent_id, name=agent_name,
                             role=_parse_role_from_md(raw), raw_md=raw)
            spec.parse_structured_fields()
            return spec
    return None


def _read_registry_entry(agent_id: str) -> dict | None:
    """同步读取注册表中的 Agent 条目（不依赖事件循环）。

    扫描全部资源根（私有优先，同 registry._read 的合并语义）——公共
    Agent 现落系统用户目录，私有副本落用户目录，都不能只看 git 种子根。
    """
    try:
        import json as _json

        from core.resource import paths as _paths

        for root in _paths.resource_roots():
            rf = root / "agents" / "registry.json"
            if not rf.exists():
                continue
            for a in _json.loads(rf.read_text(encoding="utf-8")):
                if isinstance(a, dict) and a.get("id") == agent_id:
                    return a
    except Exception:
        logger.debug("_read_registry_entry 捕获异常", exc_info=True)
    return None


@router.get("/{agent_id}/api-doc")
async def get_agent_api_doc(agent_id: str):
    """返回该 Web 服务式 Agent 的 API 说明文档（Markdown 文本）。"""
    await _visible_agent(agent_id)
    spec = _load_agent_spec(agent_id)
    if spec is None:
        raise HTTPException(404, f"未找到 Agent '{agent_id}' 的规范文档")
    if not spec.apis:
        raise HTTPException(400, f"Agent '{agent_id}' 不是 Web 服务式 Agent 或未声明 API")

    from core.resource.builder.api_doc_builder import build_api_doc_markdown

    md = build_api_doc_markdown(agent_id, spec.name or agent_id, spec)
    return {"agent_id": agent_id, "markdown": md}


@router.get("/{agent_id}/api-doc/download")
async def download_agent_api_doc(agent_id: str):
    """下载该 Web 服务式 Agent 的 API 说明文档（.md 文件）。"""
    from fastapi.responses import PlainTextResponse

    await _visible_agent(agent_id)
    spec = _load_agent_spec(agent_id)
    if spec is None:
        raise HTTPException(404, f"未找到 Agent '{agent_id}' 的规范文档")

    from core.resource.builder.api_doc_builder import build_api_doc_markdown

    md = build_api_doc_markdown(agent_id, spec.name or agent_id, spec)
    filename = f"{agent_id}-api.md"
    return PlainTextResponse(
        md,
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/{agent_id}/export")
async def export_agent(agent_id: str):
    """导出 Agent 为 .sotaagent.zip 迁移包（浏览器直接下载）。

    与工具导出同一套模式：内存打包不落服务器盘，含依赖清单、文件校验和与
    来源信息，可在其它环境用「导入」还原。
    """
    from fastapi.responses import Response

    from core.migration import agent_bundle

    await _visible_agent(agent_id)
    try:
        raw, file_name, _info = await asyncio.to_thread(
            agent_bundle.build_bundle_bytes, agent_id
        )
    except ValueError as e:
        raise HTTPException(400, str(e))

    return Response(
        content=raw,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{file_name}"'},
    )
