"""02 校验和复审均由入口负责，04 不持有循环计数。"""

import asyncio

from core.agent.base import BaseAgent
from tests.platform_base.mocks.mock_05_gateway import Mock05Gateway


class Mock03Entry(BaseAgent):
    async def execute(self, ctx, observation, **kwargs):
        if not all(observation.get(k) for k in ("observation_id", "detections", "type")):
            raise ValueError("INVALID_OBSERVATION")
        gateway = Mock05Gateway()
        gateway.log("entry", mid=ctx.mission["mission_id"])
        if gateway.config().get("hang") == "entry":
            await ctx.cancel_event.wait()
            return
        response = await self._bus.call_agent(
            "mock_03_garbage", "judge", {"observation": observation}
        )
        if not response["ok"]:
            raise RuntimeError(response["error"])
        intent = response["result"]
        for attempt in range(2):
            if ctx.cancel_event.is_set() or not ctx.remaining_budget_ms():
                raise asyncio.CancelledError
            review = await self._bus.tool_gateway_call("__record_review__", {})
            if not review["ok"] or not review["result"]["ok"]:
                return
            response = await self._bus.call_agent("mock_04_action", "collect", {"intent": intent})
            if not response["ok"]:
                raise RuntimeError(response["error"])
            packet = response["result"]
            gateway.log("packet", **packet)
            if packet["status"] == "INTERRUPTED" or packet["code"] == "TIMEOUT":
                return
            if packet["code"] == "ACTION_UNSUPPORTED" and attempt == 0:
                intent["need"]["modalities"] = ["visible"]
                continue
            if packet["status"] != "OK" or not packet["files"]:
                return
            yield {
                "event": "result",
                "data": {"disposition": "DEGRADED" if attempt else "VERIFIED"},
            }
            return
