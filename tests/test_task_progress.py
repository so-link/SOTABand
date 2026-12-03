"""长任务进度：日志兜底、独立 progress.json、列表与详情的日志载荷。

对应 PR #23 的两处回归与一处性能问题：
- ② 存量任务只写 ``metadata.epochs``，日志兜底条件收窄后进度冻结；
- ④ 推理任务的 ``--out`` 是目录，按 parent 推断读不到 ``progress.json``；
- ⑨ 列表接口每条任务都带日志，响应体按 ``limit`` 成倍膨胀。
"""

import json

import pytest

pytestmark = pytest.mark.unit


@pytest.fixture
def tm():
    from core.task.task_manager import TaskManager
    return TaskManager()


def _log(tmp_path, lines=()):
    p = tmp_path / "task.log"
    p.write_text("\n".join(lines), encoding="utf-8")
    return p


def test_legacy_task_progress_from_log(tm, tmp_path):
    """未声明 progress_unit 的存量任务，靠日志 epoch= 兜底。"""
    log = _log(tmp_path, ["start", "epoch=5"])
    task = {"id": "t", "status": "running", "log_path": str(log),
            "metadata": {"epochs": 10}, "progress": 1}
    assert tm._with_live_progress(task)["progress"] == 50


def test_non_epoch_unit_ignores_epoch_log(tm, tmp_path):
    """声明了别的单位（标注/推理的「张」）时，日志里的 epoch= 不该被当进度。"""
    log = _log(tmp_path, ["epoch=5"])
    task = {"id": "t", "status": "running", "log_path": str(log),
            "metadata": {"epochs": 10, "progress_unit": "张"}, "progress": 1}
    assert tm._with_live_progress(task)["progress"] == 1


def test_progress_json_from_declared_path(tm, tmp_path):
    """metadata.progress_path 优先于按 --out 的 parent 推断。"""
    work = tmp_path / "ds--work"
    work.mkdir()
    prog = work / "progress.json"
    prog.write_text(json.dumps({"epoch": 3, "total": 10, "progress_pct": 30,
                                "message": "推理中"}), encoding="utf-8")
    task = {"id": "t", "status": "running",
            "command": ["python", "cli.py", "--out", str(work)],
            "log_path": str(_log(tmp_path)),
            "metadata": {"progress_unit": "张", "progress_path": str(prog)},
            "progress": 0}
    got = tm._with_live_progress(task)
    assert got["progress"] == 30
    assert got["message"] == "推理中"


def test_dir_out_without_progress_path_stays_empty(tm, tmp_path):
    """反证：--out 传目录、又没声明 progress_path 时，推断结果落空。

    这条锁定了推理工具必须显式写 metadata.progress_path——谁把这个字段删掉，
    这里就会红。
    """
    work = tmp_path / "ds--work"
    work.mkdir()
    (work / "progress.json").write_text(
        json.dumps({"epoch": 3, "total": 10}), encoding="utf-8")
    task = {"id": "t", "status": "running",
            "command": ["python", "cli.py", "--out", str(work)],
            "log_path": str(_log(tmp_path)),
            "metadata": {"progress_unit": "张"}, "progress": 0}
    assert tm._with_live_progress(task)["progress"] == 0


def test_list_omits_log_but_detail_keeps_tail(tm, tmp_path, monkeypatch):
    """列表不带日志正文；详情带尾部且不超过 64KB。"""
    from core.task import task_manager as tmod

    log = tmp_path / "task.log"
    log.write_text("x" * (200 * 1024) + "\nTAIL-MARK\n", encoding="utf-8")
    reg = tmp_path / "tasks.json"
    reg.write_text(json.dumps([{
        "id": "t1", "kind": "yolo-training", "status": "running",
        "progress": 10, "log_path": str(log), "metadata": {},
    }], ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(tmod, "task_registry_file", lambda: reg)

    listed = tm.list_all(limit=10)
    assert len(listed) == 1
    assert "log_tail" not in listed[0]
    assert "progress" in listed[0]

    one = tm.get("t1")
    assert one is not None
    assert "log_tail" in one
    assert len(one["log_tail"]) <= 64 * 1024
    assert "TAIL-MARK" in one["log_tail"]


def test_yolo_infer_declares_progress_path():
    """推理任务的 --out 传的是目录，必须在 metadata 里显式声明 progress_path。

    这条锁的是**写入端**：上面两条只验证 ``TaskManager`` 怎么读，构造的 task
    是手写的。删掉 ``yolo-infer/tool.py`` 里那行 metadata 不会让它们变红，
    于是推理进度又悄悄退回恒空。
    """
    import ast
    import io
    from pathlib import Path

    tool_py = (Path(__file__).resolve().parents[1]
               / "resources" / "tools" / "implementations" / "yolo-infer" / "tool.py")
    tree = ast.parse(io.open(tool_py, "r", encoding="utf-8").read())

    for node in ast.walk(tree):
        if not isinstance(node, ast.Dict):
            continue
        keys = [k.value for k in node.keys if isinstance(k, ast.Constant)]
        if "out_dir" in keys:          # 推理 task_request 的 metadata 独有键
            assert "progress_path" in keys, "推理任务的 metadata 丢了 progress_path"
            return
    pytest.fail("没找到推理任务的 metadata 字典（out_dir 键）")
