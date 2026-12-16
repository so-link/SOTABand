import asyncio
import fcntl
import logging
from pathlib import Path


class RuntimeSupervisor:
    def __init__(self, runtime_dir, factory, audit=None, *, backoff=(1, 2, 5, 10)):
        self.directory = Path(runtime_dir)
        self.factory = factory
        self.audit = audit
        self.backoff = backoff
        self._lock = None
        self.jobs = {}
        self.residents = set()
        self.started = set()
        self.alive = False
        self.lost = None

    def acquire(self):
        if self._lock:
            raise RuntimeError("host already running")
        self.directory.mkdir(parents=True, exist_ok=True)
        lock = (self.directory / "host.lock").open("a+")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            lock.close()
            raise RuntimeError("host already running") from exc
        self._lock = lock
        self.alive = True

    def release(self):
        if self._lock:
            self._lock.close()
            self._lock = None
        self.alive = False

    @property
    def ready(self):
        return (
            self.alive
            and bool(self.residents)
            and all(self.factory.is_running(a) for a in self.residents)
        )

    async def start(self, release, lost):
        self.release_view = release
        self.lost = lost
        self.residents = {
            aid
            for aid, meta in release.agents.items()
            if meta.lifecycle == "resident" or meta.boundary_role == "dog_coordinator"
        }
        for aid in sorted(
            self.residents, key=lambda a: release.agents[a].boundary_role != "dog_coordinator"
        ):
            try:
                await self.ensure(aid)
            except (RuntimeError, OSError, PermissionError):
                logging.getLogger(__name__).exception("常驻进程启动失败 %s", aid)
            self.jobs[aid] = asyncio.create_task(self._watch(aid))

    async def ensure(self, aid):
        if not self.alive:
            raise RuntimeError("host stopping")
        r = self.release_view
        meta = r.agents[aid]
        result = await self.factory.start(
            aid,
            str(r.code_path("agent", aid).parent),
            role_id=meta.boundary_role,
            allowed_http=meta.allowed_http,
        )
        if not result.get("running"):
            raise RuntimeError(result.get("error", "agent not ready"))
        self.started.add(aid)
        return result

    async def _watch(self, aid):
        attempt = 0
        while self.alive:
            record = self.factory._instances.get(aid)
            if record and self.factory.is_running(aid):
                start = asyncio.get_running_loop().time()
                await record.proc.wait()
                if asyncio.get_running_loop().time() - start >= 30:
                    attempt = 0
            if not self.alive:
                return
            mid, alert = self.lost(aid) or (None, None)
            if self.audit:
                self.audit.record(
                    "supervisor_exit",
                    mid,
                    alert,
                    agent_id=aid,
                    generation=getattr(record, "generation", None),
                )
            while self.alive:
                await asyncio.sleep(self.backoff[min(attempt, len(self.backoff) - 1)])
                attempt += 1
                try:
                    # stop 内等待具体代次退出，on_start 在 ready 前完成重订阅。
                    if record and record is self.factory._instances.get(aid):
                        await self.factory.stop(aid, graceful_timeout=1)
                    result = await self.ensure(aid)
                except (RuntimeError, OSError, PermissionError):
                    logging.getLogger(__name__).exception("重启失败 %s", aid)
                    continue
                if self.audit:
                    self.audit.record(
                        "supervisor_restarted",
                        mid,
                        alert,
                        agent_id=aid,
                        generation=result["generation"],
                        attempt=attempt,
                    )
                break

    async def stop(self):
        self.alive = False
        for task in self.jobs.values():
            task.cancel()
        await asyncio.gather(*self.jobs.values(), return_exceptions=True)
        self.jobs.clear()
        for aid in list(self.started):
            await self.factory.stop(aid, graceful_timeout=1)
        self.started.clear()
