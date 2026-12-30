"""任务子进程的环境变量。

回归两件事：
- 工具的 ``_PROJECT_ROOT`` 依赖 ``SOTABAND_ROOT``；缺了它，工具跑在独立
  ``.venv`` 里时连 ``import resources`` 都失败（标注任务提交后立即报错）。
- 任务按**提交者**身份解析数据集与登记产物；沿用服务进程的 uid 会在多用户下
  查不到该用户的数据集。

身份下发有两层，缺一不可：``TaskManager.submit`` 拉起 worker 的第一层，以及
worker 拉起任务命令的第二层。
"""

import pytest

pytestmark = pytest.mark.unit


def test_injects_project_root_and_encoding():
    from core.task.worker import _command_env
    from core.user_paths import PROJECT_ROOT

    env = _command_env({"owner": ""}, {"PATH": "/x"})
    assert env["SOTABAND_ROOT"] == str(PROJECT_ROOT)
    assert env["PYTHONIOENCODING"] == "utf-8"


def test_keeps_valid_project_root():
    """部署时显式指定的有效根优先，不被默认值覆盖。"""
    from core.task.worker import _command_env
    from core.user_paths import PROJECT_ROOT

    env = _command_env({"owner": ""}, {"SOTABAND_ROOT": str(PROJECT_ROOT)})
    assert env["SOTABAND_ROOT"] == str(PROJECT_ROOT)


def test_rejects_invalid_project_root():
    """残留的旧安装路径不是项目根时必须纠正，否则 CLI 又找不到 resources。"""
    from core.task.worker import _command_env
    from core.user_paths import PROJECT_ROOT

    env = _command_env({"owner": ""}, {"SOTABAND_ROOT": "/definitely/not/a/root"})
    assert env["SOTABAND_ROOT"] == str(PROJECT_ROOT)


def test_owner_overrides_inherited_identity():
    from core.task.worker import _command_env
    from core.user_paths import user_home

    env = _command_env({"owner": "1000"}, {"SOTABAND_USER_ID": "0"})
    assert env["SOTABAND_USER_ID"] == "1000"
    assert env["SOTABAND_USER_HOME"] == str(user_home("1000"))


def test_without_owner_keeps_inherited_identity():
    """历史任务没有 owner 字段时按继承 uid 补齐 HOME，别让模板头读到旧 HOME。"""
    from core.task.worker import _command_env
    from core.user_paths import user_home

    env = _command_env({"owner": ""}, {"SOTABAND_USER_ID": "1000"})
    assert env["SOTABAND_USER_ID"] == "1000"
    assert env["SOTABAND_USER_HOME"] == str(user_home("1000"))


def test_base_none_falls_back_to_process_env(monkeypatch):
    from core.task.worker import _command_env

    monkeypatch.setenv("SOTABAND_TEST_MARKER", "1")
    env = _command_env({"owner": ""}, None)
    assert env.get("SOTABAND_TEST_MARKER") == "1"


def test_worker_env_carries_owner():
    """第一层：worker 进程自身的身份必须等于任务 owner。"""
    from core.task.task_manager import _worker_env
    from core.user_paths import PROJECT_ROOT, user_home

    env = _worker_env("1000")
    assert env["SOTABAND_USER_ID"] == "1000"
    assert env["SOTABAND_USER_HOME"] == str(user_home("1000"))
    assert env["SOTABAND_ROOT"] == str(PROJECT_ROOT)


def test_submit_passes_worker_env(monkeypatch, tmp_path):
    """submit 的 Popen 必须带 env；不带时 worker 会按错误 uid 读任务注册表。"""
    import types

    from core.task import task_manager as tmod

    captured = {}

    class FakeProc:
        pid = 4242

    def fake_popen(cmd, **kwargs):
        captured.update(kwargs)
        return FakeProc()

    monkeypatch.setattr(tmod, "task_runs_dir", lambda: tmp_path / "runs")
    monkeypatch.setattr(tmod, "task_registry_file", lambda: tmp_path / "tasks.json")
    (tmp_path / "tasks.json").write_text("[]", encoding="utf-8")
    monkeypatch.setattr(tmod, "subprocess", types.SimpleNamespace(Popen=fake_popen, DEVNULL=-3))

    task = tmod.TaskManager().submit(
        name="t", command=["python", "-c", "pass"], owner="1000")

    assert captured["stdin"] == captured["stdout"] == captured["stderr"] == -3
    assert captured["close_fds"]
    assert task["owner"] == "1000"
    assert captured.get("env", {}).get("SOTABAND_USER_ID") == "1000"


def test_tool_venv_interpreter_loads_shared_lib(tmp_path):
    """B1 端到端：工具独立 venv 解释器里，只靠注入的 SOTABAND_ROOT 就能 import 共享库。

    上面几条只断言 `_command_env` / `_worker_env` 返回的字典，没有验证「换一个
    解释器还成立」。这里用与工具 `.venv` 同构的隔离解释器（优先工具真实 `.venv`，
    不存在就临时建一个不带 pip、不继承系统 site-packages 的），真实执行
    `dataset-prepare/tool.py` 的路径初始化段；cwd 不在项目根、`PYTHONPATH` 被剔除，
    共享库若只能靠主解释器或继承路径可达，这条会直接 `ModuleNotFoundError`。
    同时验证 04 动作适配共享库 `_robot`（含 `config.py` 的 `.env.robot.local` 解析）在独立
    解释器下也只依赖标准库与 `SOTABAND_ROOT` 可达。
    """
    import os
    import subprocess
    import sys
    import venv
    from pathlib import Path

    from core.user_paths import PROJECT_ROOT

    root = Path(PROJECT_ROOT)
    impl = root / "resources" / "tools" / "implementations" / "dataset-prepare"
    tool_py = impl / "tool.py"
    venv_exe_name = "Scripts/python.exe" if os.name == "nt" else "bin/python"

    real_venv = impl / ".venv" / venv_exe_name
    if real_venv.is_file():
        exe = real_venv
    else:
        venv_dir = tmp_path / "tool_venv"
        venv.EnvBuilder(with_pip=False, system_site_packages=False).create(str(venv_dir))
        exe = venv_dir / venv_exe_name
    assert exe.is_file() and exe.resolve() != Path(sys.executable).resolve(), \
        "必须真的用独立解释器，不能退化成主解释器"

    # 截取 tool.py 真实的模板头（运行目录段）执行，不手写一份等价逻辑——
    # 否则模板头改坏了测试照样绿。
    src = tool_py.read_text(encoding="utf-8")
    header = src[src.index("# ── 运行目录"):src.index("# ── 数据目录")]
    probe = tmp_path / "header_probe.py"
    probe.write_text(
        "import os, sys\nfrom pathlib import Path\n" + header
        + "\nimport resources.tools._yolo.datasets as _d\n"
        + "import resources.tools._robot.config as _rc\n"
        + "print('SHARED_LIB_OK', _d.__file__, _rc.__file__)\n",
        encoding="utf-8")

    env = {k: v for k, v in os.environ.items()
           if k not in ("TOOL_DIR", "PYTHONPATH", "PYTHONHOME", "SOTABAND_ROOT",
                        "SOTABAND_HOME", "SOTABAND_USER_ID", "SOTABAND_USER_HOME")}
    env["SOTABAND_ROOT"] = str(root)
    env["SOTABAND_HOME"] = str(tmp_path / "home")
    env["SOTABAND_USER_ID"] = "0"
    env["SOTABAND_USER_HOME"] = str(tmp_path / "home" / "0")
    env["PYTHONNOUSERSITE"] = "1"

    proc = subprocess.run(
        [str(exe), str(probe)], cwd=str(tmp_path), env=env,
        capture_output=True, text=True, check=False,
        encoding="utf-8", errors="replace", timeout=120,
    )
    out = (proc.stdout or "") + (proc.stderr or "")
    assert "SHARED_LIB_OK" in out, f"独立 venv 里共享库 import 失败：\n{out[-2000:]}"
    assert "ModuleNotFoundError" not in out and "ImportError" not in out, out[-2000:]
    assert str(root) in out, "共享库不是从注入的 SOTABAND_ROOT 加载的"


def test_uv_env_reads_cache_dir_from_dotenv(tmp_path, monkeypatch):
    """板卡根分区紧张时可由 .env 的 UV_CACHE_DIR 把 uv/pip 缓存改到 /userdata。"""
    from pathlib import Path

    from core.resource import deps

    root = tmp_path / "proj"
    (root / "core" / "resource").mkdir(parents=True)
    fake_deps = root / "core" / "resource" / "deps.py"
    fake_deps.write_text("", encoding="utf-8")
    (root / ".env").write_text(
        "# 部署缓存\nUV_CACHE_DIR=/userdata/.uv-cache  # 根分区仅剩 2.9G\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(deps, "__file__", str(fake_deps), raising=False)
    for key in ("UV_CACHE_DIR", "PIP_CACHE_DIR", "UV_DEFAULT_INDEX", "UV_INDEX_URL"):
        monkeypatch.delenv(key, raising=False)

    env = deps.uv_env()
    assert env["UV_CACHE_DIR"] == "/userdata/.uv-cache"
    assert env["PIP_CACHE_DIR"] == str(Path("/userdata/.uv-cache") / "pip")
    assert env["UV_DEFAULT_INDEX"] == deps.DEFAULT_UV_INDEX

    # 宿主显式设置优先，不覆盖
    monkeypatch.setenv("UV_CACHE_DIR", "/custom/cache")
    assert deps.uv_env()["UV_CACHE_DIR"] == "/custom/cache"


def test_cache_priority_and_windows_literals(tmp_path):
    from core.resource.deps import resolve_cache_env

    config = tmp_path / ".env"
    config.write_text(
        'UV_CACHE_DIR="D:\\cache # 1" # 注释\nPIP_CACHE_DIR=win#cache  # 注释\n',
        encoding="utf-8-sig",
    )
    assert resolve_cache_env({}, config) == {
        "UV_CACHE_DIR": r"D:\cache # 1", "PIP_CACHE_DIR": "win#cache",
    }
    host = {"UV_CACHE_DIR": "a", "PIP_CACHE_DIR": "b"}
    assert resolve_cache_env(host, config) == host
    assert resolve_cache_env({"UV_CACHE_DIR": "host"}, config)["PIP_CACHE_DIR"] == "win#cache"
