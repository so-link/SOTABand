"""工具管理路由 v2 — 规格生成、代码生成、沙箱执行、自动调试、注册"""

import asyncio as _asyncio
import hashlib
import json as _json
import logging
import os as _os
import re
import threading as _threading
import time as _time
from collections import OrderedDict
from contextlib import aclosing
from datetime import datetime
from pathlib import Path as _Path
from typing import Annotated

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from pydantic import BaseModel
from sse_starlette.sse import EventSourceResponse

from app.api.deps import spec_validation
from app.api.schemas.tool_schemas import (
    ClarifyToolSpecRequest,
    ExecuteToolRequest,
    GenerateToolCodeRequest,
    GenerateToolSpecRequest,
    ModifyAndDebugRequest,
    ModifyCodeRequest,
    RefineSpecChatRequest,
    RegisterToolRequest,
)
from core import user_files
from core.executor.tool_executor import ToolExecutor
from core.llm import providers as provider_catalog
from core.llm.client import create_gen_llm_client
from core.resource.builder.tool_builder import ToolCodeBuilder, stop_debug
from core.resource.contract import ResourceContract
from core.resource.discoverer.tool_discoverer import ToolDiscoverer
from core.resource.governance import (
    ToolGovernanceMeta,
    ToolGovernancePatch,
    frontmatter,
    registration,
    spec_text,
    spec_updates,
    with_contract,
)
from core.resource.registry.tool_registry import ToolRegistry
from core.resource.seed_catalog import ensure_materialized, merge_seed_tool_entries
from core.resource.spec_outline import (
    outline_context_for_prompt,
    parse_markdown_outline,
    parse_table,
    replace_node_content,
    replace_table_in_node,
    update_table_cell,
)


async def _materialize_tool(tool_id: str) -> None:
    """按需材料化出厂工具（复制/加锁放到工作线程，避免阻塞事件循环）。"""
    await _asyncio.to_thread(ensure_materialized, tool_id)


logger = logging.getLogger(__name__)


router = APIRouter()
builder = ToolCodeBuilder()
registry = ToolRegistry()
discoverer = ToolDiscoverer()
# 规格/代码生成走「生成模型」（LLM_GEN_*，未配置时回退全局对话模型）
llm = create_gen_llm_client()


# ── 写路径解析（公共层资源就地更新）──────────────────────────────
# 读走 registry.find_def_file/find_impl_dir：私有根优先，公共层兜底。
# 而写此前一律落 registry._get_def_dir()/_get_impl_dir()（私有根）。
# 后果：编辑**公共层工具**时，改动写进私有根，读仍命中公共层那份 →
# 界面「保存成功」但内容没变（表现为改了没生效）。
# 因此写入前统一询问：原文件在哪个根就地写回（写公共层须过系统身份闸门）；
# 确实不存在才落私有根新建。

def _def_text_write_path(tool_id: str, suffix: str) -> _Path:
    """按后缀定位定义类文件（-demand.md / -reference.md）的写入路径。"""
    return registry.find_def_file(tool_id, suffix) or (
        registry._get_def_dir() / f"{tool_id}{suffix}")


def _impl_write_dir(tool_id: str) -> _Path:
    """实现目录的写入路径（内置实现就地更新）。"""
    return registry.find_impl_dir(tool_id) or (registry._get_impl_dir() / tool_id)


def _write_def_text(tool_id: str, suffix: str, text: str) -> _Path:
    """写定义类文件并返回落盘路径（自动建目录）。"""
    p = _def_text_write_path(tool_id, suffix)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def _parse_params_from_spec(spec_md: str, old_entries: list[dict]) -> tuple[list, list]:
    """从 MD 确定性解析 param_meta/modes，并继承同名参数的 hints。

    确定性解析优先：界面手工编辑是高频操作，LLM 提取既慢又可能改写参数
    语义（改一个默认值顺带把参数名和说明都换了）。

    返回 (param_meta, modes)。解析不到参数时返回空列表，由调用方决定是否
    走 LLM 兜底（见 _parse_params_from_spec_async）。
    """
    param_meta = builder._parse_spec_inputs(spec_md)
    if param_meta:
        old_hints = {
            (p.get("name"), p.get("mode")): p.get("hints")
            for p in (old_entries or []) if p.get("hints")
        }
        for p in param_meta:
            if not p.get("hints"):
                hints = old_hints.get((p.get("name"), p.get("mode")))
                if hints:
                    p["hints"] = hints
    return param_meta, builder.parse_modes(spec_md)


async def _parse_params_from_spec_async(spec_md: str, old_entries: list[dict]) -> tuple[list, list]:
    """确定性解析失败时用 LLM 兜底（仅在表格结构缺失、无法机械解析时用）。"""
    param_meta, modes = _parse_params_from_spec(spec_md, old_entries)
    if param_meta:
        return param_meta, modes
    try:
        param_meta = await builder.extract_param_metadata(spec_md)
    except Exception:
        logger.debug("_parse_params_from_spec_async 捕获异常", exc_info=True)
        param_meta = []
    return param_meta, modes


SPEC_PROMPT = """你是一个工具规格文档生成器。根据用户的自然语言描述，生成标准化的 Tool MD 规范文档。

严格按照以下 Markdown 模板输出：

---
id: {tool-id}
name: {工具名称}
version: 0.1.0
type: {function|script|api-wrapper}
language: python
status: active
created: {日期}
---

# {工具名称}

## 1. 功能概述

{描述}

## 2. 输入规范

| 参数名 | 类型 | 必填 | 默认值 | 说明 |
|--------|------|------|--------|------|

## 3. 输出规范

### 3.1 标准输出字段
| 字段 | 类型 | 说明 |
|------|------|------|
| status | string | success / failed |
| message | string | 结果说明 |
| output_format | string | text / image / table / file |
| data | dict/list | 输出数据 |

### 3.2 可视化输出格式
| output_format | data 格式 | 界面渲染方式 |
|---------------|----------|-------------|
| `text` | `{"text":"..."}` | 纯文本 |
| `image` | `{"image_path":"/path/to/file.png"}` | 直接绘制图片 |
| `table` | `{"columns":[...], "rows":[[...]]}` | 渲染表格 |
| `file` | `{"file_path":"/path/to/result.csv"}` | 下载链接 |

## 4. 依赖环境

| 依赖 | 版本 | 用途 |
|------|------|------|

## 5. 运行机制

### 5.1 执行流程
1. 读取输入数据
2. 校验参数
3. 执行核心逻辑
4. 返回结果

### 5.2 错误处理
- 文件不存在 → 返回错误信息
- 参数无效 → 返回验证错误
- 处理异常 → 捕获并返回详细错误

## 6. 版本历史
| 版本 | 日期 | 变更 |
|------|------|------|
| 0.1.0 | {日期} | 初始版本 |

多模式规则（重要）：
当用户的描述中包含「模式1」「模式2」等多个模式（每个模式有独立的输入、输出和处理过程）时，
不要用「mode 参数 + 条件必填」的方式来描述，而必须使用如下「模式定义」章节格式：

## 2. 模式定义

### 模式 1：<模式标识>（<模式中文名>）

- 模式标识：<英文小写标识，如 train/test>
- 描述：<该模式做什么>

#### 输入规范
| 参数名 | 类型 | 必填 | 默认值 | 说明 |
|--------|------|------|--------|------|
| <参数> | <类型> | 是 | 无 | <说明> |

#### 输出规范
| 字段 | 类型 | 说明 |
|------|------|------|
| <字段> | <类型> | <说明> |

#### 处理过程
1. <步骤>

### 模式 2：<模式标识>（<模式中文名>）
...（同上）

多模式关键要求：
- 每个模式下的「输入规范」中，该模式真正需要的参数「必填」列必须写「是」，
  不要写「条件」「可选」等模糊词。
- 模式之间共享的参数，在每个需要的模式里分别列出并标注「是」（对话按模式收集参数，
  缺该模式下的声明就收不到这个参数）。
- 单模式工具（只有一个功能）仍使用上面标准的「## 2. 输入规范」章节，不要用「模式定义」。

规则：
1. tool-id 使用小写字母+连字符
2. type 根据描述推断：function / script / api-wrapper
3. 合理推断输入参数和输出格式
4. 建议合适的依赖库和版本
5. 用户描述中的【xxx】表示系统API，【【xxx】】表示工具调用，原样保留
6. 除非用户明确写了标记，否则不添加系统API或工具引用
7. 多模式工具的每个模式参数「必填」列必须明确写「是」或「否」，禁止使用「条件（模式X）」「仅模式X」等模糊表述
8. 参数默认值必须可移植：「默认值」列【禁止】写机器相关的绝对路径（/root/...、/home/...、C:\\...，包括从用户描述里抄来的数据集/输出目录）。数据集目录、输出目录这类路径参数默认写「无」，并在「说明」列注明「留空时运行时按数据空间注册的数据集 id 自动解析路径」——写死的绝对路径在多用户目录迁移或换机后会静默失效（工具仍返回成功，但数据写进了没人读的目录）
8b. 【数据集定位用 id 不用目录路径】当工具要读写「数据空间里已注册的数据集」时，输入参数必须用数据集 id（如 `dataset_id`），并让工具运行时用 `_dataset_dir(dataset_id)` 解析成真实目录；【禁止】把「数据集目录的绝对路径」设计成必填参数（如 `dataset_dir`）。绝对路径用户不会填、对话里也解析不到（用户只会说数据集名称），会导致工具永远卡在「请提供目录路径」。正确做法：`dataset_id` 可选、默认「无」，说明写「留空时由用户指定或用数据空间唯一注册的数据集；运行时经 _dataset_dir 解析为目录」
9. dataset_id 只表示「数据空间里已注册的数据集 id」，【禁止】把它写成目录下的某个文件名（如 ETTh1.csv）或凭用户描述臆造一个 id。数据集目录里通常有多个文件（例如每个标的/实体一个 CSV），具体读哪个文件属于运行期事实，应在「说明」里写「由工具在数据集目录内按扩展名/文件名选择」，而不是假设只有一个文件
10. 时间/日期类处理必须在「运行机制」里写明「用 pandas 将时间列解析为时间类型后按字段分组」，【禁止】写「按行号推断小时/日期」这类假设数据规整的降级方案
11. 用户消息中可能附带「用户引用的文件内容」段落（表格结构/样例行、PDF 文本、图片转写等），或随消息直接附上图片：据此推断输入参数、输出字段与处理逻辑；但【禁止】臆造文件中没有的信息，也不要把文件内容原样复制到 MD 文档中"""


# ── 生成前的需求澄清 ────────────────────────────────────────────
# 目标：把「用户没说、但会实质改变 MD」的信息在生成前问清楚，避免模型
# 自行猜测后生成一份看似完整、实则偏离需求的文档。
#
# 关键约束：是否提问由「覆盖度 + 原文证据」决定，max_tokens 只是输出上限，
# 不参与“是否跳过”的判断。模型对一句话需求很容易一路标 covered，因此
# evidence 必须是原文子串，否则服务端强制降级为未覆盖（见
# _normalize_clarify_coverage）。

CLARIFY_MIN_DESC_CHARS = 30
CLARIFY_MAX_ROUNDS = 3
# 主调用保留思考，给足预算让推理完成；重试再用更大预算/关闭思考兜底
CLARIFY_MAX_TOKENS = 16000
CLARIFY_RETRY_MAX_TOKENS = 32000
_CLARIFY_JSON_RETRY_SUFFIX = (
    "\n\n【输出格式强制】只输出一个 JSON 对象：第一个字符必须是 {，最后一个是 }。"
    "不要输出思考过程、解释、前后缀文字或 markdown 代码块。"
)


def _tool_clarify_timeout() -> float:
    """澄清调用的服务端总时限（秒）：TOOL_CLARIFY_TIMEOUT，默认 180。

    注意：只用于 clarify-spec；generate-spec / generate-code / 自动调试 /
    refine-spec-chat 都不受这个限制。
    """
    raw = (_os.getenv("TOOL_CLARIFY_TIMEOUT", "180") or "").strip()
    try:
        value = float(raw)
    except ValueError:
        return 180.0
    return value if value >= 10 else 180.0


def _clarify_fast_extra_body() -> dict | None:
    """仅在“首次输出无法解析/被截断”的重试里使用：尽量关掉思考，拿回正文。

    主调用不关思考（避免牺牲澄清质量）；这里只做失败兜底。
    支持的网关可配置；未知 provider 返回 None，由更大的 max_tokens 兜底。
    """
    raw = (_os.getenv("TOOL_CLARIFY_FAST_EXTRA_BODY", "") or "").strip()
    if raw:
        try:
            value = _json.loads(raw)
        except Exception:
            logger.debug("_clarify_fast_extra_body 捕获异常", exc_info=True)
            print("[clarify-spec] TOOL_CLARIFY_FAST_EXTRA_BODY 不是合法 JSON，已忽略")
            return None
        return value if isinstance(value, dict) else None

    try:
        cfg = llm.config
    except Exception:
        logger.debug("_clarify_fast_extra_body 捕获异常", exc_info=True)
        return None
    provider = (getattr(cfg, "provider", "") or "").lower()
    model = (getattr(cfg, "model", "") or "").lower()
    if "deepseek" in provider or "deepseek" in model:
        return {"thinking": {"type": "disabled"}}
    if provider in ("qwen", "dashscope", "siliconflow") or "qwen" in model:
        return {"enable_thinking": False}
    if provider in ("zhipu", "glm") or "glm" in model:
        return {"thinking": {"type": "disabled"}}
    return None

CLARIFY_PROMPT = """你是一个严谨的工具需求分析师。用户准备创建一个数据处理/业务处理工具，系统会据此生成一份标准 MD 规范文档。
你的任务不是直接生成文档，而是判断「用户描述里缺少哪些会实质改变文档内容的信息」，并把缺失点变成最多 4 个问题。

## 评估维度（逐项判断，必须给出原文证据）
1. input_source：工具运行时的输入从哪来？上传文件/本地路径、数据空间里已注册的数据集 id、直接填写的参数、还是调用系统 API。
2. parameters：关键输入参数的名称、类型、是否必填、默认值。
3. output：期望输出形态（text/table/image/file）与关键字段/列。table 必须知道列名。
4. domain：工具面向的对象/物料/行业/设备/工艺规则等会改变实现方式的约束。纯通用计算工具可标 na。
5. modes：单模式还是多模式（如训练/测试）。未提及时默认单模式，标 na。

## 输出格式（严格 JSON，不要解释，不要 markdown 围栏）
{
  "coverage": {
    "input_source": {"covered": true, "evidence": "逐字引用用户原句或参考代码"},
    "parameters": {"covered": false, "evidence": ""},
    "output": {"covered": false, "evidence": ""},
    "domain": {"covered": false, "evidence": ""},
    "modes": {"covered": true, "na": true, "reason": "未提多模式，按单模式"}
  },
  "questions": [
    {"id": "q1", "dimension": "domain", "question": "……？", "why": "为什么问", "options": ["选项1", "选项2"], "allow_custom": true}
  ]
}

## 硬性规则
- evidence 必须从用户描述、参考代码、用户引用的文件内容或此前已确认的答案中逐字复制；无法引用 → covered 必须为 false。
- 用户消息中「用户引用的文件内容」及随消息附上的图片可作为需求依据（evidence 可引用其中的文字/表格片段）；已有具体细节的维度不要重复追问。
- 只要有硬性维度（input_source / parameters / output / domain）为 false，就必须至少提出 1 个问题。
- 禁止因为描述很短、像一句话就一路标 covered。用户只说一句目标属于严重信息不足，必须提问。
- 问题总数 ≤ 4，按对文档影响从大到小排序；每题给 2~6 个短选项；用户可自定义回答。
- 不要问 tool-id、工具名、版本号、type；不要重复用户已经写明的内容；不要把【API】/【【工具】】标记当成疑问。
- 如果描述中已有「## 需求澄清（与用户确认）」段落，把其中的问答视为已确认，不得重复提问。
- 如果所有硬性维度都有合法证据，questions 返回空数组。
- 宁可多问一个关键问题，也不要替用户默认一个会改变实现方式的选择。
- 每个问题必须输出 dimension：input_source / parameters / output / domain / modes / contradiction。

## 示例
用户：「我需要一个粉剂的制作工艺流程」
→ 第 1 轮：input_source / parameters / output / domain 全为 false，提问：粉剂类型/原料配比、设备与工艺约束、产出形态。
→ 用户答「药品/药用粉剂、需要设备约束」后，第 2 轮必须继续追问：剂型（散剂/颗粒剂）、GMP/洁净等级、灭菌方式。

## 多轮澄清规则（重要）
- 你会看到「此前已确认的问答」。已确认的问题不得原样重复；若新答案引出了该维度下更具体的决策点，最多再问 1 个，禁止把一个维度拆成多个问题。
- 每轮都要结合全部答案重新检查两类问题：
  1) 新细节：答案是否引入了会改变参数/流程/输出的新决策点？
     例：选了「药品/药用粉剂」→ 剂型（散剂/颗粒剂）、GMP/洁净等级、灭菌方式；
         选了「调用系统 API」→ API 名称与参数映射；
         选了「需要设备约束」→ 设备型号、温度/时间/粒度范围。
  2) 矛盾：答案与原始描述、或前后答案之间是否冲突？必须提出明确的选择题，在问题中点出冲突
     （如「描述写的是食品级，但你选择了药品级，按哪个标准生成？」），dimension 填 contradiction，禁止自行默认。
- 后续轮次只问「真正阻塞生成」的问题；能在现有信息下合理推断的不要再问。
- 如果是最后一轮：只问最关键、不确认就无法生成的问题；答完即生成。
- 如果答案已足够，questions 返回空数组。
"""

_CLARIFY_HARD_DIMS = ("input_source", "parameters", "output", "domain")
_CLARIFY_ALL_DIMS = _CLARIFY_HARD_DIMS + ("modes",)

# 具体性闸门：模型即使把某一维度标成 covered，语料里也必须出现一个
# 能落到实现上的具体线索，否则视为未覆盖。
# 例：「通过实验数据，分析不同实验条件的影响」没有任何输入通道/参数名/
# 输出形态，模型仍可能拿「实验数据」「实验条件」当证据——这不算具体。
_CLARIFY_INPUT_HINTS = (
    "文件", "上传", "路径", "数据集", "dataset", "csv", "edf", "excel",
    "xlsx", "参数", "api", "接口", "表格", "json", "数据库", "目录",
)
_CLARIFY_PARAM_HINTS = ("参数", "字段", "列", "变量", "输入项", "表单", "|")
_CLARIFY_OUTPUT_HINTS = (
    "文本", "表格", "图片", "图", "文件", "csv", "json", "excel", "xlsx",
    "报告", "文档", "清单", "曲线", "可视化", "html", "pdf", "word",
)

_CLARIFY_FALLBACK_QUESTIONS: dict[str, dict] = {
    "input_source": {
        "question": "工具运行时，输入数据/对象从哪里来？",
        "why": "决定参数设计是文件路径、数据集 id，还是直接填写",
        "options": ["上传文件/本地路径", "数据空间中的数据集", "直接填写参数", "调用系统 API"],
    },
    "parameters": {
        "question": "有哪些关键输入参数？哪些必填、默认值是多少？",
        "why": "直接决定「输入规范」表格与执行参数表单",
        "options": ["我会在下一步补充", "由你按最佳实践设计"],
    },
    "output": {
        "question": "希望得到什么形态的结果？",
        "why": "决定「输出规范」与界面渲染方式",
        "options": ["文本", "表格", "图片", "文件"],
    },
    "domain": {
        "question": "这个工具面向的对象/物料/工艺有什么约束？",
        "why": "领域约束会改变具体实现步骤",
        "options": ["无特殊约束", "我会补充说明"],
    },
}


def _norm_ws(text: str) -> str:
    """去掉全部空白，用于中文原文证据的子串比对。"""
    return re.sub(r"\s+", "", text or "")


def _is_truncation_warning(text: str) -> bool:
    return "Response truncated due to max_tokens limit" in (text or "")


def _extract_json_object(text: str) -> dict | None:
    """从 LLM 返回中提取 JSON 对象。

    容忍：markdown 围栏、JSON 前后缀说明文字、尾逗号、字符串内裸换行
    （strict=False）、以及模型只返回 questions 数组的情况。
    """
    if not text:
        return None
    clean = text.strip()
    # 客户端在 finish_reason=length 时会追加警告串；先剔除，避免污染 JSON
    clean = clean.replace(
        "# [WARNING] Response truncated due to max_tokens limit", ""
    ).strip()
    for prefix in ("```json", "```JSON", "```"):
        if clean.lower().startswith(prefix.lower()):
            clean = clean[len(prefix):].strip()
            break
    if clean.endswith("```"):
        clean = clean[:-3].strip()

    decoder = _json.JSONDecoder(strict=False)
    fallback_dict: dict | None = None
    for idx, ch in enumerate(clean):
        if ch not in "{[":
            continue
        candidate = clean[idx:]
        for attempt in (candidate, re.sub(r",\s*([}\]])", r"\1", candidate)):
            try:
                value, _ = decoder.raw_decode(attempt)
            except Exception:
                logger.debug("_extract_json_object 捕获异常", exc_info=True)
                continue
            if isinstance(value, list):
                # 模型只返回了问题数组
                return {"questions": value}
            if isinstance(value, dict):
                if "coverage" in value or "questions" in value:
                    return value
                fallback_dict = fallback_dict or value
            break
    return fallback_dict


_CLARIFY_QUESTION_DIMS = set(_CLARIFY_ALL_DIMS) | {"contradiction"}


def _has_concrete_hint(dim: str, corpus: str) -> bool:
    """该维度在语料里是否出现了能落到实现上的具体线索。"""
    hints = {
        "input_source": _CLARIFY_INPUT_HINTS,
        "parameters": _CLARIFY_PARAM_HINTS,
        "output": _CLARIFY_OUTPUT_HINTS,
    }.get(dim)
    if not hints:
        return True
    text = (corpus or "").lower()
    return any(h in text for h in hints)


def _normalize_clarify_coverage(
    raw, description: str, reference_code: str,
    clarifications: list | None = None,
    file_refs_text: str = "",
    has_image_refs: bool = False,
    has_ref_material: bool | None = None,
) -> dict:
    """校验模型自报的覆盖度：evidence 必须是原文子串，否则强制降级。

    「原文」包含用户描述、参考代码、此前已确认的答案，以及用户引用文件
    的完整可见块（标题/正文/提示行；图片直接随消息发送时没有文本语料，
    放宽子串校验）。has_ref_material 显式标记是否真的拿到了可用内容，
    避免文件不可用/转写失败的标题与提示行让具体性闸门被绕过。
    """
    answers = "\n".join(
        (getattr(qa, "answer", "") or "").strip()
        for qa in (clarifications or [])
        if (getattr(qa, "answer", "") or "").strip()
    )
    ref_text = (file_refs_text or "").strip()
    corpus = _norm_ws(f"{description}\n{reference_code}\n{answers}\n{ref_text}")
    if has_ref_material is None:
        has_material = bool(ref_text) or bool(has_image_refs)
    else:
        has_material = bool(has_ref_material)
    raw = raw if isinstance(raw, dict) else {}
    coverage: dict = {}
    for dim in _CLARIFY_ALL_DIMS:
        item = raw.get(dim)
        if not isinstance(item, dict):
            coverage[dim] = {"covered": False, "evidence": ""}
            continue
        if bool(item.get("na")) and dim in ("domain", "modes"):
            # 只有 domain / modes 允许“不适用”；输入/参数/输出不允许靠 na 跳过
            coverage[dim] = {
                "covered": True, "na": True,
                "reason": str(item.get("reason") or "").strip()[:120],
            }
            continue
        evidence = str(item.get("evidence") or "").strip()
        evidence_ok = bool(_norm_ws(evidence)) and (
            _norm_ws(evidence) in corpus or bool(has_image_refs)
        )
        covered = bool(item.get("covered")) and evidence_ok
        # 具体性闸门：参考代码/引用文件内容已给出实现细节时不拦；否则必须出现具体线索。
        if covered and not reference_code.strip() and not has_material:
            covered = _has_concrete_hint(dim, corpus)
        coverage[dim] = {"covered": covered, "evidence": evidence[:300]}
    return coverage


def _uncovered_clarify_dims(coverage: dict) -> list[str]:
    return [d for d in _CLARIFY_HARD_DIMS if not (coverage.get(d) or {}).get("covered")]


def _question_key(text: str) -> str:
    """问题去重键：去空白与中英文标点后比较。"""
    return re.sub(
        r"[\s，。！？、；：,.!?;:\"'“”‘’（）()\[\]【】<>《》\-—]",
        "", text or "",
    ).lower()


def _normalize_clarify_questions(raw, round_no: int = 1) -> list[dict]:
    questions: list[dict] = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        text = str(item.get("question") or "").strip()
        if not text:
            continue
        options: list[str] = []
        for opt in item.get("options") or []:
            opt_text = str(opt).strip()
            if opt_text and opt_text not in options:
                options.append(opt_text)
        dimension = str(item.get("dimension") or "").strip()
        if dimension not in _CLARIFY_QUESTION_DIMS:
            dimension = ""
        questions.append({
            # 强制使用轮次前缀，避免模型返回的 id 跨轮冲突
            "id": f"r{round_no}-q{len(questions) + 1}",
            "question": text[:200],
            "why": str(item.get("why") or "").strip()[:200],
            "options": options[:6],
            "allow_custom": bool(item.get("allow_custom", True)),
            "dimension": dimension,
        })
        if len(questions) >= 4:
            break
    return questions


def _dedupe_clarify_questions(
    questions: list[dict], asked_keys: set[str],
) -> list[dict]:
    """过滤掉与历史轮次完全重复的问题。"""
    return [
        q for q in questions
        if _question_key(q.get("question", "")) not in asked_keys
    ]


def _fallback_clarify_questions(
    dims: list[str], asked_dims: set[str] | None = None, round_no: int = 1,
) -> list[dict]:
    """模型该问却没问时的确定性兜底，保证模糊需求不会被静默跳过。"""
    asked = set(asked_dims or ())
    targets = [d for d in (dims or ["input_source", "output"]) if d not in asked]
    out: list[dict] = []
    for dim in targets[:4]:
        tpl = _CLARIFY_FALLBACK_QUESTIONS.get(dim)
        if not tpl:
            continue
        out.append({
            "id": f"r{round_no}-fallback-{dim}",
            "dimension": dim,
            "question": tpl["question"],
            "why": tpl["why"],
            "options": list(tpl["options"]),
            "allow_custom": True,
        })
    return out


def _is_terse_description(
    description: str, reference_code: str, has_ref_material: bool = False,
) -> bool:
    """一句话需求的硬下限：短文本、无参考代码、无引用文件内容、且没有贴表格。"""
    if reference_code.strip() or has_ref_material:
        return False
    text = description.strip()
    if "|" in text:  # 用户已经贴了表格/结构化参数
        return False
    return len(text) < CLARIFY_MIN_DESC_CHARS


def _clarify_user_content(
    description: str, reference_code: str,
    clarifications: list | None = None, round_no: int = 1,
    file_refs_block: str = "",
) -> str:
    last_round = round_no >= CLARIFY_MAX_ROUNDS
    parts = [
        f"【本轮】第 {round_no} 轮 / 最多 {CLARIFY_MAX_ROUNDS} 轮"
        + ("（最后一轮：只问不确认就无法生成的问题）" if last_round else "")
    ]
    parts.append(f"【用户需求描述】\n{description.strip()}")
    if reference_code.strip():
        parts.append(
            f"【用户提供的参考代码】\n```python\n{reference_code.strip()}\n```")
    if (file_refs_block or "").strip():
        parts.append(f"【用户引用的文件内容】\n{file_refs_block.strip()}")
    if clarifications:
        lines = ["【此前已确认的问答（按时间顺序，后者覆盖前者）】"]
        for i, qa in enumerate(clarifications, 1):
            question = (getattr(qa, "question", "") or "").strip()
            answer = (getattr(qa, "answer", "") or "").strip() or "由系统按最佳实践决定"
            lines.append(f"{i}. 问：{question}  答：{answer}")
        parts.append("\n".join(lines))
    return "\n\n".join(parts)


# ── 需求描述中的引用文件凭证（前端拖入 / 历史裸 ID 兼容）──────────
_FILE_REF_ID_RE = re.compile(r"(?<![0-9A-Za-z_])f_[0-9a-f]{12}(?![0-9a-f])")
_FILE_REF_MARKER_DATASET_RE = re.compile(r"\[(?:文件|数据集):[^\n]*?\((dataset:[^\n]*?)\)\]")
_FILE_REF_BARE_DATASET_RE = re.compile(
    r"(?<![0-9A-Za-z_])dataset:[^\s\[\]()（）,，。;；]+"
)
_FILE_REF_TOTAL_BUDGET = 100_000
_IMAGE_TRANSCRIBE_TIMEOUT = 45.0
_FILE_REF_EXTRACT_TIMEOUT = 30.0
_IMAGE_TRANSCRIBE_CONCURRENCY = 3
_FILE_REF_CACHE_TTL = 120.0
_FILE_REF_CACHE_MAX = 16
_FILE_REF_CACHE: "OrderedDict[tuple, tuple[float, dict]]" = OrderedDict()
_IMAGE_TRANSCRIBE_PROMPT = (
    "请忠实转写这张图片中与“工具需求参考”有关的全部信息："
    "可见文字（尤其是表格表头、行数据、字段与数值）、图表坐标轴与关键数值、"
    "结构或版式要点。不要推测图片中没有的内容；图片中没有可读内容时如实说明。"
)


def _extract_file_ref_tokens(text: str) -> list[str]:
    """扫描文本中的文件引用凭证（f_<12hex> 与 dataset:<id>[/<rel>]），有序去重。"""
    if not text:
        return []
    found: list[tuple[int, str]] = []
    for m in _FILE_REF_ID_RE.finditer(text):
        found.append((m.start(), m.group(0)))
    for m in _FILE_REF_MARKER_DATASET_RE.finditer(text):
        token = (m.group(1) or "").strip()
        if token:
            found.append((m.start(1), token))
    for m in _FILE_REF_BARE_DATASET_RE.finditer(text):
        found.append((m.start(), m.group(0)))
    tokens: list[str] = []
    seen: set[str] = set()
    for _, token in sorted(found, key=lambda x: x[0]):
        if token and token not in seen:
            seen.add(token)
            tokens.append(token)
    return tokens


def _format_file_size(size: int) -> str:
    if size > 1048576:
        return f"{size / 1048576:.1f}MB"
    if size > 1024:
        return f"{size / 1024:.1f}KB"
    return f"{size}B"


def _clip_ref_text(text: str, remaining: int) -> str:
    if remaining <= 0:
        return ""
    if len(text) <= remaining:
        return text
    return text[:remaining] + "\n…（内容过长，已截断）"


def _user_message_content(text: str, image_urls: list[str] | None = None):
    """无图片保持纯字符串（兼容旧契约），有图片转多模态 content 数组。"""
    urls = [u for u in (image_urls or []) if u]
    if not urls:
        return text
    return [
        {"type": "text", "text": text},
        *[{"type": "image_url", "image_url": {"url": u}} for u in urls],
    ]


def _clear_file_ref_cache() -> None:
    """清空引用文件上下文缓存（测试隔离 / 配置切换时使用）。"""
    _FILE_REF_CACHE.clear()


def _file_ref_fingerprint(token: str) -> tuple:
    """凭证对应文件的轻量指纹（路径 + mtime + size），文件覆盖后缓存自动失效。"""
    try:
        path = user_files.resolve_ref(token)
        if path is None:
            return (str(token), None)
        try:
            st = path.stat()
            return (str(path), st.st_mtime_ns, st.st_size)
        except OSError:
            return (str(path), None, None)
    except Exception:
        logger.debug("引用文件指纹不可用", exc_info=True)
        return (str(token), None)


def _file_ref_cache_key(tokens: list[str], budget_chars: int, vision: dict) -> tuple:
    try:
        from core.user_paths import current_uid
        uid = current_uid()
    except Exception:
        logger.debug("引用缓存用户身份不可用", exc_info=True)
        uid = ""
    cred = hashlib.sha256(str(vision.get("api_key") or "").encode("utf-8")).hexdigest()[:16]
    vision_sig = (
        vision.get("provider") or "",
        vision.get("model") or "",
        bool(vision.get("direct")),
        vision.get("vision_model") or "",
        vision.get("base_url") or "",
        cred,
    )
    return (
        uid,
        tuple(tokens),
        int(budget_chars),
        vision_sig,
        tuple(_file_ref_fingerprint(t) for t in tokens),
    )


def _cache_get_ref_ctx(key: tuple) -> dict | None:
    item = _FILE_REF_CACHE.get(key)
    if not item:
        return None
    expires, ctx = item
    if expires <= _time.time():
        _FILE_REF_CACHE.pop(key, None)
        return None
    _FILE_REF_CACHE.move_to_end(key)
    return ctx


def _cache_put_ref_ctx(key: tuple, ctx: dict) -> None:
    _FILE_REF_CACHE[key] = (_time.time() + _FILE_REF_CACHE_TTL, ctx)
    _FILE_REF_CACHE.move_to_end(key)
    while len(_FILE_REF_CACHE) > _FILE_REF_CACHE_MAX:
        _FILE_REF_CACHE.popitem(last=False)


def _copy_ref_ctx(ctx: dict) -> dict:
    out = dict(ctx)
    out["tokens"] = list(ctx.get("tokens") or [])
    out["image_urls"] = list(ctx.get("image_urls") or [])
    return out


def _resolve_vision_route() -> dict:
    """当前生成模型可看图则直发图片；否则选同厂商视觉模型并带其凭据配置转写。"""
    try:
        cfg = llm.config
        provider = (getattr(cfg, "provider", "") or "").strip()
        model = (getattr(cfg, "model", "") or "").strip()
        api_key = (getattr(cfg, "api_key", "") or "").strip()
        base_url = (getattr(cfg, "base_url", "") or "").strip()
    except Exception:
        logger.debug("视觉模型配置不可用", exc_info=True)
        provider = model = api_key = base_url = ""
    if provider_catalog.model_supports_vision(provider, model):
        return {"provider": provider, "model": model, "direct": True, "vision_model": model}
    return {
        "provider": provider,
        "model": model,
        "direct": False,
        "vision_model": provider_catalog.pick_vision_model(provider),
        "api_key": api_key,
        "base_url": base_url,
    }


async def _transcribe_image(
    data_url: str, name: str, provider: str, vision_model: str,
    *, api_key: str = "", base_url: str = "",
    timeout: float = _IMAGE_TRANSCRIBE_TIMEOUT,
) -> tuple[str, bool]:
    """用视觉模型把图片转写为文本；返回 (文本或失败说明, 是否成功)。

    显式透传生成模型的 api_key / base_url（LLM_GEN_API_KEY / LLM_GEN_BASE_URL
    不会被 ApiLlmChatWithConfig 的 .env 回退读取）；自定义端点仅在同时
    有 api_key 时传入，满足该 API 的安全闸门。
    """
    try:
        from core.api.implementations.api_llm import ApiLlmChatWithConfig

        messages = [{
            "role": "user",
            "content": [
                {"type": "text", "text": _IMAGE_TRANSCRIBE_PROMPT},
                {"type": "image_url", "image_url": {"url": data_url}},
            ],
        }]
        call_kwargs: dict = {
            "messages": messages,
            "provider": provider,
            "model": vision_model,
            "max_tokens": 4000,
            "temperature": 0.1,
        }
        if api_key:
            call_kwargs["api_key"] = api_key
            if base_url:
                call_kwargs["base_url"] = base_url
        effective_timeout = min(_IMAGE_TRANSCRIBE_TIMEOUT, max(0.05, float(timeout or _IMAGE_TRANSCRIBE_TIMEOUT)))
        result = await _asyncio.wait_for(
            ApiLlmChatWithConfig.call(**call_kwargs),
            timeout=effective_timeout,
        )
        if isinstance(result, dict):
            content = (result.get("content") or "").strip()
            if content:
                return content, True
            err = result.get("error") or "视觉模型返回为空"
            return f"（图片 {name} 内容转写失败：{err}）", False
        return f"（图片 {name} 内容转写失败：返回格式异常）", False
    except TimeoutError:
        return f"（图片 {name} 内容转写超时，未获取到图片内容）", False
    except Exception as e:
        logger.debug("图片转写失败", exc_info=True)
        return f"（图片 {name} 内容转写失败：{type(e).__name__}）", False


async def build_file_ref_context(
    description: str, *, budget_chars: int = _FILE_REF_TOTAL_BUDGET,
    timeout: float = _FILE_REF_EXTRACT_TIMEOUT,
) -> dict:
    """扫描 description 中的文件凭证并按格式提取内容，供 prompt 组装。

    返回 {tokens, text_block, text_corpus, image_urls, has_refs, has_material}：
    - text_block：拼进 user message 的引用文件段落
    - text_corpus：与模型实际看到的引用块一致（含标题/正文/提示行），用于 evidence 校验
    - image_urls：需随消息直接发送的图片 data URL（仅生成模型可看图时）
    - has_material：是否确实拿到了可用内容（成功提取的文本/转写/直接图片），
      文件不可用、转写失败等提示行不算
    """
    tokens = _extract_file_ref_tokens(description or "")
    if not tokens:
        return {
            "tokens": [], "text_block": "", "text_corpus": "",
            "image_urls": [], "has_refs": False, "has_material": False,
        }

    loop = _asyncio.get_running_loop()
    deadline = loop.time() + max(0.1, float(timeout or _FILE_REF_EXTRACT_TIMEOUT))
    vision = _resolve_vision_route()
    cache_key = _file_ref_cache_key(tokens, budget_chars, vision)
    cached = _cache_get_ref_ctx(cache_key)
    if cached is not None:
        return _copy_ref_ctx(cached)

    direct_vision = bool(vision.get("direct"))
    vision_model = (vision.get("vision_model") or "") if not direct_vision else ""
    remaining = max(0, int(budget_chars))
    records: list[dict] = []

    # 第一阶段：提取元数据/文本/图片 data URL（同步 IO 与解析放到线程，避免阻塞事件循环）
    for idx, token in enumerate(tokens, 1):
        left = deadline - loop.time()
        if left <= 0:
            info = {
                "token": token, "name": token, "size": 0, "suffix": "",
                "kind": "timeout", "text": None, "images": [],
                "note": "引用文件提取超时，未展开",
            }
        else:
            try:
                info = await _asyncio.wait_for(
                    _asyncio.to_thread(
                        user_files.extract_ref_content, token, budget_chars=remaining
                    ),
                    timeout=left,
                )
            except TimeoutError:
                info = {
                    "token": token, "name": token, "size": 0, "suffix": "",
                    "kind": "timeout", "text": None, "images": [],
                    "note": "引用文件提取超时，未展开",
                }
            except Exception as e:
                logger.debug("引用内容提取失败", exc_info=True)
                info = {
                    "token": token, "name": token, "size": 0, "suffix": "",
                    "kind": "unavailable", "text": None, "images": [],
                    "note": f"内容提取失败: {type(e).__name__}",
                }
        name = info.get("name") or token
        suffix = (info.get("suffix") or "").lstrip(".")
        size = int(info.get("size") or 0)
        meta = [token]
        if suffix:
            meta.append(suffix.upper())
        if size:
            meta.append(_format_file_size(size))
        title = f"【用户引用的文件 {idx}】{name}（{'，'.join(meta)}）"
        text = info.get("text")
        records.append({
            "token": token,
            "title": title,
            "name": name,
            "info": info,
            "images": list(info.get("images") or []),
            "text": text,
        })
        if text:
            remaining = max(0, remaining - len(text))

    image_urls: list[str] = []
    trans_results: dict[tuple[int, int], tuple[str, bool]] = {}
    no_vision_note = (
        "（当前生成模型不支持看图，且未找到可用的同厂商视觉模型，图片内容未读取）"
    )
    image_jobs: list[tuple[int, int, str]] = []
    for r_idx, rec in enumerate(records):
        images = rec["images"]
        if not images:
            continue
        if direct_vision:
            image_urls.extend(images)
        elif vision_model and remaining > 0:
            for i_idx, data_url in enumerate(images):
                image_jobs.append((r_idx, i_idx, data_url))

    # 第二阶段：图片转写并发执行（信号量限流 + 共享提取总预算）
    if image_jobs:
        sem = _asyncio.Semaphore(_IMAGE_TRANSCRIBE_CONCURRENCY)
        provider = vision.get("provider") or ""
        vkey = vision.get("api_key") or ""
        vbase = vision.get("base_url") or ""

        async def _run_transcribe(r_idx: int, i_idx: int, data_url: str):
            rec = records[r_idx]
            async with sem:
                left = deadline - loop.time()
                if left <= 0:
                    return (r_idx, i_idx, "（图片内容转写超时，未获取到图片内容）", False)
                desc, ok = await _transcribe_image(
                    data_url, rec["name"], provider, vision_model,
                    api_key=vkey, base_url=vbase,
                    timeout=min(_IMAGE_TRANSCRIBE_TIMEOUT, left),
                )
                return (r_idx, i_idx, desc, ok)

        results = await _asyncio.gather(
            *[_run_transcribe(r, i, u) for r, i, u in image_jobs]
        )
        for r_idx, i_idx, desc, ok in results:
            trans_results[(r_idx, i_idx)] = (desc, ok)

    # 第三阶段：按原始顺序组装并应用字符预算
    blocks: list[str] = []
    material_found = False
    for r_idx, rec in enumerate(records):
        body: list[str] = []
        images = rec["images"]
        if images:
            if direct_vision:
                body.append("（图片已随消息附上，可直接查看）")
            elif not vision_model:
                body.append(no_vision_note)
            else:
                for i_idx, _ in enumerate(images):
                    if remaining <= 0:
                        body.append("（总内容预算已用尽，图片未转写）")
                        break
                    desc, ok = trans_results.get(
                        (r_idx, i_idx), ("（图片内容未获取）", False)
                    )
                    desc = _clip_ref_text(desc, remaining)
                    if not desc:
                        continue
                    body.append(desc)
                    if ok:
                        material_found = True
                        remaining = max(0, remaining - len(desc))

        text = rec["text"]
        if text:
            body.append(text)
            material_found = True
        elif rec["info"].get("note"):
            body.append(f"（{rec['info']['note']}）")
        elif not images:
            body.append("（未提取到文本内容）")

        blocks.append(rec["title"] + ("\n" + "\n".join(body) if body else ""))

    text_block = "\n\n".join(blocks)
    if image_urls:
        material_found = True
    ctx = {
        "tokens": tokens,
        "text_block": text_block,
        "text_corpus": text_block,
        "image_urls": image_urls,
        "has_refs": True,
        "has_material": material_found,
    }
    # 只有未耗尽提取预算的结果才缓存：超时产物只对应本次紧预算，
    # 不能被缓存放大到后续 clarify / generate-spec 请求里复用。
    if loop.time() < deadline:
        _cache_put_ref_ctx(cache_key, ctx)
    return _copy_ref_ctx(ctx)


def build_spec_user_content(
    description: str, reference_code: str = "", ref_ctx: dict | None = None,
) -> str:
    """组装 generate-spec / create_tool 的 user message 文本。"""
    user_content = description
    if (reference_code or "").strip():
        user_content += f"""

---
以下为用户提供的参考代码，请完整复制到生成的 MD 文档中「5. 运行机制」部分（用 ```python 代码块包裹）：

```python
{reference_code.strip()}
```
"""
    ref_block = ((ref_ctx or {}).get("text_block") or "").strip()
    if ref_block:
        user_content += f"""

---
以下为用户引用的文件内容，请作为理解需求与实现设计的参考依据（不是要原样复制到 MD 的参考代码；不要臆造文件中没有的信息）：

{ref_block}
"""
    return user_content


# ── 生成后的对话式纠偏 ──────────────────────────────────────────
# 用户用自然语言说「要改哪里」，模型输出完整新版文档；服务端负责结构
# 校验、frontmatter 保护与改动段落统计，前端只在 done 后整篇应用。

SPEC_CHAT_PROMPT = """你是工具规范文档的保守编辑。用户会针对当前文档提出修改要求，你要输出修改后的完整文档。

## 核心原则：最小必要改动
- 只改用户本轮明确要求的地方，其余段落必须逐字保留。
- 禁止改同义词、调语序、润色措辞、改动无关表格单元格、调整格式或空行。
- 不得删除或重命名章节：功能概述 / 输入规范 / 输出规范 / 依赖环境 / 运行机制（多模式工具保留「模式定义」及其子章节）。
- 保留文档开头的 frontmatter（--- 块）原样，不得修改 id/name/version/created。
- 如果改动会牵连同一段落里的其他引用（例如改默认值后说明文字仍写旧值），一并同步。

## 输出要求
1. 只输出修改后的完整 Markdown 文档，不要解释，不要用 ``` 代码块包裹。
2. 如果本轮用户不是在要求修改（只是提问、确认或闲聊），原样返回当前文档，并在第一行加：
   <!-- 改动说明: 未做修改：<一句话原因> -->
3. 如果做了修改，在第一行加：
   <!-- 改动说明: <一句话说明改了什么> -->
4. 文档必须仍然包含上述全部必需章节。
"""

_SPEC_REQUIRED_SECTIONS = ("功能概述", "输入规范", "输出规范", "依赖环境", "运行机制")


UPLOAD_DIR = _Path("/tmp/sotaband-uploads")
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)


def _parse_test_input(raw: str) -> dict:
    """解析测试参数 JSON（test / auto-debug 共用）。

    非法 JSON 直接 400 说明原因：此前未捕获，请求会以 500 空响应体结束，
    前端只能看到「调试失败」而不知道是参数写错了（上传文件场景最容易踩到
    手工改坏 JSON）。
    """
    text = (raw or "").strip() or "{}"
    try:
        value = _json.loads(text)
    except _json.JSONDecodeError as e:
        raise HTTPException(400, f"test_input_json 不是合法 JSON：{e.msg}（第 {e.lineno} 行）")
    if not isinstance(value, dict):
        raise HTTPException(400, "test_input_json 必须是 JSON 对象")
    return value


# ── 规格生成 & 代码生成 ──

@router.post("/generate-spec")
async def generate_spec(req: GenerateToolSpecRequest):
    """NL → MD 规范文档（SSE 流式）。如有 reference_code / 引用文件，一并注入。"""
    if not req.description.strip():
        raise HTTPException(400, "描述不能为空")

    today = datetime.now().strftime("%Y-%m-%d")
    system_prompt = SPEC_PROMPT.replace("{日期}", today)

    async def event_stream():
        try:
            ref_tokens = _extract_file_ref_tokens(req.description)
            if ref_tokens:
                yield {"event": "status", "data": _json.dumps(
                    {"message": "正在读取引用文件内容…"}, ensure_ascii=False)}
            ref_ctx = (
                await build_file_ref_context(
                    req.description, timeout=_FILE_REF_EXTRACT_TIMEOUT
                )
                if ref_tokens else None
            )
            user_content = build_spec_user_content(
                req.description, req.reference_code, ref_ctx)
            messages = [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": _user_message_content(
                    user_content, (ref_ctx or {}).get("image_urls"))},
            ]
            full = ""
            async for kind, token in llm.chat_stream_events(
                messages=messages, temperature=0.3, max_tokens=100000,
            ):
                if kind == "reasoning":
                    yield {"event": "reasoning", "data": _json.dumps({"token": token}, ensure_ascii=False)}
                else:
                    full += token
                    yield {"event": "delta", "data": _json.dumps({"token": token}, ensure_ascii=False)}

            spec_md = full.strip()

            # 同时生成标签（小调用，非流式，在 done 里返回）。
            # 这个调用要 10~30 秒，期间主流已无 token 输出——不推状态事件
            # 的话，前端只看到"思考中"面板空转，观感等同于界面卡死。
            tags: list[str] = []
            yield {"event": "status", "data": _json.dumps(
                {"message": "规范文档已生成，正在生成标签…"}, ensure_ascii=False)}
            try:
                tag_prompt = f"""根据以下工具信息，生成3-5个简短的中文标签（每个2-4字），用于工具分类和检索。只输出 JSON 数组，不要输出任何其他内容。

工具描述: {req.description[:500]}
生成的 MD 规范: {spec_md[:300]}

返回格式: ["标签1", "标签2", "标签3"]"""
                tag_response = await llm.chat(
                    messages=[{"role": "user", "content": tag_prompt}],
                    temperature=0.3, max_tokens=1000,
                )
                tags = _extract_tags_json(tag_response) or []
                if not tags:
                    matches = re.findall(r'[\u4e00-\u9fff]{2,4}', tag_response)
                    tags = list(dict.fromkeys(matches))[:5]
            except Exception as e:
                logger.debug("event_stream 捕获异常", exc_info=True)
                import traceback
                traceback.print_exc()
                print(f"[generate-spec] 标签生成失败: {e}")

            yield {"event": "done", "data": _json.dumps({"spec_md": spec_md, "tags": tags}, ensure_ascii=False)}

        except Exception as exc:
            logger.debug("event_stream 捕获异常", exc_info=True)
            detail = exc.detail if isinstance(exc, HTTPException) else f"{type(exc).__name__}: {exc}"
            yield {"event": "error", "data": _json.dumps({"detail": detail}, ensure_ascii=False)}

    return EventSourceResponse(event_stream())


class _ClientDisconnected(Exception):
    """浏览器已断开：澄清请求无需再返回业务响应。"""


class _LLMTimeout(Exception):
    """澄清请求超过服务端总时限。"""


async def _watch_disconnect(request: Request) -> None:
    while True:
        if await request.is_disconnected():
            return
        await _asyncio.sleep(0.5)


async def _run_llm_cancellable(request: Request, coro, timeout: float):
    """等待一次可能挂起的 LLM 操作；客户端断开或超时时取消底层 await。

    也用于流式响应里「等下一块」：把排队（信号量在首次 anext 内）、TTFT 与
    块间静默都纳入总时限，并让断开在等待期间也能被感知。
    """
    task = _asyncio.create_task(coro)
    watcher = _asyncio.create_task(_watch_disconnect(request))
    try:
        done, _pending = await _asyncio.wait(
            {task, watcher}, timeout=max(0.01, timeout),
            return_when=_asyncio.FIRST_COMPLETED,
        )
        if task in done:
            return task.result()
        if watcher in done:
            task.cancel()
            await _asyncio.gather(task, return_exceptions=True)
            raise _ClientDisconnected()
        task.cancel()
        await _asyncio.gather(task, return_exceptions=True)
        raise _LLMTimeout()
    except _asyncio.CancelledError:
        task.cancel()
        await _asyncio.gather(task, return_exceptions=True)
        raise
    finally:
        watcher.cancel()
        await _asyncio.gather(watcher, return_exceptions=True)


# ── 需求澄清：核心流程（两个端点共用同一份实现）──────────────────

def _require_clarify_description(req: ClarifyToolSpecRequest) -> None:
    """空描述 400。必须在建流之前判定，否则 SSE 头已经发出就无法改状态码。"""
    if not (req.description or "").strip():
        raise HTTPException(400, "描述不能为空")


def _clarify_done(payload: dict) -> dict:
    """统一收尾事件：/clarify-spec 只取它的 data，/clarify-spec-stream 原样下发。"""
    return {"event": "done", "data": payload}


async def _clarify_spec_events(request, req: ClarifyToolSpecRequest, *, stream: bool):
    """澄清判定的事件流（唯一实现）：begin → reasoning/delta/status → done|error。

    支持多轮：请求带 `round` 与本轮之前已确认的 `clarifications`。
    「是否跳过澄清」由覆盖度 + 原文证据决定，max_tokens 只是输出上限。
    任何失败都不能阻塞后续生成：超时/解析失败一律以 done 收尾（timed_out /
    clarify_failed），由前端提供「重试澄清 / 直接生成文档」。

    stream 只决定「一次模型调用怎么传输、要不要下发进度」：
    - False：非流式 llm.chat + _run_llm_cancellable（保留旧契约的
      timeout / max_tokens / extra_body 参数与超时取消语义）；
    - True ：chat_stream_events 逐块下发思考与正文增量。
    澄清决策（覆盖度归一、跨轮去重、重试顺序、确定性兜底）只有这一份。
    """
    description = (req.description or "").strip()
    reference_code = (req.reference_code or "").strip()
    round_no = max(1, int(req.round or 1))
    clarifications = list(req.clarifications or [])

    # 超出轮次上限：不再调用模型，直接放行生成。
    if round_no > CLARIFY_MAX_ROUNDS:
        yield _clarify_done({
            "questions": [],
            "coverage": {},
            "enough": True,
            "degraded": False,
            "round": round_no,
            "max_rounds": CLARIFY_MAX_ROUNDS,
            "capped": True,
        })
        return

    def _status(message: str) -> dict:
        return {"event": "status", "data": {"message": message}}

    loop = _asyncio.get_running_loop()
    deadline = loop.time() + _tool_clarify_timeout()

    ref_tokens = _extract_file_ref_tokens(description)
    if stream:
        # 先发一帧：SSE 响应头立刻落地，读取引用文件期间浏览器/代理不会以为挂起
        yield {"event": "begin", "data": {"round": round_no}}
        if ref_tokens:
            yield _status("正在读取引用文件内容…")

    asked_keys = {
        _question_key(getattr(qa, "question", ""))
        for qa in clarifications
        if (getattr(qa, "question", "") or "").strip()
    }
    asked_dims = {
        (getattr(qa, "dimension", "") or "").strip()
        for qa in clarifications
        if (getattr(qa, "dimension", "") or "").strip()
    } & set(_CLARIFY_ALL_DIMS)

    # 用户引用的文件内容：提取/转写计入澄清总时限（前端固定超时为服务端超时+30s），
    # 并只分给提取最多 30% 的预算，给后续澄清 LLM 留足余量。
    if ref_tokens:
        extract_timeout = min(
            _FILE_REF_EXTRACT_TIMEOUT,
            max(0.1, (deadline - loop.time()) * 0.3),
        )
        try:
            ref_ctx = await build_file_ref_context(description, timeout=extract_timeout)
        except Exception as e:
            logger.debug("_clarify_spec_events 引用文件提取失败", exc_info=True)
            ref_ctx = {
                "tokens": ref_tokens, "text_block": f"（引用文件处理失败: {type(e).__name__}）",
                "text_corpus": "", "image_urls": [], "has_refs": True, "has_material": False,
            }
    else:
        ref_ctx = {
            "tokens": [], "text_block": "", "text_corpus": "",
            "image_urls": [], "has_refs": False, "has_material": False,
        }
    ref_image_urls = list(ref_ctx.get("image_urls") or [])
    ref_block = ref_ctx.get("text_block") or ""
    ref_text = ref_ctx.get("text_corpus") or ""
    has_ref_material = bool(ref_ctx.get("has_material"))

    # 短描述硬下限只在第 1 轮生效；后续轮次只看真实缺口，避免反复问通用问题。
    terse = round_no == 1 and _is_terse_description(
        description, reference_code, has_ref_material)
    user_content = _clarify_user_content(
        description, reference_code, clarifications, round_no, ref_block)
    # 主调用保留思考；只有解析失败后的重试才尝试关闭思考
    base_messages = [
        {"role": "system", "content": CLARIFY_PROMPT},
        {"role": "user", "content": _user_message_content(user_content, ref_image_urls)},
    ]

    def _remaining() -> float:
        return deadline - loop.time()

    def _timeout_payload() -> dict:
        return {
            "questions": [],
            "coverage": {},
            "enough": False,
            "degraded": True,
            "clarify_failed": True,
            "timed_out": True,
            "round": round_no,
            "max_rounds": CLARIFY_MAX_ROUNDS,
            "capped": False,
        }

    degraded = False
    raw = ""
    buf: list[str] = []

    async def _call(messages, *, temperature, max_tokens, extra_body=None):
        """一次模型调用：正文写入 buf，进度事件就地 yield。

        非流式分支刻意保留 llm.chat + _run_llm_cancellable（超时/断开取消语义与
        旧契约一致）；流式分支对每次「等下一块」都套 _run_llm_cancellable：排队
        （信号量在首次 anext 内）、首块 TTFT、块间静默都受剩余总时限约束，等待
        期间也能感知客户端断开。只在拿到块后查 deadline 时，上游静默/排队期间
        超时与断开都察觉不到（流式澄清时限失效的根因）。aclosing 保证提前结束时
        关闭底层流、释放 LLM 池信号量。
        """
        buf.clear()
        if not stream:
            left = _remaining()
            if left <= 0:
                raise _LLMTimeout()
            extra = {} if extra_body is None else {"extra_body": extra_body}
            buf.append(await _run_llm_cancellable(
                request,
                llm.chat(
                    messages=messages, temperature=temperature,
                    max_tokens=max_tokens, timeout=left, **extra,
                ),
                left,
            ))
            return
        async with aclosing(llm.chat_stream_events(
            messages=messages, temperature=temperature,
            max_tokens=max_tokens, extra_body=extra_body,
        )) as agen:
            async def _next_item():
                try:
                    return await agen.__anext__()
                except StopAsyncIteration:
                    return None

            while True:
                left = _remaining()
                if left <= 0:
                    raise _LLMTimeout()
                item = await _run_llm_cancellable(request, _next_item(), left)
                if item is None:
                    break
                kind, token = item
                if kind == "reasoning":
                    yield {"event": "reasoning", "data": {"token": token}}
                elif kind == "content":
                    buf.append(token)
                    yield {"event": "delta", "data": {"token": token}}

    if stream and (ref_block.strip() or ref_image_urls):
        yield _status("已读取引用文件内容，正在判断需求完整性…")

    try:
        async for ev in _call(
            base_messages, temperature=0.2, max_tokens=CLARIFY_MAX_TOKENS,
        ):
            yield ev
        raw = "".join(buf)
        payload = _extract_json_object(raw)
    except _ClientDisconnected:
        print("[clarify-spec] 客户端断开，已取消 LLM 调用")
        if not stream:
            yield _clarify_done(_timeout_payload())
        return
    except (TimeoutError, _LLMTimeout):
        print("[clarify-spec] 澄清超时")
        yield _clarify_done(_timeout_payload())
        return
    except Exception as exc:
        logger.debug("_clarify_spec_events 捕获异常", exc_info=True)
        print(f"[clarify-spec] LLM 调用失败: {type(exc).__name__}: {exc}")
        payload = None

    # 调用成功但内容不是可解析 JSON（空正文/思考过程/截断/尾逗号等）：
    # 先按“只输出 JSON”再试一次，仍失败才降级为通用问题。
    if payload is None:
        if _is_truncation_warning(raw):
            print("[clarify-spec] 模型输出被 max_tokens 截断（正文为空）")
        print(f"[clarify-spec] JSON 解析失败（len={len(raw)}）: {raw[:800]!r}")
        if stream:
            yield _status("返回内容不是合法 JSON，正在重试（关闭思考）…")
        retry_messages = [
            {"role": "system",
             "content": CLARIFY_PROMPT + _CLARIFY_JSON_RETRY_SUFFIX},
            {"role": "user", "content": _user_message_content(user_content, ref_image_urls)},
        ]
        try:
            async for ev in _call(
                retry_messages, temperature=0.0,
                max_tokens=CLARIFY_RETRY_MAX_TOKENS,
                extra_body=_clarify_fast_extra_body(),
            ):
                yield ev
            raw2 = "".join(buf)
            payload = _extract_json_object(raw2)
            if payload is None:
                if _is_truncation_warning(raw2):
                    print("[clarify-spec] JSON 重试仍被 max_tokens 截断（正文为空）")
                print(
                    f"[clarify-spec] JSON 重试仍失败（len={len(raw2)}）: "
                    f"{raw2[:800]!r}"
                )
        except _ClientDisconnected:
            print("[clarify-spec] 客户端断开，已取消 LLM 调用")
            if not stream:
                yield _clarify_done(_timeout_payload())
            return
        except (TimeoutError, _LLMTimeout):
            print("[clarify-spec] 澄清超时")
            yield _clarify_done(_timeout_payload())
            return
        except Exception as exc:
            logger.debug("_clarify_spec_events 捕获异常", exc_info=True)
            print(f"[clarify-spec] JSON 重试异常: {type(exc).__name__}: {exc}")
            payload = None

    if payload is None:
        degraded = True
        # 主调用 + JSON 重试都没有可用 JSON：不再生成通用兜底问题，
        # 明确告诉前端“澄清失败”，由用户选择重试或直接生成。
        yield _clarify_done({
            "questions": [],
            "coverage": {},
            "enough": False,
            "degraded": True,
            "clarify_failed": True,
            "round": round_no,
            "max_rounds": CLARIFY_MAX_ROUNDS,
            "capped": False,
        })
        return

    coverage = _normalize_clarify_coverage(
        payload.get("coverage"), description, reference_code, clarifications,
        ref_text, bool(ref_image_urls), has_ref_material=has_ref_material)
    questions = _dedupe_clarify_questions(
        _normalize_clarify_questions(payload.get("questions"), round_no),
        asked_keys,
    )
    uncovered = _uncovered_clarify_dims(coverage)

    # 有未覆盖的硬性维度、或第 1 轮短到像一句话，但模型没提问 → 强制重试一次。
    if (uncovered or terse) and not questions:
        if stream:
            yield _status("有缺失维度没问到，正在补齐提问…")
        strict_messages = [
            {"role": "system", "content": CLARIFY_PROMPT + (
                "\n\n【强制要求】上一轮你遗漏了必须确认的信息。"
                "现在必须为每个缺失维度提出至少一个问题，questions 不得为空；"
                "不得重复此前已确认的问题。"
            )},
            {"role": "user", "content": _user_message_content(user_content + (
                "\n\n【必须覆盖的缺失维度】"
                + "、".join(uncovered or _CLARIFY_HARD_DIMS)
            ), ref_image_urls)},
        ]
        try:
            async for ev in _call(
                strict_messages, temperature=0.2,
                max_tokens=CLARIFY_MAX_TOKENS,
            ):
                yield ev
            raw2 = "".join(buf)
            payload2 = _extract_json_object(raw2)
            if payload2 is None:
                degraded = True
                print(
                    f"[clarify-spec] 缺失维度重试解析失败（len={len(raw2)}）: "
                    f"{raw2[:800]!r}"
                )
        except _ClientDisconnected:
            print("[clarify-spec] 客户端断开，已取消 LLM 调用")
            if not stream:
                yield _clarify_done(_timeout_payload())
            return
        except (TimeoutError, _LLMTimeout):
            print("[clarify-spec] 澄清超时")
            yield _clarify_done(_timeout_payload())
            return
        except Exception as exc:
            logger.debug("_clarify_spec_events 捕获异常", exc_info=True)
            print(f"[clarify-spec] 严格重试失败: {type(exc).__name__}: {exc}")
            payload2 = None
            degraded = True
        if payload2 is not None:
            coverage = _normalize_clarify_coverage(
                payload2.get("coverage"), description, reference_code, clarifications,
                ref_text, bool(ref_image_urls), has_ref_material=has_ref_material)
            questions = _dedupe_clarify_questions(
                _normalize_clarify_questions(payload2.get("questions"), round_no),
                asked_keys,
            )
            uncovered = _uncovered_clarify_dims(coverage)

    # 重试仍不提问 → 确定性兜底；只补未覆盖且此前没问过的维度。
    if (uncovered or terse) and not questions:
        questions = _dedupe_clarify_questions(
            _fallback_clarify_questions(uncovered, asked_dims, round_no),
            asked_keys,
        )

    yield _clarify_done({
        "questions": questions,
        "coverage": coverage,
        "enough": not questions,
        "degraded": degraded,
        "round": round_no,
        "max_rounds": CLARIFY_MAX_ROUNDS,
        "capped": False,
    })


@router.post("/clarify-spec")
async def clarify_spec(request: Request, req: ClarifyToolSpecRequest):
    """生成 MD 前判断需求是否完整；缺失关键信息时返回结构化问题。

    非流式契约：内部排空同一份事件流，只返回最后 done 的载荷。前端主路径已改用
    /clarify-spec-stream；此端点保留给脚本/回归与非 SSE 客户端兜底。
    """
    _require_clarify_description(req)
    payload: dict = {}
    async for ev in _clarify_spec_events(request, req, stream=False):
        if ev.get("event") == "done":
            payload = ev.get("data") or {}
    return payload


async def _clarify_sse(events):
    """把事件流的 dict 转成 sse-starlette 认的 {event, data(JSON 字符串)}。"""
    async for ev in events:
        yield {
            "event": ev.get("event", "message"),
            "data": _json.dumps(ev.get("data") or {}, ensure_ascii=False),
        }


@router.post("/clarify-spec-stream")
async def clarify_spec_stream(request: Request, req: ClarifyToolSpecRequest):
    """同 /clarify-spec，但以 SSE 下发模型思考过程与正文增量。

    事件：begin{round} / reasoning{token} / delta{token} / status{message} /
    done{与 /clarify-spec 完全一致的载荷} / error{detail}。
    """
    _require_clarify_description(req)
    return EventSourceResponse(
        _clarify_sse(_clarify_spec_events(request, req, stream=True))
    )


@router.get("/clarify-config")
async def get_clarify_config():
    """前端读取澄清调用的服务端超时，用于自动设置「超时 + 30s」的客户端兜底。"""
    return {"timeout_seconds": _tool_clarify_timeout()}


@router.post("/generate-code")
async def generate_code(req: GenerateToolCodeRequest):
    """MD → 完整 Python 代码（SSE 流式，含思考过程）"""
    spec = {"raw_md": req.spec_md, "id": req.tool_id, "name": req.tool_name}
    if not req.spec_md.strip():
        raise HTTPException(400, "MD 规范文档不能为空")
    if not await builder.validate_spec(spec):
        raise HTTPException(400, "MD 规范文档不完整，缺少必需段落")

    # 提取参数 schema 和模式列表（非 LLM 调用，可提前算好）
    params = builder._parse_spec_inputs(req.spec_md)
    modes = builder.parse_modes(req.spec_md)

    async def event_stream():
        try:
            full = ""
            async for kind, token in builder.build_stream(spec):
                if kind == "reasoning":
                    yield {"event": "reasoning", "data": _json.dumps({"token": token}, ensure_ascii=False)}
                else:
                    full += token
                    yield {"event": "delta", "data": _json.dumps({"token": token}, ensure_ascii=False)}

            code = builder._clean_code(full)
            yield {"event": "done", "data": _json.dumps({"code": code, "params": params, "modes": modes}, ensure_ascii=False)}

        except Exception as exc:
            logger.debug("event_stream 捕获异常", exc_info=True)
            detail = exc.detail if isinstance(exc, HTTPException) else f"{type(exc).__name__}: {exc}"
            yield {"event": "error", "data": _json.dumps({"detail": detail}, ensure_ascii=False)}

    return EventSourceResponse(event_stream())


# ── 沙箱测试 v2 — 用户输入测试数据 ──

def _ports_contract(header: dict) -> ResourceContract | None:
    if "contract" not in header:
        return None
    contract = ResourceContract.parse(header["contract"], "tool")
    return contract if contract.protocol_mode == "ports" else None


def _checked_tool_result(contract: ResourceContract | None, params: dict, result: dict) -> dict:
    if contract and result.get("status") == "success":
        try:
            contract.validate_outputs(params["entry_port"], result.get("port_outputs"))
        except ValueError as exc:
            return {"status": "failed", "code": "OUTPUT_CONTRACT_VIOLATION", "message": str(exc)}
    return result


@router.post("/test")
async def test_tool(
    spec_md: Annotated[str, Form()] = "",
    tool_id: Annotated[str, Form()] = "",
    tool_name: Annotated[str, Form()] = "",
    code: Annotated[str, Form()] = "",
    test_input_json: Annotated[str, Form()] = "{}",
    files: Annotated[list[UploadFile] | None, File()] = None,
    entry_port: Annotated[str | None, Form()] = None,
):
    """沙箱测试：SSE 流式返回执行过程，支持客户端断开时强行终止子进程"""
    import asyncio as _asyncio

    # 处理上传文件
    test_input = _parse_test_input(test_input_json)
    for f in files or ():
        if f.filename:
            # 只取文件名部分，防止 ../ 穿越出上传目录
            save_path = UPLOAD_DIR / _Path(f.filename).name
            content = await f.read()
            save_path.write_bytes(content)
            for key in test_input:
                if key == f.filename or test_input[key] == f.filename or not test_input.get(key):
                    test_input[key] = str(save_path)

    with spec_validation():
        header = frontmatter(spec_md) if spec_md else {}
        if not spec_md.strip() and tool_id:
            saved = await registry.get(tool_id)
            if saved and saved.get("contract") is not None:
                header = saved
        contract = _ports_contract(header)
        if contract:
            test_input = contract.tool_params(entry_port, test_input)
            if not code.strip():
                code = registry.read_code_text(tool_id) if tool_id else ""
                if not code.strip():
                    raise ValueError("ports 工具需要提供手写代码")

    # 如果没有代码，先生成
    if not code.strip():
        spec = {"raw_md": spec_md, "id": tool_id, "name": tool_name}
        code = await builder.build(spec)

    # ── 静态安全审查门禁 ──
    # core API 约束线（core/security/review.py），与 code_scan 底线闸门并存；
    # review_mode=audit 时只记录不拦截，enforce 才阻止代码进沙箱。
    from config.settings import settings as _settings
    from core.security.review import block_violations as _blocks
    from core.security.review import review_code as _review

    _mode = _settings.security.review_mode_for(tool_id or None)
    _violations = _review(code) if _mode != "off" else []
    _blocks_found = _blocks(_violations)
    if _blocks_found and _mode == "enforce":
        async def _denied_stream():
            yield {
                "event": "security_violation",
                "data": _json.dumps({
                    "violations": [v.to_dict() for v in _blocks_found],
                    "message": f"安全审查未通过（{len(_blocks_found)} 项 block 级违规），已阻止执行",
                }, ensure_ascii=False),
            }
            yield {"event": "error", "data": _json.dumps({
                "message": "安全审查未通过，代码未执行",
                "violations": [v.to_dict() for v in _blocks_found],
            }, ensure_ascii=False)}
        return EventSourceResponse(_denied_stream())

    from core.resource.builder.tool_builder import _debug_exec_timeout

    queue: _asyncio.Queue = _asyncio.Queue()

    async def _run():
        """在后台执行工具，结果放入队列"""
        try:
            result = await ToolExecutor.execute(
                tool_id=tool_id or "test",
                params=test_input,
                code=code,
                # 单次执行超时（可在系统设置调整），避免工具死循环把测试无限挂起
                timeout=_debug_exec_timeout(),
            )
            result = _checked_tool_result(contract, test_input, result)
            await queue.put({
                "exit_code": 0 if result.get("status") == "success" else 1,
                "stdout": _json.dumps(result, ensure_ascii=False),
                "stderr": result.get("stderr", ""),
                "success": result.get("status") == "success",
            })
        except _asyncio.CancelledError:
            pass  # 被取消，不推送结果
        finally:
            await queue.put(None)  # 哨兵

    runner_task = _asyncio.create_task(_run())

    async def event_stream():
        try:
            while True:
                event = await queue.get()
                if event is None:
                    break
                yield {"event": "result", "data": _json.dumps(event, ensure_ascii=False)}
        except _asyncio.CancelledError:
            # 客户端断开 → 取消执行任务
            runner_task.cancel()
            try:
                await _asyncio.wait_for(runner_task, timeout=3.0)
            except (TimeoutError, _asyncio.CancelledError):
                pass

    return EventSourceResponse(event_stream())


# ── 文件上传 ──

@router.post("/upload-test-file")
async def upload_test_file(file: Annotated[UploadFile, File()]):
    """上传测试文件，返回临时路径"""
    # 只取文件名部分，防止 ../ 穿越出上传目录
    save_name = _Path(file.filename or "upload.bin").name
    save_path = UPLOAD_DIR / save_name
    content = await file.read()
    save_path.write_bytes(content)
    return {"file_path": str(save_path), "file_name": save_name}


# ── 依赖安装 ──

@router.get("/{tool_id}/check-deps")
async def check_deps(tool_id: str):
    """检查工具代码的第三方依赖在当前执行环境中是否齐备。

    从工具代码中静态提取 import（第三方包名），再用工具实际使用的
    Python 解释器逐个尝试 `import <mod>`，返回缺失清单。

    「添加工具到工作空间」时前端据此弹窗提示安装缺失依赖——
    否则工具加进来后第一次调用才报 ModuleNotFoundError，用户看到的是
    「Missing module: xxx」，无从下手。
    """
    await _materialize_tool(tool_id)
    entry = await registry.get(tool_id)
    if not entry:
        raise HTTPException(404, f"Tool '{tool_id}' not found")

    code = registry.read_code_text(tool_id)
    if not code.strip():
        return {"tool_id": tool_id, "deps": [], "missing": [], "install": [], "python": "", "env": ""}

    deps = builder._extract_imports(code)

    import subprocess as _sp

    from core.resource import deps as _deps

    python_exe = ToolExecutor._get_python_exe(tool_id)
    env_label = "tool_venv" if ".venv" in python_exe else (
        "project_venv" if "/venv/" in python_exe else "system"
    )

    # find_spec 只探测存在性、不执行模块代码：torch 等大包冷启动 import
    # 可能超时，真实 import 探测会把已安装的包误报为缺失
    _probe = (
        "import importlib.util, sys; "
        "sys.exit(0 if importlib.util.find_spec(sys.argv[1]) else 1)"
    )

    missing: list[str] = []
    for mod in deps:
        try:
            proc = await _asyncio.to_thread(
                _sp.run,
                stdin=_sp.DEVNULL,
                check=False,
                args=[python_exe, "-c", _probe, mod],
                capture_output=True,
                text=True,
                timeout=30,
            )
            if proc.returncode != 0:
                missing.append(mod)
        except Exception:
            # 检测本身失败（超时/解释器不可用）不计入缺失，避免误报
            logger.debug("check_deps 捕获异常", exc_info=True)
            continue

    return {
        "tool_id": tool_id,
        "deps": deps,
        "missing": missing,
        # 安装时使用的 pip 包名（与 missing 一一对应）
        "install": [_deps.pip_name(m) for m in missing],
        "python": python_exe,
        "env": env_label,
    }


@router.post("/{tool_id}/install-deps")
async def install_deps(tool_id: str, req: dict):
    """安装依赖到工具独立 .venv（uv 管理，缺失时自动引导创建）"""
    from core.resource import paths as _paths

    if not _paths.is_valid_resource_id(tool_id):
        raise HTTPException(400, "tool_id 非法")
    deps = req.get("dependencies", [])
    if not deps:
        raise HTTPException(400, "dependencies 不能为空")
    await _materialize_tool(tool_id)
    result = await builder.install_deps(tool_id, deps)
    return result


# ── 自动调试 v2 ──

def _check_direct_debug(tool_id, entry, draft=None):
    """在生成代码或调用模型前拒绝只能由网关执行的工具。"""
    saved = ToolGovernanceMeta.model_validate((entry or {}).get("governance", {}))
    try:
        blocked = (draft and draft.restricted) or ToolExecutor.requires_gateway(tool_id, saved)
    except (OSError, TypeError, ValueError) as exc:
        raise HTTPException(422, "无法核实部署或签审授权，请检查发布目录") from exc
    if blocked:
        raise HTTPException(403, "受限工具需要经部署授权和工具网关执行，不能直接自动调试")


@router.post("/auto-debug")
async def auto_debug(
    spec_md: str = Form(""),
    tool_id: str = Form(""),
    tool_name: str = Form(""),
    code: str = Form(""),
    test_input_json: str = Form("{}"),
    files: Annotated[list[UploadFile] | None, File()] = None,
    governance_json: Annotated[str | None, Form()] = None,
):
    """v2 自动调试：SSE 流式返回每轮执行结果和 LLM 分析。
    用户关闭 SSE 连接（前端 AbortController.abort()）时自动停止。
    """

    draft = None
    if governance_json is not None:
        try:
            draft = ToolGovernanceMeta.model_validate_json(governance_json)
        except ValueError as exc:
            raise HTTPException(422, "请检查工具副作用和调试轮次等配置") from exc
    test_input = _parse_test_input(test_input_json)
    from core.resource import paths as _paths
    if tool_id and not _paths.is_valid_resource_id(tool_id):
        raise HTTPException(400, "tool_id 非法：只允许小写字母/数字开头，及小写字母、数字、-、_")
    _check_direct_debug(tool_id, await registry.get(tool_id) if tool_id else None, draft)
    for f in files or ():
        if f.filename:
            # 只取文件名部分，防止 ../ 穿越出上传目录
            save_path = UPLOAD_DIR / _Path(f.filename).name
            content = await f.read()
            save_path.write_bytes(content)
            for key in list(test_input.keys()):
                if not test_input.get(key) or test_input[key] == f.filename:
                    test_input[key] = str(save_path)

    if not code.strip():
        spec = {"raw_md": spec_md, "id": tool_id, "name": tool_name}
        code = await builder.build(spec)

    import asyncio as _asyncio

    stop_event = _asyncio.Event()
    queue: _asyncio.Queue = _asyncio.Queue()

    async def _producer():
        try:
            async for event in builder.auto_debug_stream(
                spec_md, code, test_input, tool_id, stop_event=stop_event, draft=draft
            ):
                await queue.put(event)
        except _asyncio.CancelledError:
            stop_event.set()
        finally:
            await queue.put(None)  # 哨兵

    producer_task = _asyncio.create_task(_producer())

    async def event_stream():
        try:
            while True:
                event = await queue.get()
                if event is None:
                    break
                yield {"event": event["event"], "data": _json.dumps(event, ensure_ascii=False)}
        except _asyncio.CancelledError:
            # 客户端断开 → 设置停止信号 + 取消 producer
            stop_event.set()
            producer_task.cancel()
            # 等待 producer 结束
            try:
                await _asyncio.wait_for(producer_task, timeout=3.0)
            except (TimeoutError, _asyncio.CancelledError):
                pass

    return EventSourceResponse(event_stream())


# ── 停止自动调试 ──

@router.post("/auto-debug/stop")
async def stop_auto_debug(req: dict):
    """停止指定工具的自动调试。
    前端点击停止按钮、页面关闭、网络断开时都应调用此端点。
    即使 SSE 连接已断开，此端点也能通过全局标志可靠地停止后台调试。
    """
    tool_id = req.get("tool_id", "")
    if not tool_id:
        raise HTTPException(status_code=400, detail="缺少 tool_id")
    stop_debug(tool_id)
    return {"status": "ok", "message": f"已请求停止工具 {tool_id} 的调试"}


# ── 注册 v2 — 不再强制沙箱测试 ──

@router.post("/register")
async def register_tool(req: RegisterToolRequest):
    """注册工具"""
    # tool_id 会被拼进 implementations/<id> 与 definitions/<id>.md，
    # 必须拒绝 "../" 等路径穿越
    from core.resource import paths as _paths

    if not _paths.is_valid_resource_id(req.tool_id):
        raise HTTPException(400, "tool_id 非法：只允许小写字母/数字开头，及小写字母、数字、-、_")

    # 覆盖闸门：tool_id 若已命中公共/系统层，register 会在私有根写一份影子副本
    # 遮蔽公共工具（详情视图 source 与实际执行代码不一致）。非系统身份不得覆盖
    # 公共工具——要改请先「复制为我的副本」（fork）。新建或覆盖自己的私有副本放行。
    _prev = await registry.get(req.tool_id)
    if _prev is not None:
        from app.api.deps import ensure_can_touch_builtin
        ensure_can_touch_builtin(_prev.get("source"), action="覆盖")

    with spec_validation():
        data = registration(with_contract(req.spec_md, req.contract), req.governance, ToolGovernanceMeta, _prev)
    spec = {"raw_md": data["raw_md"], "id": req.tool_id, "name": req.tool_name}
    code = req.code or (await builder.build(spec))

    from core.security.trusted_boundary import scan_registered

    scan = scan_registered(code, req.tool_id, data.get("governance"), resource_kind="tool")
    if not scan.ok:
        raise HTTPException(400, "静态安全审查未通过：\n" + "\n".join(scan.errors))

    # ── 静态安全审查门禁（core API 约束线，见 core/security/review.py）──
    # code_scan 是破坏性底线，这里是对 core API 的约束线；enforce 才拦截，
    # audit 模式下 warn 级违规随注册结果返回。
    from config.settings import settings as _settings
    from core.security.review import block_violations as _blocks
    from core.security.review import review_code as _review

    _mode = _settings.security.review_mode_for(req.tool_id)
    _violations = _review(code) if _mode != "off" else []
    _blocks_found = _blocks(_violations)
    if _blocks_found and _mode == "enforce":
        from fastapi.responses import JSONResponse
        return JSONResponse(status_code=400, content={
            "detail": f"安全审查未通过：{len(_blocks_found)} 项 block 级违规，注册被拒绝",
            "violations": [v.to_dict() for v in _blocks_found],
        })

    param_meta = []
    try:
        if not data.get("contract"):
            param_meta = await builder.extract_param_metadata(req.spec_md)
    except Exception:
        logger.debug("register_tool 捕获异常", exc_info=True)
    if not param_meta:
        param_meta = builder._parse_spec_inputs(req.spec_md)

    # 解析多模式（单模式工具返回空列表）
    modes = builder.parse_modes(req.spec_md)

    resource = {
        "governance": data.get("governance"),
        "id": req.tool_id, "name": req.tool_name, "version": req.version,
        "raw_md": data["raw_md"], "code": code, "tags": req.tags,
        "param_meta": param_meta,
        "modes": modes,
    }
    # 覆盖已有工具前先快照旧代码（新建时 find_impl_dir 为空，直接跳过）
    _existing_impl = registry.find_impl_dir(req.tool_id)
    if _existing_impl is not None:
        from core.resource.versioning import VersionStore
        from core.user_context import get_current_user_id
        VersionStore(
            _existing_impl, "tool.py",
            based_on=str(((_prev or {}).get("forked_from") or {}).get("builtin_hash") or ""),
        ).snapshot("register", get_current_user_id())
    tool_id = await registry.register(resource)

    # 需求描述/参考代码：编辑已有工具时（含内置工具）就地更新原文件，
    # 新建才落私有目录——与详情接口的读取顺序保持一致。
    # 内置版本仅超级管理员可改：普通用户走到这里只会是新建或改自己的副本，
    # 若目标 id 已命中内置层，先过闸门（403 提示走 fork）。
    if (req.demand_desc or req.reference_code):
        _prev = await registry.get(req.tool_id)
        if _prev is not None:
            from app.api.deps import ensure_can_touch_builtin
            ensure_can_touch_builtin(_prev.get("source"), action="修改")
    if hasattr(req, 'demand_desc') and req.demand_desc:
        _write_def_text(tool_id, "-demand.md", req.demand_desc)

    # 保存参考代码为独立文件
    if hasattr(req, 'reference_code') and req.reference_code:
        _write_def_text(tool_id, "-reference.md", req.reference_code)

    entry = await registry.get(tool_id)

    # 异步 LLM 自动生成标签（不阻塞注册响应）
    if not req.tags and not data.get("contract"):
        import asyncio
        asyncio.create_task(_auto_generate_tags(tool_id, req.tool_name, req.spec_md))

    response = {"tool_id": tool_id, "entry": entry}
    # warn 级违规随注册结果返回（block 级已在上方拦截）
    _warns = [v for v in _violations if v.severity == "warn"]
    if _warns:
        response["security_warnings"] = [v.to_dict() for v in _warns]
    return response


async def _auto_generate_tags(tool_id: str, name: str, spec_md: str):
    """LLM 自动生成工具标签，更新到 registry"""
    try:
        # 复用模块级客户端：core.llm.client 并没有 get_llm_client 导出，
        # 旧写法会 ImportError 导致标签自动生成永远失败。
        prompt = f"""根据以下工具信息，生成3-5个简短的中文标签（每个2-4字），用于工具分类和检索。直接返回 JSON 数组。

工具名称: {name}
工具描述: {spec_md[:500]}

返回格式: ["标签1", "标签2", "标签3"]"""
        response = await llm.chat(
            messages=[{"role": "user", "content": prompt}],
            temperature=0.3, max_tokens=200, timeout=30,
        )
        print(f"[_auto_generate_tags] LLM返回 tool_id={tool_id}: {response[:200]!r}")

        # 多策略 JSON 解析
        tags = _extract_tags_json(response)
        if not tags:
            # 回退：用简单的正则提取所有引号内中文
            import re
            matches = re.findall(r'[\u4e00-\u9fff]{2,4}', response)
            tags = list(dict.fromkeys(matches))[:5]  # 去重，最多5个
            if tags:
                print(f"[_auto_generate_tags] 回退正则提取 tool_id={tool_id}: {tags}")

        if tags:
            entry = await registry.get(tool_id)
            if entry:
                await registry.update(tool_id, {"tags": tags})
                print(f"[_auto_generate_tags] 标签已更新 tool_id={tool_id}: {tags}")
        else:
            print(f"[_auto_generate_tags] 无法提取标签 tool_id={tool_id}")
    except Exception as e:
        logger.debug("_auto_generate_tags 捕获异常", exc_info=True)
        import traceback
        traceback.print_exc()
        print(f"[_auto_generate_tags] 异常 tool_id={tool_id}: {e}")


def _extract_tags_json(text: str) -> list[str] | None:
    """多策略从 LLM 返回中提取 JSON 标签数组"""
    import re
    # 策略1：直接解析整个响应（去掉可能的 markdown 标记）
    clean = text.strip()
    for prefix in ['```json', '```', '`']:
        if clean.startswith(prefix):
            clean = clean[len(prefix):].strip()
    for suffix in ['```', '`']:
        if clean.endswith(suffix):
            clean = clean[:-len(suffix)].strip()
    if clean.startswith('[') and ']' in clean:
        try:
            end = clean.rindex(']') + 1
            result = _json.loads(clean[:end])
            if isinstance(result, list) and all(isinstance(t, str) for t in result):
                return result
        except Exception:
            logger.debug("_extract_tags_json 捕获异常", exc_info=True)
    # 策略2：正则找 [...]
    match = re.search(r'\[.*\]', text, re.DOTALL)
    if match:
        try:
            result = _json.loads(match.group())
            if isinstance(result, list) and all(isinstance(t, str) for t in result):
                return result
        except Exception:
            logger.debug("_extract_tags_json 捕获异常", exc_info=True)
    # 策略3：找 [[...]] 嵌套格式
    match = re.search(r'\[\[.*?\]\]', text, re.DOTALL)
    if match:
        try:
            result = _json.loads(match.group())
            if isinstance(result, list):
                return result
        except Exception:
            logger.debug("_extract_tags_json 捕获异常", exc_info=True)
    return None


# ── 工具空间（已加载清单）—— 后端持久化 ──
# "工具空间"显示哪些工具属于引擎状态而非浏览器状态：以前清单只存前端
# localStorage，换浏览器 / 无痕窗口 / 清缓存后工作空间就全空了。
# 状态源是 USER_HOME/workspace_tools.json（前端不再本地缓存）。
_PROJECT_ROOT = _Path(__file__).resolve().parent.parent.parent.parent


def _workspace_file():
    from core.user_paths import user_home
    return user_home() / "workspace_tools.json"


# 读-改-写锁 + 原子写：并发增删不再互相覆盖丢条目；崩溃不再留半截 JSON
# （半截文件会被读函数静默吞成 []，表现为"工具空间被清空"）
_WORKSPACE_LOCK = _threading.Lock()


class WorkspaceToolItem(BaseModel):
    id: str
    name: str
    tags: list[str] = []


def _read_workspace_locked() -> list[dict]:
    f = _workspace_file()
    try:
        if f.exists():
            data = _json.loads(f.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return [t for t in data if isinstance(t, dict) and t.get("id")]
    except Exception:
        logger.debug("_read_workspace_locked 捕获异常", exc_info=True)
    return []


def _write_workspace_locked(items: list[dict]) -> None:
    from core.resource.json_store import write_json_atomic
    f = _workspace_file()
    write_json_atomic(f, items)



@router.get("/workspace")
async def get_workspace():
    """返回工作区工具清单，并过滤已从工具空间删除的条目（防止失效残留）。"""
    alive_ids = {t.get("id") for t in merge_seed_tool_entries(await registry.list_all())}
    with _WORKSPACE_LOCK:
        items = _read_workspace_locked()
        alive = [t for t in items if t.get("id") in alive_ids]
        if len(alive) != len(items):
            _write_workspace_locked(alive)
    return {"tools": alive}


@router.post("/workspace")
async def add_workspace_tool(item: WorkspaceToolItem):
    # 出厂工具在真正加入工具空间时才材料化到运行期根（懒播种）
    await _materialize_tool(item.id)
    with _WORKSPACE_LOCK:
        items = _read_workspace_locked()
        if not any(t.get("id") == item.id for t in items):
            items.append({
                "id": item.id,
                "name": item.name,
                "tags": item.tags,
                "loadedAt": datetime.now().isoformat(),
            })
            _write_workspace_locked(items)
        result = list(items)
    return {"ok": True, "tools": result}


@router.delete("/workspace/{tool_id}")
async def remove_workspace_tool(tool_id: str):
    with _WORKSPACE_LOCK:
        items = [t for t in _read_workspace_locked() if t.get("id") != tool_id]
        _write_workspace_locked(items)
    return {"ok": True, "tools": items}


# ── 列表 / 详情 / 调用 / 搜索 / 删除 ──

@router.get("/list")
async def list_tools():
    from config.settings import get_debug_max_rounds

    tools = merge_seed_tool_entries(await registry.list_all())
    # is_user_generated：是否为使用者在本地生成的工具。
    # registry 中的内置示例工具没有 owner 字段；用户通过编辑器生成/注册的
    # 工具会带 owner（注册时由 user_context 注入）。前端据此显示
    # 「⭐ 用户本地工具」标记，而不是把所有工具都当作本地工具。
    from core.user_context import get_current_user_id
    me = get_current_user_id()
    try:
        gateway_tools = ToolExecutor.deployed_gateway_tools()
    except (OSError, TypeError, ValueError):
        logger.warning("无法读取部署或签审授权，工具列表无法预判网关限制")
        gateway_tools = set()
    for t in tools:
        t["is_user_generated"] = bool(t.get("owner"))
        t["deployment_requires_gateway"] = t["id"] in gateway_tools

    return {"tools": tools, "current_user": me, "debug_max_rounds": get_debug_max_rounds()}


@router.get("/repository")
async def repository():
    """工具仓库 — 返回所有工具及其标签统计"""
    tools = merge_seed_tool_entries(await registry.list_all())
    # 聚合标签统计
    tag_stats: dict[str, int] = {}
    for t in tools:
        for tag in (t.get("tags") or []):
            tag_stats[tag] = tag_stats.get(tag, 0) + 1
    # 按数量降序排列
    sorted_tags = dict(sorted(tag_stats.items(), key=lambda x: -x[1]))
    return {"tools": tools, "tag_stats": sorted_tags, "total": len(tools)}


@router.post("/{tool_id}/tags")
async def update_tool_tags(tool_id: str, req: dict):
    """更新工具标签"""
    await _materialize_tool(tool_id)
    entry = await registry.get(tool_id)
    if not entry:
        raise HTTPException(404, f"Tool '{tool_id}' not found")
    # 内置工具不可改（此前既漏闸门、又调了不存在的 _save，运行即 500）
    from app.api.deps import ensure_can_touch_builtin
    ensure_can_touch_builtin(entry.get("source"), action="修改")
    tags = req.get("tags", [])
    if not isinstance(tags, list):
        raise HTTPException(400, "tags 必须是数组")
    entry["tags"] = [str(t).strip() for t in tags if str(t).strip()]
    await registry.update(tool_id, {"tags": entry["tags"]})
    return {"status": "ok", "tags": entry["tags"]}


@router.get("/{tool_id}")
async def get_tool(tool_id: str):
    await _materialize_tool(tool_id)
    entry = await registry.get(tool_id)
    if not entry: raise HTTPException(404, f"Tool '{tool_id}' not found")
    # 公共层工具（SB-USER/100/）与私有工具（用户家目录）的内容都要能读到，
    # 否则打开公共示例工具会因只查私有目录而界面空白。
    spec_md, _ = registry.read_def_text(tool_id, ".md")
    code = registry.read_code_text(tool_id)
    demand_md, has_demand = registry.read_def_text(tool_id, "-demand.md")
    reference_code, has_reference = registry.read_def_text(tool_id, "-reference.md")
    return {**entry, "spec_md": spec_md, "code": code, "has_demand": has_demand, "demand_md": demand_md, "has_reference": has_reference, "reference_code": reference_code,
            # source（内置/私有）来自 registry._read 的合并逻辑，
            # 详情页据此区分「内置 / 我的副本 / 我的工具」并决定编辑入口行为
            "source": entry.get("source")}


class SpecOutlineRequest(BaseModel):
    """解析文档结构请求"""
    spec_md: str = ""          # 留空则用该工具已保存的文档
    with_summary: bool = False  # 是否同时生成人话摘要（需调用 LLM）


@router.post("/{tool_id}/spec-outline")
async def get_spec_outline(tool_id: str, req: SpecOutlineRequest):
    """解析工具规范文档，返回节点树 + 可选的人话摘要。

    支撑「分层摘要呈现」与「节点级精化」两个低门槛能力：
    - 节点树让使用者能看到文档结构，而非通读 87 行表格
    - 摘要用非技术语言描述每个节点，便于领域专家判断对错

    with_summary=true 时会调用 LLM 生成各节点摘要（有 token 开销）；
    仅需要结构时传 false。

    tool_id 可以是占位值（如 `_draft_`）表示"尚未注册的新建文档"。
    概览与摘要本身不依赖注册信息——给了 spec_md 就能解析，
    因此新建工具流程同样可用，不必先注册。
    """
    await _materialize_tool(tool_id)
    spec_md = req.spec_md
    is_draft = tool_id in ("", "_draft_", "draft", "@new")
    if not spec_md.strip() and not is_draft:
        spec_md, found = registry.read_def_text(tool_id, ".md")
        if not found:
            raise HTTPException(404, "该工具尚无规范文档")

    if not spec_md.strip():
        raise HTTPException(400, "缺少 spec_md：新建文档请直接传入文档内容")

    outline = parse_markdown_outline(spec_md, tool_id=tool_id)

    # 文档无标题时（罕见），给出明确提示而非返回空树
    if not outline.nodes:
        return {
            **outline.to_dict(),
            "warning": "文档未解析出任何标题，请确认文档使用了 Markdown 标题（## / ###）",
        }

    if req.with_summary:
        key = _summary_key(spec_md)

        # 1) 命中缓存 → 直接复用，毫秒级返回
        cached = _summary_cache_get(key)
        if cached is not None:
            _apply_summaries(outline, cached)
            outline.cached = True
            return outline.to_dict()

        # 2) 正在生成中 → 告知前端轮询，避免并发重复调用模型
        if key in _SUMMARY_PENDING:
            return {**outline.to_dict(), "summarizing": True}

        # 3) 未缓存 → 生成并写入缓存
        _SUMMARY_PENDING.add(key)
        try:
            await _fill_node_summaries(outline)

            # 模型偶尔返回的数组项数不足（尤其长文档），导致部分节点缺失摘要。
            # 对缺失项做一次定向补全 —— 只补缺失的，避免重跑全部（每次约 30 秒）。
            missing = [n for n in outline.nodes if not n.summary]
            if missing and len(missing) < len(outline.nodes):
                await _fill_missing_summaries(outline, missing)

            # 全部为空说明失败，不缓存以免把失败结果固化
            if any(n.summary for n in outline.nodes):
                _summary_cache_put(key, _collect_summaries(outline))
        finally:
            _SUMMARY_PENDING.discard(key)

    return outline.to_dict()


# 正在生成中的文档，避免并发重复调用模型（30 秒/次，重复很浪费）
_SUMMARY_PENDING: set[str] = set()

# ── 摘要缓存 ──────────────────────────────────────────────
# 生成一次摘要需调用推理模型，实测约 30 秒；而同一份文档的摘要是确定的。
# 若不缓存，使用者每次点开概览都要等 30 秒，体验极差。
# 因此按「文档内容哈希」缓存，文档没变就直接复用。
_SUMMARY_CACHE: dict[str, tuple[float, list[str]]] = {}
_SUMMARY_CACHE_TTL = 3600        # 1 小时
_SUMMARY_CACHE_MAX = 64          # 上限，防止无限增长


def _summary_key(md: str) -> str:
    """缓存 key：文档内容的哈希。

    用内容而非 tool_id —— 新建阶段文档尚未落盘、没有稳定 id，
    且同一文档在编辑过程中内容会变，内容哈希天然反映"摘要是否还适用"。
    """
    return hashlib.md5((md or "").encode("utf-8")).hexdigest()


def _summary_cache_get(key: str) -> list[str] | None:
    hit = _SUMMARY_CACHE.get(key)
    if not hit:
        return None
    ts, val = hit
    if _time.time() - ts > _SUMMARY_CACHE_TTL:
        _SUMMARY_CACHE.pop(key, None)
        return None
    return val


def _summary_cache_put(key: str, val: list[str]) -> None:
    # 超限时清掉最旧的一半
    if len(_SUMMARY_CACHE) >= _SUMMARY_CACHE_MAX:
        for k in sorted(_SUMMARY_CACHE, key=lambda k: _SUMMARY_CACHE[k][0])[:_SUMMARY_CACHE_MAX // 2]:
            _SUMMARY_CACHE.pop(k, None)
    _SUMMARY_CACHE[key] = (_time.time(), val)


async def _fill_missing_summaries(outline, missing: list) -> None:
    """为缺失摘要的节点做一次定向补全（原地修改）。

    批量摘要时模型可能返回的数组短于节点数（长文档尤其常见），
    导致部分节点摘要为空。这里只对缺失项重新请求，
    而不是重跑全部——每次调用约 30 秒，重跑代价太高。
    """
    if not missing:
        return

    bullets = "\n".join(
        f"[{i+1}] {n.title}\n{n.content_md[:400]}"
        for i, n in enumerate(missing)
    )
    system_prompt = (
        "你是工具规范文档的解读助手。请用非技术人员能理解的话，"
        "把每个段落概括成一句话（15~40字），避免参数类型、字段名、库名等术语。\n"
        "直接给出结果，不要长篇分析思考。\n"
        "按编号顺序输出JSON字符串数组，只输出JSON。"
    )
    user_prompt = f"""段落：

{bullets}

请按编号顺序输出JSON数组（共 {len(missing)} 项）："""

    try:
        raw = await llm.chat(
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.2,
            max_tokens=8000,
        )
        cleaned = (raw or "").strip()
        for marker in ("```json", "```"):
            if cleaned.startswith(marker):
                cleaned = cleaned[len(marker):].strip()
                if cleaned.rstrip().endswith("```"):
                    cleaned = cleaned.rstrip()[:-3].strip()
                break
        if "[WARNING]" in cleaned:
            return
        data = _json.loads(cleaned)
        if isinstance(data, list):
            for i, n in enumerate(missing):
                if i < len(data) and isinstance(data[i], str) and data[i].strip():
                    n.summary = data[i].strip()
    except Exception:
        # 补全失败不影响已有摘要
        logger.debug("_fill_missing_summaries 捕获异常", exc_info=True)


def _collect_summaries(outline) -> list[str]:
    return [n.summary for n in outline.nodes]


def _apply_summaries(outline, summaries: list[str]) -> None:
    for i, n in enumerate(outline.nodes):
        if i < len(summaries) and isinstance(summaries[i], str):
            n.summary = summaries[i]


async def _fill_node_summaries(outline) -> None:
    """为各节点生成「人话摘要」（原地修改）。

    摘要面向非专业使用者：避免术语，用业务语言描述该段落在决定什么。

    两个关键设计：
    1. **让模型按节点顺序输出数组，而不是输出 id→摘要的对象**。
       节点 id 是系统生成的（如 `h2-gong-neng-gai-shu`），要求模型准确
       复现容易写错，导致所有摘要匹配不上而全部为空。用数组按序对应
       更稳，且输出更短。
    2. **max_tokens 必须给足**。该模型是推理模型，会先输出大量思考 token；
       额度不足时会在思考阶段就截断，返回空且只带一句 WARNING，
       ——这不是异常，静默失败极难排查。

    失败时把原因记到 outline.warning，而非静默吞掉。
    """
    if not outline.nodes:
        return

    # 每个节点只取前 400 字符：上下文越长，推理模型思考越久，越容易截断
    bullets = "\n".join(
        f"[{i+1}] {n.title}\n{n.content_md[:400]}"
        for i, n in enumerate(outline.nodes)
    )

    system_prompt = (
        "你是工具规范文档的解读助手。使用者是各领域的专业人员，不是程序员。\n"
        "请把工具规范文档的每个段落，用**非技术人员能理解的话**概括成一句话。\n\n"
        "要求：\n"
        "1. 避免出现参数类型、字段名、库名等技术术语；说清楚「这段在决定什么」\n"
        "2. 每条约 15~40 字\n"
        "3. 按下面的段落编号顺序，输出一个 JSON 字符串数组，不要输出编号\n"
        "4. 直接给出结果，不要长篇分析思考（实测可显著降低推理耗时）\n"
        "5. 只输出 JSON，不要解释，不要 markdown 代码块"
    )
    user_prompt = f"""文档各段落：

{bullets}

请按编号顺序输出 JSON 数组，例如：["说明这个工具是干什么的", "说明需要你提供哪些信息"]"""

    try:
        raw = await llm.chat(
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.2,
            # 推理模型会先输出大量思考 token，额度必须给足，否则静默返回空
            max_tokens=8000,
        )
        cleaned = (raw or "").strip()

        # 推理模型可能在正文前后留下思考残留或 markdown 围栏
        for marker in ("```json", "```"):
            if cleaned.startswith(marker):
                cleaned = cleaned[len(marker):].strip()
                if cleaned.rstrip().endswith("```"):
                    cleaned = cleaned.rstrip()[:-3].strip()
                break

        # 截断保护：模型若被截断，输出可能不是合法 JSON
        if "[WARNING]" in cleaned:
            outline.warning = "摘要生成被截断（模型思考超长），可重试或关闭摘要"
            return

        data = _json.loads(cleaned)
        if isinstance(data, list):
            for i, n in enumerate(outline.nodes):
                if i < len(data):
                    v = data[i]
                    if isinstance(v, str) and v.strip():
                        n.summary = v.strip()
        elif isinstance(data, dict):
            # 兼容模型仍返回对象的情况：按 id 或标题匹配
            for n in outline.nodes:
                v = data.get(n.id) or data.get(n.title)
                if isinstance(v, str) and v.strip():
                    n.summary = v.strip()
    except Exception as e:
        # 不静默：把原因暴露出来，否则前端只会看到一片空白
        logger.debug("_fill_node_summaries 捕获异常", exc_info=True)
        outline.warning = f"摘要生成失败：{type(e).__name__}: {str(e)[:120]}"


class UpdateTableCellRequest(BaseModel):
    """修改文档表格中的某个单元格（零延迟，不调用 LLM）"""
    node_id: str
    row_index: int                 # 数据行下标（0-based，不含表头）
    column: str                    # 列名（须在表头中存在）
    value: str                     # 新值
    spec_md: str = ""              # 留空则用已保存的文档
    save: bool = False


async def _save_spec_deterministic(tool_id: str, md: str, entry: dict) -> str:
    """落盘规范文档，并确定性重算 param_meta/modes（不调 LLM）。

    update-table-cell / refine-spec-node / refine-spec-node-stream /
    sync-spec-from-code 都改了文档正文，但此前只写 raw_md：registry 里的
    param_meta 仍是旧值，于是「在表格里把默认值从 8 改成 4」保存后，执行
    参数表单里还是 8。编辑表格本身就是一次参数改动，必须同步。

    这里刻意用确定性解析（无 LLM 兜底）：解析不到参数说明改的不是输入
    规范表格，保持原 param_meta 不动，免得把参数语义换掉。
    """
    # 统一 choke point：raw_md 落盘走「命中层就地写」，内置文档仅超级管理员可改
    from app.api.deps import ensure_can_touch_builtin
    ensure_can_touch_builtin((entry or {}).get("source"), action="修改")
    with spec_validation():
        if entry.get("contract") and "contract" not in frontmatter(md):
            md = with_contract(md, entry["contract"])
        updates = spec_updates(md, entry.get("governance"), ToolGovernanceMeta)
    md = updates["raw_md"]
    param_meta, modes = _parse_params_from_spec(md, entry.get("param_meta") or [])
    if param_meta:
        updates["param_meta"] = param_meta
        updates["modes"] = modes
    await registry.update(tool_id, updates)
    return md


@router.post("/{tool_id}/update-table-cell")
async def update_table_cell_api(tool_id: str, req: UpdateTableCellRequest):
    """修改表格中的单个单元格，由系统确定性应用，**不调用 LLM**。

    解决的问题：使用者最常见的修改是"把并发数默认值从 8 改成 4"这类
    **确定性改动**。这类改动走 LLM 有两个问题：
    1. 慢 —— 推理模型思考开销导致每次 ~11 秒
    2. 不精确 —— 模型会顺带改同义词、调语序（业界共识：LLM 重写整段
       是危险的，即使只让它改一个值）

    表格本身是结构化的，可程序化解析 → 改一个单元格 → 重渲染，
    全程毫秒级、100% 精确，只改目标单元格。

    典型场景：
    - 改参数默认值、类型、必填
    - 改输出字段名、说明
    - 改依赖版本

    若需**语义层面**的修改（如"补充说明小于 1 时怎么处理"），
    应改用 refine-spec-node。
    """
    await _materialize_tool(tool_id)
    spec_md = req.spec_md
    is_draft = tool_id in ("", "_draft_", "draft", "@new")
    if not spec_md.strip() and not is_draft:
        spec_md, found = registry.read_def_text(tool_id, ".md")
        if not found:
            raise HTTPException(404, "该工具尚无规范文档")

    if not spec_md.strip():
        raise HTTPException(400, "缺少 spec_md")

    outline = parse_markdown_outline(spec_md, tool_id=tool_id)
    node = outline.get(req.node_id)
    if node is None:
        available = ", ".join(n.id for n in outline.nodes)
        raise HTTPException(404, f"未找到节点 '{req.node_id}'。可用节点：{available}")

    try:
        new_table = update_table_cell(node, req.row_index, req.column, req.value)
    except ValueError as e:
        # 列名不存在、行号越界、节点无表格 —— 都是可预期的用户输入错误
        raise HTTPException(400, str(e))

    new_node_md = replace_table_in_node(node, new_table)
    updated_md = replace_node_content(spec_md, node, new_node_md)
    new_outline = parse_markdown_outline(updated_md, tool_id=tool_id)
    new_outline.version = outline.version + 1

    if req.save and not is_draft:
        entry = await registry.get(tool_id) or {}
        await _save_spec_deterministic(tool_id, updated_md, entry)

    return {
        "node_id": req.node_id,
        "node_md": new_node_md,
        "updated_md": updated_md,
        "outline": new_outline.to_dict(),
        "saved": bool(req.save and not is_draft),
    }


@router.post("/{tool_id}/spec-table")
async def get_spec_table(tool_id: str, req: SpecOutlineRequest):
    """读取某节点内的表格结构，供前端渲染可编辑表单。

    返回表头、各行数据、对齐方式；无表格时返回 has_table=False。
    """
    await _materialize_tool(tool_id)
    spec_md = req.spec_md
    is_draft = tool_id in ("", "_draft_", "draft", "@new")
    if not spec_md.strip() and not is_draft:
        spec_md, found = registry.read_def_text(tool_id, ".md")
        if not found:
            raise HTTPException(404, "该工具尚无规范文档")

    if not spec_md.strip():
        raise HTTPException(400, "缺少 spec_md")

    (req.spec_md or "").strip() and ""  # 占位，保持结构清晰
    outline = parse_markdown_outline(spec_md, tool_id=tool_id)
    # 找第一个含表格的节点（通常是输入规范）
    for n in outline.nodes:
        block = parse_table(n)
        if block is not None:
            return {
                "has_table": True,
                "node_id": n.id,
                "node_title": n.title,
                "header": block.header,
                "rows": block.rows,
                "align": block.align,
            }
    return {"has_table": False}


class RefineSpecNodeRequest(BaseModel):
    """精化单个文档节点"""
    node_id: str
    feedback: str                 # 使用者描述的问题
    spec_md: str = ""             # 完整文档；留空则用已保存的文档
    save: bool = False            # 是否直接写回


@router.post("/{tool_id}/refine-spec-node")
async def refine_spec_node(tool_id: str, req: RefineSpecNodeRequest):
    """只精化文档中的**一个节点**，而非重新生成整篇。

    解决的问题：使用者只想改一处（如"并发数默认改成 4"），
    但当前只能手动编辑或整体重生成——后者Token 消耗高，且可能
    顺带改动使用者没提到的段落。

    Args:
        node_id:  要修改的节点 id（来自 spec-outline）
        feedback: 使用者描述的问题，自然语言
        spec_md:  当前完整文档
        save:     是否直接落盘

    Returns:
        node_md     修改后的该段落
        updated_md  替换后的完整文档
        outline     重建后的节点树
        diff        改前/改后对比
        impact_hint 若改动可能影响其他段落，LLM 会在此说明

    同样支持占位 tool_id（`_draft_`）：新建工具未注册时也能精化，
    只是 save 必须为 False（无注册项可写）。
    """
    await _materialize_tool(tool_id)
    spec_md = req.spec_md
    is_draft = tool_id in ("", "_draft_", "draft", "@new")
    if not spec_md.strip() and not is_draft:
        spec_md, found = registry.read_def_text(tool_id, ".md")
        if not found:
            raise HTTPException(404, "该工具尚无规范文档")

    if not spec_md.strip():
        raise HTTPException(400, "缺少 spec_md：新建文档请直接传入文档内容")

    # 未注册文档不允许落盘
    if is_draft:
        req.save = False

    outline = parse_markdown_outline(spec_md, tool_id=tool_id)
    node = outline.get(req.node_id)
    if node is None:
        available = ", ".join(n.id for n in outline.nodes)
        raise HTTPException(
            404, f"未找到节点 '{req.node_id}'。可用节点：{available}"
        )

    feedback = (req.feedback or "").strip()
    if not feedback:
        raise HTTPException(400, "请说明这个节点有什么问题")

    # ── 分级策略（参照 Claude Code 的 effort 分级哲学）──
    # 实测：fast(精简prompt) 约 11 秒，full(含few-shot+上下文) 约 21 秒。
    # 默认走 fast 追求速度；仅当校验失败（越界/哈希不一致/空返回）
    # 才升级到 full 重试 —— 既快又不牺牲可靠性。
    used_mode = "fast"
    system_prompt, user_prompt, _ = _build_refine_prompt(outline, node, feedback, "fast")

    raw = await llm.chat(
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        # 文档编辑要求确定性：业界实践明确要求 temperature=0
        temperature=0.0,
        max_tokens=4000,
    )

    new_node_md, updated_md, impact_hint, new_outline, err = _postprocess_refined(
        raw, outline, node, spec_md, ""
    )

    # fast 档失败 → 用 full 档（更强的保守性约束）重试一次
    if err:
        used_mode = "full"
        system_prompt, user_prompt, _ = _build_refine_prompt(outline, node, feedback, "full")
        raw = await llm.chat(
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.0,
            max_tokens=4000,
        )
        new_node_md, updated_md, impact_hint, new_outline, err = _postprocess_refined(
            raw, outline, node, spec_md, ""
        )

    if err:
        # 区分"模型没返回内容"（500）与"校验拦截"（422）
        code = 422 if ("阻止替换" in err or "检测到未请求" in err) else 500
        raise HTTPException(code, err)

    if req.save:
        entry = await registry.get(tool_id) or {}
        await _save_spec_deterministic(tool_id, updated_md, entry)

    return {
        "node_id": req.node_id,
        "node_md": new_node_md,
        "updated_md": updated_md,
        "outline": new_outline.to_dict(),
        "diff": {"before": node.content_md, "after": new_node_md},
        "impact_hint": impact_hint,
        "saved": req.save,
        # fast=精简prompt(快) / full=含few-shot+上下文(慢但更保守)
        "mode": used_mode,
    }


def _check_value_consistency(old_md: str, new_md: str) -> str:
    """检测"改了值但说明文字仍引用旧值"的不一致。

    「最小必要改动」策略下，模型严格只改被要求之处，不会顺带同步
    段落内其他位置对同一值的引用。例如把默认值从 8 改成 4 后，
    说明文字里可能还写着"小于1时使用默认值8"。

    这不算错误（使用者可能本就只想改一处），但值得提醒，
    否则文档内部会自相矛盾。

    Returns:
        提醒文本；无不一致则返回空串。
    """
    if not old_md or not new_md or old_md == new_md:
        return ""

    old_lines = old_md.split("\n")
    new_lines = new_md.split("\n")

    hints: list[str] = []

    for i, ol in enumerate(old_lines):
        if i >= len(new_lines):
            break
        nl = new_lines[i]
        if ol == nl:
            continue

        # 只对表格行做检测（规范文档的值引用大多同行）
        if not (ol.strip().startswith("|") and nl.strip().startswith("|")):
            continue

        oc = [c.strip() for c in ol.strip().strip("|").split("|")]
        nc = [c.strip() for c in nl.strip().strip("|").split("|")]
        if len(oc) != len(nc):
            continue

        for j, (a, b) in enumerate(zip(oc, nc)):
            if a == b or not a or not b or len(a) > 16:
                continue
            # 检查同行其他单元格是否仍引用旧值。
            # 典型场景：默认值 8→4，但「说明」列仍写着"小于1时使用默认值8"。
            for k, cell in enumerate(nc):
                if k == j or not cell:
                    continue
                if a in cell:
                    col = oc[k]
                    snippet = col if len(col) <= 12 else col[:12] + "…"
                    hints.append(
                        f"「{a}」已改为「{b}」，但同行「{snippet}」中仍出现「{a}」"
                    )
                    break

    if not hints:
        return ""

    # 去重后最多提示两条，避免刷屏
    seen: set[str] = set()
    uniq = [h for h in hints if not (h in seen or seen.add(h))]
    return "注意：" + "；".join(uniq[:2]) + "，如需同步请再次说明"


def _check_untouched_intact(old_outline, new_outline, modified_id: str) -> list[str]:
    """校验：除被修改的节点外，其余节点内容必须逐字未变。

    业界（受监管行业的 surgical editing 实践）明确要求：
    未被请求修改的部分，改前改后哈希必须一致。

    LLM 重写段落时有"改写欲"，即使只让它改一个值，也可能顺带改同义词、
    调语序。行范围替换本身不会波及其他节点，本校验用于兜住解析/替换
    环节的意外，并让每次改动的范围可审计。

    Returns:
        被意外改动的节点标题列表；全部一致则返回空列表。
    """
    violations: list[str] = []

    old_map = {n.id: n.content_md for n in old_outline.nodes}
    new_map = {n.id: n.content_md for n in new_outline.nodes}

    for nid, old_content in old_map.items():
        if nid == modified_id:
            continue          # 目标节点本来就该变
        new_content = new_map.get(nid)
        # 节点消失（标题被改）也算异常，由调用方决定是否容忍
        if new_content is None:
            violations.append(f"段落缺失({nid})")
            continue
        if new_content != old_content:
            title = next((n.title for n in old_outline.nodes if n.id == nid), nid)
            violations.append(title)

    return violations


def _detect_overflow(new_md: str, outline, node_id: str) -> str | None:
    """检测模型是否越界返回了其他节点的内容。

    若返回片段中出现了其他节点的标题，说明它不只改了目标段落——
    此时拒绝替换，避免污染文档。
    """
    # 目标节点自身的标题允许出现
    target = outline.get(node_id)
    for n in outline.nodes:
        if n.id == node_id:
            continue
        # 用完整标题行匹配，避免误判
        for lvl in range(1, 7):
            if f"{'#' * lvl} {n.title}" in new_md:
                # 排除标题文字恰好是目标标题子串的情况
                if target and n.title not in (target.title or ""):
                    return f"{n.title}（{n.id}）"
                break
    return None


@router.post("/{tool_id}/modify-code")
async def modify_code(tool_id: str, req: "ModifyCodeRequest"):
    """AI 修改工具代码（SSE 流式：delta 逐 token 推送，done 返回清理后的完整代码）。"""
    await _materialize_tool(tool_id)
    entry = await registry.get(tool_id)
    if not entry: raise HTTPException(404, f"Tool '{tool_id}' not found")
    current_code = req.current_code or ""
    if not current_code.strip():
        current_code = registry.read_code_text(tool_id)
    if not req.request.strip():
        raise HTTPException(400, "修改描述不能为空")

    prompt = f"""Modify the following Python tool code according to the user's request.
IMPORTANT: Keep execute(**kwargs)->dict signature and return format. Return ONLY the complete modified code.

Current code:
```python
{current_code}
```

User's request:
{req.request}

Modified code:"""

    async def event_stream():
        try:
            full = ""
            async for kind, token in llm.chat_stream_events(
                messages=[{"role": "user", "content": prompt}],
                temperature=0.3, max_tokens=100000,
            ):
                if kind == "reasoning":
                    yield {"event": "reasoning", "data": _json.dumps({"token": token}, ensure_ascii=False)}
                else:
                    full += token
                    yield {"event": "delta", "data": _json.dumps({"token": token}, ensure_ascii=False)}
            modified_code = builder._clean_code(full)
            # core API 约束线：与保存/注册同规则。audit 只记录，enforce 拒绝返回，
            # 避免用户把「改完就能存」的错觉带到 save-code 再被拒。
            from core.security.review import gate as _review_gate
            _blocks, _ = _review_gate(modified_code, tool_id)
            if _blocks:
                yield {"event": "security_violation", "data": _json.dumps({
                    "violations": [v.to_dict() for v in _blocks],
                    "message": f"生成代码存在 {len(_blocks)} 项安全违规，未返回",
                }, ensure_ascii=False)}
                return
            yield {"event": "done", "data": _json.dumps(
                {"modified_code": modified_code, "original_code": current_code},
                ensure_ascii=False)}
        except Exception as exc:
            logger.debug("event_stream 捕获异常", exc_info=True)
            detail = exc.detail if isinstance(exc, HTTPException) else f"{type(exc).__name__}: {exc}"
            yield {"event": "error", "data": _json.dumps({"detail": detail}, ensure_ascii=False)}

    return EventSourceResponse(event_stream())


@router.post("/{tool_id}/modify-and-debug")
async def modify_and_debug(tool_id: str, req: "ModifyAndDebugRequest"):
    """AI 辅助修改 + 自动调试（SSE 流式）"""
    await _materialize_tool(tool_id)
    from sse_starlette.sse import EventSourceResponse

    from config.settings import get_debug_max_rounds
    from core.resource.builder.tool_builder import (
        _debug_exec_timeout,
        debug_round_limit,
        is_debug_running,
        set_debug_running,
        set_debug_stopped,
    )

    entry = await registry.get(tool_id)
    if not entry:
        raise HTTPException(404, f"Tool '{tool_id}' not found")
    _check_direct_debug(tool_id, entry)
    current_code = req.current_code or ""
    if not current_code.strip():
        current_code = registry.read_code_text(tool_id)
    if not req.request.strip():
        raise HTTPException(400, "修改描述不能为空")

    spec_md = req.spec_md or ""
    test_params = req.test_params or {}
    max_rounds = debug_round_limit(entry, min(50, get_debug_max_rounds()))

    builder = ToolCodeBuilder()
    project_root = str(_Path(__file__).resolve().parent.parent.parent.parent)

    # 调试日志目录（保留 7 天，写入前顺带清理过期文件，避免无限增长）
    _log_dir = _Path(project_root) / "logs" / "modify_debug"
    _log_dir.mkdir(parents=True, exist_ok=True)
    _cutoff = datetime.now().timestamp() - 7 * 86400
    for _old in _log_dir.glob("*.log"):
        try:
            if _old.stat().st_mtime < _cutoff:
                _old.unlink()
        except OSError:
            pass
    _log_file = _log_dir / f"{tool_id}_{int(datetime.now().timestamp())}.log"

    def append_log(text):
        with _log_file.open("a",encoding="utf8") as log:
            log.write(text)

    async def event_generator():
        yield {"event": "debug_start", "data": _json.dumps({"max_rounds": max_rounds, "log_file": str(_log_file)})}

        # 写入初始日志
        await _asyncio.to_thread(
            append_log,
            "=== AI 辅助修改调试日志 ===\n"
            + f"工具ID: {tool_id}\n修改建议: {req.request}\n最大轮次: {max_rounds}\n\n",
        )

        base_prompt = f"""你是一个 Python 代码修改专家。根据用户的修改建议调整工具代码。

## 工具接口约束（必须严格遵守）
- 入口函数签名必须是: def execute(**kwargs) -> dict
- 参数访问使用 kwargs.get("参数名", 默认值)
- 返回值格式: {{"status":"success"|"failed","output_format":"text"|"image"|"table"|"file","message":"结果描述","data":{{}}}}
- 不改变现有参数的名称和类型，不删除现有功能
- 异常处理完善（try/except），失败时返回 status=failed

## 工具规范文档
{spec_md if spec_md else "（无）"}

## 当前代码
```python
{current_code}
```

## 用户修改建议
{req.request}

## 要求
根据修改建议调整代码，保持接口签名和参数不变。**必须进行实质性修改**，不能原样返回当前代码。直接返回完整修改后的 Python 代码，不要任何解释和markdown标记。"""

        code = current_code
        stdout=stderr=""
        for round_num in range(1, max_rounds + 1):
            # 检查停止标志（与 auto-debug 共用同一套状态，
            # POST /auto-debug/stop 即可停止本流）
            if not is_debug_running(tool_id):
                yield {"event": "stopped", "data": _json.dumps({"code": code})}
                return

            yield {"event": "round_start", "data": _json.dumps({"round": round_num})}

            await _asyncio.to_thread(append_log, f"\n{'─'*50}\n[第{round_num}轮]\n{'─'*50}\n")

            # ── 步骤 1：LLM 输出原因分析和修改计划（流式显示在调试日志）──
            analysis_text = ""
            try:
                # 分析用的 prompt：第一轮基于修改建议分析，后续轮次基于错误信息分析
                if round_num == 1:
                    analysis_prompt = f"根据用户的修改建议，简要分析需要如何修改代码（50字内，不要输出代码）：\n修改建议: {req.request}"
                else:
                    analysis_prompt = f"根据执行错误，简要分析失败原因和修复计划（50字内，不要输出代码）：\nstdout: {stdout[:300]}\nstderr: {stderr[:300]}"
                analysis_stream = llm.chat_stream(
                    messages=[{"role": "user", "content": analysis_prompt}],
                    temperature=0.3, max_tokens=300,
                )
                async for token in analysis_stream:
                    analysis_text += token
                    yield {"event": "thinking_stream", "data": _json.dumps({"token": token})}
            except Exception:
                logger.debug("event_generator 捕获异常", exc_info=True)
                yield {"event": "thinking_stream", "data": _json.dumps({"token": "（正在分析...）"})}

            await _asyncio.to_thread(append_log, f"分析: {analysis_text}\n\n")

            # ── 步骤 2：LLM 生成完整代码（只更新代码面板，不显示在日志）──
            try:
                # 不传 timeout：硬编码 60s 对全量重写十几 KB 的工具代码必然超时，
                # 回退到 settings.llm.timeout（LLM_TIMEOUT，默认 1200s）。
                response = await llm.chat(
                    messages=[{"role": "user", "content": base_prompt}],
                    temperature=0.3, max_tokens=100000,
                )
            except Exception as e:
                logger.debug("event_generator 捕获异常", exc_info=True)
                await _asyncio.to_thread(append_log, f"❌ LLM调用失败: {e}\n")
                yield {"event": "error", "data": _json.dumps({"message": f"LLM调用失败: {e}"})}
                return

            await _asyncio.to_thread(append_log, f"LLM返回代码 ({len(response)}字符)\n")

            # 提取代码
            new_code = response
            if "```" in new_code:
                start_marker = "```python" if "```python" in new_code else "```"
                parts = new_code.split(start_marker, 1)
                if len(parts) > 1:
                    after = parts[1]
                    if "```" in after:
                        after = after.split("```", 1)[0]
                    new_code = after
            new_code = new_code.strip()
            lines = new_code.split("\n")
            for i, l in enumerate(lines):
                if l.strip() and (l.startswith(("import ", "def ", "from ", "#", "try:", "if ")) or l.strip() == ""):
                    break
                if i > 5:
                    break
            else:
                i = 0
            new_code = "\n".join(lines[i:]).strip()
            if new_code.endswith("```"):
                new_code = new_code[:-3].strip()

            code = new_code
            yield {"event": "code_updated", "data": _json.dumps({"code": code})}

            await _asyncio.to_thread(append_log, f"代码 ({len(code)}字符)\n")

            # 沙箱执行（超时与工具自动调试同源，读 DEBUG_EXEC_TIMEOUT；
            # 原先硬编码 30 会让「系统设置」里调大的超时对本流程失效）
            try:
                result = await builder.sandbox_execute(
                    code, test_params, tool_id, exec_timeout=_debug_exec_timeout()
                )
                stdout = result.get("stdout", "")
                stderr = result.get("stderr", "")
                exit_code = result.get("exit_code", -1)
                success = exit_code == 0 and not stderr.strip()

                await _asyncio.to_thread(
                    append_log,
                    f"执行: exit_code={exit_code}, success={success}\n"
                    + f"stdout: {stdout[:500]}\nstderr: {stderr[:500]}\n",
                )

                yield {"event": "exec_result", "data": _json.dumps({
                    "stdout": stdout[:1000], "stderr": stderr[:1000], "success": success
                })}

                if result.get("dispatch_state") == "unknown":
                    yield {"event":"error","data":_json.dumps({"message":"执行结果未知，已停止自动调试"})}
                    return

                if success:
                    await _asyncio.to_thread(append_log, f"✅ 调试成功！总轮次: {round_num}\n")
                    yield {"event": "done", "data": _json.dumps({"code": code, "rounds": round_num, "success": True})}
                    return

                # 失败 → 更新 prompt 用于下一轮
                base_prompt = f"""上一轮代码执行失败。

## 错误信息
stdout: {stdout[:500]}
stderr: {stderr[:500]}

## 用户修改建议
{req.request}

## 失败代码
```python
{code}
```

先简要分析失败原因和修复计划（50字内），然后输出完整修复后的 Python 代码。"""

            except Exception as e:
                logger.debug("event_generator 捕获异常", exc_info=True)
                await _asyncio.to_thread(append_log, f"❌ 沙箱执行异常: {e}\n")
                yield {"event": "error", "data": _json.dumps({"message": f"沙箱执行异常: {e}"})}
                return

        await _asyncio.to_thread(append_log, f"⚠ 达到最大轮次 {max_rounds}，调试未通过\n")
        yield {"event": "done", "data": _json.dumps({"code": code, "rounds": max_rounds, "success": False})}

    async def _managed_generator():
        # 注册运行状态，结束时清理；/auto-debug/stop 通过该状态中断本流
        set_debug_running(tool_id)
        try:
            async for ev in event_generator():
                yield ev
        finally:
            set_debug_stopped(tool_id)

    return EventSourceResponse(_managed_generator())


def _build_refine_prompt(outline, node, feedback: str,
                         mode: str = "fast") -> tuple[str, str, str]:
    """构造精化的 system/user prompt（流式与非流式共用，避免两份逻辑漂移）

    Args:
        mode:
          - "fast"：精简 prompt。实测约 11 秒。
          - "full"：含 few-shot 示例与其他节点上下文。实测约 21 秒（**慢 2 倍**）。

    为什么分档（参照 Claude Code 的 effort 分级哲学）：
    实测三档耗时 ——
        A 短prompt+短内容(改代码)   2,394 ms (1.0x)
        B 短prompt+文档段          10,896 ms (4.6x)
        C 完整prompt+文档段        21,295 ms (8.9x)
    few-shot 与其他节点上下文让耗时翻倍，但能提升改动的保守性。
    因此默认用 fast，仅在校验失败时升级到 full 重试 ——
    既快，又不牺牲可靠性。
    """
    heading_prefix = "#" * node.level

    if mode == "fast":
        system_prompt = (
            "你是保守的编辑，不是作者。只改动使用者要求的地方，其余内容原样保留。\n"
            "禁止改同义词、调语序、润色措辞、改动其他单元格。\n"
            "只输出修改后的这一个段落，保留原标题行与层级。不要解释，不要 markdown 代码块。"
        )
        user_prompt = f"""【当前要修改的段落】
{node.content_md}

【使用者反馈】
{feedback}

请输出修改后的这一个段落（标题行必须是 `{heading_prefix} {node.title}`）："""
        return system_prompt, user_prompt, heading_prefix

    context = outline_context_for_prompt(outline, exclude_id=node.id)
    system_prompt = (
        "你是**保守的编辑**，不是作者。修改工具规范文档的一个段落。\n\n"
        "【核心原则：最小必要改动】\n"
        "只改动「使用者反馈」直接要求的那几处，其余文字必须原样保留。\n"
        "禁止的行为：\n"
        "  - 改同义词（如 必须→应当、使用→采用）\n"
        "  - 调整语序或句式\n"
        "  - 补充过渡句、润色措辞\n"
        "  - 修改表格中未提及的单元格\n"
        "  - 调整格式（列宽、空行、标点）\n"
        "即使原文表达不完美，也不要顺手改进 —— 使用者没有要求。\n\n"
        "【坏例子 vs 好例子】\n"
        "反馈：「并发数默认值改成 4」\n"
        "  坏：重写整段说明文字，把「并发线程数」改成「并行处理线程数量」，\n"
        "      并给其他参数也补了说明  ← 改动远超要求\n"
        "  好：只把默认值那一格从 8 改成 4，其余一字不动\n\n"
        "【输出要求】\n"
        "1. 只输出修改后的**这一个段落**，不要输出整篇文档\n"
        "2. 必须保留原标题行，标题文字与层级不变\n"
        "3. 保持原有 Markdown 结构（表格仍是表格，行列数不变）\n"
        "4. 若该改动会影响文档其他段落，末尾另起一行写：\n"
        "   <!-- 影响提示: 说明影响 -->\n"
        "5. 不要输出任何解释，不要 markdown 代码块包裹"
    )
    user_prompt = f"""【文档其他段落】（仅供参考，绝对不要修改它们）
{context}

【当前要修改的段落】
{node.content_md}

【使用者反馈】
{feedback}

请输出修改后的这一个段落（标题行必须是 `{heading_prefix} {node.title}`，仅改动上述反馈要求之处）："""
    return system_prompt, user_prompt, heading_prefix


def _postprocess_refined(
    raw: str, outline, node, spec_md: str, impact_hint: str
) -> tuple[str, str, str, object, str]:
    """对模型返回做清洗、越界检测、一致性提醒，返回
    (new_node_md, updated_md, impact_hint, new_outline, error)

    error 非空表示应阻止替换。
    """
    new_node_md = (raw or "").strip()
    for marker in ("```markdown", "```md", "```"):
        if new_node_md.startswith(marker):
            new_node_md = new_node_md[len(marker):].strip()
            if new_node_md.rstrip().endswith("```"):
                new_node_md = new_node_md.rstrip()[:-3].strip()
            break

    if not new_node_md:
        return "", "", impact_hint, None, "模型未返回有效内容，请重试或换一种描述方式"

    overflow = _detect_overflow(new_node_md, outline, node.id)
    if overflow:
        return "", "", impact_hint, None, (
            f"模型返回的内容包含了其他段落（{overflow}），已阻止替换。"
            f"请缩小描述范围后重试。"
        )

    m = re.search(r"<!--\s*影响提示[:：]\s*(.*?)\s*-->", new_node_md, re.DOTALL)
    if m:
        hint = m.group(1).strip()
        impact_hint = f"{impact_hint}；{hint}" if impact_hint else hint
        new_node_md = re.sub(
            r"<!--\s*影响提示[:：].*?-->", "", new_node_md, flags=re.DOTALL
        ).rstrip()

    updated_md = replace_node_content(spec_md, node, new_node_md)
    new_outline = parse_markdown_outline(updated_md, tool_id=outline.tool_id)
    new_outline.version = outline.version + 1

    violations = _check_untouched_intact(outline, new_outline, node.id)
    if violations:
        return "", "", impact_hint, None, (
            f"检测到未请求的段落被改动：{', '.join(violations[:3])}。"
            f"已阻止替换以保证文档其余部分不受影响，请缩小描述范围后重试。"
        )

    consistency_hint = _check_value_consistency(node.content_md, new_node_md)
    if consistency_hint:
        impact_hint = (
            f"{impact_hint}；{consistency_hint}" if impact_hint else consistency_hint
        )

    return new_node_md, updated_md, impact_hint, new_outline, ""


@router.post("/{tool_id}/refine-spec-node-stream")
async def refine_spec_node_stream(tool_id: str, req: RefineSpecNodeRequest):
    """流式精化单个节点（SSE）。

    与 refine-spec-node 逻辑一致，但边生成边推送，让使用者看到进展。
    实测该模型思考阶段很长（TTFT 可达 10~16 秒），期间界面若无任何反馈
    会被认为"卡住"。流式至少能在生成阶段实时显示内容。

    事件类型：
    - token : 增量文本
    - done  : 完成，data 含完整结果（与 refine-spec-node 响应一致）
    - error : 失败
    """
    await _materialize_tool(tool_id)
    spec_md = req.spec_md
    is_draft = tool_id in ("", "_draft_", "draft", "@new")
    if not spec_md.strip() and not is_draft:
        spec_md, found = registry.read_def_text(tool_id, ".md")
        if not found:
            raise HTTPException(404, "该工具尚无规范文档")

    if not spec_md.strip():
        raise HTTPException(400, "缺少 spec_md：新建文档请直接传入文档内容")
    if is_draft:
        req.save = False

    feedback = (req.feedback or "").strip()
    if not feedback:
        raise HTTPException(400, "请说明这个节点有什么问题")

    outline = parse_markdown_outline(spec_md, tool_id=tool_id)
    node = outline.get(req.node_id)
    if node is None:
        raise HTTPException(404, f"未找到节点 '{req.node_id}'")

    # 默认 fast（约 11 秒）；校验失败才升级 full（约 21 秒）
    used_mode = "fast"
    system_prompt, user_prompt, _ = _build_refine_prompt(outline, node, feedback, "fast")
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]

    async def event_generator():
        nonlocal used_mode
        buf: list[str] = []
        try:
            # 先推送一个 begin 事件，前端可据此显示"模型已开始思考"
            yield {"event": "begin", "data": _json.dumps({"node_id": node.id})}

            async for tok in llm.chat_stream(
                messages=messages, temperature=0.0, max_tokens=4000
            ):
                buf.append(tok)
                yield {"event": "token", "data": _json.dumps({"t": tok}, ensure_ascii=False)}

            raw = "".join(buf)
            new_node_md, updated_md, impact_hint, new_outline, err = _postprocess_refined(
                raw, outline, node, spec_md, ""
            )

            # fast 档校验失败 → 升级 full 档重试一次
            if err:
                used_mode = "full"
                yield {"event": "retry", "data": _json.dumps(
                    {"reason": err[:160], "mode": "full"}, ensure_ascii=False)}
                s2, u2, _ = _build_refine_prompt(outline, node, feedback, "full")
                buf2: list[str] = []
                async for tok in llm.chat_stream(
                    messages=[{"role": "system", "content": s2},
                              {"role": "user", "content": u2}],
                    temperature=0.0, max_tokens=4000
                ):
                    buf2.append(tok)
                    yield {"event": "token", "data": _json.dumps({"t": tok}, ensure_ascii=False)}
                raw = "".join(buf2)
                new_node_md, updated_md, impact_hint, new_outline, err = _postprocess_refined(
                    raw, outline, node, spec_md, ""
                )

            if err:
                yield {"event": "error", "data": _json.dumps({"message": err}, ensure_ascii=False)}
                return

            saved = False
            if req.save and not is_draft:
                entry = await registry.get(tool_id) or {}
                await _save_spec_deterministic(tool_id, updated_md, entry)
                saved = True

            yield {"event": "done", "data": _json.dumps({
                "node_id": req.node_id,
                "node_md": new_node_md,
                "updated_md": updated_md,
                "outline": new_outline.to_dict(),
                "diff": {"before": node.content_md, "after": new_node_md},
                "impact_hint": impact_hint,
                "saved": saved,
            }, ensure_ascii=False)}
        except Exception as e:
            logger.debug("event_generator 捕获异常", exc_info=True)
            yield {"event": "error", "data": _json.dumps(
                {"message": f"精化失败: {str(e)[:300]}"}, ensure_ascii=False)}

    return EventSourceResponse(event_generator())


def _strip_md_fence(text: str) -> str:
    s = (text or "").strip()
    for marker in ("```markdown", "```md", "```"):
        if s.startswith(marker):
            s = s[len(marker):].strip()
            if s.endswith("```"):
                s = s[:-3].strip()
            break
    return s


def _split_frontmatter(md: str) -> tuple[str, str]:
    """拆出文首 YAML frontmatter，返回 (frontmatter, 正文)。"""
    m = re.match(r"^---\s*\n.*?\n---\s*\n", md or "", re.DOTALL)
    if m:
        return m.group(0), md[m.end():]
    return "", md or ""


def _changed_outline_nodes(
    old_md: str, new_md: str, tool_id: str
) -> tuple[list[str], list[str]]:
    old_outline = parse_markdown_outline(old_md, tool_id=tool_id)
    new_outline = parse_markdown_outline(new_md, tool_id=tool_id)
    if old_outline.nodes and not new_outline.nodes:
        raise ValueError("更新后的文档没有可识别的章节结构")
    old_map = {n.id: n.content_md for n in old_outline.nodes}
    new_map = {n.id: n.content_md for n in new_outline.nodes}
    changed = [
        n.title for n in new_outline.nodes
        if n.id not in old_map or old_map[n.id] != n.content_md
    ]
    removed = [n.title for n in old_outline.nodes if n.id not in new_map]
    return changed, removed


async def _postprocess_spec_chat(
    raw: str, old_md: str, tool_id: str
) -> tuple[str, list[str], list[str], str, str]:
    """清洗模型输出并做结构校验。

    返回 (updated_md, changed_nodes, removed_nodes, note, error)；
    error 非空表示不得应用。
    """
    updated = _strip_md_fence(raw)
    note = ""
    m = re.search(r"<!--\s*改动说明[:：]\s*(.*?)\s*-->", updated, re.DOTALL)
    if m:
        note = m.group(1).strip()
        updated = re.sub(
            r"<!--\s*改动说明[:：].*?-->", "", updated, flags=re.DOTALL
        ).strip()
    if not updated:
        return "", [], [], note, "模型未返回文档内容"

    # frontmatter 保护：id/name/version/created 不允许被顺带改掉。
    old_fm, _ = _split_frontmatter(old_md)
    new_fm, new_body = _split_frontmatter(updated)
    if old_fm and new_fm != old_fm:
        updated = old_fm + new_body

    if not await builder.validate_spec({"raw_md": updated}):
        missing = [s for s in _SPEC_REQUIRED_SECTIONS if s not in updated]
        return "", [], [], note, (
            "更新后的文档缺少必需章节：" + "、".join(missing)
        )
    if updated.strip() == old_md.strip():
        return updated, [], [], note, ""

    try:
        changed, removed = _changed_outline_nodes(old_md, updated, tool_id)
    except Exception as exc:
        logger.debug("_postprocess_spec_chat 捕获异常", exc_info=True)
        return "", [], [], note, f"文档结构解析失败：{exc}"
    return updated, changed, removed, note, ""


@router.post("/{tool_id}/refine-spec-chat")
async def refine_spec_chat(tool_id: str, req: RefineSpecChatRequest, request: Request):
    """按对话修改整篇规范文档（SSE）。

    与 refine-spec-node-stream 的分工：节点级精化用于精确改一处；本端点
    用于「整体改成表格输出」「默认值统一改成 4」这类跨段落纠偏。不落盘，
    保存仍由 Step 2 的「保存文档」按钮负责。
    """
    await _materialize_tool(tool_id)
    spec_md = req.spec_md
    is_draft = tool_id in ("", "_draft_", "draft", "@new")
    if not spec_md.strip() and not is_draft:
        spec_md, found = registry.read_def_text(tool_id, ".md")
        if not found:
            raise HTTPException(404, "该工具尚无规范文档")
    if not spec_md.strip():
        raise HTTPException(400, "缺少 spec_md：新建文档请直接传入文档内容")

    history = [
        m for m in req.messages
        if m.role in ("user", "assistant") and m.content.strip()
    ][-12:]
    if not any(m.role == "user" for m in history):
        raise HTTPException(400, "请说明要改哪里")

    def build_messages(strict: bool = False) -> list[dict]:
        lines = [
            f"{'用户' if m.role == 'user' else '助手'}：{m.content.strip()}"
            for m in history
        ]
        user_prompt = (
            f"【当前完整文档】\n{spec_md}\n\n"
            "【本轮修改对话】\n" + "\n".join(lines) + "\n\n"
            "请输出修改后的完整文档："
        )
        if strict:
            user_prompt += (
                "\n\n【上一次输出未通过结构校验】必须保留全部必需章节："
                "功能概述 / 输入规范 / 输出规范 / 依赖环境 / 运行机制，"
                "不得省略或改名。"
            )
        return [
            {"role": "system", "content": SPEC_CHAT_PROMPT},
            {"role": "user", "content": user_prompt},
        ]

    async def event_generator():
        try:
            yield {"event": "begin", "data": _json.dumps({"tool_id": tool_id})}
            buf: list[str] = []
            async with aclosing(llm.chat_stream_events(
                messages=build_messages(), temperature=0.0, max_tokens=20000,
            )) as stream:
                async for kind, token in stream:
                    if await request.is_disconnected():
                        return
                    if kind in ("reasoning", "done"):
                        continue
                    buf.append(token)
                    yield {"event": "delta",
                           "data": _json.dumps({"token": token}, ensure_ascii=False)}

            updated_md, changed, removed, note, err = await _postprocess_spec_chat(
                "".join(buf), spec_md, tool_id)

            # 结构被破坏 → 严格重试一次（静默消费 token，只推 retry 进度）
            if err:
                yield {"event": "retry", "data": _json.dumps(
                    {"reason": err[:200]}, ensure_ascii=False)}
                buf2: list[str] = []
                async with aclosing(llm.chat_stream_events(
                    messages=build_messages(strict=True), temperature=0.0,
                    max_tokens=20000,
                )) as stream2:
                    async for kind, token in stream2:
                        if await request.is_disconnected():
                            return
                        if kind in ("reasoning", "done"):
                            continue
                        buf2.append(token)
                updated_md, changed, removed, note, err = await _postprocess_spec_chat(
                    "".join(buf2), spec_md, tool_id)

            if err:
                yield {"event": "error", "data": _json.dumps(
                    {"message": err}, ensure_ascii=False)}
                return

            yield {"event": "done", "data": _json.dumps({
                "updated_md": updated_md,
                "changed_nodes": changed,
                "removed_nodes": removed,
                "impact_hint": note,
                "note": note,
                "changed": bool(changed or removed),
            }, ensure_ascii=False)}
        except Exception as exc:
            logger.debug("event_generator 捕获异常", exc_info=True)
            yield {"event": "error", "data": _json.dumps(
                {"message": f"文档修改失败: {str(exc)[:300]}"}, ensure_ascii=False)}

    return EventSourceResponse(event_generator())


@router.post("/{tool_id}/save-code")
async def save_code(tool_id: str, req: dict):
    """保存工具代码到文件系统"""
    await _materialize_tool(tool_id)
    entry = await registry.get(tool_id)
    if not entry: raise HTTPException(404, f"Tool '{tool_id}' not found")
    # 就地写回命中的层：内置版本仅超级管理员可改，普通用户先 fork
    from app.api.deps import ensure_can_touch_builtin
    ensure_can_touch_builtin(entry.get("source"), action="修改")
    code = req.get("code", "")
    if not code.strip():
        raise HTTPException(400, "代码不能为空")
    from core.security.trusted_boundary import scan_registered

    scan = scan_registered(code, tool_id, entry.get("governance"), resource_kind="tool")
    if not scan.ok:
        raise HTTPException(400, "静态安全审查未通过：\n" + "\n".join(scan.errors))
    # core API 约束线（review）：按 review_mode 灰度——audit 只记录，enforce 拒绝落盘。
    # 与 /register、/test 同一套规则，避免「测试过得了、保存却写脏」的旁路。
    from core.security.review import gate as _review_gate
    _blocks, _ = _review_gate(code, tool_id)
    if _blocks:
        raise HTTPException(400, "代码安全审查未通过：\n" + "\n".join(
            f"- {v.message}（第 {v.line} 行）" for v in _blocks))
    impl_dir = _impl_write_dir(tool_id)
    impl_dir.mkdir(parents=True, exist_ok=True)
    # 写前快照：把磁盘上的旧代码存成历史版本（内容未变时自动跳过）
    from core.resource.versioning import VersionStore
    from core.user_context import get_current_user_id
    VersionStore(
        impl_dir, "tool.py",
        based_on=str((entry.get("forked_from") or {}).get("builtin_hash") or ""),
    ).snapshot("save-code", get_current_user_id())
    with spec_validation():
        md = spec_text(impl_dir)
        if md is not None and (entry.get("contract") or "contract" in frontmatter(md)):
            await registry.update(tool_id, {"raw_md": md})
    (impl_dir / "tool.py").write_text(code, encoding="utf-8")
    return {"saved": tool_id}


# ── 代码历史版本（V4）────────────────────────────────────────────

def _version_store(tool_id: str):
    """定位工具实现目录对应的版本仓库；实现不存在时 404。"""
    from core.resource.versioning import VersionStore

    impl_dir = registry.find_impl_dir(tool_id)
    if impl_dir is None:
        raise HTTPException(404, f"工具实现不存在: {tool_id}")
    return VersionStore(impl_dir, "tool.py")


def _version_diff(store, code: str, seq: int) -> str:
    """历史版本与当前代码的 unified diff（仅供前端展示）。"""
    import difflib

    current = ""
    try:
        current = store.code_path.read_text(encoding="utf-8")
    except Exception:
        logger.debug("_version_diff 捕获异常", exc_info=True)
    return "".join(difflib.unified_diff(
        current.splitlines(keepends=True),
        code.splitlines(keepends=True),
        fromfile="current", tofile=f"v{int(seq):06d}",
    ))


@router.get("/{tool_id}/business-flow")
async def tool_business_flow(tool_id: str):
    """业务流程图：规范执行流程 + 错误处理 + 代码里的工具/API 调用。"""
    await _materialize_tool(tool_id)
    if not await registry.get(tool_id):
        raise HTTPException(404, f"Tool '{tool_id}' not found")
    from core.resource.business_flow import business_flow_cached

    spec_md, _ = registry.read_def_text(tool_id)
    return business_flow_cached("tool", spec_md or "", registry.read_code_text(tool_id))


@router.get("/{tool_id}/flowchart")
async def tool_flowchart(tool_id: str):
    """代码预览旁的流程图（AST 调用图）；失败时返回 available=False。"""
    await _materialize_tool(tool_id)
    if not await registry.get(tool_id):
        raise HTTPException(404, f"Tool '{tool_id}' not found")
    from core.resource.flowchart import flowchart_for

    return flowchart_for(registry.read_code_text(tool_id))


@router.get("/{tool_id}/versions")
async def list_tool_versions(tool_id: str):
    """列出工具代码的历史版本（按 seq 升序）。"""
    await _materialize_tool(tool_id)
    if not await registry.get(tool_id):
        raise HTTPException(404, f"Tool '{tool_id}' not found")
    return {"versions": _version_store(tool_id).list_versions()}


@router.get("/{tool_id}/versions/{seq}")
async def get_tool_version(tool_id: str, seq: int):
    """读取某个历史版本的代码，并返回与当前代码的 unified diff。"""
    await _materialize_tool(tool_id)
    if not await registry.get(tool_id):
        raise HTTPException(404, f"Tool '{tool_id}' not found")
    store = _version_store(tool_id)
    try:
        code = store.read(seq)
    except FileNotFoundError as e:
        raise HTTPException(404, str(e))
    return {"seq": seq, "code": code, "diff": _version_diff(store, code, seq)}


@router.post("/{tool_id}/versions/{seq}/rollback")
async def rollback_tool_version(tool_id: str, seq: int):
    """回滚到指定版本：先快照当前代码，再写回目标版本。"""
    await _materialize_tool(tool_id)
    entry = await registry.get(tool_id)
    if not entry:
        raise HTTPException(404, f"Tool '{tool_id}' not found")
    from app.api.deps import ensure_can_touch_builtin
    ensure_can_touch_builtin(entry.get("source"), action="回滚")

    store = _version_store(tool_id)
    try:
        code = store.read(seq)
    except FileNotFoundError as e:
        raise HTTPException(404, str(e))

    # 历史代码可能早于当前安全规则：回滚同样过两道闸门（enforce 下拒绝）
    from core.security.trusted_boundary import scan_registered

    scan = scan_registered(code, tool_id, entry.get("governance"), resource_kind="tool")
    if not scan.ok:
        raise HTTPException(400, "历史版本未通过静态安全审查：\n" + "\n".join(scan.errors))
    from core.security.review import gate as _review_gate
    _blocks, _ = _review_gate(code, tool_id)
    if _blocks:
        raise HTTPException(400, "历史版本未通过代码安全审查：\n" + "\n".join(
            f"- {v.message}（第 {v.line} 行）" for v in _blocks))

    from core.user_context import get_current_user_id
    # Read both parts before snapshot pruning can remove the selected version.
    md = store.read_spec(seq)
    store.snapshot("pre-rollback", get_current_user_id())
    if md is not None:
        with spec_validation():
            await registry.update(tool_id, {"raw_md": md})
    store.code_path.write_text(code, encoding="utf-8")
    return {"saved": tool_id, "rolled_back_to": seq}


@router.post("/{tool_id}/versions/{seq}/pin")
async def pin_tool_version(tool_id: str, seq: int, req: dict):
    """标记/取消标记版本；pinned 版本不会被保留策略淘汰。"""
    await _materialize_tool(tool_id)
    entry = await registry.get(tool_id)
    if not entry:
        raise HTTPException(404, f"Tool '{tool_id}' not found")
    # pin 写的是版本 meta.json，与 rollback 一样属于对命中层的写入
    from app.api.deps import ensure_can_touch_builtin
    ensure_can_touch_builtin(entry.get("source"), action="保留版本")
    pinned = bool((req or {}).get("pinned", True))
    if not _version_store(tool_id).pin(seq, pinned):
        raise HTTPException(404, f"版本不存在: {seq}")
    return {"seq": seq, "pinned": pinned}


class SaveSpecRequest(BaseModel):
    """保存工具 MD 规范文档请求"""
    contract: dict | None = None
    governance: ToolGovernancePatch | None = None
    spec_md: str = ""
    # 是否随文档重算 param_meta/modes。
    # 默认 true 保持原行为；只改了说明性段落（不动输入规范表格）时传
    # false，可避免「改一句描述却把参数元数据重算一遍」——确定性解析
    # 拿不到参数时会退到 LLM 提取，等于顺手改了参数语义，不是用户要的。
    resync_params: bool = True


@router.post("/{tool_id}/save-spec")
async def save_spec(tool_id: str, req: SaveSpecRequest):
    """保存规范。空文档只接受显式治理更新，正文与文件保持不变。"""
    await _materialize_tool(tool_id)
    entry = await registry.get(tool_id)
    if not entry:
        raise HTTPException(404, f"Tool '{tool_id}' not found")
    # registry.update 对内置条目会隐式 fork 条目到私有，但 _write_def_text
    # 是就地写 definitions/<id>.md——内置文档仅超级管理员可改，普通用户先 fork
    from app.api.deps import ensure_can_touch_builtin
    ensure_can_touch_builtin(entry.get("source"), action="修改")
    with spec_validation():
        md = req.spec_md
        if not md.strip():
            if req.governance is None and req.contract is None:
                raise HTTPException(400, "文档内容不能为空")
            # Legacy governance-only updates leave disk documents untouched.
            if not entry.get("contract") and req.contract is None:
                updates = spec_updates(entry.get("raw_md"), req.governance, ToolGovernanceMeta,
                                       previous=entry.get("governance"))
                await registry.update(tool_id, updates)
                return {"saved": tool_id}
            md = spec_text(registry._get_impl_dir() / tool_id) or entry.get("raw_md", "")
        md = with_contract(md, req.contract, replace=not req.spec_md.strip())
        updates = spec_updates(md, req.governance, ToolGovernanceMeta,
                               previous=entry.get("governance"))
        if req.resync_params:
            args = (updates["raw_md"], entry.get("param_meta") or [])
            if updates.get("contract"):
                param_meta, modes = _parse_params_from_spec(*args)
            else:
                param_meta, modes = await _parse_params_from_spec_async(*args)
            if param_meta:
                updates["param_meta"] = param_meta
            updates["modes"] = modes
        await registry.update(tool_id, updates)
    return {
        "saved": tool_id,
        "param_meta": updates.get("param_meta", entry.get("param_meta") or []),
        "modes": updates.get("modes", entry.get("modes") or []),
    }


class SaveStep1Request(BaseModel):
    """Step1（需求描述 / 参考代码）保存请求：给了哪个字段就只写哪个文件"""
    demand_md: str | None = None
    reference_code: str | None = None


@router.post("/{tool_id}/save-step1")
async def save_step1(tool_id: str, req: SaveStep1Request):
    """单独保存 Step1 的需求描述与参考代码，不动规范文档、代码与参数。

    此前这两个字段只在注册时落盘（tool_routes 注册分支），编辑器里改了
    只能靠「重新注册」才留得下来——而重新注册会连带覆盖文档与代码。
    这里给出独立落盘通道：写 definitions/<id>-demand.md 与
    definitions/<id>-reference.md，与详情接口读取的文件一致。
    """
    await _materialize_tool(tool_id)
    entry = await registry.get(tool_id)
    if not entry:
        raise HTTPException(404, f"Tool '{tool_id}' not found")
    # 两个文件都按「已存在就地更新」写：内置层仅超级管理员可改
    from app.api.deps import ensure_can_touch_builtin
    ensure_can_touch_builtin(entry.get("source"), action="修改")
    if req.demand_md is None and req.reference_code is None:
        raise HTTPException(400, "demand_md 与 reference_code 至少给一个")

    written: list[str] = []
    if req.demand_md is not None:
        _write_def_text(tool_id, "-demand.md", req.demand_md)
        written.append("demand")
    if req.reference_code is not None:
        _write_def_text(tool_id, "-reference.md", req.reference_code)
        written.append("reference")
    return {"saved": tool_id, "written": written}


# ── 显式 fork（覆盖层，方案 C，2026-11-04）──────────────────────
# 公共工具是系统用户目录（SB-USER/100）的系统资产：默认只读使用，要改先
# 「复制为我的副本」——复制到用户家目录（扁平布局）后才进编辑器。读取已统一
# 私有优先，副本自动生效；「丢弃副本」即恢复公共原样。

@router.get("/{tool_id}/fork-status")
async def get_fork_status(tool_id: str):
    """fork 状态：是否已复制为副本、内置是否存在、上游（内置）是否有更新。"""
    await _materialize_tool(tool_id)
    from core.resource import fork as _fork

    entry = await registry.get(tool_id)
    if not entry:
        raise HTTPException(404, f"Tool '{tool_id}' not found")
    in_builtin = _fork.exists_in_upstream("tools", tool_id)
    owner = _fork.owner_of(entry, "tools", tool_id)
    is_owner = _fork.is_owner(entry, "tools", tool_id)
    # 只有「私有实现目录与上游目录不是同一个物理路径」才算副本。
    # 系统用户（uid=100）两层重合，has_copy 必须为 False。
    has_copy = _fork.has_private_copy("tools", tool_id)
    forked_from = entry.get("forked_from") or {}
    upstream_changed = False
    base_available = False
    if in_builtin and has_copy:
        # 有 fork-base：按文件级三方对比，能区分“上游改了”与“本地改了”；
        # 旧副本没有基准：退回聚合哈希（只知道上游变了，不知道变在哪）。
        try:
            diff = _fork.compare_line("tools", tool_id)
            base_available = bool(diff.get("base_available"))
            upstream_changed = any(f.get("upstream_changed") for f in diff["files"])
        except Exception:
            logger.debug("get_fork_status 捕获异常", exc_info=True)
            up_root = _fork.upstream_root("tools", tool_id)
            if forked_from.get("builtin_hash") and up_root is not None:
                upstream_changed = (
                    _fork.content_hash(up_root, "tools", tool_id)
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


@router.post("/{tool_id}/fork")
async def fork_tool(tool_id: str):
    """把内置工具复制为当前用户的私有副本（已存在则按当前内置重新复制）。"""
    await _materialize_tool(tool_id)
    from core.resource import fork as _fork

    entry = await registry.get(tool_id)
    if not entry:
        raise HTTPException(404, f"Tool '{tool_id}' not found")
    if not _fork.exists_in_upstream("tools", tool_id):
        raise HTTPException(400, "该工具不是公共资源（本就是用户资源，直接编辑即可）")
    if _fork.is_owner(entry, "tools", tool_id):
        raise HTTPException(400, "当前身份已是该工具的所有者，直接编辑即可，无需复制副本")

    with spec_validation():
        patch = _fork.spec_patch("tools", tool_id, root=_fork.upstream_root("tools", tool_id), previous=entry)
        n = _fork.fork_copy("tools", tool_id)
    # fork 基准快照：三方对比（base/upstream/local）的依据。必须放在
    # fork_copy 之后——fork_copy 会清掉旧副本与旧基准。
    _fork.snapshot_fork_base("tools", tool_id)
    # registry 条目落私有并记 fork 血缘；param_meta 等字段原样带走。
    # 用 fork_copy 后「当前上游内容」的哈希做基准——上游比对以此为锚。
    from datetime import datetime as _dt
    await registry.update(tool_id, {
        **patch,
        "forked_from": {
            "forked_at": _dt.now().isoformat(timespec="seconds"),
            "builtin_hash": _fork.content_hash(
                _fork.upstream_root("tools", tool_id), "tools", tool_id),
        }
    })
    return {"forked": tool_id, "files": n}


class ForkSyncRequest(BaseModel):
    """把上游选中的文件同步到私有副本。"""
    files: list[str] = []
    force: bool = False


@router.get("/{tool_id}/fork-diff")
async def tool_fork_diff(tool_id: str):
    """上游 vs 本地副本的三方差异（按文件，含 unified diff）。"""
    await _materialize_tool(tool_id)
    from core.resource import fork as _fork

    entry = await registry.get(tool_id)
    if not entry:
        raise HTTPException(404, f"Tool '{tool_id}' not found")
    if not _fork.has_private_copy("tools", tool_id):
        raise HTTPException(400, "该工具没有私有副本，无法对比")
    try:
        return _fork.compare_line("tools", tool_id)
    except FileNotFoundError as e:
        raise HTTPException(404, str(e))


@router.post("/{tool_id}/fork-base")
async def rebuild_tool_fork_base(tool_id: str):
    """按当前上游重建 fork 基准快照（只写私有根，不覆盖本地文件）。"""
    await _materialize_tool(tool_id)
    from core.resource import fork as _fork

    entry = await registry.get(tool_id)
    if not entry:
        raise HTTPException(404, f"Tool '{tool_id}' not found")
    if not _fork.has_private_copy("tools", tool_id):
        raise HTTPException(400, "该工具没有私有副本，无法重建基准")
    n = _fork.snapshot_fork_base("tools", tool_id)
    return {"files": n, "base_available": n > 0}


@router.post("/{tool_id}/fork-sync")
async def tool_fork_sync(tool_id: str, req: ForkSyncRequest):
    """把上游选中的文件同步到私有副本；本地改动默认受保护。"""
    await _materialize_tool(tool_id)
    from app.api.deps import ensure_can_touch_builtin
    from core.resource import fork as _fork

    entry = await registry.get(tool_id)
    if not entry:
        raise HTTPException(404, f"Tool '{tool_id}' not found")
    if not _fork.has_private_copy("tools", tool_id):
        raise HTTPException(400, "该工具没有私有副本，无法同步")
    ensure_can_touch_builtin(entry.get("source"), action="同步上游")
    if not req.files:
        raise HTTPException(400, "files 不能为空")

    # 同步前先把当前代码存一份，误覆盖也能从历史回滚
    impl_dir = registry.find_impl_dir(tool_id)
    if impl_dir is not None and (impl_dir / "tool.py").is_file():
        from core.resource.versioning import VersionStore
        from core.user_context import get_current_user_id
        VersionStore(impl_dir, "tool.py").snapshot(
            "pre-sync", get_current_user_id())
    try:
        with spec_validation():
            report = _fork.sync_files("tools", tool_id, req.files, force=req.force)
            if any(path.endswith(("/spec.md", f"/definitions/{tool_id}.md"))
                   for path in report["synced"]):
                patch = _fork.spec_patch("tools", tool_id, previous=entry)
                if patch:
                    await registry.update(tool_id, patch)
            return report
    except FileNotFoundError as e:
        raise HTTPException(404, str(e))


@router.delete("/{tool_id}/fork")
async def discard_tool_fork(tool_id: str):
    """丢弃私有副本：删除私有文件与私有条目，恢复为直接使用内置版本。"""
    await _materialize_tool(tool_id)
    from core.resource import fork as _fork

    entry = await registry.get(tool_id)
    if not entry:
        raise HTTPException(404, f"Tool '{tool_id}' not found")
    if not _fork.has_private_copy("tools", tool_id):
        raise HTTPException(
            400, "当前没有私有副本，不能丢弃；系统/公共资源请走删除工具")

    _fork.drop_copy("tools", tool_id)
    # 私有条目必须一并移除，否则 _read 合并仍会以私有优先命中它
    from core.resource.registry.tool_registry import _WRITE_LOCK
    with _WRITE_LOCK:
        data = registry._read_private()
        registry._write([e for e in data if e.get("id") != tool_id])
    return {"discarded": tool_id}


class SyncSpecRequest(BaseModel):
    """代码 → 文档反向同步请求"""
    tool_id: str
    code: str
    original_code: str = ""
    current_spec: str = ""


@router.post("/{tool_id}/sync-spec-from-code")
async def sync_spec_from_code(tool_id: str, req: SyncSpecRequest):
    """依据使用者微调后的代码，反向更新 MD 规范文档。

    打通「文档 → 代码 → 文档」的双向闭环：AI 生成的文档产出代码，
    使用者手工微调代码后，再由 AI 把改动同步回文档，避免文档与代码脱节。
    """
    await _materialize_tool(tool_id)
    entry = await registry.get(tool_id)
    if not entry:
        raise HTTPException(404, f"Tool '{tool_id}' not found")

    code = req.code or ""
    if not code.strip():
        raise HTTPException(400, "代码不能为空")

    current_spec = req.current_spec or ""
    if not current_spec.strip():
        # 无历史文档时退化为「由代码反推文档」，保证接口始终可用
        current_spec = f"# {entry.get('name', tool_id)}\n\n（暂无历史规范文档，以下由代码反推生成）\n"

    # 截断超长代码，避免超出模型上下文；优先保留改动前后的关键片段
    MAX_CHARS = 24000
    def _clip(text: str) -> str:
        if not text:
            return "(空)"
        return text if len(text) <= MAX_CHARS else (
            text[:MAX_CHARS] + f"\n...[内容过长已截断，共 {len(text)} 字符]..."
        )

    system_prompt = (
        "你是 SOTABand 工具规范文档的维护专家。使用者手工修改了一个工具的代码，"
        "请你据此更新该工具的 MD 规范文档。\n\n"
        "【核心原则】\n"
        "1. 只更新受本次代码改动实际影响的段落（通常是：输入规范、输出规范、"
        "依赖环境、运行机制）。\n"
        "2. 未受影响的段落（功能概述、版本历史等）必须原样保留，不要改写。\n"
        "3. 严格保持原文档的 Markdown 结构、标题层级与表格格式。\n"
        "4. 若改动引入了新的输入参数，必须在「输入规范」表格中补充对应行。\n"
        "5. 若改动改变了返回值结构，必须同步「输出规范」表格。\n"
        "6. 只输出更新后的完整 MD 文档，不要任何解释性文字，不要 markdown 代码块包裹。"
    )

    user_prompt = f"""工具名称：{entry.get('name', tool_id)}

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

    # 清理模型可能附带的代码块标记
    cleaned = (updated or "").strip()
    for marker in ("```markdown", "```md", "```"):
        if cleaned.startswith(marker):
            cleaned = cleaned[len(marker):].strip()
            if cleaned.rstrip().endswith("```"):
                cleaned = cleaned.rstrip()[:-3].rstrip()
            break

    if not cleaned:
        raise HTTPException(500, "同步失败：模型未返回有效文档")

    # 落盘：更新 registry 中的 raw_md / param_meta 与 definitions 下的 spec 文件
    cleaned = await _save_spec_deterministic(tool_id, cleaned, entry)

    return {"spec_md": cleaned}


@router.post("/{tool_id}/execute")
async def execute_tool(tool_id: str, req: ExecuteToolRequest):
    await _materialize_tool(tool_id)
    entry = await registry.get(tool_id)
    if not entry: raise HTTPException(404, f"Tool '{tool_id}' not found")

    with spec_validation():
        contract = _ports_contract(entry) if entry.get("contract") is not None else None
        params = contract.tool_params(req.entry_port, req.params) if contract else req.params
    result = await ToolExecutor.execute(tool_id=tool_id, params=params, timeout=None)
    return {"status": "success", "result": _checked_tool_result(contract, params, result)}


@router.get("/search/find")
async def search_tools(q: str = "", tags: str = ""):
    tag_list = [t.strip() for t in tags.split(",") if t.strip()] if tags else None
    results = await discoverer.search(query=q, tags=tag_list)
    return {"tools": results}


@router.delete("/{tool_id}")
async def delete_tool(tool_id: str):
    """删除工具（取消收藏语义：只移除注册条目，不删磁盘文件）。

    按合并视图命中的层删除，公共与个人定制版互不影响：
    - 命中公共层（未 fork）→ **仅系统身份（act-as 令牌）可删**，只移除
      公共 registry 条目，实现保留在系统用户目录，可重新挂回
    - 命中私有（我的副本 / 我创建的工具）→ 只移除私有条目；「我的副本」
      删除后合并视图回落到公共原样，公共条目与文件都不动。
    若工具不存在于任何 registry 则返回 404。
    """
    await _materialize_tool(tool_id)
    entry = await registry.get(tool_id)
    if not entry:
        raise HTTPException(404, f"Tool '{tool_id}' not found")

    # source 是 _read 注入的派生字段：private=个人层命中，system=公共层命中
    scope = "private" if entry.get("source") == "private" else "system"
    from app.api.deps import ensure_can_touch_builtin
    ensure_can_touch_builtin(entry.get("source"), action="删除")
    await registry.unregister(tool_id, scope=scope)
    return {"deleted": tool_id, "scope": scope}


@router.get("/{tool_id}/export")
async def export_tool(tool_id: str):
    """导出工具为 .sotatool.zip 迁移包（内置/私有均可；内置只读打包）。

    统一使用迁移包格式（core.migration.tool_bundle），含依赖清单、文件校验和、
    来源信息，可在其它环境用「导入工具包」直接还原。直接在内存打包并经浏览器
    下载，不写入服务器磁盘。
    """
    await _materialize_tool(tool_id)
    import asyncio

    from fastapi.responses import Response

    from core.migration import tool_bundle

    try:
        raw, file_name, _info = await asyncio.to_thread(
            tool_bundle.build_bundle_bytes, tool_id
        )
    except ValueError as e:
        raise HTTPException(400, str(e))

    return Response(
        content=raw,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{file_name}"',
        },
    )


@router.post("/import")
async def import_tool(file: Annotated[UploadFile, File()], overwrite: bool = Form(False)):
    """导入 .sotatool.zip 迁移包到私有资源根。

    统一走迁移包导入逻辑（core.migration.tool_bundle）：落盘前做静态安全审查，
    同名冲突未带 overwrite → 409（内置同名合法，私有副本遮蔽内置，响应带
    overrode_builtin=true 由 UI 警示）。依赖不自动安装，由 check-deps 懒安装。
    """
    import asyncio

    from core.migration import tool_bundle

    raw_name = _Path(file.filename or "tool.zip").name
    if not raw_name.lower().endswith(".zip"):
        raise HTTPException(400, "请上传 .zip 工具包")
    data = await file.read()

    try:
        result = await asyncio.to_thread(tool_bundle.import_tool, None, data, overwrite)
    except ValueError as e:
        msg = str(e)
        if "已存在" in msg and not overwrite:
            raise HTTPException(409, msg)
        raise HTTPException(400, msg)

    return {
        "imported": result["tool_id"],
        "overwrote": bool(result.get("overwritten")),
        "overrode_builtin": bool(result.get("overrode_builtin")),
        "deps_installed": False,
        "import_warnings": result.get("import_warnings", []),
    }
