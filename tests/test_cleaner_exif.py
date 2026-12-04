"""清洗工具的 EXIF 重编码必须与源数据集解耦。

工作副本与源数据集共用 inode（``place()`` 优先 ``os.link``），直接
``Image.save`` 到工作副本里的路径会把源图一起截断重写，且不可逆。
``_rewrite_exif`` 改成「写 .tmp 再 os.replace」，替换后工作副本是新 inode，
源文件字节不变。
"""

import hashlib
import importlib.util
import os
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

pytest.importorskip("PIL", reason="清洗工具依赖 Pillow")

TOOL_PY = (Path(__file__).resolve().parents[1]
           / "resources" / "tools" / "implementations"
           / "image-quality-cleaner" / "tool.py")


@pytest.fixture(scope="module")
def tool():
    spec = importlib.util.spec_from_file_location("cleaner_under_test", TOOL_PY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_rotated_jpeg(path: Path) -> None:
    """造一张带 EXIF Orientation=6（需顺时针转 90°）的 JPEG。"""
    from PIL import Image

    img = Image.new("RGB", (8, 4), (200, 30, 30))
    exif = img.getexif()
    exif[0x0112] = 6
    img.save(path, format="JPEG", exif=exif)


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def test_rewrite_does_not_touch_source(tool, tmp_path):
    src = tmp_path / "src.jpg"
    _make_rotated_jpeg(src)
    before = _sha(src)

    work_dir = tmp_path / "work"
    work_dir.mkdir()
    work = work_dir / "src.jpg"
    try:
        os.link(src, work)          # 硬链接：与源共用 inode
    except OSError:
        pytest.skip("本机不支持硬链接，无法复现共享 inode 场景")

    tool._rewrite_exif(work)

    assert _sha(src) == before, "源数据集被 EXIF 重编码改写了"
    assert work.read_bytes() != src.read_bytes(), "工作副本应当已被旋转重编码"


def test_rewrite_leaves_no_tmp_file(tool, tmp_path):
    img = tmp_path / "a.jpg"
    _make_rotated_jpeg(img)

    tool._rewrite_exif(img)

    assert not list(tmp_path.glob("*.tmp"))


def test_rewrite_cleans_tmp_on_failure(tool, tmp_path, monkeypatch):
    """重编码中途失败时不能把半截 .tmp 留在副本里。"""
    from PIL import Image

    img = tmp_path / "b.jpg"
    _make_rotated_jpeg(img)

    def fail_save(self, fp, *args, **kwargs):
        Path(fp).write_bytes(b"half")      # 先落半截，再抛
        raise OSError("disk full")

    monkeypatch.setattr(Image.Image, "save", fail_save)

    with pytest.raises(OSError):
        tool._rewrite_exif(img)

    assert not list(tmp_path.glob("*.tmp"))
