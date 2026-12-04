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
