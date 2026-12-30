from core.scheme.compiler import GraphCompileError, GraphCompiler
from core.scheme.models import GraphScheme


class SchemeValidator:
    """接收已经定位到实现文件的 Agent / Tool 元数据映射。"""

    def __init__(
        self,
        agents,
        tools,
        capabilities=(),
        services=(),
        *,
        agent_contracts=None,
        tool_contracts=None,
        agent_roles=None,
        resource_errors=None,
        known_agents=None,
    ):
        self.services = {s if isinstance(s, str) else s.service_id for s in services}
        self.service_agents = {s.service_id: s.agent_id for s in services if not isinstance(s, str)}
        self.resource_errors = resource_errors or {}
        self.known_agents = set(agents if known_agents is None else known_agents)
        self.agents = agents
        self.tools = tools
        self.capabilities = set(capabilities)

        self.compiler = GraphCompiler(
            agents,
            tools,
            self.capabilities,
            self.services,
            agent_contracts=agent_contracts,
            tool_contracts=tool_contracts,
            agent_roles=agent_roles,
            resource_errors=self.resource_errors,
        )

    def uses_role_alias(self, scheme):
        return any(
            tid not in self.tools
            or (
                self.tools[tid].allowed_callers
                and b.agent_id not in self.tools[tid].allowed_callers
            )
            for b in scheme.roles.values()
            for tid in b.allowed_tools
        )

    def resolve_legacy(self, scheme):
        """A bound role is already supervised by host._run, including resident roles."""
        if isinstance(scheme, GraphScheme) or not scheme._migration:
            return scheme
        deps = []
        for name in scheme.infra_deps:
            if name not in scheme.roles:
                deps.append(name)
                continue
            aid = scheme.roles[name].agent_id
            if name in self.services and self.service_agents.get(name) != aid:
                raise ValueError(f"旧 V1 基础设施角色与服务同名且身份不明 {name}")
            deps.extend(sid for sid, target in self.service_agents.items() if target == aid)
        return scheme.model_copy(update={"infra_deps": list(dict.fromkeys(deps))})

    def notes(self, scheme):
        if not isinstance(scheme, GraphScheme) and scheme._migration:
            yield from scheme._migration.warnings
        if isinstance(scheme, GraphScheme) and scheme.enabled:
            for d in self.compiler.diagnostics(scheme):
                if d.severity == "warning":
                    yield f"{d.code} {d.message}"

    def validate(self, schemes):
        self.validate_and_compile(schemes)

    def validate_and_compile(self, schemes):
        """Only return plans from a successful validation of the whole release."""
        plans = {}
        errors = list(self.issues(schemes, plans=plans))
        if errors:
            raise ValueError(" / ".join(errors))
        return plans

    def issues(self, schemes, *, plans=None):
        """按方案、角色汇总所有错误，启用与板端加载共用同一套检查。"""
        schemes = list(schemes)
        triggers, ids = set(), set()
        role_agents = {}
        for item in schemes:
            if item.enabled and not isinstance(item, GraphScheme):
                for role, binding in item.roles.items():
                    role_agents.setdefault(role, set()).add(binding.agent_id)
        for s in schemes:
            if not s.enabled:
                continue
            if (
                not all(t.strip() for t in s.trigger_types)
                or len(set(s.trigger_types)) != len(s.trigger_types)
                or (not s.trigger_types and not isinstance(s, GraphScheme))
                or triggers.intersection(s.trigger_types)
                or s.scheme_id in ids
            ):
                yield f"方案或触发类型冲突 {s.scheme_id} {s.trigger_types}"
            triggers.update(s.trigger_types)
            ids.add(s.scheme_id)
            if isinstance(s, GraphScheme):
                try:
                    plan = self.compiler.compile(s)
                except GraphCompileError as exc:
                    for d in exc.diagnostics:
                        if d.severity == "error":
                            yield f"{s.scheme_id} {d.code} {d.message}"
                else:
                    if plans is not None:
                        plans[s.scheme_id] = plan
                continue
            if s._migration:
                yield from s._migration.errors
                try:
                    s = self.resolve_legacy(s)
                except ValueError as exc:
                    yield str(exc)
            if s.entry_role not in s.roles or len({b.agent_id for b in s.roles.values()}) != len(
                s.roles
            ):
                yield f"{s.scheme_id} 入口缺失或同方案重复绑定 agent_id"
            for edge in s.edges:
                if edge.from_role not in s.roles or edge.to_role not in s.roles:
                    yield f"协作边引用未知角色 {edge.from_role} → {edge.to_role}"
                elif not (edge.methods if edge.kind == "rpc" else edge.channels):
                    yield f"协作边缺少方法或频道 {edge.from_role} → {edge.to_role}"
            for role, b in s.roles.items():
                agent = self.agents.get(b.agent_id)
                if not agent:
                    yield self.resource_errors.get(
                        ("agent", b.agent_id), f"缺失 Agent {b.agent_id}"
                    )
                    continue
                required = set(agent.capabilities_required)
                for tid in b.allowed_tools:
                    t = self.tools.get(tid)
                    if not t:
                        yield self.resource_errors.get(("tool", tid), f"缺失 Tool {tid}")
                        continue
                    required.update(t.requires_capabilities)
                    # Only a legacy binding can use an unambiguous role alias.
                    # It never becomes a grant for another scheme, graph or service.
                    alias = (
                        s._migration
                        and role in t.allowed_callers
                        and role not in self.known_agents
                        and role_agents[role] == {b.agent_id}
                    )
                    if t.allowed_callers and b.agent_id not in t.allowed_callers and not alias:
                        yield f"工具调用者未授权 {b.agent_id} / {tid}，请核对 allowed_callers"
                if missing := required - self.capabilities:
                    yield f"{role} ACTION_UNSUPPORTED {sorted(missing)}"
            if missing := set(s.infra_deps) - self.services:
                yield f"缺失部署服务 {sorted(missing)}"
