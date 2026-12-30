"""不联网、不安装真实依赖。"""

import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from app.api.routes import migrate_routes
from config.settings import RuntimeConfig, settings
from core.resource import deps
from core.resource.builder.tool_builder import ToolCodeBuilder
from core.resource.registry.agent_registry import AgentRegistry
from scripts import check_tool_env, serve


@pytest.fixture
def offline(tmp_path, monkeypatch):
    monkeypatch.setattr(
        settings, "runtime", RuntimeConfig(mode="workbench", allow_online_pip=False)
    )
    monkeypatch.setattr(deps, "resolve_tool_dir", lambda tid: tmp_path)
    monkeypatch.setattr(deps, "uv_bin", lambda: pytest.fail("不应查找 uv"))
    monkeypatch.setattr(deps, "venv_python_path", lambda directory: Path(sys.executable))
    return ToolCodeBuilder()


@pytest.mark.parametrize("mode", ["onboard", "workbench"])
async def test_probe_before_install(offline, mode, monkeypatch):
    monkeypatch.setattr(settings.runtime, "mode", mode)
    with pytest.raises(PermissionError):
        deps.uv_pip_install_argv("uv", "python", "missing")
    probe = Mock(side_effect=[True, False])
    monkeypatch.setattr(offline, "_is_installed", probe)
    monkeypatch.setattr(offline, "_llm_analyze_pip_error", AsyncMock())
    events = [e async for e in offline.install_deps_stream("dev", ["Pillow>=8", "unavailable"])]
    assert [c.args[1] for c in probe.call_args_list] == ["PIL", "unavailable"]
    assert [e["event"] for e in events] == ["deps_start", "dep_already", "dep_failed", "deps_done"]
    assert [r["success"] for r in events[-1]["data"]["results"]] == [True, False]
    offline._llm_analyze_pip_error.assert_not_awaited()


async def test_no_venv(offline, monkeypatch):
    monkeypatch.setattr(deps, "venv_exists", lambda directory: False)
    events = [e async for e in offline.install_deps_stream("dev", ["missing"])]
    assert [e["event"] for e in events][-2:] == ["dep_failed", "deps_done"]


async def test_permission_change_in_worker(offline, monkeypatch):
    monkeypatch.setattr(settings.runtime, "allow_online_pip", True)
    monkeypatch.setattr(deps, "uv_bin", lambda: "uv")
    argv = Mock(side_effect=PermissionError("offline"))
    monkeypatch.setattr(deps, "uv_pip_install_argv", argv)
    monkeypatch.setattr(offline, "_llm_analyze_pip_error", AsyncMock())
    result = await asyncio.wait_for(offline.install_deps("dev", ["nonexistent_module_pr29"]), 5)
    assert result["results"][0]["reason"] == "offline"
    argv.assert_called_once()
    offline._llm_analyze_pip_error.assert_not_awaited()


async def test_migration(offline, monkeypatch):
    monkeypatch.setattr(AgentRegistry, "get", AsyncMock(return_value={"id": "demo"}))
    monkeypatch.setattr("core.migration.agent_bundle._agent_python", lambda: sys.executable)
    data = await migrate_routes.install_agent_deps(
        "demo", {"dependencies": ["json", "nonexistent_module_pr29"]}
    )
    assert data["results"][0]["already"]
    assert not data["results"][1]["success"] and "禁止" in data["results"][1]["reason"]


def test_scripts_respect_offline(offline, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(check_tool_env, "tool_impl_dirs", lambda: [tmp_path])
    folder = tmp_path / "tool"
    folder.mkdir()
    (folder / "tool.py").touch()
    (folder / "requirements.txt").write_text("missing==1")
    check_tool_env.check_and_install()
    assert "跳过依赖同步" in capsys.readouterr().out
    monkeypatch.setattr(serve, "run", lambda *a, **kw: pytest.fail("no install"))
    serve.step_yolo(False, "", False)
    monkeypatch.setattr(serve, "deps_installed", lambda py: True)
    serve.step_python_deps(Path(sys.executable), False)
    monkeypatch.setenv("SOTABAND_MODE", "onboard")
    monkeypatch.setattr(sys, "argv", ["serve.py", "setup"])
    with pytest.raises(SystemExit, match="1"):
        serve.main()


@pytest.mark.parametrize("windows", [False, True])
def test_serve_upgrade_probe(monkeypatch, windows):
    monkeypatch.setattr(serve, "IS_WIN", windows)
    run = Mock()
    monkeypatch.setattr(serve.subprocess, "run", run)
    serve.deps_installed(Path(sys.executable))
    code = run.call_args.args[0][-1]
    assert "filelock" in code and "httpx" in code
    assert ("tzdata" in code) is windows


@pytest.mark.parametrize("online", [False, True])
def test_windows_missing_tzdata(offline, monkeypatch, capsys, online):
    monkeypatch.setattr(serve, "IS_WIN", True)
    monkeypatch.setattr(settings.runtime, "allow_online_pip", online)
    monkeypatch.setattr(serve, "_modules_installed", lambda py, modules: "tzdata" not in modules)
    uv = Mock(return_value="uv")
    install = Mock()
    monkeypatch.setattr(deps, "ensure_uv", uv)
    monkeypatch.setattr(deps, "uv_env", dict)
    monkeypatch.setattr(serve, "run", install)
    py = Path(sys.executable)
    if online:
        serve.step_python_deps(py, skip_tools=True)
        install.assert_called_once()
        assert install.call_args.args[0] == ["uv", "pip", "install", "-e", ".[dev]", "--python", str(py)]
    else:
        with pytest.raises(SystemExit, match="1"):
            serve.step_python_deps(py, skip_tools=True)
        assert "tzdata" in capsys.readouterr().out
        uv.assert_not_called()
        install.assert_not_called()


def test_serve_file_parse_probe(monkeypatch):
    run = Mock()
    monkeypatch.setattr(serve.subprocess, "run", run)
    serve.file_parse_deps_installed(Path(sys.executable))
    code = run.call_args.args[0][-1]
    assert "openpyxl" in code and "pypdf" in code


def test_offline_missing_file_parse_deps_warns_not_fails(offline, monkeypatch, capsys):
    """离线模式缺 openpyxl/pypdf 只警告并降级，不能阻止启动。"""
    monkeypatch.setattr(serve, "deps_installed", lambda py: True)
    monkeypatch.setattr(serve, "file_parse_deps_installed", lambda py: False)
    serve.step_python_deps(Path(sys.executable), skip_tools=True)
    out = capsys.readouterr().out
    assert "openpyxl/pypdf" in out
    assert "跳过工具依赖同步" in out


def test_platform_wheel_marker():
    import tomllib

    from packaging.requirements import Requirement

    deps = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))["project"]["dependencies"]
    marker = next(Requirement(d).marker for d in deps if d.startswith("pysqlite3-binary"))
    assert marker.evaluate({"sys_platform": "linux", "platform_machine": "x86_64"})
    assert not marker.evaluate({"sys_platform": "linux", "platform_machine": "aarch64"})
    assert not marker.evaluate({"sys_platform": "win32", "platform_machine": "x86_64"})
    tzdata = next(Requirement(d).marker for d in deps if d.startswith("tzdata"))
    for platform, arch, expected in [
        ("win32", "AMD64", True),
        ("win32", "ARM64", True),
        ("linux", "x86_64", False),
        ("linux", "aarch64", False),
        ("darwin", "arm64", False),
    ]:
        assert tzdata.evaluate({"sys_platform": platform, "platform_machine": arch}) is expected


@pytest.mark.parametrize("name", ["uv", "uv.exe"])
def test_uv_next_to_running_interpreter(tmp_path, monkeypatch, name):
    monkeypatch.delenv("SOTABAND_UV", raising=False)
    monkeypatch.setattr(deps.shutil, "which", lambda _: None)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "python"))
    uv = tmp_path / name
    uv.touch()
    assert deps.uv_bin() == str(uv)
    local = tmp_path / ".local/bin/uv"
    local.parent.mkdir(parents=True)
    local.touch()
    assert deps.uv_bin() == str(uv)


def test_ensure_uv_checks_target_before_offline_policy(offline, tmp_path, monkeypatch):
    monkeypatch.setattr(deps, "uv_bin", Mock(side_effect=RuntimeError("missing")))
    run = Mock(side_effect=AssertionError("unexpected pip install"))
    monkeypatch.setattr(deps.subprocess, "run", run)
    python = str(tmp_path / "python")
    with pytest.raises(PermissionError):
        deps.ensure_uv(python)
    uv = tmp_path / ("uv.exe" if sys.platform == "win32" else "uv")
    uv.touch()
    assert deps.ensure_uv(python) == str(uv)
    run.assert_not_called()
