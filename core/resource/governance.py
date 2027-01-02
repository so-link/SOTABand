"""治理声明只描述资源。trusted_boundary 的批准记录由发布方独立维护。"""

import json
import logging
import re
from contextlib import contextmanager
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError, model_validator

from core.resource.contract import ResourceContract, SpecLoader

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
# Only for repairing a legacy, syntactically broken governance block.
_LEGACY = re.compile(r"^governance:[^\n]*(?:\n(?:\r?\n)*[ \t]+[^\n]*)*", re.MULTILINE)


def frontmatter(md: str) -> dict:
    header = _HEADER.match(md)
    if not header:
        if md.startswith("---") and re.search(r"(?m)^(contract|governance)\s*:", md):
            raise ValueError("governance/contract: frontmatter 缺失结束分隔符")
        return {}
    body = header[1]
    if re.search(r"(?m)^(contract|governance):[^\s]", body):
        raise ValueError("invalid governance or contract declaration")
    try:
        data = yaml.load(body, Loader=SpecLoader)
    except (ValueError, yaml.YAMLError):
        # Old V1 documents sometimes have non-YAML metadata.
        if "governance" in body or "contract" in body:
            raise
        return {}
    if isinstance(data, dict):
        return data
    if "governance" in body or "contract" in body:
        raise ValueError("invalid frontmatter mapping")
    return {}


def _replace_section(md: str, key: str, encoded: str) -> str:
    """Splice one top-level YAML pair. Never dump or reformat sibling nodes."""
    newline = "\r\n" if md.startswith("---\r\n") else "\n"
    line = f"{key}: {encoded}"
    header = _HEADER.match(md)
    if not header:
        frontmatter(md)  # Do not mask a contract with a missing closing delimiter.
        return newline.join(["---", line, "---", md])
    body = header[1]
    try:
        if re.search(r"(?m)^governance:[^\s]", body):
            raise yaml.YAMLError("invalid governance")
        root = yaml.compose(body, Loader=SpecLoader)
    except yaml.YAMLError:
        if key != "governance" or not _LEGACY.search(body):
            raise
        body = _LEGACY.sub(lambda _: line, body)
    else:
        if root is not None and not isinstance(root, yaml.MappingNode):
            raise ValueError("invalid frontmatter mapping")
        for name, value in root.value if root else []:
            if name.value != key:
                continue
            start, end = name.start_mark.index, value.end_mark.index
            if end < start:
                raise ValueError(f"cannot rewrite aliased {key}")
            # Block nodes end at the next key (including its leading comments).
            if isinstance(value, yaml.CollectionNode) and not value.flow_style:
                while (
                    isinstance(value, yaml.CollectionNode) and not value.flow_style and value.value
                ):
                    last = value.value[-1]
                    child = last[1] if isinstance(last, tuple) else last
                    if child.start_mark.index <= value.start_mark.index:
                        raise ValueError(f"cannot rewrite recursive or aliased {key}")
                    value = child
                end = value.end_mark.index
            # A literal or folded scalar includes the terminating line break.
            # Leave a separator in place before the next key or closing delimiter.
            if body[:end].endswith(newline):
                end -= len(newline)
            body = body[:start] + line + body[end:]
            break
        else:
            if root and root.flow_style:
                i = root.end_mark.index - 1
                body = body[:i] + (", " if root.value else "") + f'"{key}": {encoded}' + body[i:]
            else:
                body += line + newline
    return md[: header.start(1)] + body + md[header.end(1) :]


def _render_spec(md, meta):
    return _replace_section(md, "governance", meta.model_dump_json())


def with_contract(md: str, contract: dict | None, *, replace=False) -> str:
    """An explicitly supplied JSON contract is saved in the same Markdown source."""
    if contract is None:
        return md
    declared = frontmatter(md)
    if "contract" in declared:
        old = declared["contract"]
        if isinstance(old, dict) and {"version": 2, **old} == {"version": 2, **contract}:
            return md
        if not replace:
            raise ValueError("contract 与规范文档中的声明不一致")
    return _replace_section(
        md, "contract", json.dumps(contract, ensure_ascii=False, allow_nan=False)
    )


def normalize(resource, model, *, partial=False, previous=None):
    """两处声明都须合法，同时存在时以显式治理字段为准。"""
    resource = dict(resource)
    md = resource.get("raw_md") or ""
    header = frontmatter(md)
    kind = "agent" if model is AgentGovernanceMeta else "tool"
    if "contract" in header or resource.get("contract") is not None:
        role = resource.get("role")
        if header.get("role") == "interactive":
            role = "interactive"
        value = header.get("contract", resource.get("contract"))
        contract = ResourceContract.parse(value, kind, role=role)
        index = contract.model_dump(exclude_unset=True)
        index["version"] = 2
        resource["contract"] = index
        if kind == "agent":
            resource["tools"] = contract.required_tools
        if "contract" not in header and "raw_md" in resource:
            md = resource["raw_md"] = with_contract(md, index)
    value = resource.pop("governance", None)
    meta = merge_governance(previous, value, model) if value is not None else None
    if header.get("governance") is not None:
        declared = merge_governance(previous, header["governance"], model)
        if meta is None:
            meta = declared
    # Replacing the body can overwrite the only copy of the old declaration.
    inherited = meta is None and previous and "raw_md" in resource
    if inherited:
        meta = model.model_validate(previous)
    if meta is None:
        if partial:
            return resource
        meta = model.model_validate(previous or {})
    elif md or inherited:
        resource["raw_md"] = _render_spec(md, meta)
    resource["governance"] = meta.model_dump()
    return resource


def spec_text(impl_dir: Path) -> str | None:
    """Prefer the editor source. Old resources sometimes only have the runtime copy."""
    definition = impl_dir.parent.parent / "definitions" / f"{impl_dir.name}.md"
    for path in (definition, impl_dir / "spec.md"):
        if path.is_file():
            return path.read_bytes().decode("utf8")
    return None


@contextmanager
def synced_spec(impl_dir: Path, entry: dict, updates: dict):
    """Write both Markdown copies under the registry lock. Restore on index failure."""
    if "raw_md" not in updates and updates.get("contract"):
        updates["raw_md"] = with_contract(
            spec_text(impl_dir) or "", updates["contract"], replace=True
        )
    if "raw_md" not in updates:
        if entry.get("contract") and "role" in entry:
            if updates.get("role") == "interactive":
                raise ValueError("interactive Agent 不能声明 V2 contract")
            updates["tools"] = entry["contract"].get("required_tools", [])
        yield
        return
    md = updates["raw_md"]
    content = md.encode("utf8")
    if entry.get("contract") and not updates.get("contract"):
        entry.pop("contract")
        if "tools" in entry:
            entry["tools"] = []
    if updates.get("contract") and entry.get("role") == "interactive":
        raise ValueError("interactive Agent 不能声明 V2 contract")
    definition = impl_dir.parent.parent / "definitions" / f"{impl_dir.name}.md"
    runtime = impl_dir / "spec.md"
    if runtime.is_file() and runtime.read_bytes() != content:
        from core.resource.versioning import VersionStore
        from core.user_context import get_current_user_id

        filename = "agent.py" if impl_dir.parent.parent.name == "agents" else "tool.py"
        VersionStore(impl_dir, filename).snapshot("save-spec", get_current_user_id())
    old = {}
    try:
        for path in (definition, impl_dir / "spec.md"):
            before = path.read_bytes() if path.is_file() else None
            if before != content:
                path.parent.mkdir(parents=True, exist_ok=True)
                old[path] = before
                path.write_bytes(content)
        yield
    except BaseException:
        for path, content in old.items():
            if content is None:
                path.unlink(missing_ok=True)
            else:
                path.write_bytes(content)
        raise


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
    return normalize(updates, model, partial=True)


# 宿主只安装启用方案和部署服务的资源视图。子进程经启动环境取得同一白名单。
_release = None


def set_active_release(release):
    global _release
    _release = release


def active_release():
    return _release


def visible_entries(entries, model):
    import os

    from core.resource.legacy_governance import display_meta, stored_entry
    from core.user_paths import is_onboard_mode

    release = _release
    onboard = is_onboard_mode()
    if release is not None or onboard:
        scope = release.scope if release is not None else None
        if onboard and scope is None:
            scope = json.loads(os.environ.get("SOTABAND_RESOURCE_SCOPE", "{}"))
        key = "agents" if model is AgentGovernanceMeta else "tools"
        return [
            stored_entry(e, model) for e in entries if scope is None or e["id"] in scope.get(key, ())
        ]

    # 仅工作台读取历史记录时容错。保持磁盘原样，待用户编辑保存时再写回。
    result = []
    for entry in entries:
        try:
            item = stored_entry(entry, model)
        except (ValueError, TypeError, yaml.YAMLError) as exc:
            if isinstance(exc, ValidationError):
                error = exc.errors(include_input=False)[0]
                summary = f"{error['loc']}: {error['msg']}"
            else:
                summary = str(exc).split("\n", 1)[0]
            logger.warning(
                "资源 %s 的 governance/contract 无效，工作台降级读取 (%s: %s)",
                entry.get("id"),
                type(exc).__name__,
                summary,
            )
            defaults = display_meta(entry, model)
            item = {**entry, "governance": defaults.model_dump()}
            item.pop("contract", None)
            if md := entry.get("raw_md"):
                try:
                    item["raw_md"] = _render_spec(md, defaults) if isinstance(md, str) else ""
                except (ValueError, yaml.YAMLError):
                    item["raw_md"] = md
        result.append(item)
    return result


def registration(raw_md, explicit, model, previous=None):
    """旧版编辑器未提交治理字段时，保留已有治理约束。"""
    prior = (previous or {}).get("governance")
    return normalize(
        {"raw_md": raw_md, "governance": explicit},
        model,
        partial=True,
        previous=prior if prior != model().model_dump() else None,
    )
