"""治理声明只描述资源。trusted_boundary 的批准记录由发布方独立维护。"""

import re
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

Risk = Literal["R0", "R1", "R2", "R3", "SAFE"]
Isolation = Literal["stateless_shared", "per_mission", "stateful_resident"]


class Governance(BaseModel):
    model_config = ConfigDict(extra="forbid")
    trust_level: Literal["standard", "trusted_boundary"] = "standard"


class AgentGovernanceMeta(Governance):
    lifecycle: Literal["resident", "on_demand"] = "on_demand"
    access_mode: Literal["bus", "http", "boundary"] = "bus"
    decision_mode: Literal["rule", "llm", "hybrid"] = "rule"
    state_isolation: Isolation = "per_mission"
    boundary_role: Literal["none", "dog_coordinator", "cloud_gateway", "local_trigger"] = "none"
    capabilities_required: list[str] = []
    allowed_http: bool = False


class ToolGovernanceMeta(Governance):
    tool_class: Literal["software", "heavy_compute", "hardware_exclusive"] = "software"
    risk_level: Risk = "R0"
    allowed_callers: list[str] = []
    retryable: bool = True
    requires_authority: bool = False
    requires_capabilities: list[str] = []
    param_bounds: dict[str, Any] = {}
    cooldown_ms: int = Field(default=0, ge=0)
    rate_limit_per_min: int = Field(default=0, ge=0)

    @property
    def controlled(self):
        return self.tool_class != "software" or self.risk_level != "R0" or self.requires_authority

    @model_validator(mode="after")
    def enforce(self):
        if self.risk_level in {"R1", "R2"}:
            self.requires_authority = True
        elif self.risk_level == "SAFE":
            self.requires_authority = False
        if self.controlled and "retryable" not in self.model_fields_set:
            self.retryable = False
        return self


_HEADER = re.compile(r"\A---[ \t]*\r?\n(.*?)^---[ \t]*(?:\r?\n|$)", re.MULTILINE | re.DOTALL)
_FIELD = re.compile(r"^governance:[^\n]*(?:\n[ \t]+[^\n]*)*", re.MULTILINE)


def normalize(resource, model, *, partial=False):
    """显式字段优先，兼容仅在 Markdown 头部声明的资源，保留旧文档排版。"""
    resource = dict(resource)
    md = resource.get("raw_md") or ""
    header = _HEADER.match(md)
    field = _FIELD.search(header[1]) if header else None
    value = resource.pop("governance", None)
    if value is None and field:
        value = yaml.safe_load(field[0])["governance"]
    if value is None and partial:
        return resource
    meta = model.model_validate(value if value is not None else {})
    resource["governance"] = meta.model_dump()
    if md and value is not None:
        line = "governance: " + meta.model_dump_json()
        if header:
            body = header[1]
            body = _FIELD.sub(lambda _: line, body) if field else body + line + "\n"
            md = md[: header.start(1)] + body + md[header.end(1) :]
        else:
            md = "---\n" + line + "\n---\n" + md
        resource["raw_md"] = md
    return resource


# 宿主只安装已启用方案的视图。子进程经启动环境取得同一白名单。
_release = None


def set_active_release(release):
    global _release
    _release = release


def active_release():
    return _release


def visible_entries(entries, model):
    import json
    import os

    from core.user_paths import is_onboard_mode

    scope = _release.scope if _release else None
    if is_onboard_mode() and scope is None:
        scope = json.loads(os.environ.get("SOTABAND_RESOURCE_SCOPE", "{}"))
    key = "agents" if model is AgentGovernanceMeta else "tools"
    return [normalize(e, model) for e in entries if scope is None or e["id"] in scope.get(key, ())]


def registration(raw_md, explicit, model, previous=None):
    """旧版编辑器未提交治理字段时，保留已有治理约束。"""
    data = normalize({"raw_md": raw_md, "governance": explicit}, model, partial=True)
    if "governance" not in data and previous and previous.get("governance") != model().model_dump():
        data = normalize({"raw_md": raw_md, "governance": previous.get("governance")}, model)
    return data
