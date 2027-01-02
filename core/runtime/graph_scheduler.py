"""Single-loop graph execution. Only the coordinator mutates fork and queue state."""

import asyncio
import json
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass, field
from uuid import uuid4

from core.resource.contract import validate_payload
from core.run.artifacts import normalize_files
from core.run.manager import RunManager
from core.run.models import RunState, now_ms
from core.runtime.graph_context import (
    Activation,
    ExecutionToken,
    ForkFrame,
    GraphError,
    bind_inputs,
    merge_tokens,
)
from core.scheme.graph_models import START_PORT, ExecutionPlan, PortRef, TriggerGroup
from core.user_paths import execution_output_dir, user_home


def _preview(value, limit=4096):
    data = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
    if len(data) <= limit:
        return deepcopy(value)
    return {"truncated": True, "bytes": len(data), "preview": data[:limit].decode(errors="ignore")}


@dataclass
class JoinState:
    group: TriggerGroup
    active: dict[str, int] = field(default_factory=dict)
    arrivals: dict[str, ExecutionToken] = field(default_factory=dict)


class _Bucket:
    def __init__(self, limits):
        self.rate = limits.dispatch_rate_per_sec
        self.burst = self.tokens = limits.dispatch_burst
        self.last = None

    async def take(self):
        loop = asyncio.get_running_loop()
        while True:
            now = loop.time()
            if self.last is not None:
                self.tokens = min(self.burst, self.tokens + (now - self.last) * self.rate)
            self.last = now
            if self.tokens >= 1:
                self.tokens -= 1
                return
            await asyncio.sleep((1 - self.tokens) / self.rate)


class GraphScheduler:
    """One instance per admitted Run. The callback returns {exit_port: payload}."""

    def __init__(
        self,
        plan: ExecutionPlan,
        manager: RunManager,
        execute: Callable[[Activation], Awaitable[dict]],
        *,
        cleanup=None,
    ):
        self.plan = plan
        self.manager = manager
        self.execute = execute
        self.cleanup = cleanup
        self.bucket = _Bucket(plan.scheme.execution_limits)
        self.joins = {}
        self.pending_end_result = None
        self.waiting = defaultdict(deque)
        self.running = {}
        self.ready = {}
        self.done = asyncio.Queue()
        self.seq = 0
        self.scheduled = 0
        self.driver = None

    async def run(self, run_id: str, payload: dict) -> RunState:
        run = self.manager.active_runs[run_id]
        if self.driver or (run.scheme_id, run.scheme_version) != (
            self.plan.scheme.scheme_id,
            self.plan.scheme.version,
        ):
            raise ValueError("INVALID_GRAPH_RUN")
        self.manager.expire_due()
        if run.phase == "CREATED":
            self.manager.mark_running(run_id)
        if self.manager.can_dispatch(run_id):
            self.run_state = self.manager.active_runs[run_id]
            self.manager.attach_cleanup(run_id, self._cleanup)
            self.driver = asyncio.create_task(self._drive(payload))
            watcher = asyncio.create_task(self.manager.watch_deadline(run_id))
            try:
                result = await self.driver
                self.manager.finish(run_id, result=result)
            except asyncio.CancelledError:
                # Manager cleanup cancels the driver after deciding the terminal phase.
                active = self.manager.active_runs.get(run_id)
                if active and active.phase != "CANCELLING":
                    self.manager.cancel_run(run_id)
                if asyncio.current_task().cancelling():
                    await self.manager.wait_stopped(run_id)
                    raise
            except Exception as exc:  # noqa: BLE001 - host callbacks may raise arbitrary errors
                reason = exc.code if isinstance(exc, GraphError) else "NODE_FAILED"
                self.manager.finish(run_id, succeeded=False, reason=reason, summary=str(exc))
            finally:
                watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)
        elif run_id in self.manager.active_runs:
            self.manager.finish(run_id, succeeded=False, reason="DISPATCH_BLOCKED")
        if not await self.manager.wait_stopped(run_id):
            raise RuntimeError("GRAPH_CLEANUP_FAILED")
        return self.manager.store.get(run_id)

    async def _cleanup(self):
        if self.driver and not self.driver.done():
            self.driver.cancel()
            await asyncio.gather(self.driver, return_exceptions=True)
        for task in self.running.values():
            task.cancel()
        await asyncio.gather(*self.running.values(), return_exceptions=True)
        self.running.clear()
        self.waiting.clear()
        self.ready.clear()
        self.joins.clear()
        if self.cleanup:
            await self.cleanup(self.run_state.run_id)

    def _adjust(self, token, delta):
        for frame in token.fork_stack:
            state = self.joins[frame.join_id, frame.fork_id]
            state.active[frame.slot_edge_id] += delta

    def _enqueue(self, group, token):
        nid = group.target.node
        if nid != self.plan.end_id:
            self.scheduled += 1
            if self.scheduled > self.plan.scheme.execution_limits.max_activations:
                raise GraphError("MAX_ACTIVATIONS_EXCEEDED", self.plan.nodes[nid].label)
        self._adjust(token, 1)
        self.waiting[nid].append((group, token))
        self.ready[nid] = None

    def _launch(self, nid):
        if nid not in self.running and self.waiting[nid]:
            group, token = self.waiting[nid].popleft()
            task = asyncio.create_task(self._activate(group, token))
            self.running[nid] = task
            task.add_done_callback(lambda _: self.done.put_nowait(nid))

    def _deliver(self, eid, token):
        group = self.plan.group_by_edge[eid]
        if not group.join_id:
            self._enqueue(group, token)
            return
        if not token.fork_stack or token.fork_stack[-1].slot_edge_id != eid:
            raise GraphError("JOIN_SCOPE_MISMATCH", eid)
        frame = token.fork_stack[-1]
        key = (frame.join_id, frame.fork_id)
        state = self.joins[key]
        if eid in state.arrivals:
            raise GraphError("JOIN_DUPLICATE", eid)
        parent = ExecutionToken(token.snapshots, token.fork_stack[:-1])
        state.arrivals[eid] = parent
        # A held slot still represents a possible producer for all outer joins.
        self._adjust(parent, 1)
        if len(state.arrivals) == len(group.edge_ids):
            for arrival in state.arrivals.values():
                self._adjust(arrival, -1)
            self._enqueue(group, merge_tokens(group, state.arrivals))
            # Keep the state through the old producer decrement in _fan_out.

    def _fan_out(self, nid, token, outputs):
        next_token = token.completed(nid, outputs)
        selected = [
            eid for port in outputs for eid in self.plan.outgoing[PortRef(node=nid, port=port)]
        ]
        opened = []
        for group in self.plan.forks.get(nid, ()):
            # An entirely unselected fork region incurs no debt.
            if not any(
                set(selected).intersection(routes) for routes in group.producer_edges.values()
            ):
                continue
            fid = uuid4().hex
            self.joins[group.join_id, fid] = JoinState(group, dict.fromkeys(group.edge_ids, 0))
            opened.extend(ForkFrame(group.join_id, fid, eid) for eid in group.edge_ids)
        # Atomic transfer: no await or task switch until every successor has
        # acquired its producer counts and all predecessor counts are released.
        for eid in selected:
            stack = tuple(
                f
                for f in (*token.fork_stack, *opened)
                if eid in self.joins[f.join_id, f.fork_id].group.producer_edges[f.slot_edge_id]
            )
            self._deliver(eid, ExecutionToken(next_token.snapshots, stack))
        self._adjust(token, -1)
        for key, state in list(self.joins.items()):
            if len(state.arrivals) == len(state.group.edge_ids):
                del self.joins[key]
                continue
            for slot, count in state.active.items():
                if not count and slot not in state.arrivals:
                    raise GraphError("JOIN_UNSATISFIABLE", f"{key[0]} 缺少 {slot}")

        # Never dispatch a side effect from a transfer already known to be impossible.
        for target in self.ready:
            self._launch(target)
        self.ready.clear()

    async def _drive(self, payload):
        token, outputs = await self._activate(None, ExecutionToken(), initial=deepcopy(payload))
        self._fan_out(self.plan.start_id, token, outputs)
        while self.running:
            nid = await self.done.get()
            token, outputs = self.running.pop(nid).result()
            if nid != self.plan.end_id:
                self._fan_out(nid, token, outputs)
            self._launch(nid)
        if self.joins:
            raise GraphError("JOIN_UNSATISFIABLE")
        if self.pending_end_result is None:
            raise GraphError("END_NOT_REACHED")
        return self.pending_end_result

    async def _activate(self, group, token, *, initial=None):
        nid, port = (group.target.node, group.target.port) if group else (self.plan.start_id, "")
        node = self.plan.nodes[nid]
        if node.kind in ("tool", "agent"):
            await self.bucket.take()
        run = self.run_state
        if not self.manager.can_dispatch(run.run_id):
            raise GraphError("DISPATCH_BLOCKED")
        self.seq += 1
        seq = self.seq
        aid = f"a{seq}"
        trace = {
            "activation_id": aid,
            "node_id": nid,
            "alias": node.label,
            "kind": node.kind,
            "entry_port": port,
            "selected_exits": [],
            "inputs": None,
            "outputs": None,
            "started_ms": now_ms(),
            "finished_ms": None,
            "status": "running",
            "error": None,
        }
        try:
            payload = bind_inputs(self.plan, group, token) if group else initial
            entry = (
                self.plan.entries[group.target]
                if group
                else self.plan.exits[PortRef(node=nid, port=START_PORT)]
            )
            try:
                validate_payload(entry, payload, path=f"{node.label}.{port}")
                await normalize_files(
                    entry.fields, payload, base=user_home(), label=f"{node.label}.{port}"
                )
            except ValueError as exc:
                raise GraphError("INPUT_CONTRACT_VIOLATION", str(exc)) from exc
            trace["inputs"] = _preview(payload)
            if node.kind == "start":
                outputs = {START_PORT: payload}
            elif node.kind == "end":
                if self.pending_end_result is None:
                    self.pending_end_result = payload
                elif self.manager.audit:
                    self.manager.audit.record("graph_end_ignored", run.run_id, activation_id=aid)
                outputs = {}
            else:
                activation = Activation(
                    run, nid, aid, port, payload, execution_output_dir(run.run_id, nid, aid)
                )
                self.manager.store.graph_event(run.run_id, seq, trace)
                outputs = await self.execute(activation)
                contract = self.plan.contracts[nid]
                try:
                    contract.validate_outputs(port, outputs)
                except ValueError as exc:
                    raise GraphError(
                        "OUTPUT_CONTRACT_VIOLATION", f"{node.label}.{port} {exc}"
                    ) from exc
                for name, data in outputs.items():
                    await normalize_files(
                        contract.exits[name].fields,
                        data,
                        base=activation.out_dir,
                        label=f"{node.label}.{name}",
                        manager=self.manager,
                        activation=activation,
                    )
            trace.update(
                status="succeeded", selected_exits=list(outputs), outputs=_preview(outputs)
            )
            return token, outputs
        except asyncio.CancelledError:
            trace.update(status="cancelled")
            raise
        except Exception as exc:  # noqa: BLE001 - host callbacks may raise arbitrary errors
            error = (
                exc
                if isinstance(exc, GraphError)
                else GraphError("NODE_FAILED", f"{node.label} {exc}")
            )
            trace.update(status="failed", error=error.details)
            raise error
        finally:
            trace.update(finished_ms=now_ms())
            self.manager.store.graph_event(run.run_id, seq, trace)
