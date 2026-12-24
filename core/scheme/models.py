from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from core.resource.governance import Isolation


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class RoleBinding(Model):
    agent_id: str = Field(pattern=r"^[\w-]+$")
    state_isolation: Isolation = "per_run"
    required: bool = True
    max_concurrency: int = Field(default=1, ge=1)
    allowed_tools: list[str] = []


class CollaborationEdge(Model):
    from_role: str
    to_role: str
    kind: Literal["rpc", "publish"] = "rpc"
    methods: list[str] = []
    channels: list[str] = []


class ExecutionLimits(Model):
    timeout_ms: int = Field(default=60000, gt=0, strict=True)


class TaskScheme(Model):
    scheme_id: str = Field(pattern=r"^[\w-]+$")
    name: str = ""
    version: str = "1"
    enabled: bool = False
    trigger_types: list[str]
    entry_role: str
    roles: dict[str, RoleBinding]
    edges: list[CollaborationEdge] = []
    infra_deps: list[str] = []
    execution_limits: ExecutionLimits = ExecutionLimits()
