"""单工具迁移包引用平台共享库时，导入期必须显式拒绝，不能静默放行。"""
import pytest

pytestmark = pytest.mark.unit

from core.migration.tool_bundle import _check_shared_libs


def test_missing_shared_lib_is_rejected():
    with pytest.raises(ValueError, match="共享库"):
        _check_shared_libs(
            "from resources.tools._definitely_missing import helper\n", "tool.py")


def test_existing_shared_lib_passes():
    _check_shared_libs(
        "from resources.tools._yolo.datasets import place\n", "tool.py")


def test_plain_imports_are_ignored():
    _check_shared_libs("import os\nfrom core.api import get_api\n", "tool.py")


def test_comment_and_string_are_ignored():
    """注释/字符串里提到模块名不该拦住合法迁移包。"""
    _check_shared_libs(
        "# 参考 resources.tools._definitely_missing 的实现\n"
        "x = 'resources.tools._definitely_missing'\n"
        "def execute(**kwargs):\n    return {'status': 'success'}\n",
        "tool.py")


def test_missing_submodule_is_rejected():
    """库目录存在但被引子模块不存在，也要拦住。"""
    with pytest.raises(ValueError, match="共享库"):
        _check_shared_libs(
            "from resources.tools._yolo.not_exist import helper\n", "tool.py")


def test_import_gate_calls_shared_check():
    """导入期的静态审查循环必须真的调用该检查，不能只定义不用。"""
    from pathlib import Path

    src = (Path(__file__).resolve().parents[1]
           / "core" / "migration" / "tool_bundle.py").read_text(encoding="utf-8")
    assert "_check_shared_libs(_code, rel)" in src


def _seed_temp_tool(tmp_path, monkeypatch, tool_id: str, code: str):
    """构造隔离私有工具目录，测试导出期共享库声明与提示。"""
    import json

    from core.migration import tool_bundle
    from core.resource import paths

    user_root = tmp_path / "user"
    sys_root = tmp_path / "sys"
    tools_dir = user_root / "tools"
    (tools_dir / "definitions").mkdir(parents=True, exist_ok=True)
    impl_dir = tools_dir / "implementations" / tool_id
    impl_dir.mkdir(parents=True, exist_ok=True)
    (tools_dir / "definitions" / f"{tool_id}.md").write_text(
        f"# {tool_id}\n\n## 4. 依赖环境\n\n| 依赖 | 版本 |\n|---|---|\n| 标准库 | 内置 |\n",
        encoding="utf-8",
    )
    (impl_dir / "tool.py").write_text(code, encoding="utf-8")
    entry = {
        "id": tool_id, "name": tool_id, "version": "0.1.0",
        "type": "function", "language": "python", "status": "active",
    }
    (tools_dir / "registry.json").write_text(
        json.dumps([entry], ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(paths, "resource_roots", lambda: [user_root, sys_root])
    return tool_bundle


def test_export_records_shared_libs_and_warning_in_manifest(tmp_path, monkeypatch):
    import io
    import json
    import zipfile

    tb = _seed_temp_tool(
        tmp_path, monkeypatch, "robot-demo",
        "from resources.tools._robot import config\n"
        "def execute(**kwargs):\n    return {'status': 'success'}\n",
    )
    raw, _, info = tb.build_bundle_bytes("robot-demo")
    assert info["shared_libs"] == ["_robot"]
    assert len(info["warnings"]) == 1 and "_robot" in info["warnings"][0]

    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        names = zf.namelist()
    assert manifest["shared_libs"] == ["_robot"]
    assert not any(n.startswith("implementations/_robot") or "/_robot/" in n for n in names)

    out_dir = tmp_path / "exports"
    exported = tb.export_tool("robot-demo", out_dir=out_dir)
    assert exported["shared_libs"] == ["_robot"]
    assert exported["warnings"] == info["warnings"]
    listed = tb.list_bundles(out_dir)
    assert len(listed) == 1 and listed[0]["shared_libs"] == ["_robot"]


def test_export_plain_or_comment_tool_has_no_shared_libs_warning(tmp_path, monkeypatch):
    import io
    import json
    import zipfile

    tb = _seed_temp_tool(
        tmp_path, monkeypatch, "plain-demo",
        "# 说明：不导入 resources.tools._robot\n"
        "def execute(**kwargs):\n    return {'status': 'success'}\n",
    )
    raw, _, info = tb.build_bundle_bytes("plain-demo")
    assert info["shared_libs"] == []
    assert info["warnings"] == []
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
    assert manifest["shared_libs"] == []


def test_mixed_package_and_submodule_imports():
    from core.migration.tool_bundle import _extract_shared_libs

    code = "from resources.tools import _yolo as y\nimport resources.tools._yolo.datasets"
    assert _extract_shared_libs(code) == {("_yolo", None), ("_yolo", "datasets")}
    assert not _extract_shared_libs("from .resources.tools import _missing")
    _check_shared_libs(code, "tool.py")
    with pytest.raises(ValueError, match="共享库"):
        _check_shared_libs("from resources.tools import _missing as m", "tool.py")
