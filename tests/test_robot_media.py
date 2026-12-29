"""媒体下载与算法结果取图的单测。"""
from __future__ import annotations

import base64
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from resources.tools._robot import media  # noqa: E402
from resources.tools._robot.local_http import GatewayError  # noqa: E402

JPEG = b"\xff\xd8\xff" + b"\x00" * 16


class FakeGw:
    def __init__(self, fail_times=0, ai=None):
        self.fail_times = fail_times
        self.ai = ai or {}
        self.calls = 0

    def media_download(self, file_id, dest):
        self.calls += 1
        if self.calls <= self.fail_times:
            raise GatewayError("链接过期")
        with open(dest, "wb") as f:
            f.write(JPEG)
        return dest

    def ai_result(self, result_id):
        return self.ai


def test_download_ok(tmp_path):
    gw = FakeGw()
    out = media.download(gw, "f1", str(tmp_path))
    assert Path(out["local_path"]).is_file()
    assert out["size"] == len(JPEG)
    assert len(out["sha256"]) == 64


def test_download_retries_once(tmp_path):
    gw = FakeGw(fail_times=1)
    out = media.download(gw, "f1", str(tmp_path), retry=1)
    assert gw.calls == 2
    assert Path(out["local_path"]).is_file()


def test_download_fails_after_retry(tmp_path):
    gw = FakeGw(fail_times=5)
    with pytest.raises(media.MediaError):
        media.download(gw, "f1", str(tmp_path), retry=1)


def test_fetch_ai_result_decodes_image(tmp_path):
    gw = FakeGw(ai={"result_id": "r1", "image": {
        "format": "jpeg", "base64": base64.b64encode(JPEG).decode()},
        "detections": [{"class_name": "garbage"}], "synthetic": True})
    out = media.fetch_ai_result(gw, "r1", str(tmp_path))
    assert Path(out["image_path"]).is_file()
    assert out["detections"][0]["class_name"] == "garbage"
    assert out["synthetic"] is True


def test_fetch_ai_result_rejects_missing_image(tmp_path):
    gw = FakeGw(ai={"result_id": "r1"})
    with pytest.raises(media.MediaError):
        media.fetch_ai_result(gw, "r1", str(tmp_path))


def test_fetch_ai_result_rejects_bad_base64(tmp_path):
    gw = FakeGw(ai={"result_id": "r1", "image": {"base64": "!!!not-base64!!!"}})
    with pytest.raises(media.MediaError):
        media.fetch_ai_result(gw, "r1", str(tmp_path))


def test_download_definite_failures_do_not_retry(tmp_path):
    """确定失败（接口未实现 405/501、4xx、无 url/跨源等）直接抛 MediaError，不重试。"""
    class GwStatus:
        calls = 0

        def __init__(self, status):
            self.status = status

        def media_download(self, file_id, dest):
            GwStatus.calls += 1
            raise GatewayError(f"下载失败：HTTP {self.status}", status_code=self.status)

    for status in (405, 501, 403, 404, 302):
        GwStatus.calls = 0
        with pytest.raises(media.MediaError):
            media.download(GwStatus(status), "f1", str(tmp_path))
        assert GwStatus.calls == 1, status
    assert not (tmp_path / "f1.jpg").exists()

    class GwCrossOrigin:
        calls = 0

        def media_download(self, file_id, dest):
            GwCrossOrigin.calls += 1
            raise GatewayError("下载地址不是网关同源地址，已拒绝", retryable=False)

    with pytest.raises(media.MediaError):
        media.download(GwCrossOrigin(), "f1", str(tmp_path))
    assert GwCrossOrigin.calls == 1


def test_download_transient_errors_retry_once(tmp_path):
    """瞬时错误（429/5xx、无状态码的网络异常）仍重试一次（retry=1 → 共两次）。"""
    class Gw500:
        calls = 0

        def media_download(self, file_id, dest):
            Gw500.calls += 1
            raise GatewayError("下载失败：HTTP 500", status_code=500)

    with pytest.raises(media.MediaError):
        media.download(Gw500(), "f1", str(tmp_path))
    assert Gw500.calls == 2

    class GwNet:
        calls = 0

        def media_download(self, file_id, dest):
            GwNet.calls += 1
            raise GatewayError("下载失败：ConnectionError")

    with pytest.raises(media.MediaError):
        media.download(GwNet(), "f1", str(tmp_path))
    assert GwNet.calls == 2


def test_download_local_write_and_verify_oserror_become_media_error(tmp_path):
    """本地写盘/落盘校验的 OSError 转 MediaError：确定失败，不重试也不外泄裸异常。"""
    class GwOSError:
        calls = 0

        def media_download(self, file_id, dest):
            GwOSError.calls += 1
            raise OSError("disk full")

    with pytest.raises(media.MediaError) as exc:
        media.download(GwOSError(), "f1", str(tmp_path))
    assert GwOSError.calls == 1
    assert "写入失败" in str(exc.value)

    class GwMissing:
        calls = 0

        def media_download(self, file_id, dest):
            GwMissing.calls += 1
            return str(tmp_path / "missing.jpg")

    with pytest.raises(media.MediaError) as exc2:
        media.download(GwMissing(), "f1", str(tmp_path))
    assert GwMissing.calls == 1
    assert "落盘校验失败" in str(exc2.value)


def test_media_filenames_do_not_escape_out_dir(tmp_path):
    gw = FakeGw(ai={"result_id": "../evil", "image": {
        "format": "jpeg", "base64": base64.b64encode(JPEG).decode()}})
    downloaded = media.download(gw, "../evil", str(tmp_path))
    path = Path(downloaded["local_path"])
    assert path.is_file()
    assert path.resolve().parent == tmp_path.resolve()

    out = media.fetch_ai_result(gw, "../evil", str(tmp_path))
    image_path = Path(out["image_path"])
    assert image_path.is_file()
    assert image_path.resolve().parent == tmp_path.resolve()
    assert out["result_id"] == "../evil"


def _jpeg_with_description(description: str) -> bytes:
    """构造最小 JPEG：SOI + APP1 Exif(ImageDescription) + EOI（仅给 EXIF 解析测试用）。"""
    if isinstance(description, str):
        desc_bytes = description.encode("utf-8") + b"\x00"
    else:
        desc_bytes = description
    # TIFF little-endian: header(8) + IFD0(count2 + entry12 + next4 =18) → data at 26
    data_offset = 8 + 2 + 12 + 4
    ifd = (1).to_bytes(2, "little")
    ifd += (0x010E).to_bytes(2, "little") + (2).to_bytes(2, "little")
    ifd += len(desc_bytes).to_bytes(4, "little") + data_offset.to_bytes(4, "little")
    ifd += (0).to_bytes(4, "little")
    tiff = b"II" + (42).to_bytes(2, "little") + (8).to_bytes(4, "little") + ifd + desc_bytes
    payload = b"Exif\x00\x00" + tiff
    app1 = b"\xff\xe1" + (len(payload) + 2).to_bytes(2, "big") + payload
    return b"\xff\xd8" + app1 + b"\xff\xd9"


def test_read_exif_metadata_parses_real_description_structure(tmp_path):
    desc = {
        "version": 1,
        "ts": 1797730338351,
        "pose": {"x": -7.35, "y": 5.68, "z": -0.69, "yaw": 1.57, "valid": True,
                 "frame": "platform_map", "yaw_unit": "rad", "source_time": 1,
                 "map_id": "1000000000000000004"},
        "ptz": {"channel": 2, "p": 0.0, "t": 0.04, "z": 1.0, "valid": True,
                "angle_unit": "deg", "zoom_unit": "ratio", "source_time": 2},
        "extensions": {"task_id": "1000000000000000005"},
    }
    path = tmp_path / "with_exif.jpg"
    path.write_bytes(_jpeg_with_description(json.dumps(desc, ensure_ascii=False)))
    got = media.read_exif_metadata(str(path))
    assert got is not None
    assert got["version"] == 1 and got["ts"] == 1797730338351
    assert got["pose"]["map_id"] == "1000000000000000004"
    assert got["ptz"]["t"] == 0.04
    assert got["synthetic"] is False

    # 文件不存在 / 无 EXIF / 坏 JSON：返回 None 或保留原串，不抛异常
    assert media.read_exif_metadata(str(tmp_path / "missing.jpg")) is None
    plain = tmp_path / "plain.jpg"
    plain.write_bytes(b"\xff\xd8\xff\xd9")
    assert media.read_exif_metadata(str(plain)) is None
    bad = tmp_path / "bad.jpg"
    bad.write_bytes(_jpeg_with_description("not-json"))
    got_bad = media.read_exif_metadata(str(bad))
    assert got_bad["data"] is None
    assert got_bad["image_description"] == "not-json"
    assert got_bad["synthetic"] is False

    synth = tmp_path / "synth.jpg"
    synth.write_bytes(_jpeg_with_description(json.dumps({
        "version": 1, "pose": {"x": 0, "y": 0, "yaw": 0, "valid": False},
        "ptz": {"p": 1, "t": 2, "z": 3}, "synthetic": True,
        "extensions": {"source": "test_gateway", "synthetic": True}})))
    got_s = media.read_exif_metadata(str(synth))
    assert got_s["synthetic"] is True and got_s["data"]["synthetic"] is True


def test_fetch_ai_result_replaces_atomically_preserving_hardlink(tmp_path):
    import os

    src = tmp_path / "src.jpg"
    orig_bytes = b"\xff\xd8\xff\xe0ORIGINAL_SOURCE_IMAGE"
    src.write_bytes(orig_bytes)

    out_dir = tmp_path / "out"
    out_dir.mkdir()
    dest = out_dir / "res-hl.jpg"
    os.link(src, dest)

    new_bytes = JPEG + b"NEW_AI_IMAGE"
    gw = FakeGw(ai={"result_id": "res-hl", "image": {
        "format": "jpeg", "base64": base64.b64encode(new_bytes).decode()}})
    out = media.fetch_ai_result(gw, "res-hl", str(out_dir))
    assert Path(out["image_path"]) == dest
    assert src.read_bytes() == orig_bytes
    assert dest.read_bytes() == new_bytes
    assert list(out_dir.glob("*.part-*")) == []
