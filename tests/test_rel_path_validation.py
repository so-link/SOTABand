"""``_safe_rel_path``：文件夹上传时浏览器给的「批次内相对路径」校验。

这个函数是路径穿越的唯一入口，按四个维度覆盖：

- 语句：每一条 ``raise`` 都有对应用例
- 分支：每个 ``if`` 的真假两侧
- 边界：总长 1024/1025、段数 32/33、单段 255/256
- 越界：``..``、绝对路径、盘符、反斜杠、空段、``.`` 段、控制字符、
        Windows 保留名、尾随点/空格
"""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.unit

from fastapi import HTTPException

from app.api.routes.file_routes import (
    _REL_PATH_MAX_LEN,
    _REL_PATH_MAX_PARTS,
    _REL_SEGMENT_MAX,
    _safe_rel_path,
)


def _reject(raw: str) -> None:
    with pytest.raises(HTTPException) as ei:
        _safe_rel_path(raw)
    assert ei.value.status_code == 400, raw


# ── 合法输入 ──

@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("a.jpg", "a.jpg"),
        ("模型/伸缩线模块.3mf", "模型/伸缩线模块.3mf"),
        ("mydata/images/a.jpg", "mydata/images/a.jpg"),
        ("  a.jpg  ", "a.jpg"),            # 首尾空白被 strip
        (".gitignore", ".gitignore"),       # 前导点允许
        ("a..b.jpg", "a..b.jpg"),           # 中间双点不构成 ".." 段
        ("a b/c d.txt", "a b/c d.txt"),     # 中间空格允许
    ],
)
def test_accepts_valid(raw, expected):
    assert _safe_rel_path(raw) == expected


# ── 空值 ──

@pytest.mark.parametrize("raw", ["", "   ", "\t\n"])
def test_rejects_empty(raw):
    _reject(raw)


# ── 总长度边界 ──

def test_accepts_exact_max_length():
    """总长恰好 _REL_PATH_MAX_LEN 时通过。"""
    seg = "a" * 204
    raw = "/".join([seg] * 5)  # 204*5 + 4 = 1024
    assert len(raw) == _REL_PATH_MAX_LEN
    assert _safe_rel_path(raw) == raw


def test_rejects_over_max_length():
    """总长超 1 个字符即拒绝。"""
    seg = "a" * 204
    raw = "/".join([seg] * 4 + ["a" * 205])  # 1025
    assert len(raw) == _REL_PATH_MAX_LEN + 1
    _reject(raw)


# ── 段数边界 ──

def test_accepts_exact_max_parts():
    raw = "/".join(["a"] * _REL_PATH_MAX_PARTS)
    assert _safe_rel_path(raw) == raw


def test_rejects_over_max_parts():
    _reject("/".join(["a"] * (_REL_PATH_MAX_PARTS + 1)))


# ── 单段长度边界 ──

def test_accepts_exact_max_segment():
    raw = "a" * _REL_SEGMENT_MAX
    assert _safe_rel_path(raw) == raw


def test_rejects_over_max_segment():
    _reject("a" * (_REL_SEGMENT_MAX + 1))


# ── 反斜杠 ──

@pytest.mark.parametrize("raw", ["a\\b.jpg", "a/b\\c.jpg", "\\\\server\\share\\a.jpg"])
def test_rejects_backslash(raw):
    _reject(raw)


# ── 盘符 ──

@pytest.mark.parametrize("raw", ["E:/evil.jpg", "C:/a.jpg", "Z:a.jpg"])
def test_rejects_drive(raw):
    _reject(raw)


# ── 绝对路径 ──

@pytest.mark.parametrize("raw", ["/abs/evil.jpg", "//server/share/a.jpg"])
def test_rejects_absolute(raw):
    _reject(raw)


# ── 段穿越与空段 ──

@pytest.mark.parametrize(
    "raw",
    [
        "../evil.jpg",
        "a/../../evil.jpg",
        "a/./b.jpg",
        "./a.jpg",
        "a//b.jpg",
        "a/b/",
        "/a/b",
    ],
)
def test_rejects_traversal_segments(raw):
    _reject(raw)


# ── Windows 禁用字符与控制字符 ──

@pytest.mark.parametrize("raw", ['a<b.jpg', 'a>b.jpg', 'a:b.jpg', 'a"b.jpg',
                                 "a|b.jpg", "a?b.jpg", "a*b.jpg"])
def test_rejects_windows_forbidden_chars(raw):
    _reject(raw)


@pytest.mark.parametrize("raw", ["a\x00.jpg", "a\x1f.jpg", "a\nb.jpg"])
def test_rejects_control_chars(raw):
    _reject(raw)


# ── Windows 保留设备名 ──

@pytest.mark.parametrize(
    "raw",
    ["CON", "con", "CON.txt", "NUL", "nul.log", "AUX", "PRN", "COM1", "com9",
     "LPT1", "lpt9", "CLOCK$", "dir/CON.txt"],
)
def test_rejects_windows_reserved_names(raw):
    _reject(raw)


@pytest.mark.parametrize("raw", ["CONSOLE.txt", "COM10.txt", "notcon.txt", "c/d.txt"])
def test_accepts_names_containing_reserved_prefix(raw):
    """保留名必须整段匹配，CONSOLE / COM10 不是保留名。"""
    assert _safe_rel_path(raw) == raw


# ── 尾随点与空格（Windows 会静默去掉，导致不同名字落到同一文件）──

@pytest.mark.parametrize("raw", ["a.jpg.", "dir /a.jpg", "dir./a.jpg", "a/b.txt."])
def test_rejects_trailing_dot_or_space(raw):
    """段内（含最后一段）的尾随点或空格必须拒绝。"""
    _reject(raw)


def test_strips_outer_whitespace_before_checking():
    """整个路径首尾的空白先被 strip，因此不会误判为「尾随空格文件名」。"""
    assert _safe_rel_path("a.jpg ") == "a.jpg"
    assert _safe_rel_path("  a b.txt  ") == "a b.txt"


def test_accepts_single_dot_in_middle():
    """段中间的点和空格不受影响。"""
    raw = "a.b c/d.txt"
    assert _safe_rel_path(raw) == raw
