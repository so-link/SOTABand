"""Path-local values and host-owned activation identities."""

from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path

from core.run.models import RunState
from core.scheme.compiler import pointer_tokens
from core.scheme.graph_models import ExecutionPlan, PortRef, TriggerGroup


class GraphError(RuntimeError):
    def __init__(self, code, message="", *, node_id="", port="", field="", pointer=""):
        self.code = code
        self.details = {
            "code": code,
            "message": message[:1024],
            "node_id": node_id,
            "port": port,
            "field": field,
            "pointer": pointer,
        }
        super().__init__(f"{code} {message}".strip())


@dataclass(frozen=True)
class ForkFrame:
    join_id: str
    fork_id: str
    slot_edge_id: str


@dataclass(frozen=True)
class ExecutionToken:
    snapshots: dict[str, dict[str, dict]] = field(default_factory=dict)
    fork_stack: tuple[ForkFrame, ...] = ()

    def completed(self, node_id, outputs):
        # Never merge port dictionaries across activations. Values are copied
        # when bound to an input, so siblings can share these read-only maps.
        return ExecutionToken({**self.snapshots, node_id: outputs}, self.fork_stack)


@dataclass(frozen=True)
class Activation:
    run: RunState
    node_id: str
    activation_id: str
    entry_port: str
    payload: dict
    out_dir: Path

    @property
    def envelope(self):
        return {
            "scope": "run",
            "run_id": self.run.run_id,
            "scheme_id": self.run.scheme_id,
            "scheme_version": self.run.scheme_version,
            "release_id": self.run.release_id,
            "execution_profile": "v2_graph",
            "node_id": self.node_id,
            "activation_id": self.activation_id,
            "deadline_ms": self.run.deadline_ms,
            "execution_output_dir": str(self.out_dir),
        }


def merge_tokens(group: TriggerGroup, arrivals: dict[str, ExecutionToken]) -> ExecutionToken:
    parents = {tok.fork_stack for tok in arrivals.values()}
    if len(parents) != 1:
        raise GraphError("JOIN_SCOPE_MISMATCH", group.join_id)
    snapshots = {
        nid: outputs
        for eid in group.edge_ids
        for nid, outputs in arrivals[eid].snapshots.items()
        if group.snapshot_owner.get(nid, eid) == eid
    }
    return ExecutionToken(snapshots, parents.pop())


def extract(value, pointer):
    for part in pointer_tokens(pointer):
        if isinstance(value, list):
            value = value[int(part)]
        elif isinstance(value, dict):
            value = value[part]
        else:
            raise TypeError("cannot traverse scalar or null")
    return value


def bind_inputs(plan: ExecutionPlan, group: TriggerGroup, token: ExecutionToken):
    """Bind only after all join snapshots have been merged, including siblings."""
    target = group.target
    fields = plan.entries[target].fields
    payload = {}
    for eid in group.edge_ids:
        edge = plan.edges[eid]
        for key, src in edge.mapping.items():
            if src.source == "constant":
                payload[key] = deepcopy(src.value)
                continue
            ref = edge.from_port
            if src.source == "output":
                ref = src.ref
            elif src.source == "start":
                ref = PortRef(node=plan.start_id, port="out")
            try:
                value = token.snapshots[ref.node][ref.port][src.field]
                payload[key] = deepcopy(extract(value, src.pointer))
            except (ValueError, TypeError, KeyError, IndexError, OverflowError) as exc:
                if not fields[key].required:
                    continue
                label = plan.nodes[target.node].label
                source = plan.nodes[ref.node].label
                raise GraphError(
                    "INPUT_CONTRACT_VIOLATION",
                    f"{label}.{target.port}.{key} ← {source}.{ref.port}.{src.field}{src.pointer}: {exc}",
                    node_id=target.node,
                    port=target.port,
                    field=key,
                    pointer=src.pointer,
                ) from exc
    return payload
