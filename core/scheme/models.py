from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from core.resource.governance import Isolation
from core.scheme.graph_models import GraphScheme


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


def parse_scheme(raw):
    """Dispatch explicitly by document version. V1 serialization stays unchanged."""
    if isinstance(raw, TaskScheme | GraphScheme):
        return raw
    if not isinstance(raw, dict):
        raise ValueError("方案必须是对象")  # noqa: TRY004 - validation boundary
    version = raw.get("schema_version", 1)
    if type(version) is not int or version not in (1, 2):
        raise ValueError(f"不支持的方案 schema_version {version!r}")
    if version == 2:
        return GraphScheme.model_validate(raw)
    return TaskScheme.model_validate({k: v for k, v in raw.items() if k != "schema_version"})


AnyScheme = TaskScheme | GraphScheme
