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
def tm(tmp_path, monkeypatch):
    """TaskManager，但注册表目录指向 tmp。

    ``TaskManager.__init__`` 会按当前身份解析 ``task_runs_dir()`` /
    ``task_registry_file()`` 并保证目录存在——不隔离的话，非 root 的 Linux
    或 CI 上会往 ``/root/SB-USER`` 写，直接 PermissionError。
    """
    from core.task import task_manager as tmod

    monkeypatch.setattr(tmod, "task_runs_dir", lambda: tmp_path / "runs")
    monkeypatch.setattr(tmod, "task_registry_file", lambda: tmp_path / "tasks.json")
    monkeypatch.setattr(tmod, "user_home", lambda: tmp_path)
    (tmp_path / "tasks.json").write_text("[]", encoding="utf-8")
    return tmod.TaskManager()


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


def test_finished_task_does_not_read_log(tm, tmp_path, monkeypatch):
    """非运行中 + include_log=False：连日志文件都不打开。

    列表接口一次最多 500 条，历史任务的日志读进来只为丢掉，纯浪费 IO。
    """
    from core.task import task_manager as tmod

    def boom(*args, **kwargs):
        raise AssertionError("已完成任务不应该读取日志文件")

    monkeypatch.setattr(tmod, "_read_tail", boom)

    log = tmp_path / "done.log"
    log.write_text("x", encoding="utf-8")
    task = {"id": "done", "status": "succeeded",
            "log_path": str(log), "metadata": {}}

    got = tm._with_live_progress(task, include_log=False)
    assert "log_tail" not in got
    assert got["id"] == "done"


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


def test_yolo_infer_declares_run_id():
    """推理任务的 metadata 必须带 run_id，否则陈旧帧校验对它完全失效。

    同一工作副本重复推理会覆盖 ``progress.json``；没有 run_id 时
    ``TaskManager`` 只能采用上一轮遗留的帧。写入端锁住，删掉那行就红。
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
        if "out_dir" in keys:
            assert "run_id" in keys, "推理任务的 metadata 丢了 run_id"
            return
    pytest.fail("没找到推理任务的 metadata 字典（out_dir 键）")


def test_detect_cli_writes_run_id_and_keeps_progress_in_place():
    """detect_cli 的进度帧必须带 run_id，且收尾不能把 progress.json 搬走。

    搬走会让 metadata.progress_path 指向的文件在 finalizing 阶段消失——
    那个窗口 status 仍是 running、前端仍在轮询，进度会冻结在最后一帧。
    """
    from pathlib import Path

    cli_py = (Path(__file__).resolve().parents[1]
              / "resources" / "tools" / "implementations" / "yolo-infer" / "detect_cli.py")
    src = cli_py.read_text(encoding="utf-8")

    assert '"--run-id"' in src, "detect_cli 没声明 --run-id"
    assert '"run_id": run_id' in src, "进度帧没带 run_id"
    assert "infer_progress.json" not in src, (
        "收尾仍在把 progress.json 搬进 _reports，与 metadata.progress_path 不一致")


def test_outside_progress_path_is_ignored(tm, tmp_path, monkeypatch):
    """metadata 由工具控制；指向用户目录外的 JSON 不能被读进任务卡。"""
    from core.task import task_manager as tmod

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(tmod, "user_home", lambda: home)
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps({
        "epoch": 7, "total": 10, "message": "OUTSIDE-MARKER",
        "detail": [{"label": "secret", "value": "OUTSIDE-DETAIL"}],
    }), encoding="utf-8")
    task = {"id": "t", "status": "running", "log_path": str(_log(tmp_path)),
            "metadata": {"progress_path": str(outside)}, "progress": 0}
    got = tm._with_live_progress(task)
    assert "OUTSIDE-MARKER" not in str(got.get("message"))
    assert "OUTSIDE-DETAIL" not in str(got.get("progress_detail"))
    assert got["progress"] == 0


def test_stale_progress_run_id_is_ignored(tm, tmp_path):
    """同名模型上一轮遗留的 progress.json 不该被本轮任务卡读走。"""
    work = tmp_path / "model"
    work.mkdir()
    (work / "progress.json").write_text(json.dumps({
        "epoch": 9, "total": 10, "progress_pct": 99, "run_id": "old-run",
    }), encoding="utf-8")
    task = {"id": "t", "status": "running", "log_path": str(_log(tmp_path)),
            "metadata": {"progress_path": str(work / "progress.json"),
                         "run_id": "new-run"}, "progress": 0}
    assert tm._with_live_progress(task)["progress"] == 0


def test_matching_run_id_applies(tm, tmp_path):
    """run_id 一致时进度正常采用。"""
    work = tmp_path / "model"
    work.mkdir()
    (work / "progress.json").write_text(json.dumps({
        "epoch": 3, "total": 10, "progress_pct": 30, "run_id": "this-run",
    }), encoding="utf-8")
    task = {"id": "t", "status": "running", "log_path": str(_log(tmp_path)),
            "metadata": {"progress_path": str(work / "progress.json"),
                         "run_id": "this-run"}, "progress": 0}
    assert tm._with_live_progress(task)["progress"] == 30


def test_missing_run_id_in_file_gives_clear_message(tm, tmp_path):
    """未升级 CLI 写出的进度文件没有 run_id，不能让任务卡静默冻结。"""
    work = tmp_path / "model"
    work.mkdir()
    (work / "progress.json").write_text(json.dumps({
        "epoch": 3, "total": 10, "progress_pct": 30,
    }), encoding="utf-8")
    task = {"id": "t", "status": "running", "log_path": str(_log(tmp_path)),
            "metadata": {"progress_path": str(work / "progress.json"),
                         "run_id": "new-run"}, "progress": 0}
    got = tm._with_live_progress(task)
    assert got["progress"] == 0
    assert "未升级" in got["message"]


def test_other_run_id_gives_clear_message(tm, tmp_path):
    """同名并发/上一轮遗留的帧不属于本任务，要给明确文案。"""
    work = tmp_path / "model"
    work.mkdir()
    (work / "progress.json").write_text(json.dumps({
        "epoch": 5, "total": 10, "progress_pct": 50, "run_id": "other-run",
    }), encoding="utf-8")
    task = {"id": "t", "status": "running", "log_path": str(_log(tmp_path)),
            "metadata": {"progress_path": str(work / "progress.json"),
                         "run_id": "new-run"}, "progress": 0}
    got = tm._with_live_progress(task)
    assert got["progress"] == 0
    assert "另一次任务" in got["message"]


def test_non_string_progress_path_does_not_raise(tm, tmp_path):
    """工具写错 metadata 类型时详情接口不该 500。"""
    task = {"id": "t", "status": "running", "log_path": str(_log(tmp_path)),
            "metadata": {"progress_path": 123}, "progress": 7, "command": []}
    assert tm._with_live_progress(task)["progress"] == 7


def test_metrics_wrong_type_does_not_raise(tm, tmp_path):
    work = tmp_path / "model"
    work.mkdir()
    (work / "progress.json").write_text(json.dumps({
        "epoch": 3, "total": 10, "progress_pct": 30, "metrics": "abc",
    }), encoding="utf-8")
    task = {"id": "t", "status": "running", "log_path": str(_log(tmp_path)),
            "metadata": {"progress_path": str(work / "progress.json")},
            "progress": 0, "command": []}
    assert tm._with_live_progress(task)["progress"] == 30


def test_non_numeric_eta_and_batch_do_not_drop_frame(tm, tmp_path):
    work = tmp_path / "model"
    work.mkdir()
    (work / "progress.json").write_text(json.dumps({
        "epoch": 3, "total": 10, "progress_pct": 30,
        "eta_sec": "12.5", "batch_total": "abc",
    }), encoding="utf-8")
    task = {"id": "t", "status": "running", "log_path": str(_log(tmp_path)),
            "metadata": {"progress_path": str(work / "progress.json")},
            "progress": 0, "command": []}
    assert tm._with_live_progress(task)["progress"] == 30


def test_oversized_progress_file_reports(tm, tmp_path):
    from core.task import task_manager as tmod

    work = tmp_path / "model"
    work.mkdir()
    (work / "progress.json").write_text("x" * (tmod.MAX_PROGRESS_BYTES + 10),
                                        encoding="utf-8")
    task = {"id": "t", "status": "running", "log_path": str(_log(tmp_path)),
            "metadata": {"progress_path": str(work / "progress.json")},
            "progress": 7, "command": []}
    got = tm._with_live_progress(task)
    assert got["progress"] == 7
    assert "超过大小上限" in got["message"]


def test_outside_log_path_is_not_returned(tm, tmp_path, monkeypatch):
    """详情接口不能把用户目录外的日志内容回传前端。"""
    from core.task import task_manager as tmod

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(tmod, "user_home", lambda uid=None: home)
    outside = tmp_path / "outside.log"
    outside.write_text("OUTSIDE-LOG-TAIL-MARK", encoding="utf-8")
    task = {"id": "t", "status": "running", "log_path": str(outside),
            "metadata": {}, "progress": 0, "command": []}
    got = tm._with_live_progress(task, include_log=True)
    assert "OUTSIDE-LOG-TAIL-MARK" not in str(got.get("log_tail", ""))
