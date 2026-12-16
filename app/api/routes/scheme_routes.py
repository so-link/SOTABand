"""研发台的方案目录按身份隔离。草稿可不完整，所有启用途径共用校验。"""

import json
from contextlib import contextmanager

from fastapi import APIRouter, Depends, HTTPException
from filelock import FileLock, Timeout

from app.api.deps import require_login
from config.settings import settings
from core.resource.governance import AgentGovernanceMeta, ToolGovernanceMeta
from core.resource.paths import resource_roots
from core.resource.registry.agent_registry import AgentRegistry
from core.resource.registry.tool_registry import ToolRegistry
from core.scheme.models import TaskScheme
from core.scheme.store import SchemeStore
from core.scheme.validator import SchemeValidator
from core.user_paths import current_uid, user_home

router = APIRouter(dependencies=[Depends(require_login)])


def store():
    directory = user_home() / "schemes"
    if directory.is_symlink():
        raise HTTPException(403, "方案目录不能是符号链接")
    return SchemeStore(directory)


def catalog():
    result = {}
    for path, scheme in store().entries():
        if scheme.scheme_id in result:
            raise HTTPException(409, f"方案 ID 重复 {scheme.scheme_id}")
        result[scheme.scheme_id] = path, scheme
    return result


def lookup(items, sid):
    if sid not in items:
        raise HTTPException(404, "方案不存在")
    return items[sid]


async def validator():
    caps = []
    for root in [*resource_roots(), settings.runtime.release_root]:
        device = root / "device.json"
        if device.is_file() and not device.is_symlink():
            try:
                caps = json.loads(device.read_bytes()).get("capabilities", [])
                if not isinstance(caps, list) or not all(isinstance(v, str) for v in caps):
                    raise ValueError
            except (ValueError, AttributeError, OSError) as exc:
                raise HTTPException(422, "device.json 能力清单无效") from exc
            break
    agents = await AgentRegistry().list_all(current_uid())
    tools = await ToolRegistry().list_all()
    return SchemeValidator(
        {
            r["id"]: AgentGovernanceMeta.model_validate(r["governance"])
            for r in agents
            if r.get("status", "active") == "active"
        },
        {
            r["id"]: ToolGovernanceMeta.model_validate(r["governance"])
            for r in tools
            if r.get("status", "active") == "active"
        },
        caps,
    )


def check(item, items, guard):
    candidate = item.model_copy(update={"enabled": True})
    others = [s for _, s in items.values() if s.enabled and s.scheme_id != item.scheme_id]
    errors = list(guard.issues([*others, candidate]))
    warnings = []
    if not any(
        guard.agents[b.agent_id].boundary_role == "dog_coordinator"
        for b in item.roles.values()
        if b.agent_id in guard.agents
    ):
        warnings.append("未绑定狗端协调边界，单独部署此方案时宿主无法就绪")
    if item.policy_ceiling.max_risk_level > "R1":
        warnings.append("当前板端全局上限 R1，更高风险调用不会放行")
    return {"valid": not errors, "errors": errors, "warnings": warnings}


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
    if item.enabled:
        report = check(item, items, guard)
        if not report["valid"]:
            raise HTTPException(422, report)
    if existing is None and (store().directory / f"{item.scheme_id}.json").exists():
        raise HTTPException(409, "方案文件已存在")
    store().save(item, existing=existing)
    return item


@router.get("")
async def list_schemes():
    items = catalog()
    guard = await validator()
    return {
        "schemes": [
            {
                "scheme_id": s.scheme_id,
                "name": s.name,
                "version": s.version,
                "trigger_types": s.trigger_types,
                "enabled": s.enabled,
                "role_count": len(s.roles),
                "edge_count": len(s.edges),
                "validation": check(s, items, guard),
            }
            for _, s in items.values()
        ],
        "capabilities": sorted(guard.capabilities),
    }


@router.get("/{scheme_id}")
async def get_scheme(scheme_id: str):
    return lookup(catalog(), scheme_id)[1]


@router.post("")
async def create_scheme(item: TaskScheme):
    guard = await validator()
    with editing() as items:
        if item.scheme_id in items:
            raise HTTPException(409, "方案 ID 已存在")
        return persist(item, items, guard)


@router.put("/{scheme_id}")
async def update_scheme(scheme_id: str, item: TaskScheme):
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
async def validate_scheme(scheme_id: str, draft: TaskScheme | None = None):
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
