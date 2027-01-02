"""One lazy workbench subprocess. Only command responses go to the control pipe."""

import asyncio
import hashlib
import json
import logging
import os
import sys
from copy import deepcopy
from dataclasses import dataclass
from types import MappingProxyType
from uuid import uuid4

from filelock import FileLock, Timeout

from core.agent.factory import AgentFactory
from core.executor.gateway import ToolGateway
from core.observability.run_audit import RunAuditStore
from core.resource.contract import validate_payload
from core.resource.governance import set_active_release
from core.resource.paths import resource_roots
from core.run.manager import RunManager
from core.run.models import now_ms
from core.run.store import RunStore
from core.runtime.access_control import ALLOW, DENY
from core.runtime.graph_context import GraphError
from core.runtime.graph_executor import GraphNodeExecutor
from core.runtime.graph_scheduler import GraphScheduler
from core.runtime.release import Release
from core.runtime.workbench_manager import compile_target
from core.scheme.graph_models import START_PORT, ExecutionPlan, PortRef
from core.user_paths import USER_HOME_ROOT, sanitize_uid, set_exec_uid, user_home

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class WorkbenchRelease(Release):
    paths: MappingProxyType

    def code_path(self, kind, rid):
        return self.paths[kind, rid]

    @classmethod
    def bind(cls, plan, guard):
        paths, hashes = {}, {}
        for kind, ids in (("agent", plan.required_agents), ("tool", plan.required_tools)):
            for rid in ids:
                for root in resource_roots():
                    path = root / f"{kind}s" / "implementations" / rid / f"{kind}.py"
                    if path.is_file() and path.resolve().is_relative_to(root.resolve()):
                        paths[kind, rid] = path.resolve()
                        hashes[kind, rid] = hashlib.sha256(path.read_bytes()).hexdigest()
                        break
                else:
                    raise ValueError(f"找不到实现 {kind}/{rid}")
        return cls(
            uuid4().hex,
            user_home(),
            (plan.scheme,),
            MappingProxyType({k: guard.agents[k] for k in plan.required_agents}),
            MappingProxyType({k: guard.tools[k] for k in plan.required_tools}),
            MappingProxyType(hashes),
            MappingProxyType({}),
            frozenset(guard.capabilities),
            guard.deployment,
            MappingProxyType(paths),
        )


@dataclass
class PlanAccess:
    """Gateway already checks dispatchability and the requesting node's contract."""

    plan: ExecutionPlan

    def authorize_tool_node(self, plan, node_id, tool_id, run_id):
        return ALLOW if plan is self.plan and self.plan.tool_nodes.get(node_id) == tool_id else DENY

    def authorize_tool_call(self, principal, tool_id, *, run_id, binding):
        if (
            binding
            and binding.run_id == run_id
            and binding.principal == principal
            and self.plan.agent_nodes.get(binding.role_id) == principal.agent_id
            and tool_id in binding.allowed_tools
            and tool_id in self.plan.required_tools
        ):
            return ALLOW
        return DENY


def mock_responder(tid, config, contract):
    sequence = isinstance(config, list)
    rows = config if sequence else [config]
    if not rows:
        raise ValueError(f"{tid} 模拟序列为空")
    for row in rows:
        if not isinstance(row, dict) or row.get("status") not in (
            "success",
            "succeeded",
            "failed",
            "rejected",
        ):
            raise ValueError(f"{tid} 模拟返回需要 status")
        if row["status"] in ("failed", "rejected"):
            continue
        outputs = (
            row.get("port_outputs")
            if contract.protocol_mode == "ports"
            else {next(iter(contract.exits)): row.get("data")}
        )
        for entry in contract.entries:
            try:
                contract.validate_outputs(entry, outputs)
                break
            except ValueError as exc:
                reason = str(exc)
        else:
            raise ValueError(f"{tid} 模拟输出不符合契约 {reason}")

    # Actual entry/outcome is checked again by GraphNodeExecutor / GraphScheduler.
    remaining = iter(rows)

    def respond(params):
        row = next(remaining, None) if sequence else rows[0]
        if row is None:
            return {"status": "failed", "code": "MOCK_EXHAUSTED", "message": tid}
        return deepcopy(row)

    return respond


class WorkbenchRuntimeHost:
    def __init__(self):
        self.factory = AgentFactory()
        # Also fence a second server process during reload, before store.recover().
        self.slot = FileLock(USER_HOME_ROOT / "_platform" / "workbench-run.lock")
        self.residents = {}
        self.uid = self.task = self.manager = None

    async def _retire(self, aid):
        await self.factory.stop_graph_node(aid)
        self.residents.pop(aid, None)

    async def start(self, uid, scheme_id, payload, debug, draft, mocks, source, timeout):
        if uid != self.uid:
            for aid in list(self.residents):
                await self._retire(aid)
        self.uid = os.environ["SOTABAND_USER_ID"] = uid
        set_exec_uid(uid)
        plan, guard = await compile_target(scheme_id, debug=debug, draft=draft)
        validate_payload(plan.exits[PortRef(node=plan.start_id, port=START_PORT)], payload)
        if mocks and (not debug or not mocks.keys() <= plan.required_tools):
            raise ValueError("仅允许调试运行模拟方案绑定的工具")
        responders = {
            tid: mock_responder(tid, config, guard.compiler.contract("tool", tid))
            for tid, config in mocks.items()
        }
        release = WorkbenchRelease.bind(plan, guard)
        for aid in list(self.residents):
            if aid in plan.required_agents and self.residents[aid] != (
                release.code_path("agent", aid),
                release.hashes["agent", aid],
            ):
                await self._retire(aid)
        store, audit = RunStore(), RunAuditStore()
        try:
            manager = RunManager(store, audit=audit)
            manager.startup()
            gateway = ToolGateway(release, PlanAccess(plan), manager, audit)
            adapter = GraphNodeExecutor(
                plan,
                self.factory,
                gateway,
                tool_contracts=guard.compiler.tool_contracts,
                mock_tools=responders,
            )

            async def execute(a):
                if a.node_id in plan.resident_nodes and a.node_id not in adapter.instances:
                    aid = plan.agent_nodes[a.node_id]
                    path = release.code_path("agent", aid)
                    self.residents[aid] = path, release.hashes["agent", aid]
                    state = await self.factory.start(
                        aid,
                        str(path.parent),
                        graph_node=True,
                        ready_timeout=max(0, a.run.deadline_ms - now_ms()) / 1000,
                    )
                    if not state.get("running"):
                        raise GraphError("AGENT_START_FAILED", state.get("error", aid))
                return await adapter(a)

            scheduler = GraphScheduler(plan, manager, execute, cleanup=adapter.close)
            doc = plan.scheme
            ack = manager.start_run(
                event_id=uuid4().hex,
                event_type="debug" if debug else source,
                payload=payload,
                trigger_source="cron" if source == "cron" else "workbench",
                initiator=uid,
                release_id=release.release_id,
                scheme_id=doc.scheme_id,
                scheme_version=doc.version,
                timeout_ms=timeout * 1000 if timeout else doc.execution_limits.timeout_ms,
                metadata={
                    "graph": doc.model_dump(mode="json"),
                    "debug": debug,
                    "mock_tools": sorted(mocks),
                },
            )
            if ack["accepted"]:
                set_active_release(release)
                self.manager = manager
                self.task = asyncio.create_task(self._run(scheduler, ack["run_id"], payload))
            return ack
        finally:
            if not self.task or self.task.done():
                store.close()
                audit.close()

    async def _run(self, scheduler, rid, payload):
        try:
            await scheduler.run(rid, payload)
        except Exception:
            logger.exception("Graph run failed %s", rid)
            for iid in list(self.factory._instances):
                await self._retire(iid)
            self.manager.store.recover()
        finally:
            set_active_release(None)
            self.manager.store.close()
            self.manager.audit.close()
            self.manager = None
            self.slot.release()

    async def command(self, op, uid, **data):
        if uid != sanitize_uid(uid):
            raise ValueError("无效用户")
        if op == "start":
            if self.task and not self.task.done():
                return {"accepted": False, "code": "RUN_BUSY"}
            try:
                self.slot.acquire(timeout=0)
            except Timeout:
                return {"accepted": False, "code": "RUN_BUSY"}
            try:
                return await self.start(uid, **data)
            finally:
                if self.manager is None:
                    self.slot.release()
        manager = self.manager if self.uid == uid else None
        if op == "stop" and manager:
            return manager.cancel_run(data["run_id"])
        if op == "status":
            return {
                "host": {"alive": True, "ready": True},
                "active_runs": [
                    r.model_dump(
                        include={"run_id", "phase", "scheme_id", "deadline_ms", "created_ms"}
                    )
                    for r in manager.active_runs.values()
                ]
                if manager
                else [],
            }
        return {"accepted": False, "code": "NOT_ACTIVE"}

    async def close(self):
        if self.manager:
            for rid in list(self.manager.active_runs):
                self.manager.cancel_run(rid)
        if self.task:
            await self.task
        for aid in list(self.residents):
            await self._retire(aid)


async def serve():
    pipe, sys.stdout = sys.stdout, sys.stderr
    host = WorkbenchRuntimeHost()
    try:
        while line := await asyncio.to_thread(sys.stdin.buffer.readline):
            try:
                msg = json.loads(line)
                if msg["op"] == "shutdown":
                    print("{}", file=pipe, flush=True)
                    break
                result = await host.command(**msg)
            except (ValueError, OSError) as exc:
                result = {"accepted": False, "code": "INVALID_GRAPH", "message": str(exc)[:4096]}
            except Exception:
                logger.exception("Host command failed")
                result = {"accepted": False, "code": "HOST_ERROR"}
            print(json.dumps(result), file=pipe, flush=True)
    finally:
        await host.close()


if __name__ == "__main__":
    asyncio.run(serve())
