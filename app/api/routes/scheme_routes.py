"""研发台的方案目录按身份隔离。草稿可不完整，所有启用途径共用校验。"""

import hashlib
from contextlib import contextmanager
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException
from filelock import FileLock, Timeout
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, JsonValue, StrictBool

from app.api.deps import current_role, require_login, require_superuser, spec_validation
from config.settings import settings
from core.resource.contract import ResourceContract
from core.resource.governance import frontmatter
from core.runtime.deployment import Deployment, Identifier, load_deployment
from core.runtime.release import valid_release_resource_id
from core.runtime.workbench_manager import workbench_runtime, workbench_validator
from core.scheme.legacy import preserve_policy
from core.scheme.models import AnyScheme, GraphScheme, parse_scheme
from core.scheme.store import SchemeStore
from core.security.trusted_boundary import load_manifests
from core.user_paths import current_uid, user_home

SchemeBody = Annotated[AnyScheme, BeforeValidator(parse_scheme)]

router = APIRouter(dependencies=[Depends(require_login)])


def store():
    directory = user_home() / "schemes"
    if directory.is_symlink():
        raise HTTPException(403, "方案目录不能是符号链接")
    return SchemeStore(directory)


def catalog(problems=None):
    result = {}
    for path, scheme in store().entries(problems=problems if problems is not None else []):
        if scheme.scheme_id in result:
            raise HTTPException(409, f"方案 ID 重复 {scheme.scheme_id}")
        result[scheme.scheme_id] = path, scheme
    return result


def lookup(items, sid):
    if sid not in items:
        raise HTTPException(404, "方案不存在")
    return items[sid]


def current_deployment():
    try:
        return load_deployment(settings.runtime.release_root)
    except (ValueError, OSError) as exc:
        raise HTTPException(422, "部署配置无效") from exc


async def validator(deployment=None):
    deployment = deployment or current_deployment()
    try:
        manifests = load_manifests(settings.runtime.release_root)
    except (ValueError, OSError, TypeError) as exc:
        guard = await workbench_validator(deployment, None)
        guard.approval_notes.append(f"请检查 trusted_boundaries.json: {str(exc).splitlines()[0]}")
        return guard
    return await workbench_validator(deployment, manifests)


def with_history(item, items):
    previous = items.get(item.scheme_id)
    report = getattr(previous[1], "_migration", None) if previous else None
    if report is None or getattr(item, "_migration", None) is report:
        return item
    if isinstance(item, GraphScheme):
        if report.errors:
            raise HTTPException(422, list(report.errors))
        return item
    # A normal GET/PUT round trip cannot acknowledge removal of legacy policy.
    if report.errors and not set(report.roles).issubset(item.roles):
        raise HTTPException(422, list(report.errors))
    incoming = item._migration
    item = item.model_copy()
    item._migration = report
    restored = parse_scheme(preserve_policy(item))
    if incoming and incoming != restored._migration:
        raise HTTPException(422, "旧版策略与存档不一致，请核对后显式迁移")
    return restored


def check(item, items, guard):
    item = with_history(item, items)
    candidate = item.model_copy(update={"enabled": True})
    others = [s for _, s in items.values() if s.enabled and s.scheme_id != item.scheme_id]
    errors = list(guard.issues([*others, candidate]))
    warnings = list(dict.fromkeys(guard.notes(candidate)))
    report = {"valid": not errors, "errors": errors, "warnings": warnings}
    if isinstance(candidate, GraphScheme):
        report["diagnostics"] = [d.model_dump() for d in guard.compiler.diagnostics(candidate)]
    return report


@contextmanager
def editing():
    directory = store().directory
    directory.mkdir(parents=True, exist_ok=True)
    try:
        with FileLock(directory / ".edit.lock", timeout=0):
            yield catalog()
    except Timeout as exc:
        raise HTTPException(409, "方案正在更新，请稍后重试") from exc


def persist(item, items, guard, existing=None):
    item = with_history(item, items)
    if item.enabled:
        report = check(item, items, guard)
        if not report["valid"]:
            raise HTTPException(422, report)
    if existing is None and (store().directory / f"{item.scheme_id}.json").exists():
        raise HTTPException(409, "方案文件已存在")
    keep_legacy = False
    if getattr(item, "_migration", None):
        if guard and not item._migration.errors:
            try:
                item = guard.resolve_legacy(item)
            except ValueError:
                keep_legacy = True
            # Role aliases only apply to legacy V1. Preserve provenance until
            # an operator replaces the tool's caller list with exact agent IDs.
            keep_legacy |= guard.uses_role_alias(item)
        else:
            keep_legacy = True
    store().save(item, existing=existing, keep_legacy=keep_legacy)
    return item


class ServiceDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")
    service_id: Identifier
    agent_id: Identifier
    critical: StrictBool
    allowed_http: StrictBool


class DeploymentDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: str
    capabilities: list[Identifier]
    services: list[ServiceDraft]
    scheme: SchemeBody | None = None


def revision(deployment):
    return hashlib.sha256(deployment.model_dump_json(exclude_unset=True).encode()).hexdigest()


def deployment_view(guard):
    deployment = guard.deployment
    admin = current_role() == "admin"
    return {
        "deployment_id": deployment.deployment_id,
        "revision": revision(deployment) if admin else None,
        "configured": (settings.runtime.release_root / "deployment.json").is_file(),
        "path": str(settings.runtime.release_root / "deployment.json") if admin else None,
        "services": [
            s.model_dump(exclude={"allowed_tools"})
            for s in deployment.services
            if admin or s.agent_id in guard.agents
        ],
    }


@router.post("/deployment/preview", dependencies=[Depends(require_superuser)])
async def preview_deployment(draft: DeploymentDraft):
    """预检并生成部署文件，原有权限由服务器合并，不写发布目录。"""
    base = current_deployment()
    if revision(base) != draft.revision:
        raise HTTPException(409, "部署文件已变化，请刷新方案后重新编辑")
    if len({s.service_id for s in draft.services}) != len(draft.services):
        raise HTTPException(422, "常驻服务 ID 不能重复")
    if len({s.agent_id for s in draft.services}) != len(draft.services):
        raise HTTPException(422, "同一个智能体只能登记一次常驻服务")
    previous = {s.service_id: s for s in base.services}
    removed = previous.keys() - {s.service_id for s in draft.services}
    if any(previous[sid].allowed_tools for sid in removed):
        raise HTTPException(422, "被移除的服务仍有后台工具权限，请先由部署方核对并清理")
    services = []
    for row in draft.services:
        if not valid_release_resource_id(row.agent_id):
            raise HTTPException(422, f"智能体 {row.agent_id} 不能作为板端服务发布")
        old = previous.get(row.service_id)
        if old and old.agent_id != row.agent_id:
            raise HTTPException(422, "已有服务 ID 不能转给其他智能体，请使用新 ID")
        # 编辑可见字段时保留后台工具权限。删除带独立授权的服务需先处理依赖。
        service = old.model_dump(exclude_unset=True) if old else {}
        services.append({**service, **row.model_dump()})
    try:
        deployment = Deployment.model_validate(
            {
                **base.model_dump(exclude_unset=True),
                "services": services,
                "capabilities": draft.capabilities,
            }
        )
    except ValueError as exc:
        raise HTTPException(422, "设备能力重复或被移除的服务仍被授权规则引用") from exc

    guard = await validator(deployment)
    items = catalog()
    schemes = {s.scheme_id: s for _, s in items.values() if s.enabled}
    if draft.scheme:
        schemes[draft.scheme.scheme_id] = with_history(draft.scheme, items).model_copy(
            update={"enabled": True}
        )
    notes = list(guard.service_notes(schemes))
    for scheme in schemes.values():
        notes.extend(f"{scheme.scheme_id} · {note}" for note in guard.notes(scheme))
    return {
        "document": deployment.model_dump(exclude_unset=True),
        "errors": list(guard.issues(schemes.values())),
        "warnings": list(dict.fromkeys(notes)),
    }


@router.get("")
async def list_schemes():
    problems = []
    items = catalog(problems)
    guard = await validator()
    return {
        "schemes": [
            {
                "scheme_id": s.scheme_id,
                "name": s.name,
                "version": s.version,
                "trigger_types": s.trigger_types,
                "enabled": s.enabled,
                **(
                    {
                        "schema_version": 2,
                        "node_count": len(s.nodes),
                        "role_count": sum(n.kind == "agent" for n in s.nodes),
                    }
                    if isinstance(s, GraphScheme)
                    else {"role_count": len(s.roles)}
                ),
                "edge_count": len(s.edges),
                "validation": check(s, items, guard),
            }
            for _, s in items.values()
        ],
        "capabilities": sorted(guard.capabilities),
        **({"warnings": problems} if problems else {}),
        "deployment": deployment_view(guard),
    }


@router.get("/graph/resources")
async def graph_resources():
    guard = await validator()
    compiler = guard.compiler
    items = []
    for kind, index in (("agent", guard.agents), ("tool", guard.tools)):
        for rid in sorted(index):
            try:
                spec = compiler.contract(kind, rid)
            except ValueError:
                continue
            items.append({"id": rid, "kind": kind, "contract": spec.model_dump(exclude_unset=True)})
    return {"resources": items}


@router.get("/{scheme_id}")
async def get_scheme(scheme_id: str):
    return lookup(catalog(), scheme_id)[1]


@router.post("")
async def create_scheme(item: SchemeBody):
    guard = await validator()
    with editing() as items:
        if item.scheme_id in items:
            raise HTTPException(409, "方案 ID 已存在")
        return persist(item, items, guard)


@router.put("/{scheme_id}")
async def update_scheme(scheme_id: str, item: SchemeBody):
    if scheme_id != item.scheme_id:
        raise HTTPException(409, "方案 ID 不可修改")
    guard = await validator()
    with editing() as items:
        path, _ = lookup(items, scheme_id)
        return persist(item, items, guard, path)


@router.delete("/{scheme_id}")
async def delete_scheme(scheme_id: str):
    with editing() as items:
        path, item = lookup(items, scheme_id)
        if item.enabled:
            raise HTTPException(409, "请先停用方案")
        path.unlink()
        return {"ok": True}


@router.post("/{scheme_id}/validate")
async def validate_scheme(scheme_id: str, draft: SchemeBody | None = None):
    items = catalog()
    item = draft or lookup(items, scheme_id)[1]
    if item.scheme_id != scheme_id:
        raise HTTPException(409, "方案 ID 不一致")
    return check(item, items, await validator())


@router.post("/{scheme_id}/enable")
async def enable_scheme(scheme_id: str):
    guard = await validator()
    with editing() as items:
        path, item = lookup(items, scheme_id)
        return persist(item.model_copy(update={"enabled": True}), items, guard, path)


@router.post("/{scheme_id}/disable")
async def disable_scheme(scheme_id: str):
    with editing() as items:
        path, item = lookup(items, scheme_id)
        return persist(item.model_copy(update={"enabled": False}), items, None, path)


class StartBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    payload: dict[str, JsonValue] = Field(default_factory=dict)


class DebugBody(StartBody):
    scheme: GraphScheme | None = None
    mock_tools: dict[str, dict | list[dict]] = Field(default_factory=dict)


async def submit(sid, body):
    options = {}
    if isinstance(body, DebugBody):
        options = {
            "debug": True,
            "scheme": body.scheme.model_dump(mode="json") if body.scheme else None,
            "mock_tools": body.mock_tools,
        }
    try:
        ack = await workbench_runtime.start(current_uid(), sid, body.payload, **options)
    except RuntimeError as exc:
        raise HTTPException(503, str(exc)) from exc
    if ack.get("code") == "INVALID_GRAPH":
        raise HTTPException(422, ack["message"])
    return ack


@router.post("/{scheme_id}/runs")
async def start_run(scheme_id: str, body: StartBody):
    return await submit(scheme_id, body)


@router.post("/{scheme_id}/debug-runs")
async def debug_run(scheme_id: str, body: DebugBody):
    return await submit(scheme_id, body)


class ContractPreview(BaseModel):
    kind: Literal["agent", "tool"]
    spec_md: str


@router.post("/graph/contract")
async def preview_contract(body: ContractPreview):
    with spec_validation():
        header = frontmatter(body.spec_md)
        if "contract" not in header:
            return {"contract": None}
        spec = ResourceContract.parse(header["contract"], body.kind, role=header.get("role"))
        return {"contract": spec.model_dump(exclude_unset=True)}
