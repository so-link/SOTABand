"""子进程内按调用上下文登记在途工作。控制任务独立，取消不阻塞 stdin。"""

import asyncio
import logging

from core.agent.base import AgentContext, current_context

logger = logging.getLogger(__name__)


class Activity:
    def __init__(self, agent_id: str):
        self.agent_id = agent_id
        self.tasks: dict[asyncio.Task, AgentContext] = {}

    def track(self, task, ctx):
        self.tasks[task] = ctx
        task.add_done_callback(self._done)

    def _done(self, task):
        self.tasks.pop(task, None)
        if not task.cancelled() and (exc := task.exception()):
            logger.error("Agent task %s failed", task.get_name(), exc_info=exc)

    def spawn(self, coro, ctx=None, *, name=None):
        inherited = current_context.get()
        ctx = ctx or AgentContext(self.agent_id, "resident")
        token = current_context.set(ctx)
        try:
            task = asyncio.create_task(coro, name=name)
        finally:
            current_context.reset(token)
        self.track(task, ctx)
        # 正在清理的任务不能通过 finally 派生下一轮工作。
        if ctx.cancel_event.is_set() or (inherited and inherited.cancel_event.is_set()):
            task.cancel()
        return task

    def cancel(self, *, mission_id=None, req_id=None):
        matched = []
        for task, ctx in self.tasks.items():
            if task.done() or (mission_id and ctx.mission.get("mission_id") != mission_id):
                continue
            if req_id and ctx.mission.get("req_id") != req_id:
                continue
            ctx.cancel_event.set()
            if not task.cancelling():
                task.cancel()
            matched.append(task)
        return matched
