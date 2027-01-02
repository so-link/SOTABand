"""出厂工具目录懒播种（材料化）单测：隔离临时 SB-USER 与临时种子树。"""

import asyncio
import json

import pytest

from core import user_paths
from core.resource import seed_catalog
from core.resource.registry.tool_registry import ToolRegistry


def _build_seed(tmp_path):
    seed = tmp_path / "seed"
    impl = seed / "tools" / "implementations" / "demo-tool"
    defs = seed / "tools" / "definitions"
    impl.mkdir(parents=True)
    defs.mkdir(parents=True)
    (impl / "tool.py").write_text("print('demo')\n", encoding="utf-8")
    (defs / "demo-tool.md").write_text("# demo\n", encoding="utf-8")
    (seed / "tools" / "registry.json").write_text(json.dumps([
        {
            "id": "demo-tool",
            "name": "演示工具",
            "version": "0.1.0",
            "type": "function",
            "language": "python",
            "status": "active",
            "spec_path": "definitions/demo-tool.md",
            "impl_path": "implementations/demo-tool/",
            "tags": ["demo"],
        },
        {"id": "deleted-tool", "name": "已删", "status": "deleted",
         "spec_path": "definitions/deleted-tool.md", "impl_path": "implementations/deleted-tool/"},
    ], ensure_ascii=False), encoding="utf-8")
    return seed


@pytest.fixture()
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("SOTABAND_MODE", "workbench")
    home = tmp_path / "SB-USER"
    monkeypatch.setattr(user_paths, "USER_HOME_ROOT", home)
    seed = _build_seed(tmp_path)
    monkeypatch.setattr(seed_catalog, "SEED_ROOT", seed)
    return home, seed


def test_list_seed_tool_entries(isolated):
    entries = seed_catalog.list_seed_tool_entries()
    assert [e["id"] for e in entries] == ["demo-tool"]
    e = entries[0]
    assert e["source"] == "seed" and e["materialized"] is False
    assert e["owner"] == "100" and e["visibility"] == "public"


def test_merge_skips_materialized_ids(isolated):
    runtime = [{"id": "demo-tool", "source": "private"}]
    merged = seed_catalog.merge_seed_tool_entries(runtime)
    assert [e["id"] for e in merged] == ["demo-tool"]
    assert merged[0]["source"] == "private"
    only_seed = seed_catalog.merge_seed_tool_entries([])
    assert just_seed_ids(only_seed) == ["demo-tool"]


def just_seed_ids(entries):
    return [e["id"] for e in entries if e.get("source") == "seed"]


def test_ensure_materialized_copies_single_tool(isolated):
    home, _ = isolated
    assert home.joinpath("100", "tools", "implementations", "demo-tool").exists() is False
    # 首次：只复制目标工具，不存在工具及已删除条目不会被复制
    result = seed_catalog.ensure_materialized("demo-tool")
    assert result is not None and result.is_dir()
    sys_tools = home / "100" / "tools"
    assert (sys_tools / "implementations" / "demo-tool" / "tool.py").exists()
    assert (sys_tools / "definitions" / "demo-tool.md").exists()
    assert not (sys_tools / "implementations" / "deleted-tool").exists()
    reg = json.loads((sys_tools / "registry.json").read_text(encoding="utf-8"))
    assert [e["id"] for e in reg] == ["demo-tool"]
    assert reg[0]["owner"] == "100" and reg[0]["visibility"] == "public"

    # 幂等：再次调用不覆盖已存在文件、不重复写 registry
    (sys_tools / "implementations" / "demo-tool" / "tool.py").write_text("# modified\n", encoding="utf-8")
    again = seed_catalog.ensure_materialized("demo-tool")
    assert again == result
    assert (sys_tools / "implementations" / "demo-tool" / "tool.py").read_text(encoding="utf-8") == "# modified\n"
    reg2 = json.loads((sys_tools / "registry.json").read_text(encoding="utf-8"))
    assert len(reg2) == 1


def test_private_override_wins_and_skips_materialization(isolated):
    home, _ = isolated
    private_impl = home / "0" / "tools" / "implementations" / "demo-tool"
    private_impl.mkdir(parents=True)
    (private_impl / "tool.py").write_text("print('private')\n", encoding="utf-8")
    found = seed_catalog.ensure_materialized("demo-tool")
    assert found == private_impl
    assert not (home / "100" / "tools" / "implementations" / "demo-tool").exists()


def test_materialized_tool_visible_to_registry(isolated):
    import asyncio

    seed_catalog.ensure_materialized("demo-tool")
    # 新建 registry 实例（读取 resource_roots = [私有, 系统]）
    reg = ToolRegistry()
    entry = asyncio.run(reg.get("demo-tool"))
    assert entry is not None and entry["source"] == "system"
    assert "demo" in reg.read_code_text("demo-tool")


def test_unknown_or_invalid_tool_returns_none(isolated):
    assert seed_catalog.ensure_materialized("no-such-tool") is None
    assert seed_catalog.ensure_materialized("../evil") is None
    assert seed_catalog.ensure_materialized("") is None

def test_registry_read_includes_seed_entries(isolated):
    from core.resource.registry.tool_registry import iter_tool_entries

    reg = ToolRegistry()
    entries = asyncio.run(reg.list_all())
    demo = next(e for e in entries if e["id"] == "demo-tool")
    assert demo["source"] == "seed" and demo["materialized"] is False
    assert asyncio.run(reg.get("demo-tool"))["id"] == "demo-tool"
    assert any(e["id"] == "demo-tool" for e in iter_tool_entries())
    assert "demo" in reg.read_code_text("demo-tool")
    text, found = reg.read_def_text("demo-tool")
    assert found and "# demo" in text
    # 写路径解析仍只认运行期根，不把 seed 目录当写目标
    assert reg.find_impl_dir("demo-tool") is None
    assert reg.find_def_file("demo-tool") is None


def test_update_seed_tool_materializes_before_private_fork(isolated):
    home, _ = isolated
    reg = ToolRegistry()
    asyncio.run(reg.update("demo-tool", {"tags": ["updated"]}))
    # 材料化到系统根
    assert (home / "100" / "tools" / "implementations" / "demo-tool" / "tool.py").exists()
    # 私有覆盖条目由运行期条目派生，不带 seed source 空壳
    priv = json.loads((home / "0" / "tools" / "registry.json").read_text(encoding="utf-8"))
    row = next(e for e in priv if e["id"] == "demo-tool")
    assert row["tags"] == ["updated"] and "source" not in row
    entry = asyncio.run(reg.get("demo-tool"))
    assert entry["source"] == "private" and entry["tags"] == ["updated"]


def test_delete_materialized_seed_hides_from_catalog(isolated):
    home, _ = isolated
    reg = ToolRegistry()
    seed_catalog.ensure_materialized("demo-tool")
    asyncio.run(reg.unregister("demo-tool", scope="system"))
    assert "demo-tool" in json.loads(
        (home / "100" / "tools" / "seed_hidden.json").read_text(encoding="utf-8"))
    assert asyncio.run(reg.get("demo-tool")) is None
    assert all(e["id"] != "demo-tool" for e in asyncio.run(reg.list_all()))
    assert seed_catalog.is_seed_tool_id("demo-tool")

def test_id_read_routes_work_on_unmaterialized_seed(isolated):
    from app.api.routes import tool_routes as tr

    outline = asyncio.run(tr.get_spec_outline("demo-tool", tr.SpecOutlineRequest()))
    assert outline["tool_id"] == "demo-tool"
    versions = asyncio.run(tr.list_tool_versions("demo-tool"))
    assert "versions" in versions
    home, _ = isolated
    assert (home / "100" / "tools" / "implementations" / "demo-tool" / "tool.py").exists()


def test_materialize_helper_offloads_to_worker_thread(monkeypatch):
    import threading

    from app.api.routes import tool_routes as tr

    seen = []
    monkeypatch.setattr(tr, "ensure_materialized",
                        lambda tid: seen.append((tid, threading.current_thread().name)))
    asyncio.run(tr._materialize_tool("demo-tool"))
    assert len(seen) == 1 and seen[0][0] == "demo-tool"
    assert seen[0][1] != "MainThread"

