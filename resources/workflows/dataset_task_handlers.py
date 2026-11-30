"""数据集类任务的完成钩子。

对应 task kind: ``dataset-annotate``。

标注跑在 worker 子进程里（``annotate_cli.py``），只写 result.json 与 progress.json，
不碰平台 API。这里在任务成功后读取结果、把预览图登记成 file_id，
让任务卡片能直接显示产物。
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


class DatasetAnnotateTaskHandler:
    """dataset-annotate：读结果 → 登记预览图 → 回传统计。"""

    def on_start(self, task: dict[str, Any], task_id: str) -> None:
        pass

    def on_success(self, task: dict[str, Any], task_id: str) -> dict[str, Any]:
        meta = task.get("metadata") or {}
        out_dir = Path(str(meta.get("out_dir") or ""))
        result_path = out_dir / "result.json"
        if not result_path.exists():
            logger.warning("标注结果文件缺失 task=%s path=%s", task_id, result_path)
            return {"annotate_status": "no_result"}

        try:
            data = json.loads(result_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.warning("标注结果解析失败 task=%s path=%s: %s", task_id, result_path, exc)
            return {"annotate_status": "bad_result"}

        payload = data.get("data") if isinstance(data.get("data"), dict) else {}
        artifacts: dict[str, Any] = {
            "annotate_status": data.get("status", "unknown"),
            "annotate_message": str(data.get("message", ""))[:400],
            "annotate_dataset_id": payload.get("dataset_id", ""),
            "annotate_done": payload.get("annotated", 0),
            "annotate_failed": payload.get("failed", 0),
            "annotate_deferred": payload.get("deferred", 0),
        }

        preview_dir = Path(str(payload.get("preview_dir") or ""))
        previews = sorted(preview_dir.glob("*.jpg"))[:5] if preview_dir.is_dir() else []
        # 通用展示协议：前端只认 result_panels + register_result_paths 注入的 id
        artifacts["result_title"] = "标注预览"
        artifacts["result_panels"] = [
            {"label": f"样本 {i + 1}", "image_path": str(p)} for i, p in enumerate(previews)
        ]

        try:
            from core.user_files import register_result_paths

            register_result_paths(artifacts, kind="tool")
        except Exception as exc:  # noqa: BLE001 - 登记失败不影响任务完成，但要留痕
            logger.warning("标注产物登记失败 task=%s: %s", task_id, exc)

        return artifacts

    def on_failure(self, task: dict[str, Any], task_id: str) -> None:
        pass

    def on_cancel(self, task: dict[str, Any], task_id: str) -> None:
        pass
