"""Create disposable releases with real processes and typed approvals."""

import hashlib
import json

from config.settings import RuntimeConfig, settings
from core.agent.factory import AgentFactory
from core.runtime.host import DefaultOnboardRuntimeHost

AGENT = """
import asyncio
from core.agent.base import BaseAgent

class Handler(BaseAgent):
    async def execute(self, ctx, **kwargs):
        data=kwargs.get('payload',{})
        if data.get('wait'):
            await asyncio.sleep(100)
        if 'tool' in data:
            data=await self.call_tool(data['tool'], {'x':2}, operation_id=data.get('key'))
        if 'to' in data:
            data=await self._bus.call_agent(data['to'],data['method'],{'payload':data['args']})
        if 'op' in data:
            data=await self.runtime_call(data['op'],data['params'])
        yield {'event':'result','data':data}
"""
TOOL = "def execute(x): return {'status':'success','data':x+1}"


def event(key="one", **payload):
    return {"event_type": "test", "event_id": key, "payload": payload}


class Workspace:
    def __init__(self, tmp_path, monkeypatch):
        self.root = tmp_path / "release"
        self.root.mkdir()
        self.runtime = RuntimeConfig(
            mode="onboard", release_root=self.root, runtime_dir=tmp_path / "run"
        )
        monkeypatch.setattr(settings, "runtime", self.runtime)
        self.scheme = {
            "scheme_id": "demo",
            "enabled": True,
            "entry_role": "start",
            "trigger_types": ["test"],
            "roles": {"start": {"agent_id": "entry", "allowed_tools": ["compute"]}},
        }
        self.config = {}
        self.rows = {"agent": {}, "tool": {}}
        self.approvals = []
        self.add("agent", "entry", AGENT)
        self.add("tool", "compute", TOOL)

    def add(self, kind, name, code, **meta):
        dest = self.root / f"{kind}s" / "implementations" / name / f"{kind}.py"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(code, encoding="utf-8", newline="\n")
        self.rows[kind][name] = {"id": name, "governance": meta}
        return dest

    def approve(self, kind, name, *permissions, imports=()):
        data = (self.root / f"{kind}s" / "implementations" / name / f"{kind}.py").read_bytes()
        self.approvals.append(
            {
                "resource_kind": kind,
                "resource_id": name,
                "sha256": hashlib.sha256(data).hexdigest(),
                "allowed_imports": imports,
                "approved_permissions": permissions,
            }
        )

    def service(self, code=AGENT):
        path = self.add("agent", "listener", code, lifecycle="resident")
        self.config["services"] = [{"service_id": "svc", "agent_id": "listener", "critical": True}]
        return path

    def save(self):
        for kind, rows in self.rows.items():
            (self.root / f"{kind}s" / "registry.json").write_text(json.dumps(list(rows.values())))
        (self.root / "schemes").mkdir(exist_ok=True)
        (self.root / "schemes/demo.json").write_text(json.dumps(self.scheme))
        (self.root / "deployment.json").write_text(json.dumps(self.config))
        (self.root / "trusted_boundaries.json").write_text(json.dumps(self.approvals))

    def host(self):
        self.save()
        host = DefaultOnboardRuntimeHost(self.runtime, factory=AgentFactory())
        host.supervisor.backoff = (0.1,)
        return host
