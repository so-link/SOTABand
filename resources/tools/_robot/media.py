"""媒体下载与算法结果取图。

规则：
- Media 文档：下载链接 60 秒一次性，取到立即下载；失败重试一次。
- 图片 Base64 解码后校验 JPEG/PNG 头，损坏报 MEDIA_FAILED。
- 产物写调用方给的 out_dir（通常是 SOTABAND_USER_HOME 下）。
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import uuid
from pathlib import Path

from .local_http import GatewayError

_JPEG_MAGIC = b"\xff\xd8\xff"
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_UNSAFE_FILENAME_CHARS = re.compile(r"[^A-Za-z0-9._-]")
# P2：本地读取/解码资源上限（正常照片 0.5–2MB，远低于上限）
_MAX_EXIF_READ_BYTES = 4 * 1024 * 1024
_MAX_IMAGE_BYTES = 32 * 1024 * 1024


class MediaError(RuntimeError):
    """媒体失败（MEDIA_FAILED）。"""


def _safe_stem(value: str, fallback: str = "media") -> str:
    """把网关返回的文件编号/结果编号转成安全的单级文件名。

    网关返回的 file_id/result_id 直接拼路径时，若含 `/`、`\\` 或 `..` 可能写到
    out_dir 之外；这里只保留字母数字和 `._-`，去掉首尾点，空值回退默认名。
    内部存储/返回仍保留原始编号，不改调用方看到的 id。
    """
    stem = _UNSAFE_FILENAME_CHARS.sub("_", str(value or "")).strip(".")
    if not stem or stem in (".", ".."):
        return fallback
    return stem[:120]


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _parse_tiff_description(tiff: bytes, byteorder: str, ifd_offset: int,
                            depth: int = 0) -> str | None:
    """从 TIFF/EXIF IFD 中读取 ImageDescription(0x010E) ASCII 字符串。"""
    if depth > 4:
        return None  # 防止损坏/恶意 EXIF 子 IFD 造成无限递归
    if ifd_offset < 0 or ifd_offset + 2 > len(tiff):
        return None
    count = int.from_bytes(tiff[ifd_offset:ifd_offset + 2], byteorder)
    pos = ifd_offset + 2
    for _ in range(count):
        if pos + 12 > len(tiff):
            break
        tag = int.from_bytes(tiff[pos:pos + 2], byteorder)
        typ = int.from_bytes(tiff[pos + 2:pos + 4], byteorder)
        cnt = int.from_bytes(tiff[pos + 4:pos + 8], byteorder)
        val_pos = pos + 8
        if tag == 0x010E and typ == 2 and cnt > 0:
            if cnt <= 4:
                raw = tiff[val_pos:val_pos + cnt]
            else:
                off = int.from_bytes(tiff[val_pos:val_pos + 4], byteorder)
                if off + cnt > len(tiff):
                    return None
                raw = tiff[off:off + cnt]
            return raw.split(b"\x00", 1)[0].decode("utf-8", "replace")
        if tag == 0x8769 and typ in (4, 13) and cnt >= 1:
            # 有些编码器把 ImageDescription 放在 Exif 子 IFD；递归查一次。
            sub = int.from_bytes(tiff[val_pos:val_pos + 4], byteorder)
            found = _parse_tiff_description(tiff, byteorder, sub, depth + 1)
            if found is not None:
                return found
        pos += 12
    return None


def _exif_description_from_jpeg(data: bytes) -> str | None:
    """扫描 JPEG APP1 Exif 段读取 ImageDescription；不依赖 Pillow，纯标准库。"""
    if not data.startswith(b"\xff\xd8"):
        return None
    i = 2
    n = len(data)
    while i + 4 <= n:
        if data[i] != 0xFF:
            i += 1
            continue
        while i < n and data[i] == 0xFF:
            i += 1
        if i >= n:
            break
        marker = data[i]
        i += 1
        if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
            continue
        if i + 2 > n:
            break
        seg_len = int.from_bytes(data[i:i + 2], "big")
        if seg_len < 2:
            break
        seg = data[i + 2:i + seg_len]
        i += seg_len
        if marker == 0xDA:  # image scan data starts; no more metadata needed
            break
        if marker != 0xE1 or not seg.startswith(b"Exif\x00\x00"):
            continue
        tiff = seg[6:]
        if len(tiff) < 8:
            continue
        bo = tiff[:2]
        if bo == b"II":
            byteorder = "little"
        elif bo == b"MM":
            byteorder = "big"
        else:
            continue
        if int.from_bytes(tiff[2:4], byteorder) != 42:
            continue
        ifd_offset = int.from_bytes(tiff[4:8], byteorder)
        desc = _parse_tiff_description(tiff, byteorder, ifd_offset)
        if desc is not None:
            return desc
    return None


def read_exif_metadata(path: str | None) -> dict | None:
    """读取照片 EXIF ImageDescription（真机为版本化 JSON：pose/ptz/ts/task_id）。

    返回结构：
      {"image_description": 原始字符串, "data": 解析后的 JSON dict 或 None,
       "pose": ..., "ptz": ..., "ts": ..., "version": ..., "extensions": ...,
       "synthetic": bool}
    读不到文件/无 EXIF/非标准 JPEG 时返回 None，不抛异常、不编造数据。
    """
    if not path:
        return None
    try:
        with open(path, "rb") as f:
            raw = f.read(_MAX_EXIF_READ_BYTES)
    except OSError:
        return None
    desc = _exif_description_from_jpeg(raw)
    if not desc:
        return None
    meta: dict = {"image_description": desc, "data": None, "synthetic": False}
    try:
        parsed = json.loads(desc)
    except ValueError:
        return meta
    if not isinstance(parsed, dict):
        return meta
    meta["data"] = parsed
    for key in ("version", "ts", "pose", "ptz", "extensions"):
        if key in parsed:
            meta[key] = parsed[key]
    ext = parsed.get("extensions")
    meta["synthetic"] = bool(parsed.get("synthetic") is True or
                             (isinstance(ext, dict) and ext.get("synthetic") is True))
    return meta


def download(gw, file_id: str, out_dir: str, *, store=None,
             retry: int = 1) -> dict:
    """下载媒体文件；返回 {file_id, local_path, sha256, size, download_state}。

    瞬时错误（网络异常、429、5xx、下载中断）重试一次；确定失败（接口未实现
    405/501、无下载地址、跨源、重定向、其他 4xx 等）直接失败不重试；仍失败抛 MediaError。
    """
    dest = Path(out_dir) / f"{_safe_stem(file_id, 'media')}.jpg"
    last_exc: Exception | None = None
    for _ in range(retry + 1):
        try:
            path = gw.media_download(file_id, str(dest))
        except GatewayError as exc:
            retryable = getattr(exc, "retryable", None)
            if retryable is None:
                # 未显式标注时按状态码分类：网络异常（无状态码）、429、5xx（501 接口
                # 未实现除外）可重试；3xx（重定向被拒）/4xx/405/501 等立即失败。
                status = getattr(exc, "status_code", None)
                retryable = (
                    status is None
                    or status == 429
                    or (500 <= status < 600 and status != 501)
                )
            if not retryable:
                raise MediaError(f"下载 {file_id} 失败：{exc}") from exc
            last_exc = exc
            continue
        except OSError as exc:
            # 本地写盘失败（权限/磁盘满等）属确定失败，重试无意义，也不编造成功回执。
            raise MediaError(f"下载 {file_id} 写入失败：{exc}") from exc
        try:
            digest = sha256_file(path)
            size = Path(path).stat().st_size
            if store is not None:
                store.record_media(file_id, dest.name, path, digest)
        except OSError as exc:
            raise MediaError(f"下载 {file_id} 完成但落盘校验失败：{exc}") from exc
        return {"file_id": file_id, "local_path": path,
                "sha256": digest, "size": size,
                "download_state": "DOWNLOADED"}
    raise MediaError(f"下载 {file_id} 失败：{last_exc}")


def fetch_ai_result(gw, result_id: str, out_dir: str) -> dict:
    """取算法结果并把图片 Base64 落盘。

    返回 {result_id, image_path, detections, pose, ptz, synthetic}；
    图片缺失或损坏抛 MediaError。
    """
    row = gw.ai_result(result_id) or {}
    if not row or row.get("detail"):
        raise MediaError(f"没有 {result_id} 的算法结果")

    image = row.get("image") or {}
    b64 = image.get("base64") if isinstance(image, dict) else None
    if not b64:
        raise MediaError(f"{result_id} 不含图片")
    if not isinstance(b64, str):
        raise MediaError(f"{result_id} 图片 Base64 格式非法")
    if len(b64) > 4 * ((_MAX_IMAGE_BYTES + 2) // 3):
        raise MediaError(f"{result_id} 图片过大（Base64 长度超过上限）")

    try:
        raw = base64.b64decode(b64, validate=True)
    except (ValueError, TypeError) as exc:
        raise MediaError(f"{result_id} 图片 Base64 损坏") from exc
    if len(raw) > _MAX_IMAGE_BYTES:
        raise MediaError(f"{result_id} 图片过大（解码后超过上限）")

    if not (raw.startswith(_JPEG_MAGIC) or raw.startswith(_PNG_MAGIC)):
        raise MediaError(f"{result_id} 图片不是 JPEG/PNG")

    ext = "jpg" if raw.startswith(_JPEG_MAGIC) else "png"
    dest = Path(out_dir) / f"{_safe_stem(result_id, 'result')}.{ext}"
    dest.parent.mkdir(parents=True, exist_ok=True)
    # 与 local_http.media_download 保持一致：先写同目录临时文件再原子替换，
    # 避免半成品或原地覆写硬链接
    tmp = dest.with_name(f".{dest.name}.part-{uuid.uuid4().hex}")
    try:
        tmp.write_bytes(raw)
        os.replace(tmp, dest)
        tmp = None
    except OSError as exc:
        raise MediaError(f"{result_id} 图片写入失败：{exc}") from exc
    finally:
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

    return {
        "result_id": result_id,
        "task_id": row.get("task_id"),
        "model_id": row.get("model_id"),
        "model_version": row.get("model_version"),
        "frame_timestamp": row.get("frame_timestamp"),
        "image_path": str(dest),
        "detections": row.get("detections") or [],
        "pose": row.get("pose"),
        "ptz": row.get("ptz"),
        "synthetic": bool(row.get("synthetic")),
    }
