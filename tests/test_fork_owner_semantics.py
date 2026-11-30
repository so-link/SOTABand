"""所有权与副本判断：owner 是作者，副本只看实现目录的物理路径。"""

from __future__ import annotations

from pathlib import Path

import pytest

from core import user_paths
from core.resource import fork
from core.user_paths import SYSTEM_UID


@pytest.fixture()
def roots(tmp_path, monkeypatch):
    """系统根 = tmp/100，默认私有根 = tmp/1000。"""
    monkeypatch.setattr(user_paths, "USER_HOME_ROOT", tmp_path)
    token = user_paths.set_exec_uid("1000")
    yield tmp_path
    user_paths.reset_exec_uid(token)


def _write(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def _seed_system(root: Path) -> None:
    _write(root, "tools/definitions/demo.md", "# demo")
    _write(root, "tools/implementations/demo/tool.py", "v1")


def test_owner_of_uses_entry_owner(roots):
    _seed_system(roots / SYSTEM_UID)

    assert fork.owner_of({"owner": "100"}, "tools", "demo") == "100"
    assert fork.is_owner({"owner": "100"}, "tools", "demo") is False
    assert fork.is_owner({"owner": "1000"}, "tools", "demo") is True


def test_owner_of_falls_back_to_system_for_upstream(roots):
    _seed_system(roots / SYSTEM_UID)

    assert fork.owner_of({}, "tools", "demo") == SYSTEM_UID
    assert fork.is_owner({}, "tools", "demo") is False


def test_owner_of_falls_back_to_current_for_private_only(roots):
    _write(roots / "1000", "tools/implementations/mine/tool.py", "local")

    assert fork.owner_of({}, "tools", "mine") == "1000"
    assert fork.is_owner({}, "tools", "mine") is True


def test_system_identity_has_no_copy_even_though_paths_exist(roots):
    """uid=100 时私有根 == 系统根：不能把公共资源当私有副本。"""
    _seed_system(roots / SYSTEM_UID)
    token = user_paths.set_exec_uid(SYSTEM_UID)
    try:
        assert fork.exists_in_private("tools", "demo") is True  # 旧信号仍为真
        assert fork.has_private_copy("tools", "demo") is False
    finally:
        user_paths.reset_exec_uid(token)


def test_regular_user_fork_is_a_copy(roots):
    _seed_system(roots / SYSTEM_UID)
    fork.fork_copy("tools", "demo")

    assert fork.has_private_copy("tools", "demo") is True


def test_user_created_tool_is_not_a_copy(roots):
    _write(roots / "1000", "tools/implementations/mine/tool.py", "local")

    assert fork.exists_in_upstream("tools", "mine") is False
    assert fork.has_private_copy("tools", "mine") is False


def test_fork_copy_guard_does_not_delete_system_layer(roots):
    system = roots / SYSTEM_UID
    _seed_system(system)
    token = user_paths.set_exec_uid(SYSTEM_UID)
    try:
        with pytest.raises(ValueError, match="公共层"):
            fork.fork_copy("tools", "demo")
    finally:
        user_paths.reset_exec_uid(token)

    assert (system / "tools/definitions/demo.md").read_text(encoding="utf-8") == "# demo"
    assert (system / "tools/implementations/demo/tool.py").read_text(encoding="utf-8") == "v1"
