"""Read-only deployment grants. Configuration cannot grant its own approval."""

import logging
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator

from core.security.trusted_boundary import read_policy

Identifier = Annotated[str, Field(pattern=r"^[\w.-]+$", min_length=1, max_length=128)]
RuntimeOperation = Literal["run.start", "run.cancel", "run.status"]


class Declaration(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    @model_validator(mode="after")
    def unique_entries(self):
        for name in type(self).model_fields:
            values = getattr(self, name)
            if isinstance(values, tuple) and len(set(values)) != len(values):
                raise ValueError(f"duplicate {name}")
        return self


class Service(Declaration):
    service_id: Identifier
    agent_id: Identifier
    critical: StrictBool = False
    allowed_http: StrictBool = False
    allowed_tools: tuple[Identifier, ...] = ()


class RuntimePermission(Declaration):
    service_id: Identifier
    operations: tuple[RuntimeOperation, ...] = Field(min_length=1)
    schemes: tuple[Identifier, ...] = Field(min_length=1)


class ToolACL(Declaration):
    tool_id: Identifier
    allowed_services: tuple[Identifier, ...] = ()
    allowed_schemes: tuple[Identifier, ...] = ()
    scope: Literal["run", "service"] = "run"

    @model_validator(mode="after")
    def check_callers(self):
        if not self.allowed_services and not self.allowed_schemes:
            raise ValueError("tool ACL requires a service or scheme")
        if self.allowed_schemes and self.scope != "run":
            raise ValueError("allowed_schemes requires run scope")
        return self

    def permits_run(self, *, scheme_id=None, service_id=None):
        return self.scope == "run" and (
            scheme_id in self.allowed_schemes or service_id in self.allowed_services
        )


class ApiPermissions(Declaration):
    host: tuple[Identifier, ...] = ()
    services: dict[Identifier, tuple[Identifier, ...]] = Field(default_factory=dict)


class Deployment(Declaration):
    schema_version: int = Field(default=1, strict=True, ge=1, le=1)
    deployment_id: Identifier = "local-node"
    capabilities: tuple[Identifier, ...] = ()
    services: tuple[Service, ...] = ()
    runtime_permissions: tuple[RuntimePermission, ...] = ()
    tool_acl: tuple[ToolACL, ...] = ()
    api_permissions: ApiPermissions = Field(default_factory=ApiPermissions)

    @model_validator(mode="after")
    def check_bindings(self):
        services = {s.service_id for s in self.services}
        if len(services) != len(self.services):
            raise ValueError("duplicate service id")
        if len({a.tool_id for a in self.tool_acl}) != len(self.tool_acl):
            raise ValueError("duplicate tool ACL")
        for apis in self.api_permissions.services.values():
            if len(apis) != len(set(apis)):
                raise ValueError("duplicate service API permission")
        referenced = {p.service_id for p in self.runtime_permissions}
        referenced.update(self.api_permissions.services)
        for acl in self.tool_acl:
            referenced.update(acl.allowed_services)
        if referenced - services:
            raise ValueError("undeclared service")
        return self


def load_deployment(root: Path) -> Deployment:
    raw = read_policy(root, "deployment.json", {})
    deployment = Deployment.model_validate(raw)
    if "capabilities" in deployment.model_fields_set:
        return deployment
    device = read_policy(root, "device.json", {})
    if not isinstance(device, dict):
        raise ValueError("device.json 必须是对象，请迁移至 deployment.json")  # noqa: TRY004 - configuration error
    if "capabilities" not in device:
        return deployment
    deployment = Deployment.model_validate({**raw, "capabilities": device["capabilities"]})
    logging.getLogger(__name__).warning(
        "device.json 已弃用，当前使用旧 capabilities，请迁移至 deployment.json"
    )
    return deployment
