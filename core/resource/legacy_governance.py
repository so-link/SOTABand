"""Read historical resource declarations without granting implicit permissions."""

import json
from pathlib import Path

import yaml
from pydantic import ValidationError

from core.resource.governance import (
    AgentGovernanceMeta,
    ToolGovernanceMeta,
    _render_spec,
    frontmatter,
    normalize,
)


class MigrationRequired(ValueError):
    """The old enforcement mechanism cannot be represented by a current declaration."""


_TOOL_DEFAULTS = {
    "tool_class": "software",
    "risk_level": "R0",
    "requires_authority": False,
    "param_bounds": {},
    "cooldown_ms": 0,
    "rate_limit_per_min": 0,
}


def convert_fields(raw, model):
    if not isinstance(raw, dict):
        raise ValueError("governance 必须是对象")  # noqa: TRY004 - configuration error
    fields = raw.copy()
    defaults = {"boundary_role": "none"} if model is AgentGovernanceMeta else _TOOL_DEFAULTS
    for key, default in defaults.items():
        old = fields.pop(key, default)
        if type(old) is not type(default) or old != default:
            raise MigrationRequired(f"请人工迁移旧治理字段 {key}")
    if model is AgentGovernanceMeta:
        if fields.get("access_mode") == "boundary":
            raise MigrationRequired("请人工迁移旧治理字段 access_mode=boundary")
        if fields.get("state_isolation") == "per_mission":
            fields["state_isolation"] = "per_run"
    elif "retryable" in fields:
        if (
            type(fields.pop("retryable")) is not bool
            or fields.get("retry_policy", "never") != "never"
        ):
            raise MigrationRequired("请人工核对 retryable")
        fields["retry_policy"] = "never"
    model.model_validate(fields)
    return fields


def stored_entry(row, model, documents=()):
    """Check every source before combining explicitly specified fields."""
    merged = {}
    declarations = [row["governance"]] if "governance" in row else []
    for md in (row.get("raw_md"), *documents):
        if not md:
            continue
        if not isinstance(md, str):
            raise ValueError("规范文档必须是字符串")  # noqa: TRY004 - configuration error
        header = frontmatter(md)
        if "governance" in header:
            declarations.append(header["governance"])
        if "contract" in header:
            normalize(
                {**row, "raw_md": "", "contract": header["contract"], "governance": {}}, model
            )
    for raw in declarations:
        fields = convert_fields(raw, model)
        for field, value in fields.items():
            if field in merged and merged[field] != value:
                # Governance-only saves intentionally leave old Markdown untouched.
                # Only these scheduling preferences may use registry precedence.
                if field in {"execution_mode", "lifecycle"} and field in row.get("governance", {}):
                    continue
                raise MigrationRequired(f"治理声明冲突 {field}")
            merged[field] = value
    if not declarations:
        return normalize(row, model)
    entry = {**row, "governance": merged}
    if row.get("raw_md") and "governance" in frontmatter(row["raw_md"]):
        entry["raw_md"] = _render_spec(row["raw_md"], model.model_validate(merged))
    return normalize(entry, model)


def display_meta(row, model):
    """Best-effort editor view only. Never pass this result to an execution gate."""
    fields = {}
    try:
        header = frontmatter(row.get("raw_md") or "")
    except (TypeError, ValueError, yaml.YAMLError):
        header = {}
    for source in (header.get("governance"), row.get("governance")):
        if not isinstance(source, dict):
            continue
        for key, value in source.items():
            if key not in model.model_fields:
                continue
            if key == "state_isolation" and value == "per_mission":
                value = "per_run"
            try:
                model.model_validate({key: value})
            except ValidationError:
                continue
            fields[key] = value
    return model.model_validate(fields)


def protect_legacy_write(row, model, impl_dir):
    """A normal editor save may repair malformed YAML, never retire a known control."""
    kind = "agent" if model is AgentGovernanceMeta else "tool"
    docs = list(spec_documents(impl_dir.parents[2], kind, impl_dir.name))
    declarations = [row.get("governance")]
    for md in (row.get("raw_md"), *docs):
        if isinstance(md, str):
            try:
                declarations.append(frontmatter(md).get("governance"))
            except (ValueError, yaml.YAMLError):
                continue  # allow the existing broken-header repair workflow
    for raw in declarations:
        if isinstance(raw, dict):
            try:
                convert_fields(raw, model)
            except ValidationError:
                continue  # unknown fields may be corrected in the editor
    try:
        previous = stored_entry(row, model, docs)["governance"]
    except MigrationRequired:
        raise
    except (ValueError, yaml.YAMLError):
        # Preserve valid registry fields while repairing malformed Markdown.
        previous = display_meta(row, model).model_dump()
    if previous == row.get("governance") == model().model_dump():
        return None
    return previous


def spec_documents(root: Path, kind, rid):
    base = root / f"{kind}s"
    for path in (base / "implementations" / rid / "spec.md", base / "definitions" / f"{rid}.md"):
        if path.is_file():
            if not path.resolve().is_relative_to(root.resolve()):
                raise ValueError("spec outside release")
            yield path.read_bytes().decode("utf-8-sig")


def execution_entries(kind, entries):
    """Resolve the private-first raw registry once per batch, scoped to this request."""
    from core.resource.paths import resource_roots

    model = AgentGovernanceMeta if kind == "agent" else ToolGovernanceMeta
    selected = {}
    roots = resource_roots()
    for root in roots:
        path = root / f"{kind}s" / "registry.json"
        if not path.is_file():
            continue
        if not path.resolve().is_relative_to(root.resolve()):
            raise ValueError("registry outside resource root")
        rows = json.loads(path.read_bytes())
        if not isinstance(rows, list):
            raise ValueError("资源索引必须是列表")  # noqa: TRY004 - configuration error
        for row in rows:
            if isinstance(row, dict) and isinstance(row.get("id"), str):
                selected.setdefault(row["id"], (root, row))
    for rid, entry in entries.items():
        try:
            if rid in selected:
                root, row = selected[rid]
                result = stored_entry(row, model, spec_documents(root, kind, rid))
            else:
                # A manually installed implementation may only have a spec.md.
                documents = (md for root in roots for md in spec_documents(root, kind, rid))
                result = stored_entry(entry, model, documents)
        except (TypeError, ValueError, OSError, yaml.YAMLError) as exc:
            yield rid, None, f"{kind} {rid} 治理或规范无效，请修复后执行: {exc}"
        else:
            yield rid, model.model_validate(result["governance"]), None


def execution_meta(kind, rid, entry=None):
    rid = (entry or {}).get("id", rid)
    try:
        _, meta, error = next(execution_entries(kind, {rid: entry or {}}))
    except (OSError, ValueError) as exc:
        raise MigrationRequired(f"无法核对 {kind} {rid} 的治理声明") from exc
    if error:
        raise MigrationRequired(error)
    return meta
