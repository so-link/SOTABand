"""文件管理路由 — 上传与受控访问（按 file_id，不接受任意路径）

2026-11 改造：接口一律不再收发文件系统路径。此前 image/download/audio/delete
都接受 ``?path=`` 绝对路径，等于把"本机任意可读文件"暴露成接口（黑名单式
校验挡不住）；现在只有登记过的文件可访问，标识是 ``core.user_files`` 签发的
file_id，解析永远落在**当前用户目录**内。任意本地目录浏览（scan-directory /
browse-directory）随之删除——工作区只能装用户自己的受控文件。
"""

import json as _json
import os
import re
import shutil
import time
from pathlib import Path, PureWindowsPath
from typing import Any

from fastapi import APIRouter, UploadFile, File, Form, HTTPException
from pydantic import BaseModel

from core import user_files

router = APIRouter()

# 上传子目录名：只允许单层字母/数字/._-（如 2026-10-31、dataset_1759...），
# 拒绝 "/" 与 ".."——否则 subdir 可把上传文件写到任意绝对路径。
_UPLOAD_SUBDIR_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

# ── 文件夹上传：批次内的文件相对路径 ──
# 「上传文件夹」时浏览器给出 webkitRelativePath（如 mydata/images/a.jpg），
# 后端按它还原目录结构。这个字符串来自客户端，不能信，必须逐段校验。
_REL_PATH_MAX_LEN = 1024
_REL_PATH_MAX_PARTS = 32
_REL_SEGMENT_MAX = 255
# Windows 文件名禁用字符 + 控制字符
_REL_PATH_BAD_CHARS = re.compile(r'[<>:"|?*\x00-\x1f]')
# Windows 保留设备名：CON / NUL / COM1 … 在 NTFS 上创建会失败或行为异常
_WIN_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL", "CLOCK$",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def _safe_rel_path(raw: str) -> str:
    """校验并归一化「批次内的文件相对路径」。

    接受形如 ``mydata/images/a.jpg`` 的 POSIX 分隔路径，返回同样形态。
    非法一律 400，不做"尽力修复"——修复过的路径更容易写出预期之外的位置。

    挡掉的写法（都有对应的绕过手法，缺一条就是路径穿越）：
    - 反斜杠：Windows 分隔符，``a\\..\\..\\x`` 在只检查 "/" 的实现里会漏
    - 盘符：``E:/x`` 在 Windows 上被 Path 当作绝对路径，直接跳到 E 盘
    - 前导 "/"：绝对路径
    - ".." / "." / 空段：``a//b`` 这类会被某些路径函数压缩，结果和预期不一致
    - Windows 禁用字符与控制字符
    """
    s = (raw or "").strip()
    if not s:
        raise HTTPException(400, "文件相对路径为空")
    if len(s) > _REL_PATH_MAX_LEN:
        raise HTTPException(400, "文件相对路径过长")
    if "\\" in s:
        raise HTTPException(400, "文件相对路径不能含反斜杠")
    # 盘符必须在归一化前判断：PureWindowsPath 才认 "E:/x"
    if PureWindowsPath(s).drive:
        raise HTTPException(400, "文件相对路径不能含盘符")
    if s.startswith("/"):
        raise HTTPException(400, "文件相对路径不能是绝对路径")

    parts = s.split("/")
    if len(parts) > _REL_PATH_MAX_PARTS:
        raise HTTPException(400, "文件相对路径层级过深")
    for part in parts:
        if not part or part in (".", ".."):
            raise HTTPException(400, f"文件相对路径含非法片段: {part!r}")
        if _REL_PATH_BAD_CHARS.search(part):
            raise HTTPException(400, f"文件名含非法字符: {part!r}")
        if len(part) > _REL_SEGMENT_MAX:
            raise HTTPException(400, f"文件名过长（>{_REL_SEGMENT_MAX} 字符）: {part[:20]}…")
        # Windows 会把结尾的点和空格静默去掉，导致两个不同名字落到同一文件
        if part.rstrip(" .") != part:
            raise HTTPException(400, f"文件名不能以点或空格结尾: {part!r}")
        # 保留设备名对扩展名同样生效（CON.txt 也是 CON）
        stem = part.split(".")[0].strip().upper()
        if stem in _WIN_RESERVED_NAMES:
            raise HTTPException(400, f"文件名是 Windows 保留名: {part!r}")
    return "/".join(parts)


# 上传文件存储根目录（用户目录：USER_HOME/uploads，每用户隔离）
from core.user_paths import user_home as _user_home


def _upload_root() -> Path:
    """当前用户的上传根（每请求动态解析：导入期求值会把所有人固定到同一个用户）。"""
    root = _user_home() / "uploads"
    root.mkdir(parents=True, exist_ok=True)
    return root


# ── 工作区间文件树 —— 后端持久化 ──
# 「工作区间」里的文件节点属于引擎状态，而非浏览器状态：以前整棵树只存在
# 前端 localStorage，换浏览器/清缓存后工作区间就全空了。现在状态源是
# USER_HOME/workspace_tree.json（与工具空间 workspace_tools.json 同一范式）。
# 文件节点存 fileId（不存路径）——路径由服务端按身份解析，树数据搬到家外
# 机器、给别的浏览器看都不会指错文件。
def _workspace_tree_file() -> Path:
    return _user_home() / "workspace_tree.json"


class WorkspaceTreePayload(BaseModel):
    root: dict[str, Any]


def _read_workspace_tree() -> dict | None:
    tree_file = _workspace_tree_file()
    try:
        if tree_file.exists():
            data = _json.loads(tree_file.read_text(encoding="utf-8"))
            if isinstance(data, dict) and "root" in data:
                return data["root"]
    except Exception:
        pass
    return None


def _write_workspace_tree(root: dict) -> None:
    tree_file = _workspace_tree_file()
    tree_file.parent.mkdir(parents=True, exist_ok=True)
    tree_file.write_text(
        _json.dumps({"root": root}, ensure_ascii=False, indent=2), encoding="utf-8"
    )


_CATEGORY_BY_EXT = {
    "image": {"png", "jpg", "jpeg", "gif", "bmp", "webp", "tiff"},
    "table": {"csv", "tsv", "xlsx", "xls", "parquet"},
    "text": {"txt", "md", "json", "yaml", "yml", "log", "py", "js", "ts"},
    "eeg": {"edf", "bdf", "set", "fif"},
    "model": {"pt", "pth", "ckpt", "onnx", "h5", "safetensors"},
    "archive": {"zip", "tar", "gz", "bz2", "7z"},
}


def _category_of(ext: str) -> str:
    for cat, exts in _CATEGORY_BY_EXT.items():
        if ext in exts:
            return cat
    return "unknown"


@router.get("/workspace/tree")
async def get_workspace_tree():
    """返回当前用户的工作区间文件树（节点以 fileId 引用文件）。"""
    return {"root": _read_workspace_tree()}


@router.put("/workspace/tree")
async def save_workspace_tree(payload: WorkspaceTreePayload):
    """整体覆盖保存工作区间文件树（上传 / 删除 / 展开收起后调用）。"""
    _write_workspace_tree(payload.root)
    return {"ok": True}


@router.post("/upload")
async def upload_file(
    file: UploadFile = File(...),
    subdir: str = Form(""),
    rel_path: str = Form(""),
):
    """上传文件：保存到当前用户 uploads/ 并登记，返回 file_id。

    响应里不再有 filePath——浏览器拿到路径就等于拿到越权素材，
    后续一切访问都以 fileId 为凭证。

    ``rel_path`` 仅用于「上传文件夹」：浏览器给的批次内相对路径
    （形如 ``mydata/images/a.jpg``），用于还原目录结构。缺省时行为与
    以前完全一致（按 basename 平铺），工作区上传那条链路不受影响。
    """
    if not file.filename:
        raise HTTPException(400, "文件名不能为空")

    # 安全文件名
    safe_name = Path(file.filename).name
    # 子目录：优先用传入的 subdir，否则按日期；只允许安全单层目录名
    dir_name = subdir.strip() if subdir else time.strftime("%Y-%m-%d")
    if not _UPLOAD_SUBDIR_RE.fullmatch(dir_name):
        raise HTTPException(400, "子目录名非法：只允许字母、数字、点、下划线、连字符")
    dest_dir = _upload_root() / dir_name

    if rel_path.strip():
        # 文件夹上传：保留批次内的目录结构
        rel = _safe_rel_path(rel_path)
        dest_path = dest_dir / rel
        # 兜底复核：段校验之外再按真实路径确认没跑出 dest_dir。
        # 必须在 mkdir 之前——先建目录再校验的话，校验失败时目录已经落盘了。
        try:
            dest_path.resolve().relative_to(dest_dir.resolve())
        except ValueError:
            raise HTTPException(400, "文件相对路径越界")
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
    else:
        dest_dir.mkdir(parents=True, exist_ok=True)
        # 同名文件直接覆盖：保留原名，且 user_files.register 幂等——
        # 同路径已登记则复用原 file_id（旧引用不会失效）
        dest_path = dest_dir / safe_name

    with open(dest_path, "wb") as f:
        shutil.copyfileobj(file.file, f)

    rec = user_files.register(dest_path, kind="upload")
    fmt = dest_path.suffix.lstrip(".").lower()

    return {
        "fileId": rec["file_id"],
        "fileName": rec["name"],
        "fileSize": rec["size"],
        "format": fmt,
        # 批次内相对路径（uploads/ 之后的部分），前端展示与调试用
        "relPath": rec["rel_path"],
        "uploadedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


@router.get("")
async def list_registered_files():
    """当前用户登记过的全部文件（工作区兜底重建、调试用）。"""
    return {"files": user_files.list_files()}


@router.get("/{file_id}")
async def serve_file(file_id: str):
    """按 file_id 提供文件内容（预览/下载/图片/音频共用）。

    inline 处置：前端以 <img>/<audio>/fetch 消费；另存为用下载按钮在
    浏览器端完成。404 语义统一——未登记、非法、跨用户、磁盘缺失都是
    "文件不存在"，不给探测他人文件留侧信道。
    """
    from fastapi.responses import FileResponse
    import mimetypes

    try:
        abs_path = user_files.resolve(file_id)
    except FileNotFoundError as e:
        raise HTTPException(404, str(e))
    mime_type, _ = mimetypes.guess_type(str(abs_path))
    # 检测实际文件格式（某些工具生成 AIFF-C 但用 .wav 扩展名）
    if mime_type == "audio/wav":
        try:
            with open(abs_path, "rb") as _f:
                header = _f.read(12)
                if header[8:12] in (b"AIFC", b"AIFF"):
                    mime_type = "audio/aiff"
        except OSError:
            pass
    return FileResponse(
        abs_path,
        media_type=mime_type or "application/octet-stream",
        filename=abs_path.name,
        content_disposition_type="inline",
    )


@router.delete("/{file_id}")
async def delete_registered_file(file_id: str):
    """删除文件：注销登记并删掉磁盘文件（工作区删除语义）。"""
    if user_files.get(file_id) is None:
        raise HTTPException(404, "文件不存在")
    user_files.delete(file_id, purge=True)
    return {"status": "ok"}
