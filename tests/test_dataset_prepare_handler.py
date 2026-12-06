"""dataset-prepare 完成钩子：读划分结果 → 把子集计数压成 result_metrics。

前端完成态产物区只认 ``result_metrics`` / ``result_panels``，钩子只写业务字段
时产物区是空的——这条测试锁住「必须写 result_metrics」。
"""
import json
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit


@pytest.fixture
def handler():
    from resources.workflows.dataset_task_handlers import DatasetPrepareTaskHandler

    return DatasetPrepareTaskHandler()


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    """把 user_home 指到临时目录：钩子会校验 result_path 在当前用户目录内。"""
    import core.user_paths as up

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(up, "user_home", lambda uid=None: home)
    return home


@pytest.fixture(autouse=True)
def _no_register(monkeypatch):
    """登记 file_id 需要真实用户目录，这里只验证钩子产出的字段形状。"""
    import core.user_files as uf

    monkeypatch.setattr(uf, "register_result_paths", lambda *a, **k: None)


def _task(result_path: Path) -> dict:
    return {"metadata": {"result_path": str(result_path)}}


def _write_result(path: Path, counts: dict, warnings=()) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "status": "success", "message": "划分完成",
        "data": {"counts": counts, "warnings": list(warnings),
                 "dataset_id": "ds--work", "verdict": "ok",
                 "names_source": "参数", "skipped": 0, "invalid": 0,
                 "yaml_path": str(path.parent / "data.yaml"),
                 "report_path": str(path.parent / "split_report.json")},
    }, ensure_ascii=False), encoding="utf-8")


def test_metrics_carry_subset_counts(handler, _home):
    result = _home / "result.json"
    _write_result(result, {"train": 70, "valid": 20, "test": 10})

    artifacts = handler.on_success(_task(result), "task-1")

    assert artifacts["prepare_status"] == "success"
    assert artifacts["result_title"] == "划分结果"
    metrics = artifacts["result_metrics"]
    assert metrics["train"] == 70 and metrics["valid"] == 20 and metrics["test"] == 10


def test_metrics_include_skipped_and_warning_count(handler, _home):
    """跳过/排除/告警要进指标，否则用户看不到「为什么数量对不上」。"""
    result = _home / "result.json"
    _write_result(result, {"train": 8, "valid": 2}, warnings=["a", "b"])
    data = json.loads(result.read_text(encoding="utf-8"))
    data["data"]["skipped"] = 3
    data["data"]["invalid"] = 1
    result.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    metrics = handler.on_success(_task(result), "task-1")["result_metrics"]

    assert metrics["跳过无标签"] == 3
    assert metrics["排除不合法"] == 1
    assert metrics["告警"] == 2


def test_zero_skipped_is_not_reported(handler, _home):
    """0 不进指标：没有跳过项时不该凭空多出两行。"""
    result = _home / "result.json"
    _write_result(result, {"train": 5, "valid": 5})

    metrics = handler.on_success(_task(result), "task-1")["result_metrics"]

    assert "跳过无标签" not in metrics
    assert "排除不合法" not in metrics
    assert "告警" not in metrics


def test_missing_result_file(handler, _home):
    artifacts = handler.on_success(_task(_home / "nope.json"), "task-1")
    assert artifacts == {"prepare_status": "no_result"}


def test_broken_result_file(handler, _home):
    result = _home / "result.json"
    result.write_text("{ not json", encoding="utf-8")

    artifacts = handler.on_success(_task(result), "task-1")

    assert artifacts == {"prepare_status": "bad_result"}


def test_empty_metadata_does_not_read_cwd(handler, _home, monkeypatch):
    """metadata 缺 result_path 时不能退化成读当前目录下的 result.json。"""
    monkeypatch.chdir(_home)
    _write_result(_home / "result.json", {"train": 1, "valid": 1})

    artifacts = handler.on_success({"metadata": {}}, "task-1")

    assert artifacts == {"prepare_status": "no_result"}


def test_outside_home_result_path_is_rejected(handler, tmp_path, _home):
    """result_path 越出用户目录必须拒绝——它是工具提交的外部输入。"""
    outside = tmp_path / "outside.json"
    _write_result(outside, {"train": 1, "valid": 1})

    artifacts = handler.on_success(_task(outside), "task-1")

    assert artifacts == {"prepare_status": "no_result"}


# ── on_failure：把 result.json 的失败原因回写任务，任务卡不能只显示「退出码 1」──

def _capture_update(monkeypatch):
    import core.task.task_manager as tm

    captured: dict = {}

    class FakeTM:
        def _update(self, task_id, updates, **kw):
            captured.update({"task_id": task_id, "updates": updates, "kw": kw})
            return dict(updates)

    monkeypatch.setattr(tm, "TaskManager", FakeTM)
    return captured


def test_on_failure_writes_reason(handler, _home, monkeypatch):
    result = _home / "result.json"
    result.write_text(json.dumps(
        {"status": "failed", "message": "体检不通过，未改动任何文件：跨子集泄漏"},
        ensure_ascii=False), encoding="utf-8")
    captured = _capture_update(monkeypatch)

    handler.on_failure(_task(result), "task-1")

    assert captured["task_id"] == "task-1"
    assert captured["updates"]["message"].startswith("体检不通过")
    # 只覆盖 failed 终态，不能把已 completed 的任务改回去
    assert captured["kw"]["expected_status"] == "failed"


def test_on_failure_keeps_original_message_when_no_reason(handler, _home, monkeypatch):
    """result.json 里没有 message 时不写，保留 worker 的「退出码 N」文案。"""
    result = _home / "result.json"
    result.write_text(json.dumps({"status": "failed", "message": "   "}),
                      encoding="utf-8")
    captured = _capture_update(monkeypatch)

    handler.on_failure(_task(result), "task-1")

    assert captured == {}


def test_on_failure_ignores_missing_result(handler, _home, monkeypatch):
    captured = _capture_update(monkeypatch)

    handler.on_failure(_task(_home / "nope.json"), "task-1")

    assert captured == {}


def test_on_failure_survives_broken_result(handler, _home, monkeypatch):
    result = _home / "result.json"
    result.write_text("{ not json", encoding="utf-8")
    captured = _capture_update(monkeypatch)

    handler.on_failure(_task(result), "task-1")

    assert captured == {}


def test_on_failure_rejects_outside_home(handler, tmp_path, _home, monkeypatch):
    """越界路径不能读——on_failure 收到的 task 未经 worker 的归属清洗。"""
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps({"status": "failed", "message": "leak"}),
                       encoding="utf-8")
    captured = _capture_update(monkeypatch)

    handler.on_failure(_task(outside), "task-1")

    assert captured == {}
