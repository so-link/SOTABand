"""YOLO 任务完成钩子：产物字段协议与数据集登记。

对应 PR #23 的两处回归：
- ⑤ 推理产物按工作副本名再登记一条，导致按名字查询歧义；
- ⑦ 训练/推理只写 ``*_path``，前端产物区读的是 ``result_panels``。
"""

import json

import pytest

pytestmark = pytest.mark.unit


@pytest.fixture
def handlers(tmp_path, monkeypatch):
    """把 handler 的用户目录指向临时目录，不碰真实数据。"""
    from resources.workflows import yolo_task_handler as mod
    monkeypatch.setattr(mod, "user_home", lambda: tmp_path)
    return mod, tmp_path


def test_training_artifacts_expose_panels(handlers):
    mod, home = handlers
    run = home / "data" / "yolo_tasks" / "t1"
    run.mkdir(parents=True)
    plots = {
        "pr_curve": str(run / "pr.png"),
        "confusion_matrix": str(run / "cm.png"),
        "results": str(run / "res.png"),
    }
    (run / "result.json").write_text(json.dumps({
        "status": "ok", "model_path": "", "elapsed_sec": 12,
        "metrics": {"map50": 0.9, "map5095": 0.7, "nested": {"a": 1}},
        "plots": plots,
    }), encoding="utf-8")

    art = mod.YoloTrainingTaskHandler().on_success(
        {"metadata": {"model_name": "m1",
                      "result_path": str(run / "result.json")}}, "t1")

    assert art["result_title"] == "训练产物"
    # 嵌套对象不进指标区，前端只会渲染成 [object Object]
    assert art["result_metrics"] == {"map50": 0.9, "map5095": 0.7}
    assert [p["label"] for p in art["result_panels"]] == ["PR 曲线", "混淆矩阵", "训练曲线"]
    assert all(p["image_path"] for p in art["result_panels"])


def test_training_without_plots_has_empty_panels(handlers):
    mod, home = handlers
    run = home / "data" / "yolo_tasks" / "t2"
    run.mkdir(parents=True)
    (run / "result.json").write_text(json.dumps({
        "status": "ok", "model_path": "", "metrics": {}, "plots": {},
    }), encoding="utf-8")

    art = mod.YoloTrainingTaskHandler().on_success(
        {"metadata": {"result_path": str(run / "result.json")}}, "t2")
    assert art["result_panels"] == []


def test_inference_reuses_work_dataset_id(handlers):
    """默认（用户没指定 output_dataset）复用工作副本条目，不新建。"""
    mod, home = handlers
    work = home / "data" / "datasets" / "ds--work"
    work.mkdir(parents=True)
    (work / "a.txt").write_text("", encoding="utf-8")
    result = work / "_reports" / "infer_result.json"
    result.parent.mkdir(parents=True)
    result.write_text(json.dumps({
        "status": "ok", "ok": 3, "empty": 0, "fail": 0, "boxes": 9,
        "preview": str(work / "_previews" / "p1.jpg"),
    }), encoding="utf-8")

    art = mod.YoloInferenceTaskHandler().on_success({
        "metadata": {
            "work_dataset_id": "ds--work", "output_dataset": "ds--work",
            "out_dir": str(work), "result_path": str(result),
        },
    }, "t3")

    assert art["yolo_infer_dataset_id"] == "ds--work"
    assert art["yolo_infer_dataset_name"] == "ds--work"
    assert art["result_title"] == "推理预览"
    assert len(art["result_panels"]) == 1


def test_inference_without_preview_has_empty_panels(handlers):
    mod, home = handlers
    work = home / "data" / "datasets" / "ds2--work"
    work.mkdir(parents=True)
    result = work / "r.json"
    result.write_text(json.dumps({"status": "ok", "ok": 1}), encoding="utf-8")

    art = mod.YoloInferenceTaskHandler().on_success({
        "metadata": {
            "work_dataset_id": "ds2--work", "out_dir": str(work),
            "result_path": str(result),
        },
    }, "t4")

    assert art["result_panels"] == []
    assert art["infer_preview_path"] == ""


def test_outside_result_path_is_not_read(handlers, tmp_path, monkeypatch):
    """工具提交的 result_path 越出用户目录时，worker 先清洗，钩子读不到内容。"""
    from core.task import worker as wmod

    mod, home = handlers
    monkeypatch.setattr(wmod, "user_home", lambda uid=None: home)
    outside = tmp_path.parent / "outside-result.json"
    outside.write_text(json.dumps({
        "status": "ok", "model_path": "", "metrics": {"SECRET_MARK": "OUTSIDE"},
        "plots": {},
    }), encoding="utf-8")
    try:
        cleaned = wmod._with_owned_metadata(
            {"metadata": {"model_name": "m", "result_path": str(outside)}})
        assert cleaned["metadata"]["result_path"] == ""
        art = mod.YoloTrainingTaskHandler().on_success(cleaned, "t5")
        assert "SECRET_MARK" not in json.dumps(art, ensure_ascii=False)

        cleaned2 = wmod._with_owned_metadata({"metadata": {
            "work_dataset_id": "ds", "out_dir": str(home),
            "result_path": str(outside),
        }})
        assert cleaned2["metadata"]["result_path"] == ""
        art2 = mod.YoloInferenceTaskHandler().on_success(cleaned2, "t6")
        assert "SECRET_MARK" not in json.dumps(art2, ensure_ascii=False)
    finally:
        outside.unlink()


def test_train_cli_json_write_is_atomic(tmp_path):
    """progress/result 的 JSON 写入走 tmp + os.replace，不留半写文件。"""
    import importlib.util
    from pathlib import Path

    cli = (Path(__file__).resolve().parents[1] / "resources" / "tools"
           / "implementations" / "yolo-train" / "train_cli.py")
    spec = importlib.util.spec_from_file_location("train_cli_under_test", cli)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    target = tmp_path / "progress.json"
    module.write_json(target, {"epoch": 1, "total": 10})
    assert json.loads(target.read_text(encoding="utf-8"))["epoch"] == 1
    assert not list(tmp_path.glob("*.tmp"))


# ── 推理指标区：前端只读 result_metrics，只写 yolo_infer_* 时指标区恒空 ──

def test_inference_exposes_result_metrics(handlers):
    mod, home = handlers
    work = home / "data" / "datasets" / "ds--work"
    work.mkdir(parents=True)
    result = work / "r.json"
    result.write_text(json.dumps({
        "status": "ok", "ok": 7, "empty": 2, "fail": 1, "boxes": 23,
        "nested": {"a": 1},
    }), encoding="utf-8")

    art = mod.YoloInferenceTaskHandler().on_success({
        "metadata": {"work_dataset_id": "ds--work", "out_dir": str(work),
                     "result_path": str(result)},
    }, "t7")

    assert art["result_metrics"] == {"成功": 7, "未检出": 2, "失败": 1, "框数": 23}


def test_inference_metrics_skip_non_scalar(handlers):
    """非标量不进指标区，否则前端渲染成 [object Object]。"""
    mod, home = handlers
    work = home / "data" / "datasets" / "ds2--work"
    work.mkdir(parents=True)
    result = work / "r.json"
    result.write_text(json.dumps({
        "status": "ok", "ok": 3, "boxes": {"a": 1}, "fail": None,
    }), encoding="utf-8")

    art = mod.YoloInferenceTaskHandler().on_success({
        "metadata": {"work_dataset_id": "ds2--work", "out_dir": str(work),
                     "result_path": str(result)},
    }, "t8")

    assert art["result_metrics"] == {"成功": 3}


# ── metadata 缺 result_path：不能退化成 Path(".") 相对 worker cwd 判定 ──

def test_training_missing_result_path_returns_no_result(handlers):
    """缺字段且按模型名 glob 落空 → no_result，不能是 bad_result。

    Path("") 会退化成 Path(".")：exists() 相对 worker cwd（项目根）为真，
    接着 read_text() 抛 IsADirectoryError 被 except 吞掉，返回 bad_result。
    """
    mod, _home = handlers

    art = mod.YoloTrainingTaskHandler().on_success(
        {"metadata": {"model_name": "no-such-model"}}, "t9")

    assert art == {"yolo_status": "no_result", "model_name": "no-such-model"}


def test_training_missing_result_path_does_not_read_cwd(handlers, monkeypatch):
    """worker cwd 下恰好有 result.json 时也不能被读走。"""
    mod, home = handlers
    monkeypatch.chdir(home)
    (home / "result.json").write_text(json.dumps({
        "status": "ok", "model_path": "", "metrics": {"CWD_MARK": "LEAK"},
        "plots": {},
    }), encoding="utf-8")

    art = mod.YoloTrainingTaskHandler().on_success(
        {"metadata": {"model_name": "m"}}, "t10")

    assert art["yolo_status"] == "no_result"
    assert "CWD_MARK" not in json.dumps(art, ensure_ascii=False)


def test_inference_missing_result_path_does_not_read_cwd(handlers, monkeypatch):
    mod, home = handlers
    monkeypatch.chdir(home)
    (home / "result.json").write_text(json.dumps({
        "status": "ok", "ok": 99, "boxes": 999, "preview": "CWD_LEAK.jpg",
    }), encoding="utf-8")

    art = mod.YoloInferenceTaskHandler().on_success(
        {"metadata": {"work_dataset_id": "ds", "out_dir": ""}}, "t11")

    assert art["yolo_infer_ok"] == 0
    assert art["result_metrics"] == {}
    assert art["result_panels"] == []
    assert "CWD_LEAK" not in json.dumps(art, ensure_ascii=False)
