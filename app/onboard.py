"""板端独立入口。运行 python -m app.onboard 时先选模式，再导入任何项目模块。"""

import argparse
import asyncio
import hmac
import os
import signal
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Protocol


class OnboardRuntimeHost(Protocol):
    async def start(self) -> None: ...
    async def stop(self) -> None: ...
    def status(self) -> dict: ...
    def result(self, run_id: str) -> dict | None: ...
    async def trigger(self, event: dict) -> dict: ...
    async def cancel(self, run_id: str) -> dict: ...


@asynccontextmanager
async def _lifetime(host):
    from core.user_paths import onboard_artifacts_dir

    onboard_artifacts_dir().mkdir(parents=True, exist_ok=True)
    try:
        if host is not None:
            await host.start()
        yield
    finally:
        if host is not None:
            await host.stop()


def create_ops_app(host: OnboardRuntimeHost | None = None):
    from fastapi import FastAPI, Header, HTTPException, Response

    from config.settings import settings

    runtime = settings.runtime
    if runtime.mode != "onboard":
        raise RuntimeError("请使用 python -m app.onboard")

    @asynccontextmanager
    async def lifespan(app):
        async with _lifetime(host):
            yield

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/onboard/health")
    async def health():
        return {"alive": True}

    @app.get("/onboard/status")
    async def status(token: str = Header("", alias="X-Onboard-Ops-Token")):
        authorize(token)
        return {"device_id": runtime.device_id, **(host.status() if host else {"ready": False})}

    @app.get("/onboard/ready")
    async def ready(response: Response):
        ok = host is not None and host.status().get("ready") is True
        response.status_code = 200 if ok else 503
        return {"ready": ok}

    def authorize(token):
        if not runtime.ops_token or not hmac.compare_digest(
            token.encode(), runtime.ops_token.encode()
        ):
            raise HTTPException(403, "运维鉴权失败")
        if host is None:
            raise HTTPException(503, "任务宿主尚未挂载")

    @app.post("/onboard/trigger")
    async def trigger(
        event: dict, response: Response, token: str = Header("", alias="X-Onboard-Ops-Token")
    ):
        from core.agent.protocol import validate_runtime_request

        authorize(token)
        try:
            validate_runtime_request("http", "run.start", event)
        except ValueError as exc:
            raise HTTPException(422, "事件格式无效") from exc
        result = await host.trigger(event)
        if not result.get("accepted"):
            response.status_code = {
                "RUN_BUSY": 409,
                "EVENT_CONFLICT": 409,
                "NO_MATCHING_SCHEME": 422,
                "INVALID_REQUEST": 422,
            }.get(result.get("code"), 503)
        return result

    @app.get("/onboard/runs/{run_id}/result")
    async def result(run_id: str, token: str = Header("", alias="X-Onboard-Ops-Token")):
        authorize(token)
        data = host.result(run_id)
        if data is None:
            raise HTTPException(404, "任务不存在")
        return data

    @app.post("/onboard/runs/{run_id}/cancel")
    async def cancel(run_id: str, token: str = Header("", alias="X-Onboard-Ops-Token")):
        authorize(token)
        return await host.cancel(run_id)

    return app


async def _headless(host):
    stopped = asyncio.Event()
    loop = asyncio.get_running_loop()
    installed, fallback = [], {}
    try:
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, stopped.set)
                installed.append(sig)
            except NotImplementedError:
                # Windows event loops have no add_signal_handler.
                fallback[sig] = signal.signal(
                    sig, lambda *_: loop.call_soon_threadsafe(stopped.set)
                )
        async with _lifetime(host):
            await stopped.wait()
    finally:
        for sig in installed:
            loop.remove_signal_handler(sig)
        for sig, previous in fallback.items():
            signal.signal(sig, previous)


def main(argv=None, *, host_factory=None):
    parser = argparse.ArgumentParser(description="SOTABand onboard")
    parser.add_argument("--release-root", type=Path)
    parser.add_argument("--runtime-dir", type=Path)
    parser.add_argument("--scheme-dir", type=Path)
    parser.add_argument("--ops-host", default="127.0.0.1")
    parser.add_argument("--ops-port", type=int, default=8202)
    parser.add_argument("--no-ops-http", action="store_true")
    args = parser.parse_args(argv)
    os.environ["SOTABAND_MODE"] = "onboard"
    for name in ("release_root", "runtime_dir"):
        path = getattr(args, name)
        if path:
            os.environ[f"SOTABAND_{name.upper()}"] = str(path.resolve())

    from config.settings import refresh_settings

    runtime = refresh_settings().runtime
    if host_factory is None:
        from core.runtime.host import DefaultOnboardRuntimeHost

        host_factory = DefaultOnboardRuntimeHost
    host = host_factory(runtime, args.scheme_dir)
    if args.no_ops_http:
        asyncio.run(_headless(host))
    else:
        import uvicorn

        uvicorn.run(create_ops_app(host), host=args.ops_host, port=args.ops_port)


if __name__ == "__main__":
    main()
