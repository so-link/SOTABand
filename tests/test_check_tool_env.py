"""YOLO 专用环境的解释器判定、健康检查与 CLI 依赖扫描稳定性。"""
import importlib.util
import os
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

CHECK_TOOL_ENV = (Path(__file__).resolve().parents[1]
                  / "scripts" / "check_tool_env.py")


@pytest.fixture(scope="module")
def mod():
    spec = importlib.util.spec_from_file_location("check_tool_env_under_test", CHECK_TOOL_ENV)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_yolo_env_python_path(mod):
    p = mod.yolo_env_python()
    assert p.parent.parent.name == "yolo"
    assert p.parent.parent.parent.name == "envs"
    assert p.name == ("python.exe" if os.name == "nt" else "python")


def test_final_status_when_yolo_env_missing(mod, tmp_path):
    text = mod.final_status({"yolo-train": ["ultralytics"]}, tmp_path / "nope", [])
    assert "🎉" not in text
    assert "setup_yolo_env" in text


def test_final_status_when_deps_missing(mod, tmp_path):
    marker = tmp_path / "python"
    marker.write_text("", encoding="utf-8")
    text = mod.final_status({"yolo-train": ["torch"]}, marker, ["torch"])
    assert "🎉" not in text
    assert "torch" in text
    assert "setup_yolo_env" in text


def test_final_status_when_ready(mod, tmp_path):
    marker = tmp_path / "python"
    marker.write_text("", encoding="utf-8")
    assert mod.final_status({"yolo-train": []}, marker, []) == "🎉 所有工具运行环境就绪！"


def test_final_status_probe_failed_is_not_a_green_light(mod, tmp_path):
    """探测失败但没列出缺什么时，也不能宣布全就绪。"""
    marker = tmp_path / "python"
    marker.write_text("", encoding="utf-8")
    text = mod.final_status({"yolo-train": ["torch"]}, marker, [], ready=False)
    assert "🎉" not in text
    assert "setup_yolo_env" in text


def test_yolo_health_without_env(mod, monkeypatch, tmp_path):
    monkeypatch.setattr(mod, "yolo_env_python", lambda: tmp_path / "nope")
    ready, missing = mod.yolo_health({"yolo-train": ["ultralytics"]})
    assert ready is False
    assert missing == []


def test_yolo_health_on_current_env(mod):
    ready, missing = mod.yolo_health({"yolo-train": ["ultralytics"]})
    assert isinstance(ready, bool)
    assert isinstance(missing, list)


def test_cli_runtime_deps_on_real_tool(mod):
    from core.resource import deps

    tool_dir = (Path(__file__).resolve().parents[1]
                / "resources" / "tools" / "implementations" / "yolo-train")
    names = mod.cli_runtime_deps(tool_dir, deps.pip_name)
    assert isinstance(names, list)
    assert all(isinstance(n, str) for n in names)
