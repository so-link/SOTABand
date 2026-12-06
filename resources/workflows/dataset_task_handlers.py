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


def _owned_path(raw: Any) -> Path | None:
    """metadata 里的路径字段 → 校验在当前用户目录内的 Path；空或越界返回 None。

    空值**不能**退化成 ``Path(".")``：那会让 ``.is_file()`` / ``.exists()`` /
    ``.glob()`` 相对 worker 的 cwd（项目根）判定，随机命中项目根下的同名文件，
    ``preview_dir`` 那种还会扫走项目根的图片。越界路径同理必须拒绝——这些字段
    由工具通过 task_request 提交，属于外部输入。
    """
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        from core.user_paths import user_home

        p = Path(s).expanduser().resolve()
        p.relative_to(user_home().resolve())
        return p
    except (ValueError, OSError):
        return None


def _write_failure_reason(task: dict[str, Any], task_id: str,
                          result_path: Path | None) -> None:
    """把 result.json 里的失败原因回写任务。

    worker 在 ``return_code != 0`` 时先把 message 设成「任务失败，退出码 N」再调
    ``on_failure``；这里用 ``expected_status="failed"`` 覆盖它，让任务卡显示真正
    的原因（体检阻断项、可用对数不足等）。查不到原因就保持原文案。
    """
    if result_path is None or not result_path.is_file():
        return
    try:
        data = json.loads(result_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    message = str(data.get("message") or "").strip()
    if not message:
        return
    try:
        from core.task.task_manager import TaskManager

        TaskManager()._update(task_id, {"message": message[:400]},
                              expected_status="failed")
    except Exception as exc:  # noqa: BLE001 - 回写失败只留痕，不影响任务终态
        logger.warning("回写失败原因失败 task=%s: %s", task_id, exc)


class DatasetPrepareTaskHandler:
    """dataset-prepare：读划分结果 → 回传子集计数与告警。

    划分产物（``data.yaml`` / ``_reports/split_report.json``）都在工作副本里，
    工作副本本身已是注册数据集，这里不需要再登记；只把结果文件登记成 file_id，
    并把子集计数压成 ``result_metrics``——前端完成态产物区只认
    ``result_metrics`` / ``result_panels``，只写业务字段时产物区是空的。
    """

    def on_start(self, task: dict[str, Any], task_id: str) -> None:
        pass

    def on_success(self, task: dict[str, Any], task_id: str) -> dict[str, Any]:
        meta = task.get("metadata") or {}
        result_path = _owned_path(meta.get("result_path"))
        if result_path is None or not result_path.is_file():
            logger.warning("划分结果文件缺失 task=%s path=%s", task_id, result_path)
            return {"prepare_status": "no_result"}

        try:
            data = json.loads(result_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.warning("划分结果解析失败 task=%s path=%s: %s", task_id, result_path, exc)
            return {"prepare_status": "bad_result"}

        payload = data.get("data") if isinstance(data.get("data"), dict) else {}
        counts = payload.get("counts") if isinstance(payload.get("counts"), dict) else {}
        warnings = payload.get("warnings") if isinstance(payload.get("warnings"), list) else []

        artifacts: dict[str, Any] = {
            "prepare_status": data.get("status", "unknown"),
            "prepare_message": str(data.get("message", ""))[:400],
            "prepare_dataset_id": payload.get("dataset_id", ""),
            "prepare_counts": counts,
            "prepare_verdict": payload.get("verdict", ""),
            "prepare_names_source": payload.get("names_source", ""),
            "prepare_skipped": payload.get("skipped", 0),
            "prepare_invalid": payload.get("invalid", 0),
            "prepare_yaml_path": payload.get("yaml_path", ""),
            "prepare_report_path": payload.get("report_path", ""),
            "prepare_check_path": payload.get("check_path", ""),
        }

        # 完成态产物区走通用协议：子集计数压成指标，报告与 yaml 走 *_path → *_id
        artifacts["result_title"] = "划分结果"
        metrics: dict[str, Any] = {
            str(k): v for k, v in counts.items() if isinstance(v, (int, float, str, bool))
        }
        for label, key in (("跳过无标签", "skipped"), ("排除不合法", "invalid")):
            val = payload.get(key)
            if isinstance(val, (int, float, str, bool)) and val:
                metrics[label] = val
        if warnings:
            metrics["告警"] = len(warnings)
        artifacts["result_metrics"] = metrics

        try:
            from core.user_files import register_result_paths

            register_result_paths(artifacts, kind="tool")
        except Exception as exc:  # noqa: BLE001 - 登记失败不影响任务完成，但要留痕
            logger.warning("划分产物登记失败 task=%s: %s", task_id, exc)
            artifacts["result_title"] = (
                f"{artifacts.get('result_title') or '划分结果'}（部分产物未登记）")

        return artifacts

    def on_failure(self, task: dict[str, Any], task_id: str) -> None:
        meta = task.get("metadata") or {}
        _write_failure_reason(task, task_id, _owned_path(meta.get("result_path")))

    def on_cancel(self, task: dict[str, Any], task_id: str) -> None:
        pass


class DatasetAnnotateTaskHandler:
    """dataset-annotate：读结果 → 登记预览图 → 回传统计。"""

    def on_start(self, task: dict[str, Any], task_id: str) -> None:
        pass

    def on_success(self, task: dict[str, Any], task_id: str) -> dict[str, Any]:
        meta = task.get("metadata") or {}
        out_dir = _owned_path(meta.get("out_dir"))
        result_path = (out_dir / "result.json") if out_dir is not None else None
        if result_path is None or not result_path.is_file():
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

        preview_dir = _owned_path(payload.get("preview_dir"))
        previews = (sorted(preview_dir.glob("*.jpg"))[:5]
                    if preview_dir is not None and preview_dir.is_dir() else [])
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
            # 前端会过滤掉没有 fid 的 panel，静默失败用户只看到「完成却没图」；
            # 在卡片标题上写明，别让空图无迹可循（与训练/推理钩子同一处理）。
            artifacts["result_title"] = (
                f"{artifacts.get('result_title') or '标注预览'}（部分产物未登记）")

        return artifacts

    def on_failure(self, task: dict[str, Any], task_id: str) -> None:
        meta = task.get("metadata") or {}
        out_dir = _owned_path(meta.get("out_dir"))
        _write_failure_reason(task, task_id,
                              (out_dir / "result.json") if out_dir is not None else None)

    def on_cancel(self, task: dict[str, Any], task_id: str) -> None:
        pass
