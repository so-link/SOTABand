"""04 仅在临时方案内使用，所有动作均经宿主工具门面。"""

import asyncio
import time

from core.runtime.boundaries.dog_coordinator_base import REVOKE_CODES, DogCoordinatorBase
from tests.platform_base.mocks.mock_05_gateway import Mock05Gateway


class Mock04Action(DogCoordinatorBase):
    async def on_start(self):
        await super().on_start()
        self.gateway = Mock05Gateway()
        await self._bus.subscribe(["gateway.events"])
        self.gateway.log("starting")
        while self.gateway.config().get("hold_ready"):
            await asyncio.sleep(0.02)
        self.spawn_task(self.watch_device())

    async def watch_device(self):
        last = None
        while True:
            cfg = self.gateway.config()
            if cfg["capabilities"] != last:
                last = cfg["capabilities"]
                await self.report_capabilities(last)
            if event := cfg.get("signal"):
                self.gateway.configure(signal=None)
                if event == "STOP":
                    reply = await self.call_tool("robot_stop", {}, step_id="stop")
                    self.gateway.log("safe", code=reply["code"])
                elif event == "RELEASE":
                    await self.report_local_release()
                else:
                    await self.report_signal(event)
            await asyncio.sleep(0.02)

    async def background(self, ctx):
        self.gateway.log("background")
        try:
            await asyncio.Event().wait()
        finally:
            self.gateway.log("cleanup", cancelled=ctx.cancel_event.is_set())
            while self.gateway.config().get("hold_cleanup"):
                await asyncio.sleep(0.01)
            self.gateway.log("cleaned")

    async def execute(self, ctx, intent, **kwargs):
        self.gateway.log("intent", **intent)
        cfg = self.gateway.config()
        if cfg.get("hang") == "action":
            await ctx.cancel_event.wait()
            return
        if cfg.get("hold_cleanup"):
            self.spawn_task(self.background(ctx))
        ir = "ir" in intent["need"]["modalities"]
        ptz = {"channel": 1, "t": -25}
        if cfg["model"] != "HM3":
            ptz["z"] = 4
        steps = [
            ("ptz_position_set", ptz, "position"),
            (
                "photo_capture",
                {"camera": {"type": "extension", "channel": 0 if cfg["model"] == "K40T" else 1}},
                "visible",
            ),
        ]
        if ir:
            steps.extend(
                [
                    (
                        "thermal_measure_once",
                        {"type": "region", "points": [420, 610, 600, 700]},
                        "thermal",
                    ),
                    ("photo_capture", {"camera": {"type": "extension", "channel": 2}}, "ir"),
                ]
            )
        results = []
        try:
            if cfg.get("queue"):
                results = await asyncio.gather(
                    *(self.call_tool(t, p, step_id=s) for t, p, s in steps)
                )
            else:
                for tool, params, step in steps:
                    if ctx.cancel_event.is_set() or not ctx.remaining_budget_ms():
                        return
                    result = await self.call_tool(tool, params, step_id=step)
                    results.append(result)
                    if not result["final"] or result["phase"] != "SUCCEEDED":
                        break
        except asyncio.CancelledError:
            self.gateway.log("rpc_cancel", cancelled=ctx.cancel_event.is_set())
            if cfg.get("late_reply"):
                # 故意模拟不合作的旧适配器，吞掉取消后仍然提交成功结果。
                self.gateway.log("late_rpc")
                yield {
                    "event": "result",
                    "data": {"status": "OK", "code": "OK", "files": [{"file_id": "late"}]},
                }
                return
            raise
        last = results[-1]
        status = "FAILED"
        if last["code"] in REVOKE_CODES:
            status = "INTERRUPTED"
        elif all(r["phase"] == "SUCCEEDED" and r["final"] for r in results):
            status = "OK"
        packet = {
            "status": status,
            "code": last["code"],
            "alert_id": ctx.mission["alert_id"],
            "observation_id": intent["observation_id"],
            "step_id": last["step_id"],
            "request_id": last["request_id"],
            "files": [
                r["data"]
                for r in results
                if r["tool"] == "photo_capture" and r["phase"] == "SUCCEEDED"
            ],
            "pose": {"valid": False},
            "ptz": ptz,
            "frame_ts": int(time.time() * 1000),
            "model_id": "mock",
            "model_version": "1",
            "evidence": last["evidence"],
            "tool_results": results,
        }
        yield {"event": "result", "data": packet}
