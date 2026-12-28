"""治理声明只描述资源。trusted_boundary 的批准记录由发布方独立维护。"""

import logging
import re
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError, model_validator

logger = logging.getLogger(__name__)

Isolation = Literal["stateless_shared", "per_run", "stateful_resident"]


class Governance(BaseModel):
    model_config = ConfigDict(extra="forbid")
    trust_level: Literal["standard", "trusted_boundary"] = "standard"
    # 作者备注。旧版 decision_mode 可能来自默认值，不能据此推断是否调用模型。
    uses_llm: StrictBool | None = None


class AgentGovernanceMeta(Governance):
    lifecycle: Literal["resident", "on_demand"] = "on_demand"
    access_mode: Literal["bus", "http"] = "bus"
    decision_mode: Literal["rule", "llm", "hybrid"] = "rule"
    state_isolation: Isolation = "per_run"
    capabilities_required: list[str] = []
    allowed_http: bool = False


class ToolGovernancePatch(Governance):
    """请求可以只提交部分属性。跨字段限制在合并历史值后执行。"""

    execution_mode: Literal["one_shot", "worker"] = "one_shot"
    concurrency_limit: int = Field(default=1, ge=1, strict=True)
    side_effect: Literal["none", "idempotent", "non_idempotent", "unknown"] = "unknown"
    retry_policy: Literal["never", "before_dispatch"] = "never"
    allowed_callers: list[str] = []
    requires_capabilities: list[str] = []
    max_debug_rounds: int | None = Field(default=None, ge=1, strict=True)


class ToolGovernanceMeta(ToolGovernancePatch):
    @model_validator(mode="after")
    def enforce(self):
        if self.side_effect not in ("none", "idempotent") and self.retry_policy != "never":
            self.retry_policy = "never"
        return self

    @property
    def restricted(self) -> bool:
        return bool(self.allowed_callers) or self.side_effect == "non_idempotent"


_HEADER = re.compile(r"\A---[ \t]*\r?\n(.*?)^---[ \t]*(?:\r?\n|$)", re.MULTILINE | re.DOTALL)
_FIELD = re.compile(r"^governance:[^\n]*(?:\n(?:\r?\n)*[ \t]+[^\n]*)*", re.MULTILINE)


def _render_spec(md, meta):
    """只替换治理段，保留文档其余内容。"""
    line = "governance: " + meta.model_dump_json()
    header = _HEADER.match(md)
    if not header:
        return "---\n" + line + "\n---\n" + md
    body, count = _FIELD.subn(lambda _: line, header[1])
    if not count:
        body += line + "\n"
    return md[: header.start(1)] + body + md[header.end(1) :]


def normalize(resource, model, *, partial=False, previous=None):
    """两处声明都须合法，同时存在时以显式字段为准。"""
    resource = dict(resource)
    md = resource.get("raw_md") or ""
    header = _HEADER.match(md)
    value = resource.pop("governance", None)
    meta = merge_governance(previous, value, model) if value is not None else None
    if header:
        for field in _FIELD.finditer(header[1]):
            data = yaml.safe_load(field[0])
            if not isinstance(data, dict) or "governance" not in data:
                raise ValueError("invalid governance declaration")
            if data["governance"] is not None:
                declared = merge_governance(previous, data["governance"], model)
                if meta is None:
                    meta = declared
    if meta is None:
        if partial:
            return resource
        meta = model()
    elif md:
        resource["raw_md"] = _render_spec(md, meta)
    resource["governance"] = meta.model_dump()
    return resource


def merge_governance(previous, patch, model):
    """按实际提交的键更新，避免旧客户端或精简表单清掉已有权限限制。"""
    if patch is None:
        return previous
    fields = patch.model_dump(exclude_unset=True) if isinstance(patch, BaseModel) else patch
    if previous and isinstance(fields, dict):
        fields = {**previous, **fields}
    return model.model_validate(fields)


def spec_updates(raw_md, governance, model, *, previous=None):
    """编辑正文时用已验证的治理值覆盖旧文档中的声明。"""
    governance = merge_governance(previous, governance, model)
    if governance is None:
        return normalize({"raw_md": raw_md}, model, partial=True)
    meta = model.model_validate(governance)
    updates = {"governance": meta.model_dump()}
    if raw_md is not None:
        updates["raw_md"] = _render_spec(raw_md, meta) if raw_md else ""
    return updates


# 宿主只安装启用方案和部署服务的资源视图。子进程经启动环境取得同一白名单。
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

    release = _release
    onboard = is_onboard_mode()
    if release is not None or onboard:
        scope = release.scope if release is not None else None
        if onboard and scope is None:
            scope = json.loads(os.environ.get("SOTABAND_RESOURCE_SCOPE", "{}"))
        key = "agents" if model is AgentGovernanceMeta else "tools"
        return [
            normalize(e, model) for e in entries if scope is None or e["id"] in scope.get(key, ())
        ]

    # 仅工作台读取历史记录时容错。保持磁盘原样，待用户编辑保存时再写回。
    result = []
    for entry in entries:
        try:
            item = normalize(entry, model)
        except (ValueError, TypeError, yaml.YAMLError) as exc:
            if isinstance(exc, ValidationError):
                error = exc.errors(include_input=False)[0]
                summary = f"{error['loc']}: {error['msg']}"
            else:
                summary = str(exc).split("\n", 1)[0]
            logger.warning(
                "资源 %s 的 governance 无效，工作台使用默认值 (%s: %s)",
                entry.get("id"), type(exc).__name__, summary,
            )
            defaults = model()
            item = {**entry, "governance": defaults.model_dump()}
            if md := entry.get("raw_md"):
                item["raw_md"] = _render_spec(md, defaults) if isinstance(md, str) else ""
        result.append(item)
    return result


def registration(raw_md, explicit, model, previous=None):
    """旧版编辑器未提交治理字段时，保留已有治理约束。"""
    prior = (previous or {}).get("governance")
    data = normalize(
        {"raw_md": raw_md, "governance": explicit}, model, partial=True, previous=prior
    )
    if "governance" not in data and prior and prior != model().model_dump():
        data = normalize({"raw_md": raw_md, "governance": prior}, model)
    return data
