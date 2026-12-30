"""Agent 子进程入口 — 通过 stdin/stdout JSON-line 协议与主进程通信

用法: python -m core.agent.entrypoint --agent-id xxx --impl-path core/agent/implementations/xxx
"""

import argparse
import asyncio
import importlib.util
import json
import logging
import os
import sys
import uuid
from contextlib import aclosing
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from core.agent.activity import Activity
from core.agent.base import AgentContext, AgentRole, current_context
from core.agent.protocol import (
    FRAME_NODE_EXECUTE,
    FRAME_NODE_REPLY,
    FRAME_RUNTIME_CALL_RESPONSE,
    is_frame,
    make_frame,
)
from core.user_paths import current_uid, is_onboard_mode, set_exec_uid


def load_agent(impl_path: Path, agent_id: str):
    """从 implementations/{agent-id}/agent.py 加载 Agent 实例"""
    agent_file = impl_path / "agent.py"
    if not agent_file.exists():
        raise FileNotFoundError(f"Agent 代码不存在: {agent_file}")

    spec = importlib.util.spec_from_file_location(f"agent_{agent_id}", agent_file)
    module = importlib.util.module_from_spec(spec)
    if digest := os.environ.get("SOTABAND_AGENT_HASH"):
        import hashlib

        source = agent_file.read_bytes()
        if hashlib.sha256(source).hexdigest() != digest:
            raise PermissionError("Agent SHA-256 mismatch")
        # 只执行已核验的字节，避免加载旧 pyc 或二次读盘。
        from importlib.machinery import SourceFileLoader

        class VerifiedLoader(SourceFileLoader):
            def get_code(self, fullname):
                return self.source_to_code(source, str(agent_file))

        VerifiedLoader(module.__name__, str(agent_file)).exec_module(module)
    else:
        spec.loader.exec_module(module)

    from core.agent.base import AgentSpec, BaseAgent

    # 查找 BaseAgent 子类
    agent_cls = None
    for name in dir(module):
        obj = getattr(module, name)
        if isinstance(obj, type) and issubclass(obj, BaseAgent) and obj is not BaseAgent:
            if obj.__module__ == module.__name__:
                agent_cls = obj
                break
            agent_cls = agent_cls or obj

    if agent_cls is None:
        raise ValueError(f"Agent 代码中未找到继承 BaseAgent 的类: {agent_file}")

    # 读取 spec（优先 spec.md；交互 Agent 等内置类型可能没有 spec.md，
    # 此时回退到 definitions/{id}.md，并从 MD 中解析 role）
    # 规范文档检索范围：内置 + 私有资源根。
    spec_file = impl_path / "spec.md"
    raw_md = ""
    if spec_file.exists():
        raw_md = spec_file.read_text(encoding="utf-8")
    else:
        try:
            from core.resource import paths as _paths

            _def_dirs = [r / "agents" / "definitions" for r in _paths.resource_roots()]
        except Exception:
            if is_onboard_mode():
                raise
            _def_dirs = [PROJECT_ROOT / "resources" / "agents" / "definitions"]
        for _d in _def_dirs:
            _f = _d / f"{agent_id}.md"
            if _f.exists():
                raw_md = _f.read_text(encoding="utf-8")
                break

    role = _parse_role_from_md(raw_md) if raw_md else AgentRole.TASK
    spec = AgentSpec(id=agent_id, name=agent_id, role=role)
    if is_onboard_mode() and (metadata := os.environ.get("SOTABAND_AGENT_META")):
        meta = json.loads(metadata)
        for key in ("lifecycle", "access_mode", "decision_mode", "state_isolation"):
            setattr(spec, key, meta[key])
    spec.raw_md = raw_md
    # 解析 task 的 flow / web-service 的 server+apis（失败时保持空值）
    spec.parse_structured_fields()

    # 按构造函数签名实例化：
    # - 部分 Agent（如内置交互 Agent）的 __init__ 只接受 llm_client 等自定义参数，
    #   不接受 spec；若盲目传 spec 会被当作 llm_client，导致 self.spec 错乱。
    # - 因此仅当构造函数显式接受 spec 参数时才传入。
    import inspect

    try:
        params = inspect.signature(agent_cls.__init__).parameters
    except (TypeError, ValueError):
        params = {}

    if "spec" in params:
        return agent_cls(spec)
    return agent_cls()


def _parse_role_from_md(raw_md: str) -> AgentRole:
    """从 MD 规范文档头部的 front-matter / 字段中解析 role。"""
    import re as _re

    m = _re.search(r"^\s*role\s*:\s*([a-zA-Z_\-]+)", raw_md, _re.MULTILINE)
    if not m:
        m = _re.search(r"[-*]\s*role\s*[:：]\s*([a-zA-Z_\-]+)", raw_md)
    if m:
        return AgentRole(m.group(1).strip())
    return AgentRole.TASK


async def main():
    # Windows Proactor 事件循环不支持 connect_read_pipe/write_pipe 挂标准流；
    # 统一强制 UTF-8 行协议，读写都走线程（见下方 send_event / 主读循环）。
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace", newline="\n")
        except (AttributeError, ValueError):
            pass

    parser = argparse.ArgumentParser()
    parser.add_argument("--agent-id", required=True)
    parser.add_argument("--impl-path", required=True)
    parser.add_argument("--allowed-http", action="store_true")
    args = parser.parse_args()
    os.environ["SOTABAND_AGENT_ID"] = args.agent_id

    impl_path = Path(args.impl_path)
    if not impl_path.is_absolute():
        impl_path = PROJECT_ROOT / impl_path

    # 加载 Agent — 失败时仍建立协议通道以报告错误
    try:
        if is_onboard_mode():
            from config.settings import settings
            from core.api.policy import bind_child

            bind_child(args.agent_id)
            # 兼容旧版生成模板。子进程不能直接启动另一个解释器绕过宿主。
            def guard_process(event, args):
                if event in {
                    "subprocess.Popen",
                    "os.system",
                    "os.posix_spawn",
                    "os.fork",
                    "os.exec",
                    "os.spawn",
                }:
                    raise PermissionError("onboard: ToolGateway required")

            sys.addaudithook(guard_process)

            if args.agent_id in ("interactive_agent", "interactive-agent") or not (
                impl_path / "agent.py"
            ).resolve().is_relative_to(settings.runtime.release_root):
                raise PermissionError("无头模式禁止加载该 Agent")
        agent = load_agent(impl_path, args.agent_id)
        agent.spec.allowed_http = args.allowed_http
        agent_loaded = True
    except Exception as e:
        logging.getLogger(__name__).debug("加载 Agent 失败", exc_info=True)
        import traceback
        load_error = f"Agent 加载失败: {e}\n{traceback.format_exc()}"
        agent = None
        agent_loaded = False

    # 通过 stdin/stdout JSON-line 协议通信。不用 loop 的 pipe transport：
    # Windows Proactor 无法把标准流管道挂进事件循环（Linux 上则是
    # 该实现异常时静默丢事件、Agent 空回复）。写侧包装成 StreamWriter
    # 兼容对象（write 入队 / drain 线程内 flush），bus 与 send_event 共用，
    # 锁保证后台任务与主循环同时发帧时不交错。
    write_lock = asyncio.Lock()
    _pending: list[bytes] = []

    async def _flush_pending():
        # 切分在事件循环内完成（与 write 追加无竞态），字节写出走线程。
        if not _pending:
            return
        data = b"".join(_pending)
        _pending.clear()
        async with write_lock:
            await asyncio.to_thread(_write_now, data)

    def _write_now(data: bytes):
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()

    class _LineWriter:
        def write(self, data: bytes) -> None:
            _pending.append(data)

        async def drain(self) -> None:
            await _flush_pending()

    writer = _LineWriter()

    async def send_event(event: dict):
        """发送 JSON 行到主进程（立即 flush，不等缓冲区攒满）。"""
        line = (json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8")
        try:
            writer.write(line)
            await writer.drain()
        except (OSError, RuntimeError):
            logging.getLogger(__name__).debug("stdout closed", exc_info=True)

    # 加载失败 → 通知主进程后退出
    if not agent_loaded:
        await send_event({"event": "error", "data": {"message": load_error[:500]}})
        await send_event({"event": "done", "data": {"messageId": "fatal"}})
        return

    # ── Agent 间通信（todo 4.5）：绑定总线客户端 ──
    # Agent 代码在 execute/on_start 期间可经 self._bus 使用
    # publish / subscribe / call_agent。帧经本通道与主进程交换。
    from core.agent.bus import AgentBusClient

    bus = AgentBusClient(args.agent_id)
    bus.bind(writer)
    agent._bus = bus
    graph_node = os.getenv("SOTABAND_GRAPH_NODE") == "1"
    if graph_node:
        agent.config["use_tool_gateway"] = True

    if is_onboard_mode():
        import threading

        from core.api.policy import denial_reporter

        loop = asyncio.get_running_loop()
        loop_thread = threading.get_ident()

        def report_denied(api_id):
            ctx = current_context.get()
            mid = ctx.run.get("run_id") if ctx else None
            frame = make_frame("o", "api_denied", api_id=api_id, run_id=mid)
            # 同步 API 可运行于工作线程。调度到 IPC 所属循环，先于 RPC 返回写出。
            def enqueue():
                writer.write((json.dumps(frame) + "\n").encode())
                control(writer.drain())

            if threading.get_ident() == loop_thread:
                enqueue()
            else:
                loop.call_soon_threadsafe(enqueue)

        denial_reporter.set(report_denied)

    async def _handle_rpc(from_agent: str, method: str, params: dict,
                          caller_uid: str | None = None) -> dict:
        """被调侧：以 execute 语义执行 RPC，把事件流聚合为一次性响应。

        聚合规则：error 事件 → 失败；result 事件 → 取其 data；
        否则拼接 content 事件文本。RPC 事件不外发，避免混入本 Agent
        正常执行轮次的事件流。

        身份和任务归属由读循环从宿主帧创建，随 task 隔离。
        """
        ctx = current_context.get()
        result = None
        contents: list = []
        err: str | None = None
        # 把调用参数平铺进 kwargs，被调方（如 task 型 Agent）可直接按
        # 自己声明的入参名取用（content 等）；同时保留 bus_method/bus_params
        # 供只需要自定义方法名的 Agent 使用，两者互不影响。
        invoke_kwargs = dict(params or {})
        invoke_kwargs["bus_method"] = method
        invoke_kwargs["bus_params"] = params or {}
        card_summary: str | None = None
        card_payload: dict | None = None
        try:
            async for event in agent.execute(ctx, **invoke_kwargs):
                et = event.get("event")
                if et == "error":
                    err = event.get("data", {}).get("message", "error")
                elif et == "result":
                    result = event.get("data")
                elif et == "content":
                    contents.append(event.get("data", {}).get("text", ""))
                elif et == "delta":
                    # 流式增量同样属于回复正文：Agent 里只要用了 delta（如
                    # InteractiveAgentBase 的对话/整理结果路径），这里不收集
                    # 就会把整段回复丢掉，调用方只剩「未返回文本结果」。
                    contents.append(event.get("data", {}).get("text", ""))
                elif et == "card":
                    # 结果卡是最终答复的载体：InteractiveAgentBase 的工具结果
                    # 只放在 result-summary 卡里，正文留给 LLM 小结。只收集
                    # 正文会让「某次小结没提到结论」的轮次整体丢失答案。
                    d = event.get("data") or {}
                    if d.get("type") == "platform-confirm":
                        # 仅回传操作编号，由宿主按委派身份恢复真正的确认卡。
                        return {"ok": True, "result": {"pending_op_id": (d.get("data") or {}).get("op_id")}}
                    if d.get("type") == "result-summary":
                        if d.get("summary"):
                            card_summary = str(d["summary"])
                        # 表格/图片/文件结果只存在于卡片的 data.result 里，
                        # 调用方（交互 Agent 派发）要用它渲染结果卡；
                        # 只带 summary 会让对话里只剩一句「成功处理 N 只」。
                        if isinstance(d.get("data"), dict):
                            card_payload = d["data"]
        except Exception as e:
            logging.getLogger(__name__).debug("RPC 失败", exc_info=True)
            return {"ok": False, "error": f"{type(e).__name__}: {e}"}
        if err is not None:
            return {"ok": False, "error": err}
        if result is not None:
            return {"ok": True, "result": result}
        text = "".join(contents).strip()
        # 正文为空时才用卡片摘要兜底；有正文（如 Agent 的汇总结论）时再拼摘要，
        # 前端正文与卡片会重复显示同一句「成功处理 N 只」。
        if not text and card_summary:
            text = card_summary
        out: dict = {"text": text}
        if card_payload:
            out["card"] = {"type": "result-summary",
                           "title": "",
                           "summary": card_summary or "",
                           "data": card_payload}
        return {"ok": True, "result": out}

    bus.add_handler("__call__", _handle_rpc)

    activity = agent._activity = Activity(args.agent_id)
    controls = set()
    initialized = asyncio.Event()
    current_execute = None

    def control(coro):
        task = asyncio.create_task(coro)
        controls.add(task)
        task.add_done_callback(controls.discard)

    def context(msg):
        data = msg.get("context") or {}
        run = dict(msg.get("run") or data.get("run") or {})
        run.setdefault("req_id", msg.get("req") or uuid.uuid4().hex)
        caller = msg.get("from", "")
        uid = current_uid() if is_onboard_mode() else (
            str(msg.get("user_id") or data.get("user_id") or "0").strip() or "0")
        return AgentContext(
            agent_id=args.agent_id, session_id=data.get("session_id", f"rpc:{caller}"),
            user_id=uid, metadata={**(data.get("metadata") or {}), "from": caller},
            run=run, caller_agent_id=caller,
            entry_port=data.get("entry_port", "default"), node_id=run.get("node_id", ""),
            instance_id=data.get("instance_id", ""), activation_id=run.get("activation_id", ""),
            out_dir=Path(run["execution_output_dir"]) if msg.get("type") == FRAME_NODE_EXECUTE else None,
        )

    async def node_work(msg, ctx):
        outputs = {}
        previous = Path.cwd()
        try:
            # Only dedicated processes own their cwd. Resident services also
            # accept unrelated HTTP work and must use ctx.out_dir explicitly.
            if graph_node:
                os.chdir(ctx.out_dir)
                os.environ["SOTABAND_OUTPUT_DIR"] = str(ctx.out_dir)
            async with aclosing(agent.execute(ctx, **msg["params"])) as events:
                async for event in events:
                    name, data = event.get("event"), event.get("data")
                    if name == "error":
                        raise RuntimeError(str(data))
                    if name == "result":
                        if len(msg["exit_ports"]) != 1:
                            raise ValueError("OUTPUT_CONTRACT_VIOLATION: ambiguous result")
                        data = {msg["exit_ports"][0]: data}
                    elif name != "node_outputs":
                        if name != "done":
                            await send_event(event)
                        continue
                    if not isinstance(data, dict) or outputs.keys() & data.keys():
                        raise ValueError("OUTPUT_CONTRACT_VIOLATION: invalid or duplicate exit")
                    outputs.update(data)
            try:
                json.dumps(outputs, allow_nan=False)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"OUTPUT_CONTRACT_VIOLATION: {exc}") from exc
            reply = {"ok": True, "port_outputs": outputs}
        except Exception as exc:  # noqa: BLE001 - all user exceptions require a terminal frame
            reply = {"ok": False, "error": str(exc)[:2048]}
        finally:
            if graph_node:
                os.chdir(previous)
                os.environ.pop("SOTABAND_OUTPUT_DIR", None)
        await send_event(make_frame("o", FRAME_NODE_REPLY, req=msg["req"], **reply))

    async def run_work(msg, ctx):
        await initialized.wait()
        set_exec_uid(ctx.user_id)
        os.environ["SOTABAND_USER_ID"] = ctx.user_id
        if msg.get("type") == FRAME_NODE_EXECUTE:
            await node_work(msg, ctx)
            return
        if is_frame(msg):
            await bus.deliver(msg)
            return
        try:
            async with aclosing(agent.execute(ctx, **msg.get("params", {}))) as events:
                async for event in events:
                    if ctx.cancel_event.is_set():
                        break
                    await send_event(event)
        except Exception as exc:
            logging.getLogger(__name__).debug("Agent 执行失败", exc_info=True)
            await send_event({"event": "error", "data": {"message": str(exc)}})
            await send_event({"event": "done", "data": {}})

    def submit(msg):
        ctx = context(msg)
        task = activity.spawn(run_work(msg, ctx), ctx)
        # 即使在协程第一次执行之前取消，也必须结束 RPC 等待和流式读取。
        def finish(done):
            if not ctx.cancel_event.is_set():
                return
            if msg.get("type") == FRAME_NODE_EXECUTE:
                control(send_event(make_frame("o", FRAME_NODE_REPLY, req=msg["req"],
                                              ok=False, error="cancelled")))
            elif msg.get("type") == "agent_call":
                control(send_event(make_frame("o", "agent_reply", req=msg["req"],
                                              ok=False, error="cancelled")))
            elif msg.get("action") == "execute":
                control(send_event({"event": "done", "data": {"cancelled": True}}))

        task.add_done_callback(finish)
        return task

    async def finish_cancel(msg, matched):
        async def ack(stage):
            await send_event(make_frame("o", "cancel_ack", req=msg.get("req"),
                                        stage=stage, matched=len(matched)))

        await ack("accepted")
        await asyncio.gather(*matched, return_exceptions=True)
        await ack("stopped")

    async def legacy_cancel(matched):
        pending = (await asyncio.wait(matched, timeout=3))[1] if matched else []
        await send_event({"event": "round_cancelled", "data": {"cleared": not pending}})

    async def reset(msg, matched):
        mid = msg["run_id"]
        await asyncio.gather(*matched, return_exceptions=True)
        try:
            await bus.reset_run(mid)
            reset_result = await agent.on_run_reset(mid)
            if reset_result is False or (isinstance(reset_result,dict) and reset_result.get("ok") is not True):
                raise RuntimeError("run_reset failed")
            result = {"ok": True}
        except Exception as exc:
            logging.getLogger(__name__).debug("任务复位失败", exc_info=True)
            result = {"ok": False, "error": str(exc)}
        await send_event(make_frame("o", "run_reset_ack", req=msg.get("req"), **result))

    async def read_stdin():
        nonlocal current_execute
        while line := await asyncio.to_thread(sys.stdin.buffer.readline):
            try:
                msg = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if not isinstance(msg, dict):
                continue
            if is_frame(msg):
                kind = msg.get("type")
                if kind in ("agent_call_response", "tool_gateway_response", FRAME_RUNTIME_CALL_RESPONSE):
                    bus.resolve(msg)
                elif kind == "platform_call_response":
                    bus.resolve_platform(msg)
                elif kind == FRAME_NODE_EXECUTE:
                    submit(msg)
                elif kind in ("bus_message", "agent_call"):
                    if kind != "bus_message" or len(activity.tasks) < 512:
                        submit(msg)
                elif kind == "cancel_scope":
                    mid, rid = msg.get("run_id"), msg.get("req_id")
                    if mid or rid or msg.get("scope") == "all" or msg.get("all") is True:
                        matched = activity.cancel(run_id=mid, req_id=rid)
                        control(finish_cancel(msg, matched))
                elif kind == "run_reset" and msg.get("run_id"):
                    control(reset(msg, activity.cancel(run_id=msg["run_id"])))
                continue

            action = msg.get("action")
            if action == "stop":
                return
            if action == "ping":
                control(send_event({"event": "pong", "data": {}}))
            elif action == "cancel":
                control(legacy_cancel(activity.cancel(req_id=msg.get("req_id"))))
            elif action == "execute":
                if current_execute and not current_execute.done():
                    await send_event({"event": "error", "data": {
                        "message": "Agent 正忙（上一轮 execute 尚未结束）"}})
                else:
                    current_execute = submit(msg)

    reader = asyncio.create_task(read_stdin())
    reader.add_done_callback(lambda _: bus.disconnect())
    web = None
    try:
        await asyncio.sleep(0)  # 在 on_start 前运行读循环，初始化 RPC 的响应可直接唤醒 bus。
        await agent.on_start()
        bus.save_resident_handlers()
        if not graph_node and (agent.role == AgentRole.WEB_SERVICE or agent.spec.access_mode == "http"):
            if is_onboard_mode() and not args.allowed_http:
                raise PermissionError("onboard 未批准 Agent HTTP 服务 (allowed_http)")
            from core.agent.web_server import WebServiceHost

            cfg = agent.spec.server or {}
            web = WebServiceHost(agent, host=cfg.get("host", "127.0.0.1"),
                                 port=int(cfg.get("port") or 0))
            port = await web.start()
            await send_event({"event": "service_ready", "data": {
                "host": web.host, "port": port, "apis": [a.get("name") for a in agent.spec.apis]}})

            async def warmup():
                try:
                    result = await agent.warmup_resident_tools()
                    if result:
                        await send_event({"event": "tools_warmed", "data": result})
                except Exception as exc:
                    logging.getLogger(__name__).debug("预热失败", exc_info=True)
                    await send_event({"event": "error", "data": {"message": str(exc)}})

            agent.spawn_task(warmup())
        initialized.set()
        await send_event(make_frame("o", "agent_ready"))
        await reader
    except Exception as exc:
        logging.getLogger(__name__).debug("Agent 启动或通信失败", exc_info=True)
        await send_event({"event": "error", "data": {"message": f"Agent 启动或通信失败: {exc}"}})
        await send_event({"event": "done", "data": {"messageId": "fatal"}})
    finally:
        reader.cancel()
        if web:
            await web.stop()
        await asyncio.gather(*activity.cancel(), return_exceptions=True)
        await asyncio.gather(*controls, return_exceptions=True)
        await agent.on_stop()


if __name__ == "__main__":
    asyncio.run(main())
