"""PR-23 复核收尾：本轮契约修复的回归测试。

覆盖四类改动，都是「改完不锁住就会悄悄回退」的边界：
- 标注任务补齐 run_id（metadata / command / CLI / 进度帧四层要同时存在）；
- 推理任务的唯一产物目录与同副本并发拦截；
- 数据集绝对路径按真实位置归一（软链接/.. 别名）；
- 推理产物登记的重名规避与失败可见。
"""
import ast
import importlib.util
import json
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
IMPL = ROOT / "resources" / "tools" / "implementations"


def _source(tool: str, name: str = "tool.py") -> str:
    return (IMPL / tool / name).read_text(encoding="utf-8")


def _metadata_keys(src: str, marker: str) -> set:
    """找出含 marker 键的 metadata 字典，返回它的全部键。"""
    for node in ast.walk(ast.parse(src)):
        if not isinstance(node, ast.Dict):
            continue
        keys = [k.value for k in node.keys if isinstance(k, ast.Constant)]
        if marker in keys:
            return set(keys)
    return set()


def _calls_with_keyword(src: str, func_name: str, keyword: str) -> int:
    """统计以 keyword=... 调用 func_name 的次数。"""
    return sum(
        1 for node in ast.walk(ast.parse(src))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == func_name
        and any(k.arg == keyword for k in node.keywords)
    )


def _load(tool: str, mod_name: str):
    """按工具模板头自身的路径逻辑加载 tool.py。"""
    path = IMPL / tool / "tool.py"
    spec = importlib.util.spec_from_file_location(mod_name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---- 标注任务 run_id 四层契约 ----

def test_annotate_task_declares_run_id_in_every_layer():
    tool = _source("batch-ai-bbox-labeling")
    cli = _source("batch-ai-bbox-labeling", "annotate_cli.py")

    assert {"run_id", "progress_path"} <= _metadata_keys(tool, "out_dir")
    assert '"--run-id", run_id' in tool
    assert '"--run-id"' in cli
    assert '"run_id": args.run_id' in cli
    # 起始帧与逐张帧都要带 run_id，漏一处就会在陈旧帧上失守
    assert _calls_with_keyword(tool, "_write_progress", "run_id") >= 2
    assert '"run_id": run_id' in tool


def test_annotate_run_dir_is_unique_per_submission():
    """产物目录必须含 run_id，否则同秒两次提交共写一份 progress/result。"""
    tool = _source("batch-ai-bbox-labeling")
    assert 'f"{_stamp()}-{run_id}"' in tool


def test_annotate_preview_and_report_share_the_run_suffix():
    """预览/报告不能退回秒级目录：完成钩子 glob 预览目录，串图会渲染上一轮结果。"""
    tool = _source("batch-ai-bbox-labeling")
    assert 'run_suffix = run_id or f"local-{time.time_ns()}"' in tool
    assert 'work / "_previews" / run_suffix' in tool
    assert 'REPORTS_DIR / f"{run_suffix}.json"' in tool
    assert '_previews" / _stamp()' not in tool
    assert 'annotate_{_stamp()}.json' not in tool


# ---- 推理：唯一目录 + 并发拦截 ----

def test_infer_preview_dir_and_prepare_run_dir_use_run_id():
    infer = _source("yolo-infer")
    prepare = _source("dataset-prepare")
    assert '"infer_" + run_id' in infer
    assert "f\"{time.strftime('%Y%m%d%H%M%S')}-{run_id}\"" in prepare


def test_work_copy_busy_only_blocks_same_kind_and_same_work(monkeypatch):
    """训练任务同名不能被误判成推理占用；只有同一工作副本的推理才拦。"""
    mod = _load("yolo-infer", "yolo_infer_under_test")

    class FakeManager:
        def list_all(self, limit=100, owner=None):
            return [
                {"id": "train-1", "kind": "yolo-training", "status": "running",
                 "metadata": {"work_dataset_id": "ds--work", "model_name": "ds--work"}},
                {"id": "infer-1", "kind": "yolo-inference", "status": "running",
                 "metadata": {"work_dataset_id": "other--work"}},
                {"id": "infer-2", "kind": "yolo-inference", "status": "completed",
                 "metadata": {"work_dataset_id": "ds--work"}},
                {"id": "infer-3", "kind": "yolo-inference", "status": "queued",
                 "metadata": {"work_dataset_id": "ds--work"}},
            ]

    import core.task.task_manager as tmod
    monkeypatch.setattr(tmod, "TaskManager", FakeManager)
    assert mod._work_copy_busy("ds--work") == "infer-3"
    assert mod._work_copy_busy("nobody--work") == ""


# ---- 数据集绝对路径归一 ----

def test_norm_resolved_follows_symlink(tmp_path):
    from resources.tools._yolo import datasets

    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    try:
        link.symlink_to(real, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("当前环境不允许创建目录软链接")

    assert datasets.norm_resolved(link / "a.txt") == datasets.norm_resolved(real / "a.txt")
    assert datasets.norm(link / "a.txt") != datasets.norm(real / "a.txt")


def test_norm_resolved_does_not_break_on_missing_path(tmp_path):
    from resources.tools._yolo import datasets

    p = tmp_path / "missing" / ".." / "x"
    assert datasets.norm_resolved(p) == datasets.norm(Path(str(p)).resolve())


# ---- 推理完成钩子：重名规避 + 登记失败可见 ----

def _inference_fixture(tmp_path, monkeypatch):
    from resources.workflows import yolo_task_handler as mod

    monkeypatch.setattr(mod, "user_home", lambda: tmp_path)
    work = tmp_path / "data" / "datasets" / "ds--work"
    work.mkdir(parents=True)
    result = work / "_reports" / "infer_result.json"
    result.parent.mkdir(parents=True)
    result.write_text(json.dumps({"ok": 3, "preview": ""}), encoding="utf-8")
    return mod, work, result


def test_inference_renames_on_existing_dataset_name(tmp_path, monkeypatch):
    """注册表不校验 name 唯一，重名会让 api-data-get 直接 ambiguous。"""
    mod, work, result = _inference_fixture(tmp_path, monkeypatch)
    calls = {}

    class FakeApi:
        def __init__(self, name):
            self.name = name

        def call(self, **kwargs):
            calls.setdefault(self.name, []).append(kwargs)
            if self.name == "api-data-get":
                return {"dataset": {"id": "other"}}
            return {"dataset_id": "yolo_infer_t9"}

    monkeypatch.setattr("core.api.get_api", lambda name: FakeApi(name))
    art = mod.YoloInferenceTaskHandler().on_success({
        "metadata": {"work_dataset_id": "ds--work", "output_dataset": "已有名字",
                     "out_dir": str(work), "result_path": str(result)},
    }, "t9")

    assert calls["api-data-register"][0]["name"] == "已有名字-t9"
    assert art["yolo_infer_dataset_name"] == "已有名字-t9"


def test_inference_keeps_name_when_lookup_fails(tmp_path, monkeypatch):
    """查重接口不可用时不能阻断正常登记。"""
    mod, work, result = _inference_fixture(tmp_path, monkeypatch)
    calls = {}

    class FakeApi:
        def __init__(self, name):
            self.name = name

        def call(self, **kwargs):
            calls.setdefault(self.name, []).append(kwargs)
            if self.name == "api-data-get":
                raise RuntimeError("registry down")
            return {"dataset_id": "yolo_infer_t9"}

    monkeypatch.setattr("core.api.get_api", lambda name: FakeApi(name))
    art = mod.YoloInferenceTaskHandler().on_success({
        "metadata": {"work_dataset_id": "ds--work", "output_dataset": "新名字",
                     "out_dir": str(work), "result_path": str(result)},
    }, "t9")

    assert calls["api-data-register"][0]["name"] == "新名字"
    assert art["yolo_infer_dataset_name"] == "新名字"


def test_register_failure_is_visible_in_result_title(tmp_path, monkeypatch):
    """登记失败时前端会过滤掉没有 file_id 的 panel，不能让用户看到静默空图。"""
    from resources.workflows import yolo_task_handler as mod

    monkeypatch.setattr(mod, "user_home", lambda: tmp_path)

    def boom(*args, **kwargs):
        raise RuntimeError("登记炸了")

    import core.user_files as uf
    monkeypatch.setattr(uf, "register_result_paths", boom)

    art = mod.YoloInferenceTaskHandler().on_success({"metadata": {}}, "t1")
    assert "部分产物未登记" in art["result_title"]
