"""Host-side decisions over verified release bytes and current, host-owned bindings."""

from collections.abc import Callable
from dataclasses import dataclass

from core.runtime.deployment import Deployment


@dataclass(frozen=True)
class AccessDecision:
    allowed: bool
    code: str


ALLOW = AccessDecision(True, "OK")
DENY = AccessDecision(False, "ACCESS_DENIED")


@dataclass(frozen=True)
class Principal:
    """Created from the current process record, never from child-supplied claims."""

    agent_id: str
    instance_id: str
    generation: int
    service_id: str | None = None


@dataclass(frozen=True)
class RunBinding:
    """One active participant of a pinned scheme version."""

    run_id: str
    principal: Principal
    role_id: str
    allowed_tools: frozenset[str]
    scheme_id: str | None = None  # Populated only by the V2 executor.


class AccessControl:
    """Use host-bound principals and bindings, never child-provided role or service IDs.

    The release supplies (kind, id) -> verified source bytes plus its restricted
    tool set. Grants use run.*, http, api:<id>, tool:<id> and restricted (tool).
    """

    def __init__(
        self,
        deployment: Deployment,
        manifests,
        code,
        *,
        current: Callable[[Principal], bool],
        run_valid: Callable[[str], bool],
        protected_tools=(),
    ):
        self.deployment = deployment
        self._service_apis = dict(deployment.api_permissions.services)
        self.current = current
        self.run_valid = run_valid
        self.services = {s.service_id: s for s in deployment.services}
        self.tool_acl = {acl.tool_id: acl for acl in deployment.tool_acl}
        # Typed signatures cover the exact bytes in this release. A legacy record
        # cannot authorize a new service, even if its ID and digest happen to match.
        self.resources = frozenset(code)
        self.grants = {}
        for key, manifest in manifests.items():
            if isinstance(key, tuple) and key in code:
                kind, rid = key
                manifest.verify(rid, code[key], resource_kind=kind)
                self.grants[key] = frozenset(manifest.approved_permissions)
        restricted = set(protected_tools) | {
            rid
            for (kind, rid), grants in self.grants.items()
            if kind == "tool" and "restricted" in grants
        }
        restricted.update(
            grant[5:]
            for (kind, _), grants in self.grants.items()
            if kind == "agent"
            for grant in grants
            if grant.startswith("tool:") and ("tool", grant[5:]) in self.resources
        )
        if restricted - self.tool_acl.keys():
            raise PermissionError("missing tool ACL")
        self._validate()

    def _require(self, service_id, permission):
        key = ("agent", self.services[service_id].agent_id)
        if permission not in self.grants.get(key, ()):
            raise PermissionError(f"unapproved permission: {permission}")

    def _validate(self):
        for sid, service in self.services.items():
            if ("agent", service.agent_id) not in self.resources:
                raise ValueError("missing service implementation")
            if service.allowed_http:
                self._require(sid, "http")
            for tool in service.allowed_tools:
                if ("tool", tool) not in self.resources:
                    raise ValueError("missing service tool")
        for permission in self.deployment.runtime_permissions:
            for op in permission.operations:
                self._require(permission.service_id, op)
        for sid, apis in self._service_apis.items():
            for api in apis:
                self._require(sid, "api:" + api)
        for tool, acl in self.tool_acl.items():
            if "restricted" not in self.grants.get(("tool", tool), ()):
                raise PermissionError("missing typed tool approval")
            for sid in acl.allowed_services:
                self._require(sid, "tool:" + tool)

    def _live(self, principal):
        if ("agent", principal.agent_id) not in self.resources or not self.current(principal):
            return False
        if principal.service_id is None:
            return True
        service = self.services.get(principal.service_id)
        return bool(service and service.agent_id == principal.agent_id)

    def authorize_service_http(self, principal):
        service = self.services.get(principal.service_id)
        return ALLOW if service and service.allowed_http and self._live(principal) else DENY

    def authorize_service_api(self, principal, api_id):
        apis = self._service_apis.get(principal.service_id, ())
        return ALLOW if api_id in apis and self._live(principal) else DENY

    def authorize_runtime_call(self, principal, operation, scheme_id):
        """scheme_id is resolved by the host from the event or stored Run."""
        if self._live(principal) and any(
            p.service_id == principal.service_id
            and operation in p.operations
            and scheme_id in p.schemes
            for p in self.deployment.runtime_permissions
        ):
            return ALLOW
        return DENY

    def authorize_tool_node(self, plan, node_id, tool_id, run_id):
        if (
            not self.run_valid(run_id)
            or plan.tool_nodes.get(node_id) != tool_id
            or ("tool", tool_id) not in self.resources
        ):
            return DENY
        acl = self.tool_acl.get(tool_id)
        if acl and not acl.permits_run(scheme_id=plan.scheme.scheme_id):
            return DENY
        return ALLOW

    def authorize_tool_call(self, principal, tool_id, *, run_id=None, binding=None):
        if not self._live(principal) or ("tool", tool_id) not in self.resources:
            return DENY
        acl = self.tool_acl.get(tool_id)
        if run_id is not None:
            if (
                not binding
                or binding.run_id != run_id
                or binding.principal != principal
                or not self.run_valid(run_id)
                or tool_id not in binding.allowed_tools
                or (
                    acl
                    and not acl.permits_run(
                        service_id=principal.service_id, scheme_id=binding.scheme_id
                    )
                )
            ):
                return DENY
        else:
            service = self.services.get(principal.service_id)
            if (
                binding
                or not service
                or tool_id not in service.allowed_tools
                or (
                    acl
                    and (acl.scope != "service" or principal.service_id not in acl.allowed_services)
                )
            ):
                return DENY
        return ALLOW

    def _edge(self, run_id, source, target, edges, kind, name):
        if (
            source.run_id != run_id
            or target.run_id != run_id
            or not self.run_valid(run_id)
            or not self._live(source.principal)
            or not self._live(target.principal)
        ):
            return DENY
        for edge in edges:
            if (
                edge.kind == kind
                and edge.from_role == source.role_id
                and edge.to_role == target.role_id
                and name in (edge.methods if kind == "rpc" else edge.channels)
            ):
                return ALLOW
        return DENY

    def authorize_agent_call(self, run_id, source, target, edges, method):
        return self._edge(run_id, source, target, edges, "rpc", method)

    def authorize_publish(self, run_id, source, target, edges, channel):
        return self._edge(run_id, source, target, edges, "publish", channel)
