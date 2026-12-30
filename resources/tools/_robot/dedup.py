"""业务幂等：同一业务键在窗口内复用同一请求编号。

与网关的 60 秒协议去重不同：这里防的是「同一业务步骤生成了新编号」。
业务键格式：<alert_id>:<step_id>:<action>。
"""
from __future__ import annotations

from .store import Store


def biz_key(alert_id: str, step_id: str, action: str) -> str:
    return f"{alert_id}:{step_id}:{action}"


def lookup(store: Store, key: str, window_s: int = 60) -> str | None:
    return store.dedup_lookup(key, window_s)


def remember(store: Store, key: str, request_id: str) -> None:
    store.dedup_remember(key, request_id)
