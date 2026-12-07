"""dataset-prepare 的长任务契约：同步阶段只读零写盘，划分全部在任务子进程里。

原「同步划分规模预检」（``MAX_PREPARE_IMAGES`` / ``MAX_PREPARE_BYTES`` /
``_preflight_size``）已随长任务化移除——超限不再失败，而是本来就不会撞
Agent 的 300s 上限。本文件改为锁定新的切分边界：

- ``execute`` 只做只读校验并返回 ``task_request``，不建副本、不移动文件；
- 必须先问用户才能继续的判断（ratios 合法性、names 是否够用）留在同步阶段；
- ``_run_prepare`` 在子进程里做全部写盘，进度帧带 ``run_id``。
"""
import importlib.util
import json
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

pytest.importorskip("PIL", reason="划分前校验依赖 Pillow")

TOOL_PY = (Path(__file__).resolve().parents[1]
           / "resources" / "tools" / "implementations"
           / "dataset-prepare" / "tool.py")


@pytest.fixture(scope="module")
def tool():
    spec = importlib.util.spec_from_file_location("dataset_prepare_under_test", TOOL_PY)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _jpeg(path: Path) -> None:
    from PIL import Image

    Image.new("RGB", (16, 16), (10, 20, 30)).save(path, format="JPEG")


def _pair(root: Path, stem: str) -> None:
    """造一对「图 + 合法标签」。标签 5 列、类别 0、坐标在 [0,1]、宽高大于 0。"""
    root.mkdir(parents=True, exist_ok=True)
    _jpeg(root / f"{stem}.jpg")
    (root / f"{stem}.txt").write_text("0 0.5 0.5 0.2 0.2\n", encoding="utf-8")


def _wire(tool, monkeypatch, src: Path, out_root: Path) -> None:
    """把平台相关调用换成测试替身：数据集解析、API、产物目录、解释器。"""
    monkeypatch.setattr(tool, "_resolve_dataset",
                        lambda value: ({"id": "ds", "name": "ds"}, src))
    monkeypatch.setattr(tool, "_call_api", lambda *a, **k: {})
    monkeypatch.setattr(tool, "_tool_python", lambda: "python")

    def fake_out_dir(*parts):
        d = out_root.joinpath(*parts)
        d.mkdir(parents=True, exist_ok=True)
        return d

    monkeypatch.setattr(tool, "_out_dir", fake_out_dir)


def _forbid_write(tool, monkeypatch) -> None:
    """同步阶段不允许碰任何写盘路径。"""
    def boom(*args, **kwargs):
        raise AssertionError("同步阶段不应写盘")

    for name in ("_ensure_work_copy", "_merge_back", "_move_pair",
                 "_retire_cache", "_write_data_yaml"):
        monkeypatch.setattr(tool, name, boom)


def test_execute_returns_task_request_without_writing(tool, monkeypatch, tmp_path):
    src, out = tmp_path / "src", tmp_path / "out"
    _pair(src, "a")
    _wire(tool, monkeypatch, src, out)
    _forbid_write(tool, monkeypatch)

    res = tool.execute(dataset="ds", ratios="0.7/0.2/0.1", names="0:cat")

    assert res["status"] == "success"
    assert res["output_format"] == "task"
    request = res["data"]["task_request"]
    assert request["kind"] == "dataset-prepare"
    assert "--run-id" in request["command"]


def test_task_request_declares_progress_result_and_run_id(tool, monkeypatch, tmp_path):
    """任务卡靠 metadata 找进度与结果；run_id 让它忽略上一轮遗留的帧。"""
    src, out = tmp_path / "src", tmp_path / "out"
    _pair(src, "a")
    _wire(tool, monkeypatch, src, out)

    meta = tool.execute(dataset="ds", ratios="0.8/0.2",
                        names="0:cat")["data"]["task_request"]["metadata"]

    assert meta["progress_path"] and meta["result_path"]
    assert meta["run_id"].startswith("prepare-")
    assert meta["progress_label"] and meta["progress_unit"]


def test_execute_requires_ratios(tool, monkeypatch, tmp_path):
    src, out = tmp_path / "src", tmp_path / "out"
    _pair(src, "a")
    _wire(tool, monkeypatch, src, out)

    res = tool.execute(dataset="ds", names="0:cat")

    assert res["status"] == "failed"
    assert "ratios" in res["message"]


def test_execute_asks_for_missing_names(tool, monkeypatch, tmp_path):
    """names 缺类别时必须同步失败并给出写法，Agent 才能立刻追问用户。"""
    src, out = tmp_path / "src", tmp_path / "out"
    _pair(src, "a")
    _wire(tool, monkeypatch, src, out)

    res = tool.execute(dataset="ds", ratios="0.7/0.2/0.1")

    assert res["status"] == "failed"
    assert "names" in res["message"]


def test_execute_rejects_bad_ratios(tool, monkeypatch, tmp_path):
    src, out = tmp_path / "src", tmp_path / "out"
    _pair(src, "a")
    _wire(tool, monkeypatch, src, out)

    res = tool.execute(dataset="ds", ratios="0.7/0.2/0.1/0.1", names="0:cat")

    assert res["status"] == "failed"
    assert "ratios" in res["message"]


def test_run_prepare_writes_progress_with_run_id(tool, monkeypatch, tmp_path):
    """异步阶段真正划分；每帧进度都带本轮 run_id。"""
    from resources.tools._vision import dataset_preflight

    src, work, out = tmp_path / "src", tmp_path / "work", tmp_path / "out"
    for stem in ("a", "b"):
        _pair(src, stem)
    work.mkdir()
    for stem in ("a", "b"):
        _pair(work, stem)
    _wire(tool, monkeypatch, src, out)
    monkeypatch.setattr(tool, "_ensure_work_copy",
                        lambda entry, s: ({"id": "ds--work"}, work))
    monkeypatch.setattr(dataset_preflight, "run_checks",
                        lambda root, strict=True, names=None: {
                            "verdict": "ok", "issues": [], "stats": {}})

    progress_path = out / "progress.json"
    result_path = out / "result.json"
    res = tool._run_prepare({
        "dataset": "ds", "ratios": "0.7/0.2/0.1", "seed": "42",
        "names": "0:cat", "run_id": "prepare-test",
        "_progress_path": str(progress_path), "_result_path": str(result_path),
    })

    assert res["status"] == "success"
    assert progress_path.is_file()
    assert json.loads(progress_path.read_text(encoding="utf-8"))["run_id"] == "prepare-test"
    assert result_path.is_file()
    payload = json.loads(result_path.read_text(encoding="utf-8"))["data"]
    assert set(payload["counts"]) == {"train", "valid"}
    assert (work / "data.yaml").is_file()
    assert (work / "_reports" / "split_report.json").is_file()


def test_run_prepare_progress_frames_are_monotonic(tool, monkeypatch, tmp_path):
    """进度百分比不能倒退，否则任务卡会来回跳。"""
    from resources.tools._vision import dataset_preflight

    src, work, out = tmp_path / "src", tmp_path / "work", tmp_path / "out"
    for i in range(30):
        _pair(src, f"a{i}")
        _pair(work, f"a{i}")
    _wire(tool, monkeypatch, src, out)
    monkeypatch.setattr(tool, "_ensure_work_copy",
                        lambda entry, s: ({"id": "ds--work"}, work))
    monkeypatch.setattr(dataset_preflight, "run_checks",
                        lambda root, strict=True, names=None: {
                            "verdict": "ok", "issues": [], "stats": {}})

    frames = []
    real_write = tool._write_progress

    def spy(path, payload):
        frames.append(payload.get("progress_pct", 0))
        real_write(path, payload)

    monkeypatch.setattr(tool, "_write_progress", spy)
    tool._run_prepare({
        "dataset": "ds", "ratios": "0.7/0.2/0.1", "seed": "42",
        "names": "0:cat", "run_id": "prepare-test",
        "_progress_path": str(out / "progress.json"),
        "_result_path": str(out / "result.json"),
    })

    assert frames, "应当至少写一帧进度"
    assert frames == sorted(frames), f"进度倒退: {frames}"
