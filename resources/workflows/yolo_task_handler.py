"""YOLO11 训练任务的生命周期钩子：完成后把 best.pt 注册到模型空间。

对应 task kind: "yolo-training"
训练 CLI 只写 result.json，不碰平台 API；注册在这里做（worker 进程有平台身份）。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from core.task.task_manager import _now
from core.user_paths import user_home


class YoloTrainingTaskHandler:
    """YOLO 训练完成 → 注册模型 + 回传指标 artifacts。"""

    def on_start(self, task: dict[str, Any], task_id: str) -> None:
        pass

    def on_success(self, task: dict[str, Any], task_id: str) -> dict[str, Any]:
        metadata = task.get("metadata", {})
        model_name = str(metadata.get("model_name", "") or "yolo-model")
        result_path = Path(user_home()) / "data" / "yolo_tasks" / task_id / "result.json"
        if not result_path.exists():
            # CLI 可能把结果写在 out 目录旁，按 model_name 再找一次
            candidates = list((Path(user_home()) / "models").glob(f"**/{model_name}/result.json"))
            result_path = candidates[0] if candidates else result_path
        if not result_path.exists():
            return {"yolo_status": "no_result", "model_name": model_name}

        try:
            data = json.loads(result_path.read_text(encoding="utf-8"))
        except Exception:
            return {"yolo_status": "bad_result", "model_name": model_name}

        model_path = str(data.get("model_path", "") or "")
        metrics = data.get("metrics", {}) or {}
        model_id = ""

        if model_path and Path(model_path).exists():
            try:
                from core.api import get_api
                reg = get_api("api-model-register").call(
                    name=model_name,
                    raw_md=(f"YOLO11 训练产出；mAP50={metrics.get('map50', 0)}, "
                            f"mAP50-95={metrics.get('map5095', 0)}；"
                            f"数据集 {metadata.get('dataset_id', '')}；task {task_id}"),
                    framework="Ultralytics-YOLO11",
                    model_path=model_path,
                    input_format=f"image/{metadata.get('imgsz', 416)}",
                    output_format="json/bbox",
                    version="0.1.0",
                    tags=["YOLO11", "目标检测", metadata.get("device", "cpu")],
                    associated_tool_id="yolo-train",
                ) or {}
                model_id = str(reg.get("model_id", "") or "")
            except Exception:
                pass

        plots = data.get("plots", {}) or {}
        artifacts: dict[str, Any] = {
            "yolo_status": data.get("status", "unknown"),
            "yolo_model_id": model_id,
            "yolo_model_name": model_name,
            "yolo_model_path": model_path,
            "yolo_metrics": metrics,
            "yolo_elapsed_sec": data.get("elapsed_sec", 0),
            # 图表路径用标准 *_path 字段名，供 user_files.register_result_paths
            # 注入 <key>_id → 前端 ImageOutput / pickFileId 直接渲染。
            "pr_curve_path": plots.get("pr_curve", ""),
            "confusion_path": plots.get("confusion_matrix", ""),
            "train_curve_path": plots.get("results", ""),
            "yolo_plots": plots,
        }
        # 注入 file_id（训练图在 USER_HOME 下）；失败不影响任务完成，仅图不显示。
        try:
            from core.user_files import register_result_paths
            register_result_paths(artifacts, kind="tool")
        except Exception:
            pass
        return artifacts

    def on_failure(self, task: dict[str, Any], task_id: str) -> None:
        pass

    def on_cancel(self, task: dict[str, Any], task_id: str) -> None:
        pass


class YoloInferenceTaskHandler:
    """YOLO 推理完成 → 把产出目录注册成数据集，回传计数与预览图。"""

    def on_start(self, task: dict[str, Any], task_id: str) -> None:
        pass

    def on_success(self, task: dict[str, Any], task_id: str) -> dict[str, Any]:
        metadata = task.get("metadata", {}) or {}
        out_dir = str(metadata.get("out_dir", "") or "")
        result_path = Path(str(metadata.get("result_path", "") or ""))
        data: dict[str, Any] = {}
        if result_path.is_file():
            try:
                data = json.loads(result_path.read_text(encoding="utf-8"))
            except Exception:
                data = {}

        ds_id = ""
        if out_dir and Path(out_dir).is_dir() and int(data.get("ok", 0) or 0) > 0:
            try:
                from core.api import get_api
                total_size = sum(f.stat().st_size for f in Path(out_dir).rglob("*") if f.is_file())
                reg = get_api("api-data-register").call(
                    id=f"yolo_infer_{task_id}",
                    name=str(metadata.get("output_dataset") or Path(out_dir).name),
                    raw_md=(f"YOLO11 推理产出；成功 {data.get('ok', 0)} 张，"
                            f"未检出 {data.get('empty', 0)} 张，失败 {data.get('fail', 0)} 张，"
                            f"共 {data.get('boxes', 0)} 个框；"
                            f"来源数据集 {metadata.get('source_dataset_id', '')}；task {task_id}"),
                    data_path=out_dir,
                    file_count=int(data.get("ok", 0) or 0),
                    total_size=total_size,
                    formats=["jpg", "txt", "yaml"],
                ) or {}
                ds_id = str(reg.get("dataset_id", "") or "")
            except Exception:
                pass

        artifacts: dict[str, Any] = {
            "yolo_infer_status": data.get("status") or ("ok" if data.get("ok") else "unknown"),
            "yolo_infer_ok": data.get("ok", 0),
            "yolo_infer_empty": data.get("empty", 0),
            "yolo_infer_fail": data.get("fail", 0),
            "yolo_infer_boxes": data.get("boxes", 0),
            "yolo_infer_elapsed_sec": data.get("elapsed_sec", 0),
            "yolo_infer_dataset_id": ds_id,
            "yolo_infer_dataset_name": str(metadata.get("output_dataset", "") or ""),
            "yolo_infer_dir": out_dir,
            # 首张带框图走标准 *_path → *_id 注入，卡片直接渲染
            "infer_preview_path": data.get("preview", ""),
        }
        try:
            from core.user_files import register_result_paths
            register_result_paths(artifacts, kind="tool")
        except Exception:
            pass
        return artifacts

    def on_failure(self, task: dict[str, Any], task_id: str) -> None:
        pass

    def on_cancel(self, task: dict[str, Any], task_id: str) -> None:
        pass
