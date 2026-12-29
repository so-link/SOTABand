"""工作台的部署预检只读元数据，不执行代码，不替代发布加载时的签审和鉴权。"""

from core.scheme.models import GraphScheme
from core.scheme.validator import SchemeValidator


class WorkbenchValidator(SchemeValidator):
    def __init__(self, agents, tools, deployment, web_agents, manifests, **catalog):
        super().__init__(agents, tools, deployment.capabilities, deployment.services, **catalog)
        self.deployment = deployment
        self.web_agents = web_agents
        self.by_agent = {s.agent_id: s for s in deployment.services}
        self.acls = {a.tool_id: a for a in deployment.tool_acl}
        self.manifests = manifests or {}
        self.invalid_manifests = manifests is None

    def _permissions(self, kind, rid):
        manifest = self.manifests.get((kind, rid))
        return manifest.approved_permissions if manifest else ()

    def agent_notes(self, aid, *, graph=False):
        agent = self.agents.get(aid)
        if not agent:
            return
        service = self.by_agent.get(aid)
        if agent.lifecycle == "resident" and not service:
            yield f"{aid} 要求常驻，请在部署配置中登记服务"
        if agent.trust_level == "trusted_boundary" and ("agent", aid) not in self.manifests:
            yield f"{aid} 缺少受信任代码的签审记录"
        if graph and not service and agent.lifecycle == "on_demand":
            return  # Graph-only processes never open an HTTP listener.
        if (aid in self.web_agents or agent.access_mode == "http") and not agent.allowed_http:
            yield f"{aid} 会启动 HTTP 接口，请先在智能体中声明 HTTP 服务需求"
        if agent.allowed_http != bool(service and service.allowed_http):
            yield f"{aid} 的 HTTP 需求和部署服务许可不一致"
        if service and service.allowed_http:
            if "http" not in self._permissions("agent", aid):
                yield f"{aid} 缺少 HTTP 服务签审授权"
            yield f"{aid} 部署时还需开启板端 SOTABAND_ALLOW_AGENT_HTTP"

    def tool_notes(self, aid, tid, scope, scheme_id=None):
        tool = self.tools.get(tid)
        if not tool:
            return
        if tool.trust_level == "trusted_boundary" and ("tool", tid) not in self.manifests:
            yield f"工具 {tid} 缺少受信任代码的签审记录"
        acl = self.acls.get(tid)
        service = self.by_agent.get(aid)
        approved = "restricted" in self._permissions("tool", tid)
        caller_approved = f"tool:{tid}" in self._permissions("agent", aid)
        if not acl:
            if tool.restricted or approved or caller_approved:
                yield f"受限工具 {tid} 缺少部署授权规则（tool_acl），仅勾选工具无法授权"
            return
        if scheme_id and acl.permits_run(scheme_id=scheme_id):
            if not approved:
                yield f"工具 {tid} 缺少 restricted 签审记录"
            return
        if acl.scope != scope or not service or service.service_id not in acl.allowed_services:
            yield f"{aid} 没有在当前范围使用 {tid} 的服务授权"
        if not approved or not caller_approved:
            yield f"请核对工具 {tid} 和调用者 {aid} 的双向签审授权"

    def _bindings(self, scheme):
        if isinstance(scheme, GraphScheme):
            for node in scheme.nodes:
                if node.kind != "agent":
                    continue
                try:
                    contract = self.compiler.contract("agent", node.agent_id)
                except ValueError:
                    continue  # The compiler reports the invalid binding in issues().
                yield node.label, node.agent_id, contract.required_tools
        else:
            for role, binding in scheme.roles.items():
                yield role, binding.agent_id, binding.allowed_tools

    def notes(self, scheme):
        yield from super().notes(scheme)
        if self.invalid_manifests:
            yield "无法读取签审清单，发布前请检查 trusted_boundaries.json"
        if isinstance(scheme, GraphScheme):
            for node in scheme.nodes:
                if node.kind == "tool":
                    meta = self.tools.get(node.tool_id)
                    acl = self.acls.get(node.tool_id)
                    if (meta and meta.restricted) or acl:
                        if not acl or not acl.permits_run(scheme_id=scheme.scheme_id):
                            yield f"{node.label} · 独立受限工具 {node.tool_id} 部署时请核对 tool_acl"
                        elif "restricted" not in self._permissions("tool", node.tool_id):
                            yield f"{node.label} · 工具 {node.tool_id} 缺少 restricted 签审记录"
                    if (
                        meta
                        and meta.trust_level == "trusted_boundary"
                        and ("tool", node.tool_id) not in self.manifests
                    ):
                        yield f"{node.label} · 工具 {node.tool_id} 缺少受信任代码的签审记录"
        for role, agent_id, tools in self._bindings(scheme):
            for note in self.agent_notes(agent_id, graph=isinstance(scheme, GraphScheme)):
                yield f"{role} · {note}"
            for tid in tools:
                for note in self.tool_notes(
                    agent_id,
                    tid,
                    "run",
                    scheme.scheme_id if isinstance(scheme, GraphScheme) else None,
                ):
                    yield f"{role} · {note}"

    def service_notes(self, schemes):
        if self.invalid_manifests:
            yield "无法读取签审清单，发布前请检查 trusted_boundaries.json"
        services = {s.service_id: s for s in self.deployment.services}
        for grant in self.deployment.runtime_permissions:
            if set(grant.schemes) - schemes.keys():
                yield f"服务 {grant.service_id} 的运行权限引用了未启用的方案"
            aid = services[grant.service_id].agent_id
            if set(grant.operations) - set(self._permissions("agent", aid)):
                yield f"服务 {grant.service_id} 缺少对应的任务操作签审授权"
        for sid, apis in self.deployment.api_permissions.services.items():
            approved = self._permissions("agent", services[sid].agent_id)
            if any(f"api:{api}" not in approved for api in apis):
                yield f"服务 {sid} 缺少对应的 API 签审授权"
        for acl in self.acls.values():
            for scheme_id in acl.allowed_schemes:
                scheme = schemes.get(scheme_id)
                if not isinstance(scheme, GraphScheme) or not (
                    any(n.kind == "tool" and n.tool_id == acl.tool_id for n in scheme.nodes)
                    or any(acl.tool_id in tools for _, _, tools in self._bindings(scheme))
                ):
                    yield f"授权规则中的方案 {scheme_id} 缺少工具 {acl.tool_id} 的对应绑定"
            for sid in acl.allowed_services:
                service = services[sid]
                bound = (
                    acl.tool_id in service.allowed_tools
                    if acl.scope == "service"
                    else any(
                        aid == service.agent_id and acl.tool_id in tools
                        for s in schemes.values()
                        for _, aid, tools in self._bindings(s)
                    )
                )
                if not bound:
                    yield f"授权规则中的服务 {sid} 缺少工具 {acl.tool_id} 的对应绑定"
        for service in self.deployment.services:
            aid = service.agent_id
            agent = self.agents.get(aid)
            if not agent:
                yield f"服务 {service.service_id} 的智能体 {aid} 不在当前工作台，请核对发布目录"
                continue
            yield from self.agent_notes(aid)
            required = set(agent.capabilities_required)
            for tid in service.allowed_tools:
                tool = self.tools.get(tid)
                if not tool:
                    yield f"服务 {service.service_id} 缺少工具 {tid}"
                    continue
                required.update(tool.requires_capabilities)
                if tool.allowed_callers and aid not in tool.allowed_callers:
                    yield f"工具 {tid} 不允许 {aid} 调用"
                yield from self.tool_notes(aid, tid, "service")
            if missing := required - self.capabilities:
                yield f"服务 {service.service_id} 缺少设备能力 {', '.join(sorted(missing))}"
