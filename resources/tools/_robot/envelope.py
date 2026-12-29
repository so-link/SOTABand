"""V1.1 下行报文的构造与校验。

契约出处：《PROTOCOLV1.1.md》第 4 节“下行公共信封”。
- version 必须是字符串 "1.1"
- id 1–64 位字母、数字、下划线、短横线
- ts Unix 毫秒，最多领先网关 1 秒
- ttl_ms 1–5000
- params 为对象；业务关联字段不得夹带
"""
from __future__ import annotations

import secrets
import time

_ID_CHARS = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-")
_FORBIDDEN_PARAM_KEYS = ("id", "ts", "ttl_ms", "mission_id", "step_id", "alert_id", "version")


def now_ms() -> int:
    """当前 Unix 毫秒。"""
    return int(time.time() * 1000)


def new_id(prefix: str = "req") -> str:
    """生成 1–64 位的唯一请求编号：<prefix>-<毫秒>-<6 位随机>。"""
    rand = secrets.token_hex(3)
    return f"{prefix}-{now_ms()}-{rand}"


def build(action: str, params: dict | None = None, *, ttl_ms: int = 5000,
          request_id: str | None = None, ts: int | None = None) -> dict:
    """构造一条下行报文。

    业务参数不得包含 id/ts/ttl_ms/mission_id/step_id/alert_id/version，
    出现即抛 ValueError（由调用方转成失败回执）。
    """
    params = dict(params or {})
    smuggled = [k for k in _FORBIDDEN_PARAM_KEYS if k in params]
    if smuggled:
        raise ValueError("业务参数不得夹带：" + "/".join(smuggled))
    if not action or not isinstance(action, str):
        raise ValueError("action 必须是非空字符串")
    if isinstance(ttl_ms, bool):
        raise ValueError("ttl_ms 必须是 1–5000 的整数")
    try:
        ttl_val = int(ttl_ms)
    except (TypeError, ValueError) as exc:
        raise ValueError("ttl_ms 必须是 1–5000 的整数") from exc
    if not (1 <= ttl_val <= 5000):
        raise ValueError("ttl_ms 必须在 1–5000")
    return {
        "version": "1.1",
        "id": request_id or new_id(),
        "ts": int(ts) if ts is not None else now_ms(),
        "ttl_ms": ttl_val,
        "action": action,
        "params": params,
    }


def validate(env: dict, *, now: int | None = None) -> list[str]:
    """校验报文；返回问题列表，空列表表示通过。

    只做本地可判定的静态检查；时钟偏差以传入的 now 为准。
    """
    problems: list[str] = []
    if not isinstance(env, dict):
        return ["报文必须是 JSON 对象"]

    if env.get("version") != "1.1":
        problems.append('version 必须是字符串 "1.1"')

    rid = env.get("id")
    if not isinstance(rid, str) or not (1 <= len(rid) <= 64) or not set(rid) <= _ID_CHARS:
        problems.append("id 必须是 1–64 位字母、数字、下划线或短横线")

    ts = env.get("ts")
    current = now if now is not None else now_ms()
    if not isinstance(ts, int) or isinstance(ts, bool):
        problems.append("ts 必须是 Unix 毫秒整数")
    elif ts - current > 1000:
        problems.append("ts 最多领先当前时间 1 秒")

    ttl = env.get("ttl_ms")
    if not isinstance(ttl, int) or isinstance(ttl, bool) or not (1 <= ttl <= 5000):
        problems.append("ttl_ms 必须是 1–5000 的整数")

    action = env.get("action")
    if not isinstance(action, str) or not action:
        problems.append("缺少 action")

    if not isinstance(env.get("params", {}), dict):
        problems.append("params 必须是对象")
    elif isinstance(env.get("params"), dict):
        smuggled = [k for k in _FORBIDDEN_PARAM_KEYS if k in env["params"]]
        if smuggled:
            problems.append("业务参数不得夹带：" + "/".join(smuggled))

    return problems
