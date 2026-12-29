"""Per-Run process adapter shared by graph hosts. Host owns release and factory."""

import asyncio
from dataclasses import replace
from uuid import uuid4

from core.resource.contract import ResourceContract, validate_payload
from core.run.artifacts import normalize_files
from core.run.models import now_ms
from core.runtime.access_control import Principal, RunBinding
from core.runtime.graph_context import Activation, GraphError


def _tool_inputs(contract, entry, params):
    if not contract:
        if entry is not None:
            raise ValueError("entry_port requires a V2 tool")
        return None, params
    if contract.protocol_mode == "ports":
        params = contract.tool_params(entry, params)
        return params["entry_port"], params
    name = next(iter(contract.entries))
    if entry is not None and entry != name:
        raise ValueError(f"unknown entry_port {entry}")
    validate_payload(contract.entries[name], params)
    return name, params


def _outputs(contract, result):
    if contract.protocol_mode == "ports":
        return result.port_outputs
    return {next(iter(contract.exits)): result.data}


class GraphNodeExecutor:
    """Lazy-start one isolated process per non-resident node; never restart mid-Run."""

    def __init__(self, plan, factory, gateway, *, tool_contracts=None, mock_tools=None):
        self.plan = plan
        self.factory = factory
        self.gateway = gateway
        self.tool_contracts = {
            tid: value
            if isinstance(value, ResourceContract)
            else ResourceContract.parse(value, "tool")
            for tid, value in (tool_contracts or {}).items()
            if tid in plan.required_tools and value is not None
        }
        self.tool_contracts.update(
            {tid: plan.contracts[nid] for nid, tid in plan.tool_nodes.items()}
        )
        self.mock_tools = mock_tools
        self.instances = {}
        self.temporary = set()

    async def _instance(self, a):
        nid = a.node_id
        if nid in self.instances:
            return self.instances[nid]
        agent_id = self.plan.agent_nodes[nid]
        iid = agent_id
        if nid not in self.plan.resident_nodes:
            iid = f"{a.run.run_id}.{nid}"
            self.temporary.add(iid)
            path = self.gateway.release.code_path("agent", agent_id)
            status = await self.factory.start(
                agent_id,
                str(path.parent),
                instance_id=iid,
                role_id=nid,
                graph_node=True,
                ready_timeout=max(0, a.run.deadline_ms - now_ms()) / 1000,
            )
            if not status.get("running"):
                raise GraphError("AGENT_START_FAILED", status.get("error", agent_id))
        rec = self.factory._instances.get(iid)
        if not rec or rec.agent_id != agent_id or rec.state != "ready":
            raise GraphError("AGENT_NOT_READY", iid)
        self.instances[nid] = rec
        return rec

    async def _internal_tool(self, a, rec, frame):
        tid = frame["tool_id"]
        allowed = frozenset(self.plan.contracts[a.node_id].required_tools)
        if tid not in allowed:
            raise GraphError("UNDECLARED_TOOL", str(tid))
        contract = self.tool_contracts.get(tid)
        try:
            entry, params = _tool_inputs(contract, frame.get("entry_port"), frame["params"])
            if contract:
                await normalize_files(
                    contract.entries[entry].fields, params, base=a.out_dir, label=tid
                )
        except ValueError as exc:
            raise GraphError("INPUT_CONTRACT_VIOLATION", str(exc)) from exc
        child_dir = a.out_dir / "tools" / uuid4().hex
        child_dir.mkdir(parents=True)
        service = next(
            (
                s.service_id
                for s in self.gateway.release.services
                if a.node_id in self.plan.resident_nodes and s.agent_id == rec.agent_id
            ),
            None,
        )
        principal = Principal(rec.agent_id, rec.instance_id, rec.generation, service)
        binding = RunBinding(a.run.run_id, principal, a.node_id, allowed, a.run.scheme_id)
        context = {
            **a.envelope,
            "operation_id": frame["run"]["operation_id"],
            "instance_generation": rec.generation,
            "execution_output_dir": str(child_dir),
        }
        result = await self.gateway.call(
            principal, tid, params, context, binding, plan=self.plan, mock_tools=self.mock_tools
        )
        if result.status != "succeeded":
            raise GraphError(result.code, result.message)
        if contract:
            outputs = _outputs(contract, result)
            try:
                contract.validate_outputs(entry, outputs)
            except ValueError as exc:
                raise GraphError("OUTPUT_CONTRACT_VIOLATION", str(exc)) from exc
            for port, payload in outputs.items():
                await normalize_files(
                    contract.exits[port].fields,
                    payload,
                    base=child_dir,
                    label=tid,
                    manager=self.gateway.manager,
                    activation=replace(a, out_dir=child_dir),
                )
        return result.model_dump()

    async def __call__(self, a: Activation):
        node = self.plan.nodes[a.node_id]
        contract = self.plan.contracts[a.node_id]
        if node.kind == "tool":
            _, params = _tool_inputs(contract, a.entry_port, a.payload)
            result = await self.gateway.call(
                None, node.tool_id, params, a.envelope, plan=self.plan, mock_tools=self.mock_tools
            )
            if result.status != "succeeded":
                raise GraphError(result.code, result.message)
            return _outputs(contract, result)
        rec = await self._instance(a)
        errors = []

        async def gateway_call(frame):
            try:
                return await self._internal_tool(a, rec, frame)
            except GraphError as exc:
                errors.append(exc)
                raise

        try:
            outputs = await self.factory.execute_node(
                rec.instance_id,
                run=a.envelope,
                entry_port=a.entry_port,
                params=a.payload,
                exit_ports=contract.exits,
                tool_handler=gateway_call,
                expected=rec,
            )
        except RuntimeError as exc:
            if errors:
                raise errors[0] from exc
            for code in ("V2_BUS_DISABLED", "OUTPUT_CONTRACT_VIOLATION"):
                if str(exc).startswith(code):
                    raise GraphError(code, str(exc)) from exc
            raise
        if errors:
            raise errors[0]
        return outputs

    async def close(self, run_id, *, reset_resident=None):
        async def reset(rec):
            if self.factory._instances.get(rec.instance_id) is not rec:
                raise RuntimeError("resident instance lost")
            result = await self.factory.run_reset(rec.instance_id, run_id)
            if not result.get("ok"):
                raise RuntimeError("resident reset failed")

        jobs = [self.factory.stop_graph_node(iid) for iid in self.temporary]
        jobs.extend(
            (reset_resident(rec) if reset_resident else reset(rec))
            for nid, rec in self.instances.items()
            if nid in self.plan.resident_nodes
        )
        results = await asyncio.gather(*jobs, return_exceptions=True)
        self.temporary.clear()
        self.instances.clear()
        for result in results:
            if isinstance(result, BaseException):
                raise result
