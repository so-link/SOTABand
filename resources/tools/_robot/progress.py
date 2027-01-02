"""运行进度写盘（仅用于前端实时展示）。

规则：
- 进度写到 ctx["progress_file"] 指定的 JSONL 文件（每次运行一个独立文件
  `progress-<run>.jsonl`，见 tool.py）；
- 任何写盘异常静默忽略，不影响主流程；未提供路径时为空操作；
- 只记录动作/阶段/简要数值，不记录令牌、下载链接、图片内容。
"""
from __future__ import annotations

import json
import time
from pathlib import Path


def _path(ctx) -> Path | None:
    if not isinstance(ctx, dict):
        return None
    raw = ctx.get("progress_file")
    if not raw:
        return None
    try:
        return Path(str(raw))
    except Exception:
        return None


def emit(ctx, text: str, **extra) -> None:
    """追加一行进度；失败静默。"""
    p = _path(ctx)
    if p is None:
        return
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        rec = {"at": int(time.time() * 1000), "text": str(text)}
        rec.update(extra)
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass
