import asyncio
import logging
from pathlib import Path

from core.agent.factory import agent_factory
from core.api.policy import bind_host
from core.executor.gateway import ToolGateway, ToolResult
from core.mission.manager import MissionManager
from core.mission.models import now_ms
from core.mission.store import MissionStore
from core.observability.mission_audit import MissionAuditStore
from core.policy.cooldown import CooldownTracker
from core.policy.engine import PolicyEngine
from core.resource.governance import set_active_release
from core.runtime.boundaries.dog_coordinator_base import REVOKE_CODES, DogCoordinatorBase
from core.runtime.boundaries.local_trigger import LocalObservationTrigger
from core.runtime.release import LocalWorkspaceReleaseLoader
from core.runtime.supervisor import RuntimeSupervisor
from core.user_db import sqlite3


class DefaultOnboardRuntimeHost:
    def __init__(
        self, runtime, scheme_dir=None, *, loader=None, factory=agent_factory, coordinator=None
    ):
        self.runtime = runtime
        self.loader = loader or LocalWorkspaceReleaseLoader(runtime.release_root, scheme_dir)
        self.factory = factory
        self.supervisor = RuntimeSupervisor(runtime.runtime_dir, factory)
        self.coordinator = coordinator or DogCoordinatorBase(device_id=runtime.device_id)
        self.manager = None
        self.audit = None
        self.store = None
        self.release = None
        self.job = None
        self.dog = None
        self.gateways = {}
        self.participants = set()
        self.interrupted_by_exit = {}
        self.safety_calls = set()

    async def start(self):
        self.supervisor.acquire()
        try:
            bind_host(True)
            self.gateways.clear()
            self.release = r = self.loader.load()
            set_active_release(r)
            directory = Path(self.runtime.runtime_dir)
            self.supervisor.audit = self.audit = MissionAuditStore(directory / "audit.db")
            for rid, manifest in r.manifests.items():
                self.audit.record("boundary_verified", resource_id=rid, sha256=manifest.sha256)
            self.store = MissionStore(directory / "mission.db")
            self.manager = MissionManager(self.store, cancel=self._cancel, audit=self.audit)
            self.manager.startup()
            self.coordinator.revoke = self.manager.revoke
            self.trigger_source = LocalObservationTrigger(self.manager, r.schemes)
            self.capabilities = set(r.capabilities)
            self.dog = next(
                (aid for aid, a in r.agents.items() if a.boundary_role == "dog_coordinator"), None
            )
            self.schemes = {s.scheme_id: s for s in r.schemes}
            for s in r.schemes:
                policy = PolicyEngine(
                    s,
                    r.tools,
                    self.manager.provider,
                    CooldownTracker(self.store),
                    device_model=r.device_model,
                    audit=self.audit,
                )
                self.gateways[s.scheme_id] = ToolGateway(
                    policy, release=r, audit=self.audit, coordinator=self.coordinator
                )
            self.factory.set_rpc_interceptor(self._bus)
            self.factory.set_publish_interceptor(self._bus)
            self.factory.set_tool_gateway_handler(self._tool)
            self.factory.set_api_denial_handler(self._api_denied)
            if self.dog:
                await self.coordinator.on_start()
            await self.supervisor.start(r, self._supervisor_lost)
            self._ready()
            self.monitor = asyncio.create_task(self._monitor())
        except BaseException:
            await self.stop()
            raise

    def _ready(self):
        if (
            self.dog
            and self.supervisor.ready
            and self.manager.healthy
            and not self.manager.draining
        ):
            state = self.manager.authority
            if state.status == "SUSPENDED" or state.yield_reason == "PROCESS_EXIT":
                self.manager.local_ready()

    async def _monitor(self):
        sweep_at = 0
        while self.supervisor.alive:
            self._ready()
            if now_ms() >= sweep_at:
                sweep_at = now_ms() + 1000
                try:
                    self.manager.outbox.expire()
                except (sqlite3.Error, OSError):
                    logging.getLogger(__name__).exception("补报库不可写")
                    self.manager.healthy = False
                    if self.manager.active:
                        self.manager.revoke("STORAGE_FAILURE")
            if self.manager.active:
                for aid in self.participants:
                    if not self.factory.is_running(aid):
                        self._lost(aid)
                        break
            await asyncio.sleep(0.1)

    def _lost(self, aid):
        if self.manager.authority.status == "LOCAL_HELD":
            # 监控循环可能先于 supervisor 发现退出。保留被打断的任务供自愈审计关联。
            mission = self.manager.active
            if mission and aid in self.supervisor.residents:
                self.interrupted_by_exit[aid] = (mission.mission_id, mission.alert_id)
            self.manager.revoke("PROCESS_EXIT")

    def _supervisor_lost(self, aid):
        self._lost(aid)
        return self.interrupted_by_exit.pop(aid, None)

    def status(self):
        m = self.manager.active if self.manager else None
        return {
            "alive": self.supervisor.alive,
            "enabled_scheme_count": len(self.release.schemes) if self.release else 0,
            "boundary": {
                "agent_id": self.dog,
                "alive": bool(self.dog and self.factory.is_process_alive(self.dog)),
                "ready": bool(self.dog and self.factory.is_running(self.dog)),
            },
            "ready": bool(
                self.dog
                and self.supervisor.ready
                and self.manager.healthy
                and not self.manager.draining
                and self.manager.authority.status == "LOCAL_HELD"
            ),
            "release_id": self.release.release_id if self.release else None,
            "authority": self.manager.authority.model_dump() if self.manager else None,
            "mission": m.model_dump() if m else None,
        }

    async def abort(self, mission_id, authority_epoch):
        m = self.manager.active
        if not m or mission_id != m.mission_id or authority_epoch != m.authority_epoch:
            return {"ok": False, "code": "SUPERSEDED"}
        self.manager.record_audit("abort_requested", m, authority_epoch=authority_epoch)
        draining = self.manager.revoke("OPS_ABORT")
        if draining is not None:
            await draining
        return {"ok": True, "phase": m.phase}

    async def trigger(self, observation):
        if not self.status()["ready"]:
            return {"accepted": False, "code": "NOT_READY"}
        result = self.trigger_source.submit(observation)
        if result["accepted"]:
            self.job = asyncio.create_task(self._run(self.manager.active, observation))
        return result

    async def _run(self, m, observation):
        s = self.schemes[m.scheme_id]
        try:
            for binding in s.roles.values():
                if self.manager.active is not m:
                    return
                if binding.agent_id in self.supervisor.residents:
                    if not self.factory.is_running(binding.agent_id):
                        self._lost(binding.agent_id)
                        return
                else:
                    await self.supervisor.ensure(binding.agent_id)
                self.participants.add(binding.agent_id)
            if self.manager.active is not m:
                return
            response = await self.factory.call_agent(
                "host",
                s.roles[s.entry_role].agent_id,
                "observation",
                {"observation": observation},
                timeout=max(0.01, (m.deadline_ms - now_ms()) / 1000),
                mission=m.model_dump(),
            )
            if self.manager.active is not m:
                return
            # EOF 可能先于 supervisor 的 wait() 唤醒嵌套 RPC。
            if any(not self.factory.is_running(a) for a in self.participants):
                self.manager.revoke("PROCESS_EXIT")
                return
            result = response.get("result")
            if (
                not response.get("ok")
                or not isinstance(result, dict)
                or not result.get("disposition")
            ):
                self.manager.revoke("TIMEOUT" if now_ms() >= m.deadline_ms else "ENTRY_FAILED")
            else:
                self.manager.finish(m.mission_id, str(result["disposition"]))
        except Exception:
            logging.getLogger(__name__).exception("入口执行异常")
            if self.manager.active is m:
                self.manager.revoke("ENTRY_FAILED")

    def _bind(self, frame):
        m = self.manager.active
        env = frame["mission"]
        if (
            not m
            or m.mission_id != env.get("mission_id")
            or now_ms() >= m.deadline_ms
            or not self.supervisor.ready
            or any(not self.factory.is_running(a) for a in self.participants)
        ):
            raise PermissionError("SUPERSEDED")
        s = self.schemes[m.scheme_id]
        roles = {b.agent_id: key for key, b in s.roles.items()}
        aid = env["caller_agent_id"]
        if env["role_id"] or aid != "host":
            if aid not in self.participants:
                raise PermissionError("unexpected participant")
            env["role_id"] = roles[aid]
        env.update(
            mission_id=m.mission_id,
            scheme_id=m.scheme_id,
            alert_id=m.alert_id,
            authority_epoch=m.authority_epoch,
            deadline_ms=m.deadline_ms,
        )
        return s, roles, self.gateways[m.scheme_id]

    def _bus(self, frame):
        s, roles, gateway = self._bind(frame)
        env = frame["mission"]
        target = frame["to"]
        role = roles.get(target)
        kind = "rpc" if frame["type"] == "agent_call" else "publish"
        method = frame.get("method") if kind == "rpc" else frame.get("channel")
        if not env["role_id"]:
            if role != s.entry_role or method != "observation" or kind != "rpc":
                raise PermissionError("invalid entry")
        else:
            decision = gateway.policy.authorize_bus_call(
                frame["from"], env["role_id"], target, role, method, kind, env
            )
            if not decision.allowed:
                raise PermissionError(decision.code)
        self.audit.record(
            "rpc_dispatched",
            env["mission_id"],
            env["alert_id"],
            caller=frame["from"],
            target=target,
            method=method,
            kind=kind,
            req_id=env["req_id"],
        )

    def _api_denied(self, agent_id, frame):
        m = self.manager.active
        if not (m and agent_id in self.participants and frame.get("mission_id") == m.mission_id):
            m = None
        self.manager.record_audit(
            "policy_denied",
            m,
            caller=agent_id,
            api_id=str(frame.get("api_id"))[:128],
            code="POLICY_FORBIDDEN",
        )

    async def _tool(self, frame):
        env = frame["mission"]
        tool = frame["tool_id"]
        params = frame["params"]
        if (
            frame["from"] == self.dog
            and tool == "__authority_signal__"
            and params.get("code") in REVOKE_CODES
        ):
            self.manager.revoke(params["code"])
            return {"ok": True}
        if frame["from"] == self.dog and tool == "__local_released__":
            if not self.supervisor.ready or self.manager.active:
                return {"ok": False}
            self.manager.local_ready()
            return {"ok": self.manager.healthy}
        if frame["from"] == self.dog and tool == "__capabilities__":
            updated = set(params["capabilities"])
            self.capabilities.clear()
            self.capabilities.update(updated)
            return {"ok": True}
        meta = self.release.tools.get(tool)
        if meta and meta.risk_level == "SAFE":
            gateway = next(iter(self.gateways.values()))
            env.pop("request_id", None)
            # 急停先使旧代次失效。其派发必须独立于正在撤销的任务树。
            if tool == "robot_sdk_emergency_stop":
                self.manager.revoke("ESTOP")
            task = asyncio.create_task(
                gateway.call(frame["from"], env["role_id"], tool, params, env, self.capabilities)
            )
            self.safety_calls.add(task)
            task.add_done_callback(self.safety_calls.discard)
            return (await asyncio.shield(task)).model_dump()
        else:
            try:
                scheme, _, gateway = self._bind(frame)
                if tool == "__record_review__":
                    if env["role_id"] != scheme.entry_role:
                        raise PermissionError("POLICY_FORBIDDEN")
                    return {"ok": self.manager.record_review(env["mission_id"], scheme)}
            except PermissionError as exc:
                self.audit.record(
                    "policy_denied", env.get("mission_id"), code=str(exc), tool_id=tool
                )
                return ToolResult.normalize(
                    tool, env, {"phase": "REJECTED", "code": str(exc)}
                ).model_dump()
        env.pop("request_id", None)
        result = await gateway.call(
            frame["from"], env["role_id"], tool, params, env, self.capabilities
        )
        return result.model_dump()

    async def _cancel(self, mid):
        if self.job and not self.job.done():
            self.job.cancel()

        async def clear(aid):
            def record_ack(reply):
                self.audit.record("cancel_ack", mid, agent_id=aid, stage=reply["stage"])

            if self.factory.is_running(aid):
                if aid in self.supervisor.residents:
                    await self.factory.mission_reset(aid, mid, on_ack=record_ack)
                else:
                    try:
                        await self.factory.cancel_scope(aid, mission_id=mid, on_ack=record_ack)
                    finally:
                        await self.factory.stop(aid, graceful_timeout=1)

        try:
            results = await asyncio.gather(
                *(clear(a) for a in self.participants), return_exceptions=True
            )
            if self.job:
                await asyncio.gather(self.job, return_exceptions=True)
            failures = [result for result in results if isinstance(result, BaseException)]
            if failures:
                raise RuntimeError("cancel failed") from failures[0]
        finally:
            self.participants.clear()
            self.coordinator.forget_mission(mid)

    async def stop(self):
        if not self.supervisor.alive:
            return
        bind_host(False)
        if hasattr(self, "monitor"):
            self.monitor.cancel()
            await asyncio.gather(self.monitor, return_exceptions=True)
        if self.manager:
            if self.manager.active:
                self.manager.revoke("HOST_STOP")
            if self.manager.draining:
                await self.manager.draining
        await self.supervisor.stop()
        if self.safety_calls:
            await asyncio.gather(*self.safety_calls, return_exceptions=True)
        if self.dog:
            await self.coordinator.on_stop()
        self.factory.set_rpc_interceptor(None)
        self.factory.set_publish_interceptor(None)
        self.factory.set_tool_gateway_handler(None)
        self.factory.set_api_denial_handler(None)
        set_active_release(None)
        if self.audit:
            self.audit.close()
        if self.store:
            self.store.close()
        self.supervisor.release()
