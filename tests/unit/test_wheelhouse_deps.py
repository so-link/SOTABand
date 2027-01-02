"""本地 wheelhouse 安装链路单测：源参数、权限、uv 命令构造。"""

import os
import sys
from pathlib import Path

import pytest

from config.settings import RuntimeConfig, settings
from core.resource import deps


@pytest.fixture()
def wh(tmp_path, monkeypatch):
    a = tmp_path / "base"
    b = tmp_path / "packs" / "torch"
    a.mkdir(parents=True)
    b.mkdir(parents=True)
    monkeypatch.setenv("SOTABAND_WHEELHOUSE", os.pathsep.join([str(a), str(b)]))
    monkeypatch.setattr(deps, "_runtime_root", lambda: tmp_path / "no-runtime")
    return a, b


def _set_offline(monkeypatch, offline: bool):
    monkeypatch.setattr(settings, "runtime", RuntimeConfig(mode="workbench", allow_online_pip=not offline))


def test_wheelhouse_dirs_from_env(wh):
    assert deps.wheelhouse_dirs() == list(wh)


def test_wheelhouse_dirs_package_layout(tmp_path, monkeypatch):
    monkeypatch.delenv("SOTABAND_WHEELHOUSE", raising=False)
    runtime = tmp_path / "runtime"
    base = runtime / "wheelhouse" / "base"
    pack = runtime / "wheelhouse" / "packs" / "cv"
    base.mkdir(parents=True)
    pack.mkdir(parents=True)
    monkeypatch.setattr(deps, "_runtime_root", lambda: runtime)
    assert deps.wheelhouse_dirs() == [base, pack]


def test_offline_without_wheelhouse_still_denied(tmp_path, monkeypatch):
    monkeypatch.delenv("SOTABAND_WHEELHOUSE", raising=False)
    monkeypatch.setattr(deps, "_runtime_root", lambda: tmp_path / "no-runtime")
    _set_offline(monkeypatch, True)
    assert deps.wheelhouse_dirs() == []
    with pytest.raises(PermissionError):
        deps._check_install_allowed()
    assert deps.uv_source_args() == []


def test_offline_with_wheelhouse_allowed_and_no_index(wh, monkeypatch):
    _set_offline(monkeypatch, True)
    deps._check_install_allowed()  # 不抛异常
    args = deps.uv_source_args()
    assert "--no-index" in args
    for d in wh:
        assert "--find-links" in args and str(d) in args
    argv = deps.uv_pip_install_argv("uv", "python", "pillow==1")
    assert "--no-index" in argv
    assert "--extra-index-url" not in argv
    assert "unsafe-best-match" not in argv
    assert deps.offline_missing_hint()


def test_online_with_wheelhouse_uses_find_links_fallback(wh, monkeypatch):
    _set_offline(monkeypatch, False)
    args = deps.uv_source_args()
    assert "--no-index" not in args
    assert "--find-links" in args
    argv = deps.uv_pip_install_argv("uv", "python", "torch==1")
    assert "--extra-index-url" in argv and "unsafe-best-match" in argv
    assert "--find-links" in argv and "--no-index" not in argv
    assert deps.offline_missing_hint() == ""


def test_online_without_wheelhouse_unchanged(tmp_path, monkeypatch):
    monkeypatch.delenv("SOTABAND_WHEELHOUSE", raising=False)
    monkeypatch.setattr(deps, "_runtime_root", lambda: tmp_path / "no-runtime")
    _set_offline(monkeypatch, False)
    assert deps.uv_source_args() == []
    argv = deps.uv_pip_install_argv("uv", "python", "pillow")
    assert "--find-links" not in argv and "--no-index" not in argv


def test_bundled_uv_discovered(tmp_path, monkeypatch):
    monkeypatch.delenv("SOTABAND_UV", raising=False)
    monkeypatch.setattr(deps.shutil, "which", lambda name: None)
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    uv_name = "uv.exe" if os.name == "nt" else "uv"
    (runtime / uv_name).write_bytes(b"")
    monkeypatch.setattr(deps, "_runtime_root", lambda: runtime)
    assert Path(deps.uv_bin()) == runtime / uv_name


def test_create_tool_venv_passes_offline_source_args(tmp_path, wh, monkeypatch):
    _set_offline(monkeypatch, True)
    monkeypatch.setattr(deps, "uv_bin", lambda: "uv")
    calls = []

    def fake_run(argv, **kwargs):
        calls.append(argv)
        if len(calls) == 1:  # uv venv <tmp>：造出解释器占位
            venv_dir = Path(argv[2])
            sub = ("Scripts" if os.name == "nt" else "bin")
            (venv_dir / sub).mkdir(parents=True, exist_ok=True)
            (venv_dir / sub / ("python.exe" if os.name == "nt" else "python")).write_bytes(b"")
        class R:
            returncode = 0
            stdout = ""
            stderr = ""
        return R()

    monkeypatch.setattr(deps.subprocess, "run", fake_run)
    tool_dir = tmp_path / "tool"
    tool_dir.mkdir()
    (tool_dir / "requirements.txt").write_text("pillow==13.0.0\n", encoding="utf-8")
    python_path = deps.create_tool_venv(tool_dir, requirements=True)
    assert Path(python_path).exists()
    assert len(calls) == 2
    install_cmd = calls[1]
    assert "--no-index" in install_cmd and "--find-links" in install_cmd
    assert "--index-strategy" not in install_cmd
