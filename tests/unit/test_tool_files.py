"""工具只能在当前用户的工作副本内搬移文件。"""

import pytest

from core.resource.tool_files import ensure_tool_directory, replace_work_file

pytestmark = pytest.mark.unit


@pytest.fixture
def work(tmp_path, monkeypatch):
    root = tmp_path / "user" / "work"
    root.mkdir(parents=True)
    monkeypatch.setenv("SOTABAND_USER_HOME", str(root.parent))
    return root


def test_replace_and_restore_file(work):
    src = work / "sample.txt"
    src.write_text("one")
    backup = work / "backup" / src.name
    replace_work_file(work, src, backup)
    assert not src.exists()
    src.write_text("two")
    replace_work_file(work, backup, src)
    assert src.read_text() == "one"
    assert not backup.exists()


def test_both_paths_must_stay_in_work_copy(work):
    src = work / "sample.txt"
    src.write_text("one")
    outside = work / ".." / "other"
    outside.write_text("two")
    with pytest.raises(PermissionError):
        replace_work_file(work, src, outside)
    with pytest.raises(PermissionError):
        replace_work_file(work, outside, src)
    assert src.read_text() == "one"
    assert outside.read_text() == "two"


def test_reject_other_user_root(work, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    src = other / "file"
    src.touch()
    with pytest.raises(PermissionError):
        replace_work_file(other, src, other / "backup")
    assert src.exists()


def test_reject_symlink_parent_before_creating_dirs(work):
    link = work / "link"
    try:
        link.symlink_to(work.parent, target_is_directory=True)
    except OSError:
        pytest.skip("当前环境不支持目录符号链接")
    src = work / "file"
    src.touch()
    with pytest.raises(PermissionError):
        replace_work_file(work, src, link / "other" / src.name)
    assert src.exists()
    assert not (work.parent / "other").exists()


def test_model_directory_stays_relative_to_user_home(work, monkeypatch):
    monkeypatch.chdir(work.parent)
    ensure_tool_directory("./models")
    ensure_tool_directory("./models")
    assert (work.parent / "models").is_dir()
    with pytest.raises(PermissionError):
        ensure_tool_directory("../other")
    assert not (work.parent.parent / "other").exists()
