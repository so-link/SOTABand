"""可跨方案复用的模拟研判角色。"""

from core.agent.base import BaseAgent
from core.api import get_api
from tests.platform_base.mocks.mock_05_gateway import Mock05Gateway


class Mock03Garbage(BaseAgent):
    previous = None

    async def execute(self, ctx, observation, **kwargs):
        gateway = Mock05Gateway()
        gateway.log("judge", previous=self.previous, scheme=ctx.mission["scheme_id"])
        self.previous = ctx.mission["mission_id"]
        if gateway.config().get("probe"):
            denied = await self.call_tool("photo_capture", {}, step_id="forbidden")
            try:
                get_api("api-agent-stop").call(agent_id="mock_04_action")
            except PermissionError:
                gateway.log("denied", code=denied["code"])
        result = await self.call_tool(
            "inspect_bbox", {"detections": observation["detections"]}, step_id="inspect"
        )
        if result["phase"] != "SUCCEEDED":
            raise RuntimeError(str(result))
        intent = {
            "alert_id": ctx.mission["alert_id"],
            "observation_id": observation["observation_id"],
            "purpose": "verify_" + observation["type"],
            "goal": "原地核验目标",
            "target": {
                "bbox_hint": result["data"],
                "bearing": "front-right",
                "distance_band": "near",
            },
            "need": {
                "modalities": ["visible", "ir"],
                "view": "overhead",
                "with_context": True,
                "verify_people": True,
            },
            "budget_hint": {"max_iterations": 2, "timeout_ms": ctx.remaining_budget_ms()},
            "forbidden": ["move_body", "leave_route"],
        }
        yield {"event": "result", "data": intent}

    async def on_mission_reset(self, mission_id):
        Mock05Gateway().log("reset", mission_id=mission_id, previous=self.previous)
        self.previous = None
        await super().on_mission_reset(mission_id)
