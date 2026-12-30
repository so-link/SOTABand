"""Own the process bindings, Run admission, dispatch fences and shutdown order."""

import asyncio
import logging
from dataclasses import dataclass, field
from pathlib import Path

from core.agent.factory import agent_factory
from core.agent.protocol import validate_runtime_request
from core.api.policy import bind_host
from core.executor.gateway import ToolGateway
from core.observability.run_audit import RunAuditStore
from core.resource.governance import set_active_release
from core.run.manager import RunManager
from core.run.store import RunStore
from core.runtime.access_control import Principal, RunBinding
from core.runtime.graph_executor import GraphNodeExecutor
from core.runtime.graph_scheduler import GraphScheduler
from core.runtime.release import LocalWorkspaceReleaseLoader
from core.runtime.supervisor import RuntimeSupervisor
from core.scheme.matcher import SchemeMatcher
from core.scheme.models import AnyScheme, GraphScheme


@dataclass
class Participants:
    scheme: AnyScheme
    dependencies: dict[str, Principal]
    bindings: dict[str, RunBinding] = field(default_factory=dict)
    requests: dict[str, str] = field(default_factory=dict)
    job: asyncio.Task | None = None
    graph: GraphNodeExecutor | None = None


class DefaultOnboardRuntimeHost:
    def __init__(self, runtime, scheme_dir=None, *, loader=None, factory=agent_factory):
        self.runtime = runtime
        self.loader = loader or LocalWorkspaceReleaseLoader(runtime.release_root, scheme_dir)
        self.factory = factory
        self.supervisor = RuntimeSupervisor(runtime.runtime_dir, factory)
        self.manager = self.audit = self.store = self.release = self.monitor = None
        self.participants: dict[str, Participants] = {}
        self.graph_jobs = set()
        self.services = {}
        self.accepting = False

    async def start(self):
        self.supervisor.acquire()
        try:
            bind_host(True)
            directory = Path(self.runtime.runtime_dir)
            self.supervisor.audit = self.audit = RunAuditStore(directory / "run_audit.db")
            try:
                self.release = r = self.loader.load()
            except (PermissionError, ValueError) as exc:
                self.audit.record("release_denied", error_type=type(exc).__name__)
                raise
            set_active_release(r)
            self.store = RunStore(directory / "run.db")
            self.manager = RunManager(self.store, cleanup=self._cleanup, audit=self.audit)
            self.manager.startup()
            self.matcher = SchemeMatcher(r.schemes)
            self.services = {s.agent_id: s for s in r.services}
            self.access = r.access_control(self._current, self._valid)
            self.gateway = ToolGateway(r, self.access, self.manager, self.audit)
            self.factory.set_rpc_interceptor(self._bus)
            self.factory.set_publish_interceptor(self._bus)
            self.factory.set_delivery_guard(self._deliverable)
            self.factory.set_tool_gateway_handler(self._tool)
            self.factory.set_api_denial_handler(self._api_denied)
            self.factory.set_runtime_call_handler(
                self._runtime, access=self.access, resolve_target=self._resolve
            )
            await self.supervisor.start(r, self._lost)
            self.accepting = True
            self.monitor = asyncio.create_task(self._monitor())
        except BaseException:
            await self.stop()
            raise

    def _principal(self, aid):
        record = self.factory._instances.get(aid)
        if record is None or not self.factory.is_running(aid):
            raise PermissionError("ACCESS_DENIED")
        service = self.services.get(aid)
        return Principal(
            record.agent_id,
            record.instance_id,
            record.generation,
            service.service_id if service else None,
        )

    def _current(self, p):
        try:
            return self.supervisor.alive and self._principal(p.instance_id) == p
        except PermissionError:
            return False

    def _live(self, group):
        if group.graph and any(
            self.factory._instances.get(rec.instance_id) is not rec
            or not self.factory.is_running(rec.instance_id)
            for rec in group.graph.instances.values()
        ):
            return False
        return all(self._current(p) for p in group.dependencies.values()) and all(
            self._current(b.principal) for b in group.bindings.values()
        )

    def _valid(self, rid):
        return (
            self.manager.can_dispatch(rid)
            and rid in self.participants
            and self._live(self.participants[rid])
        )

    def _lost(self, aid, record):
        for rid, g in self.participants.items():
            if (
                record
                and aid in g.dependencies
                and g.dependencies[aid].generation != record.generation
            ):
                continue
            if aid in g.dependencies or aid in g.bindings:
                self.manager.cancel_run(rid, "PROCESS_EXIT")
                return rid

    async def _monitor(self):
        while self.supervisor.alive:
            self.manager.expire_due()
            for rid, group in self.participants.items():
                if not self.manager.healthy:
                    self.manager.cancel_run(rid, "STORAGE_FAILURE")
                elif not self._live(group):
                    self.manager.cancel_run(rid, "PROCESS_EXIT")
            await asyncio.sleep(0.05)

    def status(self):
        ready = bool(self.accepting and self.supervisor.ready and self.manager.healthy)
        return {
            "ready": ready,
            "host": {
                "alive": self.supervisor.alive,
                "ready": ready,
                "release_id": self.release.release_id if self.release else None,
            },
            "services": [
                {
                    "service_id": s.service_id,
                    "agent_id": aid,
                    "critical": s.critical,
                    "ready": self.factory.is_running(aid),
                }
                for aid, s in self.services.items()
            ],
            "enabled_scheme_count": len(self.release.schemes) if self.release else 0,
            "active_runs": [r.model_dump() for r in self.manager.active_runs.values()]
            if self.manager
            else [],
            "max_active_runs": RunManager.max_active_runs,
        }

    def _resolve(self, rec, operation, params):
        service = self.services.get(rec.agent_id)
        if not service or not self.accepting:
            self.audit.record("runtime_denied", actor=rec.agent_id, operation=operation)
            raise PermissionError
        if operation == "run.start":
            target = self.matcher.match(params["event_type"]).scheme
        else:
            target = self.manager.active_runs.get(params["run_id"]) or self.store.get(
                params["run_id"]
            )
        if (
            not target
            or not self.access.authorize_runtime_call(
                self._principal(rec.agent_id), operation, target.scheme_id
            ).allowed
        ):
            self.audit.record("runtime_denied", actor=service.service_id, operation=operation)
            raise PermissionError
        return service.service_id, target.scheme_id

    async def _runtime(self, request):
        op, params, sid = request["operation"], request["params"], request["service_id"]
        self.audit.record(
            "runtime_call",
            params.get("run_id"),
            actor=sid,
            operation=op,
            request_id=request["request_id"],
            generation=request["instance_generation"],
        )
        if op == "run.start":
            return await self.trigger(params, source="service:" + sid)
        rid = params["run_id"]
        if op == "run.cancel":
            return await self.cancel(rid, params.get("reason", "CANCELLED"))
        return (self.manager.active_runs.get(rid) or self.store.get(rid)).model_dump()

    def result(self, run_id):
        run = self.store.get(run_id)
        if run is None:
            return None
        return run.model_dump(
            include={
                "run_id",
                "phase",
                "result",
                "termination_reason",
                "result_summary",
            }
        )

    async def cancel(self, run_id, reason="CANCELLED"):
        return self.manager.cancel_run(run_id, reason)

    async def trigger(self, event, *, source="ops"):
        try:
            validate_runtime_request("host", "run.start", event)
        except ValueError:
            return {"accepted": False, "code": "INVALID_REQUEST"}
        if not self.status()["ready"]:
            return {"accepted": False, "code": "NOT_READY"}
        match = self.matcher.match(event["event_type"])
        if not match.allowed:
            return {"accepted": False, "code": match.code}
        s = match.scheme
        if isinstance(s, GraphScheme):
            return self._trigger_graph(s, event, source)
        deps = {
            aid: self._principal(aid)
            for aid, service in self.services.items()
            if service.critical
            or service.service_id in s.infra_deps
            or source == "service:" + service.service_id
            or any(b.agent_id == aid for b in s.roles.values())
        }
        result = self.manager.start_run(
            **event,
            trigger_source=source,
            initiator=source,
            release_id=self.release.release_id,
            scheme_id=s.scheme_id,
            scheme_version=s.version,
            timeout_ms=s.execution_limits.timeout_ms,
        )
        if result["code"] == "CREATED":
            rid = result["run_id"]
            group = self.participants[rid] = Participants(s, deps)
            group.job = asyncio.create_task(self._run(rid, group, event))
        return result

    def _trigger_graph(self, scheme, event, source):
        plan = self.release.plans[scheme.scheme_id]
        deps = {
            aid: self._principal(aid)
            for aid, service in self.services.items()
            if service.critical
            or service.service_id in scheme.infra_deps
            or source == "service:" + service.service_id
            or aid in plan.required_agents
        }
        executor = GraphNodeExecutor(
            plan,
            self.factory,
            self.gateway,
            tool_contracts=self.release.tool_contracts,
        )
        result = self.manager.start_run(
            **event,
            trigger_source=source,
            initiator=source,
            release_id=self.release.release_id,
            scheme_id=scheme.scheme_id,
            scheme_version=scheme.version,
            timeout_ms=scheme.execution_limits.timeout_ms,
            metadata={"graph": scheme.model_dump(mode="json")},
        )
        if result["code"] != "CREATED":
            return result
        rid = result["run_id"]
        group = self.participants[rid] = Participants(scheme, deps, graph=executor)

        async def execute(activation):
            if not self._valid(rid):
                self.manager.cancel_run(rid, "PROCESS_EXIT")
                raise RuntimeError("PROCESS_EXIT")
            return await executor(activation)

        async def cleanup(run_id):
            # A restarted service must never receive a reset for the old generation.
            async def reset(rec):
                aid = rec.agent_id
                if self.factory._instances.get(aid) is not rec or not self._current(deps[aid]):
                    return
                try:
                    if (await self.factory.run_reset(aid, run_id, timeout=2)).get("ok"):
                        self.audit.record("run_reset", run_id, actor=aid)
                        return
                except Exception:
                    logging.getLogger(__name__).exception("Reset failed: %s", aid)
                self.audit.record("instance_isolated", run_id, actor=aid)
                if self.factory._instances.get(aid) is rec:
                    await self.factory.stop(aid, graceful_timeout=1, expected=rec)

            await executor.close(run_id, reset_resident=reset)

        scheduler = GraphScheduler(plan, self.manager, execute, cleanup=cleanup)
        group.job = asyncio.create_task(self._run_graph(scheduler, rid, event["payload"]))
        self.graph_jobs.add(group.job)
        group.job.add_done_callback(self.graph_jobs.discard)
        return result

    async def _run_graph(self, scheduler, rid, payload):
        try:
            await scheduler.run(rid, payload)
        except Exception:
            logging.getLogger(__name__).exception("Graph run failed %s", rid)
            self.manager.finish(rid, succeeded=False, summary="GRAPH_FAILED")

    async def _run(self, rid, g, event):
        s = g.scheme
        try:
            for role, b in s.roles.items():
                if b.agent_id not in self.services:
                    await self.supervisor.ensure(b.agent_id)
                g.bindings[b.agent_id] = RunBinding(
                    rid, self._principal(b.agent_id), role, frozenset(b.allowed_tools)
                )
            if not self.manager.mark_running(rid):
                self.manager.cancel_run(rid, "START_FAILED")
                return
            # RunManager owns the entry deadline. An independent event-loop timer
            # can fire before the Run clock reaches it and report a spurious failure.
            reply = await self.factory.call_agent(
                "host",
                s.roles[s.entry_role].agent_id,
                "run",
                event,
                timeout=None,
                run={"run_id": rid},
            )
            if not self._live(g):
                self.manager.cancel_run(rid, "PROCESS_EXIT")
            else:
                ok = bool(reply.get("ok"))
                self.manager.finish(
                    rid,
                    succeeded=ok,
                    summary=str(reply.get("result" if ok else "error", ""))[:2048],
                )
        except Exception:
            logging.getLogger(__name__).exception("Run failed %s", rid)
            self.manager.finish(rid, succeeded=False, summary="ENTRY_FAILED")

    def _caller(self, ctx):
        principal = self._principal(ctx["caller_agent_id"])
        if (
            principal.instance_id != ctx["caller_instance_id"]
            or principal.generation != ctx["instance_generation"]
        ):
            raise PermissionError("ACCESS_DENIED")
        rid = ctx.get("run_id")
        if rid is None:
            if ctx.get("parent_call_id") or not principal.service_id:
                raise PermissionError("ACCESS_DENIED")
            ctx.update(scope="service", service_id=principal.service_id)
            return principal, None
        group = self.participants.get(rid)
        if not group or group.requests.get(ctx.get("parent_call_id")) != principal.agent_id:
            raise PermissionError("ACCESS_DENIED")
        binding = group.bindings.get(principal.agent_id)
        if not binding or binding.principal != principal or not self._valid(rid):
            raise PermissionError("ACCESS_DENIED")
        ctx.update(
            scope="run",
            role_id=binding.role_id,
            scheme_id=group.scheme.scheme_id,
            deadline_ms=self.manager.active_runs[rid].deadline_ms,
        )
        return principal, binding

    def _bus(self, frame):
        try:
            self._authorize_route(frame)
        except PermissionError:
            self.audit.record(
                "rpc_denied" if frame["type"] == "agent_call" else "publish_denied",
                frame["run"].get("run_id"),
                actor=frame["from"],
                target=frame["to"],
                code="ACCESS_DENIED",
            )
            raise

    def _authorize_route(self, frame):
        ctx = frame["run"]
        rid = ctx.get("run_id")
        if not self._valid(rid):
            raise PermissionError("ACCESS_DENIED")
        group = self.participants[rid]
        target = group.bindings.get(frame["to"])
        rpc = frame["type"] == "agent_call"
        method = frame.get("method" if rpc else "channel")
        if not target:
            raise PermissionError("ACCESS_DENIED")
        if "instance_generation" not in ctx:
            if (
                not rpc
                or frame["from"] != "host"
                or method != "run"
                or target.role_id != group.scheme.entry_role
            ):
                raise PermissionError("ACCESS_DENIED")
        else:
            _, source = self._caller(ctx)
            authorize = self.access.authorize_agent_call if rpc else self.access.authorize_publish
            if not authorize(rid, source, target, group.scheme.edges, method).allowed:
                raise PermissionError("ACCESS_DENIED")
        ctx.update(
            scope="run",
            scheme_id=group.scheme.scheme_id,
            scheme_version=group.scheme.version,
            release_id=self.release.release_id,
            deadline_ms=self.manager.active_runs[rid].deadline_ms,
        )
        group.requests[ctx["req_id"]] = target.principal.agent_id
        self.audit.record(
            "rpc_dispatched" if rpc else "publish_queued",
            rid,
            actor=frame["from"],
            target=frame["to"],
            method=method,
            request_id=ctx["req_id"],
            parent_call_id=ctx.get("parent_call_id"),
        )

    def _deliverable(self, rec, frame):
        ctx = frame["run"]
        rid = ctx["run_id"]
        return (
            self._valid(rid) and self.participants[rid].requests.get(ctx["req_id"]) == rec.agent_id
        )

    def _api_denied(self, aid, frame):
        self.audit.report(
            aid,
            "api_denied",
            {"api_id": str(frame.get("api_id"))[:128]},
            run_id=frame.get("run_id"),
        )

    async def _tool(self, frame):
        ctx = frame["run"]
        try:
            principal, binding = self._caller(ctx)
        except PermissionError:
            # The factory binds "from" to the process, independent of the rejected context.
            return self.gateway.reject(
                ctx, frame.get("from", "unknown"), frame.get("tool_id"), "ACCESS_DENIED"
            ).model_dump()
        result = await self.gateway.call(principal, frame["tool_id"], frame["params"], ctx, binding)
        return result.model_dump()

    async def _cleanup(self, rid):
        g = self.participants[rid]
        if g.graph:
            # GraphScheduler already drained its tasks and process adapter. Its
            # own job awaits this manager transition and cannot be joined here.
            self.participants.pop(rid)
            return
        if g.job and not g.job.done():
            g.job.cancel()
            # The job can itself be waiting for a child cancellation acknowledgement.
            # Drain it alongside the instance reset/stop so a stalled child is reaped.

        async def clear(aid):
            record = self.factory._instances.get(aid)
            if not record:
                return
            if aid in self.services:
                if not self._current(g.dependencies[aid]):
                    return
                try:
                    reply = await self.factory.run_reset(aid, rid, timeout=2)
                    if reply.get("ok") is True:
                        self.audit.record("run_reset", rid, actor=aid)
                        return
                except Exception:
                    logging.getLogger(__name__).exception("Reset failed: %s", aid)
                self.audit.record("instance_isolated", rid, actor=aid)
            if record is self.factory._instances.get(aid):
                await self.factory.stop(aid, graceful_timeout=1, expected=record)

        await asyncio.gather(*(clear(b.agent_id) for b in g.scheme.roles.values()))
        if g.job:
            await asyncio.gather(g.job, return_exceptions=True)
        self.participants.pop(rid)

    async def stop(self):
        if not self.supervisor.alive:
            return
        self.accepting = False
        if self.monitor:
            self.monitor.cancel()
            await asyncio.gather(self.monitor, return_exceptions=True)
        if self.manager:
            for rid in list(self.manager.active_runs):
                self.manager.cancel_run(rid, "HOST_STOP")
                await self.manager.wait_stopped(rid)
        await asyncio.gather(*self.graph_jobs, return_exceptions=True)
        await self.supervisor.stop()
        self.factory.set_rpc_interceptor(None)
        self.factory.set_publish_interceptor(None)
        self.factory.set_delivery_guard(None)
        self.factory.set_tool_gateway_handler(None)
        self.factory.set_runtime_call_handler(None)
        self.factory.set_api_denial_handler(None)
        bind_host(False)
        set_active_release(None)
        if self.audit:
            self.audit.close()
        if self.store:
            self.store.close()
        self.supervisor.release()
