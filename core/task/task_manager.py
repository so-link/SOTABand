"""Persistent subprocess task manager.

Tasks are deliberately independent from FastAPI request lifetimes.  The worker
owns the actual command and writes status to disk, so the UI can safely poll
after an Agent reply or a backend restart.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

from core.resource.registry.json_store import update_json_list
from core.user_context import get_current_user_id
from core.workflow.paths import task_registry_file, task_runs_dir


# 进度文案由任务自己在 metadata 里声明（progress_label / progress_unit）。
# core 不认识任何具体业务类型——新增任务只要在创建时写这两个字段，
# 不必回来改这里（原先的 kind→措辞字典会被迫随每个新业务扩张）。
def _progress_label(task: dict[str, Any]) -> str:
    meta = task.get("metadata") or {}
    return str(meta.get("progress_label") or "处理中")


def _progress_message(task: dict[str, Any], epoch: int, total: int,
                      raw_message: Any = None) -> str:
    """进度文案：CLI 自带 message 时优先；否则按 metadata 的 label/unit 拼。

    单位（如 "epoch"）同样由任务自定义，缺省不带单位，避免按张计数的
    任务被显示成 "epoch X/Y"。
    """
    if raw_message:
        return str(raw_message)
    label = _progress_label(task)
    unit = str((task.get("metadata") or {}).get("progress_unit") or "").strip()
    return f"{label}: {unit} {epoch}/{total}" if unit else f"{label}: {epoch}/{total}"


def _owned_by(task: dict[str, Any], owner: str | None) -> bool:
    """归属过滤：``owner=None`` 表示内部调用（worker / workflow，不过滤）。

    8.1 之前提交的历史任务没有 ``owner`` 字段，无法判定归属：按 fail-closed
    处理 —— HTTP 用户看不到（避免把 command / cwd / log_path 泄露给任意登录
    用户），内部调用（worker、workflow、脚本）仍能按 id 访问。
    """
    if owner is None:
        return True
    return str(task.get("owner") or "") == str(owner)


class TaskManager:
    """Create, inspect, and cancel durable subprocess tasks."""

    def __init__(self) -> None:
        # core.workflow.paths 内部按当前身份解析并保证目录/空注册表存在
        task_runs_dir()
        task_registry_file()

    def _read(self) -> list[dict[str, Any]]:
        try:
            return json.loads(task_registry_file().read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []

    def _write(self, tasks: list[dict[str, Any]]) -> None:
        task_registry_file().write_text(
            json.dumps(tasks, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def _update(
        self, task_id: str, updates: dict[str, Any], *,
        expected_status: str | None = None, not_finalizing: bool = False,
    ) -> dict[str, Any] | None:
        def change(tasks):
            for task in tasks:
                if task.get("id") == task_id:
                    current = task.get("status")
                    if (expected_status is not None and current != expected_status
                            or not_finalizing and task.get("phase") == "finalizing"
                            or current in {"completed", "failed", "cancelled"}):
                        return dict(task)
                    task.update(updates)
                    task["updated_at"] = _now()
                    return dict(task)
            return None

        return update_json_list(task_registry_file(), change)

    def submit(
        self,
        *,
        name: str,
        command: list[str],
        kind: str = "tool",
        metadata: dict[str, Any] | None = None,
        cwd: str | None = None,
        owner: str | None = None,
    ) -> dict[str, Any]:
        if not command:
            raise ValueError("task command cannot be empty")

        task_id = f"task-{int(time.time())}-{uuid.uuid4().hex[:8]}"
        task_dir = task_runs_dir() / task_id
        task_dir.mkdir(parents=True, exist_ok=False)
        log_path = task_dir / "task.log"
        # 归属：优先显式传入（HTTP 入口用 ctx.user_id），否则取当前执行身份
        # （Agent 子进程里由 entrypoint 注入的 SOTABAND_USER_ID）。
        owner_id = str(owner or "").strip() or get_current_user_id()
        task = {
            "id": task_id,
            "name": name,
            "kind": kind,
            "owner": owner_id,
            "status": "queued",
            "progress": 0,
            "message": "任务已提交，等待启动",
            "command": command,
            "cwd": cwd or "",
            "log_path": str(log_path),
            "metadata": metadata or {},
            "created_at": _now(),
            "updated_at": _now(),
            "started_at": None,
            "finished_at": None,
            "pid": None,
            "worker_pid": None,
            "command_pid": None,
            "phase": "queued",
            "return_code": None,
        }
        update_json_list(task_registry_file(), lambda tasks: tasks.append(task))

        worker_command = [sys.executable, "-m", "core.task.worker", task_id]
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            process = subprocess.Popen(
                worker_command,
                cwd=str(Path(__file__).resolve().parents[2]),
                creationflags=creationflags,
                close_fds=os.name != "nt",
            )
        except OSError as exc:
            self._update(task_id, {
                "status": "failed", "phase": "finished", "progress": 100,
                "message": f"无法启动任务工作进程: {exc}",
                "finished_at": _now(), "return_code": -1,
            }, expected_status="queued")
            raise RuntimeError(f"无法启动任务工作进程: {exc}") from exc
        return self._update(task_id, {
            "pid": process.pid, "worker_pid": process.pid,
        }) or task

    def claim(self, task_id: str, updates: dict[str, Any]) -> dict[str, Any] | None:
        """Atomically claim queued work; a losing worker receives no task."""
        def change(tasks):
            for task in tasks:
                if task.get("id") == task_id and task.get("status") == "queued":
                    task.update(updates)
                    task["updated_at"] = _now()
                    return dict(task)
            return None
        return update_json_list(task_registry_file(), change)

    def get(self, task_id: str, *, owner: str | None = None) -> dict[str, Any] | None:
        """读取任务；``owner`` 非空时只返回该 owner 的任务（他人 → None/404）。"""
        task = next((item for item in self._read() if item.get("id") == task_id), None)
        if task is None or not _owned_by(task, owner):
            return None
        return self._with_live_progress(task)

    def list_all(self, limit: int = 100, *, owner: str | None = None) -> list[dict[str, Any]]:
        """列出任务；``owner`` 非空时只返回该 owner 的任务。"""
        tasks = [item for item in self._read() if _owned_by(item, owner)]
        # 列表只给状态，不带日志正文：一次最多 500 条，每条带几十 KB 日志会让
        # 响应体成倍膨胀。日志由详情接口按需返回。
        return [self._with_live_progress(task, include_log=False)
                for task in tasks[-limit:]][::-1]

    def cancel(self, task_id: str, *, owner: str | None = None) -> dict[str, Any] | None:
        """取消任务；``owner`` 非空时只能取消自己的任务（他人 → None/404）。"""
        task = self.get(task_id, owner=owner)
        if task is None:
            return None
        if task.get("status") not in {"queued", "running"}:
            return task
        cancelled = self._update(task_id, {
            "status": "cancelled", "phase": "finished", "progress": 100,
            "message": "任务已取消", "finished_at": _now(),
        }, expected_status=task["status"], not_finalizing=True)
        if not cancelled or cancelled.get("status") != "cancelled":
            return cancelled
        worker_pid = cancelled.get("worker_pid") or cancelled.get("pid")
        command_pid = cancelled.get("command_pid")
        if worker_pid or command_pid:
            try:
                if os.name == "nt":
                    target = worker_pid or command_pid
                    subprocess.run(["taskkill", "/PID", str(target), "/T", "/F"], check=False,
                                   capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                else:
                    if command_pid:
                        os.killpg(int(command_pid), 15)
                    if worker_pid:
                        os.kill(int(worker_pid), 15)
            except (OSError, ProcessLookupError):
                pass
        from core.task.handlers import get_task_handler
        handler = get_task_handler(str(cancelled.get("kind", "")))
        if handler:
            handler.on_cancel(cancelled, task_id)
        return cancelled

    def _with_live_progress(self, task: dict[str, Any], *,
                            include_log: bool = True) -> dict[str, Any]:
        """把磁盘上的实时状态合并进任务对象：日志尾部 + progress.json 里的进度。

        两个调用方：``get``（详情，前端任务卡每 1.5s 轮询）与 ``list_all``
        （列表）。列表由 ``include_log=False`` 直接不带日志正文；详情保留，
        但上限按"响应体积"而不是"文件体积"来定，详见下方常量处的说明。
        """
        log_path = Path(task.get("log_path", ""))
        if not log_path.exists():
            return task
        try:
            # 日志只回最近 64KB（字节，不是字符）：
            #   - 64KB ≈ 6.5 万英文字符 / 2.1 万中文字符 / 600~800 行，
            #     约等于 20 次以上完整 Python traceback，或几百轮训练摘要；
            #   - 旧实现是 read_text()[-8000:] 再取 tail[-3000:]，即"读 8000
            #     字符、只回 3000 字符"，一次长 traceback 就会被切头；
            #   - 之后一度放大到 1MB（约旧返回值的 340 倍），属于过度修正。
            #
            # ⚠️ 改这个上限前先看三个消费方：
            #   1) GET /api/task-jobs/list 曾经给每个任务都带一份 log_tail，
            #      limit 默认 100、最大 500，最坏响应 = N × 上限；本版已改为
            #      列表不带日志，只剩详情一条路径；
            #   2) 任务卡运行期间每 1.5s 轮询 /api/task-jobs/{id}，日志面板
            #      收起时也照传，1MB 时约 40MB/分钟/任务；
            #   3) read_bytes() 是先读整个文件再切片，日志越大内存峰值越高；
            #      要彻底解决得改成 seek 尾部读取，属于行为变更，需单独评估。
            #
            # 另：get/list 目前原样返回 command / cwd / log_path，未做字段剥离
            # （已确认暂不处理，勿在无讨论的情况下顺手改）。
            raw = log_path.read_bytes()[-64 * 1024:]
            tail = raw.decode("utf-8", errors="replace")
            # ultralytics 的日志带 ANSI 颜色码（colorstr 不认 NO_COLOR），
            # 写进文件后前端会显示成 [34m[1m 这类乱码，展示前统一剥掉。
            tail = re.sub(r"\x1b\[[0-9;?]*[ -/]*[@-~]", "", tail)
        except OSError:
            return task
        task = dict(task)
        if include_log:
            task["log_tail"] = tail

        if task.get("status") == "running":
            # 首选：CLI 写的独立 progress.json（不受日志刷屏影响，指标/batch 都在这）。
            # 路径从 command 的 --out 推断：best.pt 同目录的 progress.json。
            cmd = [str(x) for x in (task.get("command") or [])]
            meta = task.get("metadata") or {}
            progress_p = Path(meta["progress_path"]) if meta.get("progress_path") else None
            if progress_p is None and "--out" in cmd:
                try:
                    out = Path(cmd[cmd.index("--out") + 1])
                    progress_p = out.parent / "progress.json"
                except (IndexError, OSError):
                    progress_p = None
            loaded = False
            if progress_p and progress_p.exists():
                try:
                    p = json.loads(progress_p.read_text(encoding="utf-8"))
                    epoch, total = int(p["epoch"]), int(p["total"])
                    if total > 0:
                        # CLI 可以给小数点级的总进度（含当前 epoch 已跑完的 batch）
                        try:
                            computed = min(99, max(0, int(float(p.get("progress_pct")))))
                        except (TypeError, ValueError):
                            computed = min(99, int(epoch * 100 / total))
                        task["progress"] = max(int(task.get("progress") or 0), computed)
                        # CLI 可以自带 message（如"标注中 3/12 张"），没有才按类型兜底
                        task["message"] = _progress_message(task, epoch, total, p.get("message"))
                        # 进度明细完全由 progress.json 决定：有 detail 就用 detail，
                        # 否则把 metrics 的键值原样转成行。后端不认识任何业务字段，
                        # 所以标注、训练、清洗、审核共用同一套渲染。
                        detail = p.get("detail")
                        if not (isinstance(detail, list) and detail):
                            detail = [{"label": "进度", "value": f"{epoch}/{total}"}]
                            for k, v in (p.get("metrics") or {}).items():
                                detail.append({"label": str(k), "value": v})
                            if p.get("eta_sec"):
                                detail.append({"label": "eta", "value": f"{int(p['eta_sec'])}s"})
                        task["progress_detail"] = detail
                        if int(p.get("batch_total") or 0) > 0:
                            task["progress_batch"] = {
                                "done": int(p.get("batch") or 0),
                                "total": int(p["batch_total"]),
                                "label": str(p.get("batch_label") or "本批"),
                            }
                        loaded = True
                except (ValueError, KeyError, TypeError, OSError):
                    pass
            if loaded:
                return task
            # 兼容旧日志（无 progress.json 的老任务）：读最后一条 epoch=N，单调递增
            epoch_matches = re.findall(r"epoch=(\d+)", tail)
            epochs = int(task.get("metadata", {}).get("epochs") or 0)
            # 老日志兜底只对 epoch 单位的任务生效，别的任务日志里
            # 出现 epoch= 不该被当进度。未声明 progress_unit 的是任务化之前
            # 提交的存量任务（只写 metadata.epochs），必须沿用旧行为，
            # 否则它们的进度条会永久冻结在 1%。
            if (str(meta.get("progress_unit") or "") in ("", "epoch")
                    and epoch_matches and epochs > 0):
                epoch = int(epoch_matches[-1])
                task["progress"] = min(99, max(int(task.get("progress") or 0), int(epoch * 100 / epochs)))
                task["message"] = _progress_message(task, epoch, epochs)
        return task


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
