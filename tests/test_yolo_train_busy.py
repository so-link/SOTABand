"""yolo-train 的同名并发训练拦截。

两个任务同时训同一个 ``output_model_name`` 会共用 ``models/<name>/progress.json``：
run_id 互相不匹配，两张任务卡都读不到自己的进度（都显示「属于另一次训练」），
``result.json`` / ``best.pt`` 也会互相覆盖。提交前必须拦。
"""
import importlib.util
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

TOOL_PY = (Path(__file__).resolve().parents[1]
           / "resources" / "tools" / "implementations"
           / "yolo-train" / "tool.py")


@pytest.fixture(scope="module")
def tool():
    spec = importlib.util.spec_from_file_location("yolo_train_under_test", TOOL_PY)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _fake_tasks(monkeypatch, tasks):
    import core.task.task_manager as tm
    import core.user_context as uc

    class FakeTM:
        def list_all(self, limit=100, owner=None):
            return list(tasks)

    monkeypatch.setattr(tm, "TaskManager", FakeTM)
    monkeypatch.setattr(uc, "get_current_user_id", lambda: "0")


def test_running_same_name_is_busy(tool, monkeypatch):
    _fake_tasks(monkeypatch, [
        {"id": "task-a", "status": "running", "metadata": {"model_name": "m1"}},
    ])
    assert tool._model_name_busy("m1") == "task-a"


def test_queued_same_name_is_busy(tool, monkeypatch):
    """queued 也要拦：它马上就会开始写同一个 progress.json。"""
    _fake_tasks(monkeypatch, [
        {"id": "task-q", "status": "queued", "metadata": {"model_name": "m1"}},
    ])
    assert tool._model_name_busy("m1") == "task-q"


def test_finished_same_name_is_free(tool, monkeypatch):
    """已结束的任务不算占用——同名二次训练是允许的（靠 run_id 忽略旧进度）。"""
    _fake_tasks(monkeypatch, [
        {"id": "task-done", "status": "completed", "metadata": {"model_name": "m1"}},
        {"id": "task-fail", "status": "failed", "metadata": {"model_name": "m1"}},
        {"id": "task-cx", "status": "cancelled", "metadata": {"model_name": "m1"}},
    ])
    assert tool._model_name_busy("m1") == ""


def test_other_model_name_is_free(tool, monkeypatch):
    _fake_tasks(monkeypatch, [
        {"id": "task-a", "status": "running", "metadata": {"model_name": "other"}},
    ])
    assert tool._model_name_busy("m1") == ""


def test_task_without_model_name_is_ignored(tool, monkeypatch):
    """其他 kind 的任务没有 model_name，不能被当成占用。"""
    _fake_tasks(monkeypatch, [
        {"id": "task-x", "status": "running", "metadata": {}},
        {"id": "task-y", "status": "running"},
    ])
    assert tool._model_name_busy("m1") == ""


def test_registry_read_failure_does_not_block(tool, monkeypatch):
    """平台状态读失败就放行——不该因为任务表读不到挡住正常训练。"""
    import core.task.task_manager as tm
    import core.user_context as uc

    class BoomTM:
        def list_all(self, limit=100, owner=None):
            raise OSError("registry unreadable")

    monkeypatch.setattr(tm, "TaskManager", BoomTM)
    monkeypatch.setattr(uc, "get_current_user_id", lambda: "0")

    assert tool._model_name_busy("m1") == ""
