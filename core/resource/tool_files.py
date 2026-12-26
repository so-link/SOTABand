"""工具在工作副本内移动文件或提交同目录临时文件的公共入口。"""

import os
from pathlib import Path


def ensure_tool_directory(directory: str) -> None:
    """保留工具相对路径契约，创建目录前检查其实际位置。"""
    path = Path(directory)
    home = Path(os.environ.get("SOTABAND_USER_HOME") or Path.cwd())
    if not path.resolve().is_relative_to(home.resolve()):
        raise PermissionError("工具输出目录超出当前用户目录")
    path.mkdir(parents=True, exist_ok=True)


def replace_work_file(root: Path, src: Path, dst: Path) -> None:
    """只在同一工作目录树内原子替换普通文件，保留源数据集的硬链接内容。"""
    root = root.resolve(strict=True)
    home = os.environ.get("SOTABAND_USER_HOME")
    if home and not root.is_relative_to(Path(home).resolve()):
        raise PermissionError("工作目录超出当前用户目录")
    for path in (src, dst):
        if path.is_symlink() or not path.parent.resolve().is_relative_to(root):
            raise PermissionError(f"文件超出工作目录或为符号链接: {path}")
    if not src.is_file():
        raise FileNotFoundError(src)
    dst.parent.mkdir(parents=True, exist_ok=True)
    os.replace(src, dst)
