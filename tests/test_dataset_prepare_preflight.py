"""dataset-prepare 同步划分的规模预检：超限必须明确失败，不创建工作副本。"""
import importlib.util
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

TOOL_PY = (Path(__file__).resolve().parents[1]
           / "resources" / "tools" / "implementations"
           / "dataset-prepare" / "tool.py")


@pytest.fixture(scope="module")
def tool():
    spec = importlib.util.spec_from_file_location("dataset_prepare_under_test", TOOL_PY)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_preflight_counts_only_images(tool, tmp_path):
    for i in range(3):
        (tmp_path / f"a{i}.jpg").write_bytes(b"x" * 10)
    (tmp_path / "a0.txt").write_bytes(b"x" * 100)
    n, size = tool._preflight_size(tmp_path)
    assert n == 3
    assert size == 30


def test_execute_rejects_too_many_images(tool, monkeypatch, tmp_path):
    for i in range(tool.MAX_PREPARE_IMAGES + 1):
        (tmp_path / f"a{i}.jpg").write_bytes(b"x")

    monkeypatch.setattr(tool, "_resolve_dataset", lambda value: ({"id": "x"}, tmp_path))

    def boom(*args, **kwargs):
        raise AssertionError("超限时不应创建工作副本")

    monkeypatch.setattr(tool, "_ensure_work_copy", boom)
    res = tool.execute(dataset="x")
    assert res["status"] == "failed"
    assert "上限" in res["message"]
    assert res["data"]["text"] == res["message"]


def test_execute_rejects_too_many_bytes(tool, monkeypatch, tmp_path):
    (tmp_path / "a.jpg").write_bytes(b"x" * 10)
    monkeypatch.setattr(tool, "MAX_PREPARE_BYTES", 5)
    monkeypatch.setattr(tool, "_resolve_dataset", lambda value: ({"id": "x"}, tmp_path))
    res = tool.execute(dataset="x")
    assert res["status"] == "failed"
    assert "上限" in res["message"]


def test_preflight_skips_internal_directories(tool, tmp_path):
    """`_` 开头的内部目录（报告/排除图等）不算数据集内容。"""
    (tmp_path / "a.jpg").write_bytes(b"x" * 10)
    internal = tmp_path / "_reports"
    internal.mkdir()
    (internal / "b.jpg").write_bytes(b"x" * 100)
    assert tool._preflight_size(tmp_path) == (1, 10)
