"""V5 用户派生版本线：fork 基准、三方对比、选择性同步与冲突保护。

用两个临时资源根模拟「系统层 100 / 用户层 1000」，不依赖工具市场。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from core import user_paths
from core.resource import fork


@pytest.fixture()
def roots(tmp_path, monkeypatch):
    """系统根 = tmp/100，私有根 = tmp/1000。"""
    monkeypatch.setattr(user_paths, "USER_HOME_ROOT", tmp_path)
    token = user_paths.set_exec_uid("1000")
    yield tmp_path
    user_paths.reset_exec_uid(token)


@pytest.fixture()
def demo(roots):
    system = roots / "100"
    for rel, text in {
        "tools/definitions/demo.md": "# demo spec",
        "tools/implementations/demo/tool.py": "v1",
        "tools/implementations/demo/spec.md": "spec-v1",
    }.items():
        p = system / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    return roots


def _write(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def _file(diff: dict, suffix: str) -> dict:
    for f in diff["files"]:
        if f["path"].endswith(suffix):
            return f
    raise AssertionError(f"未找到 {suffix}: {[f['path'] for f in diff['files']]}")


def test_content_hash_excludes_versions(demo):
    system = demo / "100"
    before = fork.content_hash(system, "tools", "demo")
    _write(system, "tools/implementations/demo/versions/v000001/tool.py", "old")
    assert fork.content_hash(system, "tools", "demo") == before


def test_fork_copy_excludes_versions_and_snapshots_base(demo):
    system = demo / "100"
    _write(system, "tools/implementations/demo/versions/v000001/tool.py", "old")

    n = fork.fork_copy("tools", "demo")
    private = demo / "1000"
    assert n == 3  # 定义 1 + 实现 2，versions 不计入
    assert (private / "tools/implementations/demo/tool.py").read_text(encoding="utf-8") == "v1"
    assert not (private / "tools/implementations/demo/versions").exists()

    fork.snapshot_fork_base("tools", "demo")
    base = private / "fork-base/tools/demo/implementations/demo"
    assert (base / "tool.py").read_text(encoding="utf-8") == "v1"
    assert (base / "spec.md").read_text(encoding="utf-8") == "spec-v1"


def test_compare_line_distinguishes_local_and_upstream(demo):
    fork.fork_copy("tools", "demo")
    fork.snapshot_fork_base("tools", "demo")

    diff = fork.compare_line("tools", "demo")
    assert diff["base_available"] is True
    assert all(f["status"] == "unchanged" for f in diff["files"])

    _write(demo / "1000", "tools/implementations/demo/tool.py", "local-v2")
    diff = fork.compare_line("tools", "demo")
    assert _file(diff, "tool.py")["status"] == "local"
    assert _file(diff, "spec.md")["status"] == "unchanged"

    _write(demo / "100", "tools/implementations/demo/spec.md", "spec-v2")
    diff = fork.compare_line("tools", "demo")
    assert _file(diff, "spec.md")["status"] == "upstream"
    assert "spec-v2" in _file(diff, "spec.md")["upstream_diff"]


def test_compare_line_marks_both_changed_as_conflict(demo):
    fork.fork_copy("tools", "demo")
    fork.snapshot_fork_base("tools", "demo")

    _write(demo / "1000", "tools/implementations/demo/tool.py", "local-v2")
    _write(demo / "100", "tools/implementations/demo/tool.py", "upstream-v2")

    item = _file(fork.compare_line("tools", "demo"), "tool.py")
    assert item["status"] == "both"
    assert item["local_changed"] is True and item["upstream_changed"] is True


def test_sync_only_selected_file_and_keep_local_changes(demo):
    fork.fork_copy("tools", "demo")
    fork.snapshot_fork_base("tools", "demo")
    _write(demo / "1000", "tools/implementations/demo/tool.py", "local-v2")
    _write(demo / "100", "tools/implementations/demo/spec.md", "spec-v2")

    report = fork.sync_files(
        "tools", "demo", ["tools/implementations/demo/spec.md"])

    assert report["synced"] == ["tools/implementations/demo/spec.md"]
    assert (demo / "1000/tools/implementations/demo/spec.md").read_text(encoding="utf-8") == "spec-v2"
    # 本地 tool.py 的修改保持不变
    assert (demo / "1000/tools/implementations/demo/tool.py").read_text(encoding="utf-8") == "local-v2"
    # 基准跟着更新：再次对比 spec 已是 unchanged
    assert _file(fork.compare_line("tools", "demo"), "spec.md")["status"] == "unchanged"


def test_sync_blocks_conflict_unless_forced(demo):
    fork.fork_copy("tools", "demo")
    fork.snapshot_fork_base("tools", "demo")
    _write(demo / "1000", "tools/implementations/demo/tool.py", "local-v2")
    _write(demo / "100", "tools/implementations/demo/tool.py", "upstream-v2")

    report = fork.sync_files(
        "tools", "demo", ["tools/implementations/demo/tool.py"])
    assert report["conflicts"] == [
        {"path": "tools/implementations/demo/tool.py", "reason": "local_modified"}]
    assert (demo / "1000/tools/implementations/demo/tool.py").read_text(encoding="utf-8") == "local-v2"

    report = fork.sync_files(
        "tools", "demo", ["tools/implementations/demo/tool.py"], force=True)
    assert report["synced"] == ["tools/implementations/demo/tool.py"]
    assert (demo / "1000/tools/implementations/demo/tool.py").read_text(encoding="utf-8") == "upstream-v2"


def test_compare_without_base_is_unknown(demo):
    """V5 之前创建的老副本没有基准：只给当前差异，并标明无法判断双方改动。"""
    fork.fork_copy("tools", "demo")  # 不调用 snapshot_fork_base

    diff = fork.compare_line("tools", "demo")

    assert diff["base_available"] is False
    assert all(f["status"] == "unknown" for f in diff["files"])
    assert all("current_diff" in f for f in diff["files"])


def test_sync_without_base_adds_upstream_new_file(demo):
    """没有基准时，上游新增而本地没有的文件可以直接同步（不会丢内容）。"""
    fork.fork_copy("tools", "demo")  # 不调用 snapshot_fork_base
    rel = "tools/implementations/demo/extra.py"
    _write(demo / "100", rel, "upstream-only")

    report = fork.sync_files("tools", "demo", [rel])

    assert report["synced"] == [rel]
    assert (demo / "1000" / rel).read_text(encoding="utf-8") == "upstream-only"


def test_sync_without_base_blocks_diverged_file_unless_forced(demo):
    """没有基准且两边内容不同：仍视为冲突，必须显式 force。"""
    fork.fork_copy("tools", "demo")
    rel = "tools/implementations/demo/tool.py"
    _write(demo / "1000", rel, "local-v2")
    _write(demo / "100", rel, "upstream-v2")

    report = fork.sync_files("tools", "demo", [rel])
    assert report["conflicts"] == [{"path": rel, "reason": "no_base"}]
    assert (demo / "1000" / rel).read_text(encoding="utf-8") == "local-v2"

    forced = fork.sync_files("tools", "demo", [rel], force=True)
    assert forced["synced"] == [rel]
    assert (demo / "1000" / rel).read_text(encoding="utf-8") == "upstream-v2"


def test_discard_removes_private_copy_and_base(demo):
    fork.fork_copy("tools", "demo")
    fork.snapshot_fork_base("tools", "demo")

    fork.drop_copy("tools", "demo")

    assert not (demo / "1000/tools/implementations/demo").exists()
    assert not (demo / "1000/fork-base").exists()
    # 系统层不受影响
    assert (demo / "100/tools/implementations/demo/tool.py").is_file()
