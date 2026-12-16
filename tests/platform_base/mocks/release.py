"""用临时实现目录装配两个共享常驻角色的方案。"""

import asyncio
import json
from pathlib import Path

from core.runtime.boundaries.dog_coordinator_base import DogCoordinatorBase
from core.scheme.models import TaskScheme
from core.scheme.store import SchemeStore

DOG = "mock_04_action"
ENTRY = "mock_03_entry"
JUDGE = "mock_03_garbage"
ACTIONS = {"ptz_position_set": "ptz", "photo_capture": "visible", "thermal_measure_once": "ir"}


class MockCoordinator(DogCoordinatorBase):
    def __init__(self, gateway):
        super().__init__()
        self.gateway = gateway

    async def query_status(self, request_id):
        reply = self.gateway.query_status(request_id)
        if self.gateway.config().get("late_reply"):
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                # 已经到达的遥测晚于撤权才被交还给 ToolGateway。
                self.gateway.log("late_tool", request_id=request_id)
        return reply

    async def dispatch(self, tool_id, params, envelope, send, *, policy=None):
        self.gateway.log("queued", tool=tool_id, step=envelope["step_id"])
        try:
            return await super().dispatch(tool_id, params, envelope, send, policy=policy)
        except asyncio.CancelledError:
            self.gateway.log("withdrawn", step=envelope["step_id"])
            raise


def build_release(root, model="HM2", timeout=15000):
    agents = {
        ENTRY: {"lifecycle": "resident"},
        JUDGE: {"lifecycle": "resident"},
        DOG: {
            "lifecycle": "resident",
            "boundary_role": "dog_coordinator",
            "access_mode": "boundary",
        },
    }
    tools = {
        k: {
            "risk_level": "R1",
            "tool_class": "hardware_exclusive",
            "allowed_callers": ["dog"],
            "requires_capabilities": [cap],
        }
        for k, cap in ACTIONS.items()
    }
    tools["robot_stop"] = {"risk_level": "SAFE", "tool_class": "hardware_exclusive"}
    tools["inspect_bbox"] = {"risk_level": "R0", "allowed_callers": ["judge"]}
    for kind, resources in (("agent", agents), ("tool", tools)):
        directory = root / (kind + "s")
        rows = []
        for rid, meta in resources.items():
            rows.append({"id": rid, "governance": meta})
            folder = directory / "implementations" / rid
            folder.mkdir(parents=True)
            if kind == "agent":
                code = Path(__file__).with_name(rid + ".py").read_text()
            elif rid == "inspect_bbox":
                code = 'def execute(detections): return {"status":"success","data":detections[0]["bbox"]}'
            else:
                code = f"""from tests.platform_base.mocks.mock_05_gateway import Mock05Gateway

def execute(**params):
    return Mock05Gateway().execute("{rid}",params)
"""
            (folder / (kind + ".py")).write_text(code)
        (directory / "registry.json").write_text(json.dumps(rows))
    (root / "device.json").write_text(
        json.dumps({"model": model, "capabilities": list(ACTIONS.values())})
    )
    for trigger in ("garbage", "fire_cabinet_check"):
        scheme = TaskScheme(
            scheme_id=trigger,
            enabled=True,
            trigger_types=[trigger],
            entry_role="entry",
            roles={
                "entry": {"agent_id": ENTRY},
                "judge": {"agent_id": JUDGE, "allowed_tools": ["inspect_bbox"]},
                "dog": {
                    "agent_id": DOG,
                    "allowed_tools": [*ACTIONS, "robot_stop"],
                    "max_risk_level": "R1",
                },
            },
            edges=[
                {"from_role": "entry", "to_role": "judge", "methods": ["judge"]},
                {"from_role": "entry", "to_role": "dog", "methods": ["collect"]},
            ],
            infra_deps=["dog_coordinator"],
            policy_ceiling={"mission_timeout_ms": timeout},
        )
        SchemeStore(root / "schemes").save(scheme)
