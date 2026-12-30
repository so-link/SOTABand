"""Git 工作目录加载器。只读取启用方案和已声明服务引用的实现，执行前再次验证内容哈希。"""

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Protocol

from core.resource.contract import ResourceContract
from core.resource.governance import AgentGovernanceMeta, ToolGovernanceMeta, frontmatter
from core.resource.legacy_governance import spec_documents, stored_entry
from core.runtime.access_control import AccessControl
from core.runtime.deployment import Deployment, load_deployment
from core.scheme.graph_models import GraphScheme
from core.scheme.store import SchemeStore, resource_whitelist
from core.scheme.validator import SchemeValidator
from core.security.code_scan import scan_code
from core.security.review import block_violations, review_code
from core.security.trusted_boundary import legacy_notice, load_manifests


def valid_release_resource_id(rid: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z0-9_-]+", rid)) and rid not in {
        "interactive-agent",
        "interactive_agent",
    }


@dataclass(frozen=True)
class Release:
    release_id: str
    root: Path
    schemes: tuple
    agents: MappingProxyType
    tools: MappingProxyType
    hashes: MappingProxyType
    manifests: MappingProxyType
    capabilities: frozenset
    deployment: Deployment
    plans: MappingProxyType = field(default_factory=lambda: MappingProxyType({}), kw_only=True)
    tool_contracts: MappingProxyType = field(
        default_factory=lambda: MappingProxyType({}), kw_only=True
    )

    @property
    def services(self):
        return self.deployment.services

    def api_ids(self, agent_id=None, *, tool=False):
        from core.api.policy import deployment_apis

        return deployment_apis(self.deployment, agent_id, tool=tool)

    def access_control(self, current, run_valid):
        return AccessControl(
            self.deployment,
            self.manifests,
            {k: self.read_code(*k).encode() for k in self.hashes},
            current=current,
            run_valid=run_valid,
            protected_tools={tid for tid, t in self.tools.items() if t.restricted},
        )

    @property
    def allowed_agent_ids(self):
        return frozenset(self.agents)

    @property
    def allowed_tool_ids(self):
        return frozenset(self.tools)

    @property
    def scope(self):
        return {"agents": sorted(self.agents), "tools": sorted(self.tools)}

    def code_path(self, kind, rid):
        path = (self.root / f"{kind}s" / "implementations" / rid / f"{kind}.py").resolve()
        if not path.is_relative_to(self.root) or (kind, rid) not in self.hashes:
            raise PermissionError("resource outside release")
        return path

    def read_code(self, kind, rid):
        data = self.code_path(kind, rid).read_bytes()
        if hashlib.sha256(data).hexdigest() != self.hashes[kind, rid]:
            raise PermissionError(f"SHA-256 mismatch {rid}")
        return data.decode("utf8")


class ReleaseLoader(Protocol):
    def load(self) -> Release: ...


class LocalWorkspaceReleaseLoader:
    def __init__(self, root, scheme_dir=None):
        self.root = Path(root).resolve()
        self.store = SchemeStore(scheme_dir or self.root / "schemes")

    def load(self):
        schemes = tuple(s for s in self.store.load() if s.enabled)
        deployment = load_deployment(self.root)
        services = deployment.services
        agents, _ = resource_whitelist(schemes, services)
        contracts = {"agent": {}, "tool": {}}
        roles = {}
        known_agents = set()
        manifests = load_manifests(self.root)
        capabilities = frozenset(deployment.capabilities)
        hashes = {}
        content = {
            "deployment": deployment.model_dump(exclude_unset=True),
        }

        def read(kind, allowed, model):
            directory = self.root / f"{kind}s"
            result = {}
            if not allowed:
                return result
            registry = directory / "registry.json"
            if not registry.resolve().is_relative_to(self.root) or not registry.is_file():
                raise ValueError(f"缺失或越界 {kind} registry")
            rows = json.loads(registry.read_bytes())
            for row in rows:
                rid = row.get("id")
                if kind == "agent":
                    known_agents.add(rid)
                if rid not in allowed or row.get("status", "active") != "active":
                    continue
                if rid in result or not valid_release_resource_id(rid):
                    raise ValueError(f"invalid or duplicate resource {rid}")
                folder = directory / "implementations" / rid
                path = folder / f"{kind}.py"
                if not path.resolve().is_relative_to(self.root) or not path.is_file():
                    raise ValueError(f"缺失或越界 {rid}")
                docs = list(spec_documents(self.root, kind, rid))
                # Validate embedded sources even when the runtime spec takes precedence.
                embedded = stored_entry(row, model, docs)
                if docs:
                    row = {**row, "raw_md": docs[0].replace("\r\n", "\n").replace("\r", "\n")}
                    normalized = stored_entry({**row, "governance": embedded["governance"]}, model)
                else:
                    normalized = embedded
                meta = model.model_validate(normalized["governance"])
                if kind == "agent":
                    roles[rid] = frontmatter(row.get("raw_md") or "").get("role") or row.get(
                        "role", "task"
                    )
                if normalized.get("contract") is not None:
                    if kind == "agent" and roles[rid] not in ("task", "web-service"):
                        raise ValueError(f"{rid}: 非法图节点角色 {roles[rid]}")
                    spec_contract = ResourceContract.parse(
                        normalized["contract"], kind, role=roles.get(rid)
                    )
                    if row.get("contract") is not None and (
                        ResourceContract.parse(row["contract"], kind, role=roles.get(rid))
                        != spec_contract
                    ):
                        raise ValueError(f"{rid}: registry 与 spec.md 的 contract 不一致")
                    contracts[kind][rid] = spec_contract
                data = path.read_bytes()
                code = data.decode("utf8")
                if rid in manifests:
                    raise ValueError(legacy_notice(list(manifests).index(rid) + 1, rid))
                manifest = manifests.get((kind, rid))
                scan = scan_code(
                    code,
                    resource_kind=kind,
                    resource_id=rid,
                    trust_level=meta.trust_level,
                    manifest=manifest,
                )
                violations = block_violations(review_code(code, strip_template=False))
                if not scan.ok or violations:
                    raise PermissionError(f"{rid}: {scan.errors} {violations}")
                hashes[kind, rid] = hashlib.sha256(data).hexdigest()
                content[f"{kind}:{rid}"] = [
                    row,
                    # 未填写的新备注不改变既有发布的内容摘要。
                    meta.model_dump(exclude={"uses_llm"} if meta.uses_llm is None else set()),
                    hashes[kind, rid],
                    manifest.model_dump() if manifest else None,
                ]
                result[rid] = meta
            return result

        agent_meta = read("agent", agents, AgentGovernanceMeta)
        _, tools = resource_whitelist(
            schemes,
            services,
            agent_tools={aid: c.required_tools for aid, c in contracts["agent"].items()},
        )
        tool_meta = read("tool", tools, ToolGovernanceMeta)
        validator = SchemeValidator(
            agent_meta,
            tool_meta,
            capabilities,
            services,
            agent_roles=roles,
            known_agents=known_agents,
            agent_contracts=contracts["agent"],
            tool_contracts=contracts["tool"],
        )
        plans = validator.validate_and_compile(schemes)
        schemes = tuple(validator.resolve_legacy(s) for s in schemes)
        content["schemes"] = [s.model_dump() for s in schemes]
        legacy_agents = {
            b.agent_id for s in schemes if not isinstance(s, GraphScheme) for b in s.roles.values()
        }
        by_agent = {s.agent_id: s for s in services}
        if len(by_agent) != len(services):
            raise ValueError("duplicate service implementation")
        for aid, agent in agent_meta.items():
            if set(agent.capabilities_required) - capabilities:
                raise ValueError("missing agent capability")
            service = by_agent.get(aid)
            if agent.lifecycle == "resident" and not service:
                raise ValueError("missing service declaration")
            # An on-demand graph-only instance never binds an HTTP listener.
            if not service and aid not in legacy_agents:
                continue
            if (
                agent.access_mode == "http" and not agent.allowed_http
            ) or agent.allowed_http != bool(service and service.allowed_http):
                raise PermissionError("HTTP approval mismatch")
        for service in services:
            for tid in service.allowed_tools:
                meta = tool_meta.get(tid)
                if not meta or set(meta.requires_capabilities) - capabilities:
                    raise ValueError("missing service tool or capability")
                if meta.allowed_callers and service.agent_id not in meta.allowed_callers:
                    raise PermissionError("service caller denied")
        for grant in deployment.runtime_permissions:
            if set(grant.schemes) - {s.scheme_id for s in schemes}:
                raise ValueError("missing permission target")
        for acl in deployment.tool_acl:
            if any(
                sid not in plans or acl.tool_id not in plans[sid].required_tools
                for sid in acl.allowed_schemes
            ):
                raise PermissionError("missing scheme tool binding")
            for sid in acl.allowed_services:
                service = next(s for s in services if s.service_id == sid)
                if acl.scope == "service":
                    bound = acl.tool_id in service.allowed_tools
                else:
                    bound = any(
                        b.agent_id == service.agent_id and acl.tool_id in b.allowed_tools
                        for scheme in schemes
                        if not isinstance(scheme, GraphScheme)
                        for b in scheme.roles.values()
                    ) or any(
                        plan.agent_nodes[nid] == service.agent_id
                        and acl.tool_id in plan.contracts[nid].required_tools
                        for plan in plans.values()
                        for nid in plan.resident_nodes
                    )
                if not bound:
                    raise PermissionError("missing tool binding")
        acls = {acl.tool_id: acl for acl in deployment.tool_acl}
        for scheme in schemes:
            if isinstance(scheme, GraphScheme):
                plan = plans[scheme.scheme_id]
                for tid in plan.tool_nodes.values():
                    if tid in acls and not acls[tid].permits_run(scheme_id=scheme.scheme_id):
                        raise PermissionError(f"tool ACL denied {scheme.scheme_id}/{tid}")
                for nid, aid in plan.agent_nodes.items():
                    service = by_agent.get(aid) if nid in plan.resident_nodes else None
                    for tid in plan.contracts[nid].required_tools:
                        if tid in acls and not acls[tid].permits_run(
                            service_id=service.service_id if service else None,
                            scheme_id=scheme.scheme_id,
                        ):
                            raise PermissionError(f"tool ACL denied {scheme.scheme_id}/{nid}/{tid}")
                continue
            for binding in scheme.roles.values():
                for acl in deployment.tool_acl:
                    if acl.tool_id in binding.allowed_tools:
                        service = by_agent.get(binding.agent_id)
                        if (
                            acl.scope != "run"
                            or not service
                            or service.service_id not in acl.allowed_services
                        ):
                            raise PermissionError("tool ACL denied")

        release_id = hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()
        release = Release(
            release_id,
            self.root,
            schemes,
            MappingProxyType(agent_meta),
            MappingProxyType(tool_meta),
            MappingProxyType(hashes),
            MappingProxyType({k: v for k, v in manifests.items() if k in hashes}),
            capabilities,
            deployment,
            plans=MappingProxyType(plans),
            tool_contracts=MappingProxyType(contracts["tool"]),
        )
        release.access_control(lambda _: False, lambda _: False)
        release.api_ids()
        return release
