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
    monkeypatch.setattr(tmod, "subprocess", types.SimpleNamespace(Popen=fake_popen))

    task = tmod.TaskManager().submit(
        name="t", command=["python", "-c", "pass"], owner="1000")

    assert task["owner"] == "1000"
    assert captured.get("env", {}).get("SOTABAND_USER_ID") == "1000"
