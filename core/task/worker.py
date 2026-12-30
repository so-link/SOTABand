"""Worker entry point used by :mod:`core.task.task_manager`."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from core.task.handlers import get_task_handler
from core.task.task_manager import TaskManager, _now
from core.user_paths import PROJECT_ROOT, user_home


def _command_env(task: dict, base: dict | None) -> dict:
    """任务子进程的环境变量。

    比服务进程多两样东西：

    1. ``SOTABAND_ROOT`` —— 工具的 ``_PROJECT_ROOT`` 靠它定位项目根，进而把
       项目根插进 sys.path，才能 import core / resources。工具跑在独立
       ``.venv`` 里、cwd 又是用户目录时，``_find_up(TOOL_DIR, "core")`` 会落空，
       少了这个变量连工具模块都加载不进来
       （ModuleNotFoundError: No module named 'resources'）。
    2. ``SOTABAND_USER_ID`` / ``SOTABAND_USER_HOME`` —— 按**提交者**身份解析
       数据集、登记产物。worker 继承的是服务进程环境，多用户下那份 uid 通常
       不是提交者，会导致 CLI 查不到该用户的数据集、产物登记到别人名下。

    ``SOTABAND_ROOT`` 用 setdefault 保留部署时显式指定的值；owner 那两个必须
    覆盖——环境里残留的服务进程 uid 会指向错误用户。
    修正：显式值只在确实是项目根（存在 core/）时才保留；owner 为空时按继承的
    SOTABAND_USER_ID 补齐 HOME，避免模板头读到旧 HOME。
    """
    env = dict(base or os.environ)
    env.setdefault("PYTHONIOENCODING", "utf-8")
    root = str(env.get("SOTABAND_ROOT") or "").strip()
    if not root or not (Path(root) / "core").is_dir():
        env["SOTABAND_ROOT"] = str(PROJECT_ROOT)
    owner = (str(task.get("owner") or "").strip()
             or str(env.get("SOTABAND_USER_ID") or "").strip())
    if owner:
        env["SOTABAND_USER_ID"] = owner
        try:
            env["SOTABAND_USER_HOME"] = str(user_home(owner))
        except (ValueError, OSError):
            # owner 非法（空串以外的怪值）时不要因为拼路径失败让整个任务起不来；
            # CLI 会按 SOTABAND_USER_ID 自己解析用户目录
            pass
    return env


def _with_owned_metadata(task: dict) -> dict:
    """完成钩子收到的 metadata 路径字段，先校验在当前用户目录内。

    这些字段由工具通过 task_request 提交，属于外部输入；handler 会直接拿去
    read_text / 注册数据集，越界路径会让服务进程读走任意文件。统一在这里
    清洗，所有 handler 都受保护，不必逐个补校验。
    """
    meta = dict(task.get("metadata") or {})
    try:
        home = user_home().resolve()
    except (ValueError, OSError):
        home = None
    for key in ("result_path", "out_dir", "progress_path"):
        raw = meta.get(key)
        if not isinstance(raw, (str, Path)) or not str(raw).strip():
            continue
        try:
            resolved = Path(raw).expanduser().resolve()
            if home is None:
                raise ValueError("用户目录不可用")
            resolved.relative_to(home)
        except (ValueError, OSError):
            meta[key] = ""
    return {**task, "metadata": meta}


def main(task_id: str) -> int:
    manager = TaskManager()
    task = manager.get(task_id)
    if task is None:
        return 2
    if task.get("status") != "queued":
        return 0

    handler = get_task_handler(str(task.get("kind", "")))
    log_path = Path(task["log_path"])
    claimed = manager.claim(task_id, {
        "status": "running", "phase": "starting", "progress": 1,
        "message": "任务运行中", "started_at": _now(),
    })
    if not claimed or claimed.get("status") != "running":
        return 0
    if handler:
        try:
            handler.on_start(task, task_id)
        except Exception as exc:  # noqa: BLE001 - task hooks may fail with any plugin error
            manager._update(task_id, {"status": "failed", "phase": "finished", "progress": 100,
                                       "message": f"任务启动处理失败: {exc}",
                                       "finished_at": _now(), "return_code": -1}, expected_status="running")
            handler.on_failure(task, task_id)
            return 1
    if (manager.get(task_id) or {}).get("status") == "cancelled":
        if handler:
            handler.on_cancel(task, task_id)
        return 0
    command_env = _command_env(
        task,
        handler.process_environment()
        if handler and hasattr(handler, "process_environment") else None,
    )
    try:
        with log_path.open("w", encoding="utf-8", errors="replace") as log:
            process = subprocess.Popen(
                task["command"], cwd=task.get("cwd") or None, stdout=log, env=command_env,
                stdin=subprocess.DEVNULL, stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                start_new_session=sys.platform != "win32",
            )
            manager._update(task_id, {"command_pid": process.pid, "phase": "executing"},
                            expected_status="running")
            if (manager.get(task_id) or {}).get("status") == "cancelled":
                process.terminate()
            return_code = process.wait()
    except OSError as exc:
        manager._update(task_id, {
            "status": "failed", "phase": "finished", "progress": 100,
            "message": f"无法启动任务: {exc}",
            "finished_at": _now(), "return_code": -1,
        }, expected_status="running")
        if handler:
            handler.on_failure(task, task_id)
        return 1

    latest = manager.get(task_id)
    if latest and latest.get("status") == "cancelled":
        return return_code

    if return_code == 0:
        claimed = manager._update(task_id, {"phase": "finalizing", "message": "正在校验任务产物"},
                                  expected_status="running")
        if not claimed or claimed.get("status") != "running":
            return 0
        artifacts = {}
        if handler:
            try:
                artifacts = handler.on_success(_with_owned_metadata(task), task_id) or {}
            except Exception as exc:  # noqa: BLE001 - task hooks may fail with any plugin error
                manager._update(task_id, {"status": "failed", "phase": "finished", "progress": 100,
                                           "message": f"任务完成处理失败: {exc}",
                                           "finished_at": _now()}, expected_status="running")
                handler.on_failure(task, task_id)
                return 1
        latest_task = manager.get(task_id) or task
        manager._update(task_id, {
            "status": "completed", "phase": "finished", "progress": 100, "message": "任务完成",
            "finished_at": _now(), "return_code": return_code,
            "metadata": {**(latest_task.get("metadata") or {}), **artifacts},
        }, expected_status="running")
    else:
        manager._update(task_id, {
            "status": "failed", "phase": "finished", "progress": 100,
            "message": f"任务失败，退出码 {return_code}",
            "finished_at": _now(), "return_code": return_code,
        }, expected_status="running")
        if handler:
            handler.on_failure(task, task_id)
    return return_code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1]))
