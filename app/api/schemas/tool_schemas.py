"""Tool 相关的 Pydantic 模型"""

from pydantic import BaseModel, Field

from core.resource.governance import ToolGovernancePatch


class GenerateToolSpecRequest(BaseModel):
    """自然语言 → MD 工具描述文档"""
    description: str = ""
    reference_code: str = ""  # 用户提供的参考代码


class ClarifyQA(BaseModel):
    """一轮澄清中已确认的问答"""
    question: str = ""
    answer: str = ""
    dimension: str = ""


class ClarifyToolSpecRequest(BaseModel):
    """生成 MD 前的需求澄清：判断描述缺哪些关键信息（支持多轮）"""
    description: str = ""
    reference_code: str = ""
    clarifications: list[ClarifyQA] = Field(default_factory=list)
    round: int = 1


class SpecChatMessage(BaseModel):
    """规范文档对话纠偏中的一条消息（仅 user / assistant）"""
    role: str = "user"
    content: str = ""


class RefineSpecChatRequest(BaseModel):
    """按对话修改整篇 MD 规范文档"""
    spec_md: str = Field(default="", alias="specMd")
    messages: list[SpecChatMessage] = Field(default_factory=list)

    model_config = {"populate_by_name": True}


class GenerateToolCodeRequest(BaseModel):
    """MD → 工具代码 + 测试数据"""
    spec_md: str = Field(alias="specMd")
    tool_id: str = Field(default="custom-tool", alias="toolId")
    tool_name: str = Field(default="Custom Tool", alias="toolName")
    code: str = ""  # 可选：已有代码时跳过 LLM 重新生成

    model_config = {"populate_by_name": True}


class RegisterToolRequest(BaseModel):
    """注册工具"""
    contract: dict | None = None
    governance: ToolGovernancePatch | None = None
    spec_md: str = Field(alias="specMd")
    code: str = ""
    tool_id: str = Field(alias="toolId")
    tool_name: str = Field(default="Custom Tool", alias="toolName")
    version: str = "0.1.0"
    tags: list[str] = Field(default_factory=list)
    test_data: dict = Field(default_factory=dict)
    demand_desc: str = Field(default="", alias="demandDesc")
    reference_code: str = Field(default="", alias="referenceCode")

    model_config = {"populate_by_name": True}


class ModifyCodeRequest(BaseModel):
    """AI 辅助修改代码"""
    current_code: str = Field(default="", alias="currentCode")
    request: str = ""  # 用户的自然语言修改描述

    model_config = {"populate_by_name": True}


class ModifyAndDebugRequest(BaseModel):
    """AI 辅助修改 + 自动调试"""
    current_code: str = Field(default="", alias="current_code")
    request: str = ""  # 用户修改描述
    spec_md: str = Field(default="", alias="spec_md")
    tool_id: str = Field(default="", alias="tool_id")
    test_params: dict = Field(default_factory=dict, alias="test_params")
    modify_history: list[str] = Field(default_factory=list, alias="modify_history")

    model_config = {"populate_by_name": True}


class ExecuteToolRequest(BaseModel):
    """调用工具"""
    entry_port: str | None = None
    params: dict = Field(default_factory=dict)
