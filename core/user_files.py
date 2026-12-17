"""用户文件登记表（file_id ↔ 用户目录内相对路径）

设计动机：文件接口此前按**绝对路径**收发——上传返回 ``filePath``，预览/
下载/删除再把路径原样传回。这有两个根本问题：

1. **越权**：``GET /api/file/download?path=/root/SB-USER/0/uploads/x.png``
   谁都能拼。黑名单式校验挡不住任意路径读取，根因是"路径即凭证"。
2. **路径即接口契约**：目录结构调整、用户搬家，所有存过路径的地方
   （工作区树 JSON、数据集清单、历史消息卡片）全部失效。

现在对外只有 ``file_id``：文件实体仍落在用户目录
（``<USER_HOME>/uploads/...``），但浏览器只见 id；服务端经
``core.user_paths.user_home()`` 把 id 解析成**当前用户目录下**的绝对路径，
跨用户读取在解析这一步就不可能。相对路径存在这里，用户目录整体可以
搬迁 / 换根。

表的存放沿用 ``user_prefs`` 范式：每用户一份，落在自己的 platform.db，
天然按用户隔离——file_id 即使被猜到，也只在属主自己的库里查得到。
"""

from __future__ import annotations

import mimetypes
import re
import secrets
import time
from pathlib import Path

# 复用 user_db 已解析好的驱动（系统 sqlite3 可能缺符号被替换为 pysqlite3），
# 异常类必须同源，否则 IntegrityError 捕获会失效
from core.user_db import sqlite3
from core.user_db import UserDbPool
from core.user_paths import user_home

_SCHEMA = """
CREATE TABLE IF NOT EXISTS user_files (
    file_id    TEXT PRIMARY KEY,
    rel_path   TEXT NOT NULL UNIQUE,
    name       TEXT NOT NULL,
    size       INTEGER NOT NULL DEFAULT 0,
    mime       TEXT NOT NULL DEFAULT '',
    kind       TEXT NOT NULL DEFAULT 'upload',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL DEFAULT 0   -- 覆盖上传/重登记时刷新
);
"""


def _migrate(conn) -> None:
    """老库补列：CREATE TABLE IF NOT EXISTS 不会给已存在的表加列。"""
    cols = [r["name"] for r in conn.execute("PRAGMA table_info(user_files)").fetchall()]
    if "updated_at" not in cols:
        conn.execute("ALTER TABLE user_files ADD COLUMN updated_at REAL NOT NULL DEFAULT 0")


_pool = UserDbPool(_SCHEMA, migrate=_migrate)

# 文件种类：upload=用户上传, plot=绘图产物, tool=工具输出, other=其它受控文件
KINDS = {"upload", "plot", "tool", "other"}


def _lock():
    return _pool.uid_lock()


def _db():
    return _pool.get()


def _new_file_id() -> str:
    return f"f_{secrets.token_hex(6)}"


def to_rel(path: str | Path) -> str:
    """把 USER_HOME 内的路径规范化为相对路径；目录外一律拒绝。

    resolve() 之后再比，符号链接指向 USER_HOME 外也会被识破。
    """
    home = user_home().resolve()
    p = Path(str(path)).expanduser()
    if not p.is_absolute():
        p = home / p
    resolved = p.resolve()
    try:
        rel = resolved.relative_to(home)
    except ValueError:
        raise ValueError(f"路径不在用户目录内: {path}")
    rel = str(rel).replace("\\", "/")
    if not rel or rel == ".":
        raise ValueError("路径不能是用户目录本身")
    return rel


def _row_to_dict(r: sqlite3.Row) -> dict:
    return {
        "file_id": r["file_id"],
        "rel_path": r["rel_path"],
        "name": r["name"],
        "size": r["size"],
        "mime": r["mime"],
        "kind": r["kind"],
        "created_at": r["created_at"],
        "updated_at": r["updated_at"],
    }


def register(path: str | Path, kind: str = "upload") -> dict:
    """登记一个用户目录内的文件；同路径已登记则复用原 file_id（幂等）。

    幂等很重要：工具每次运行都返回同一个产物路径（如固定命名的图），
    重复登记若生成新 id，历史卡片就会指向一堆死 id。
    """
    rel = to_rel(path)
    abs_path = (user_home() / rel).resolve()
    if not abs_path.is_file():
        raise FileNotFoundError(rel)
    if kind not in KINDS:
        kind = "other"
    size = abs_path.stat().st_size
    mime = mimetypes.guess_type(str(abs_path))[0] or ""
    name = abs_path.name
    now = time.time()
    with _lock():
        db = _db()
        row = db.execute(
            "SELECT * FROM user_files WHERE rel_path=?", (rel,)
        ).fetchone()
        if row is not None:
            # 复用 id，但刷新可能变化的元数据（同名覆盖上传）：
            # 大小/格式变了就更新 updated_at，让"最后修改时间"可用
            db.execute(
                "UPDATE user_files SET name=?, size=?, mime=?, kind=?, updated_at=?"
                " WHERE file_id=?",
                (name, size, mime, kind, now, row["file_id"]),
            )
            db.commit()
            row = db.execute(
                "SELECT * FROM user_files WHERE file_id=?", (row["file_id"],)
            ).fetchone()
            return _row_to_dict(row)
        file_id = _new_file_id()
        try:
            db.execute(
                "INSERT INTO user_files"
                " (file_id, rel_path, name, size, mime, kind, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (file_id, rel, name, size, mime, kind, now, now),
            )
        except sqlite3.IntegrityError:
            # 并发登记同一路径：以先插入者为准
            db.commit()
            row = db.execute(
                "SELECT * FROM user_files WHERE rel_path=?", (rel,)
            ).fetchone()
            if row is None:
                raise
            return _row_to_dict(row)
        db.commit()
    return {
        "file_id": file_id, "rel_path": rel, "name": name, "size": size,
        "mime": mime, "kind": kind, "created_at": now, "updated_at": now,
    }


def get(file_id: str) -> dict | None:
    with _lock():
        r = _db().execute(
            "SELECT * FROM user_files WHERE file_id=?", (str(file_id),)
        ).fetchone()
    return _row_to_dict(r) if r else None


def resolve(file_id: str) -> Path:
    """file_id → 当前用户目录下的绝对路径。

    防御纵深：登记项是可信的，但表可能被旧数据/手工改动污染，解析结果
    仍必须落在 user_home() 内才放行。
    """
    rec = get(file_id)
    if rec is None:
        raise FileNotFoundError(f"文件不存在: {file_id}")
    try:
        checked = to_rel(user_home() / rec["rel_path"])  # 校验用，返回规范相对路径
    except ValueError:
        delete(rec["file_id"])
        raise FileNotFoundError(f"文件记录非法: {file_id}")
    abs_path = (user_home() / checked).resolve()
    if not abs_path.is_file():
        raise FileNotFoundError(f"文件已被删除: {rec['name']}")
    return abs_path


def list_files(kind: str | None = None) -> list[dict]:
    with _lock():
        if kind:
            rows = _db().execute(
                "SELECT * FROM user_files WHERE kind=? ORDER BY created_at DESC",
                (kind,),
            ).fetchall()
        else:
            rows = _db().execute(
                "SELECT * FROM user_files ORDER BY created_at DESC"
            ).fetchall()
    return [_row_to_dict(r) for r in rows]


def delete(file_id: str, purge: bool = True) -> bool:
    """注销登记。purge=True 时同时删除磁盘文件（工作区删除语义）。

    磁盘删除只在 resolve 校验通过（路径确在当前用户目录内）之后进行，
    防止登记数据被污染时删到目录外的文件。
    """
    rec = get(file_id)
    if rec is None:
        return False
    purged = False
    if purge:
        try:
            abs_path = (user_home() / to_rel(user_home() / rec["rel_path"])).resolve()
            if abs_path.is_file():
                abs_path.unlink()
                purged = True
        except (OSError, ValueError):
            pass
    with _lock():
        _db().execute("DELETE FROM user_files WHERE file_id=?", (rec["file_id"],))
        _db().commit()
    return purged


# ── 工具产物自动登记 ──

# 递归扫描结果对象的最大深度（工具返回是浅结构，超深即异常数据）
_SCAN_MAX_DEPTH = 4


def register_result_paths(obj, kind: str = "tool") -> list[dict]:
    """递归登记结果对象中引用的用户目录文件，就地注入 ``<字段名>_id``。

    工具（含 AI 生成的工具）的产物路径约定为 ``*_path`` 字段（image_path /
    file_path / output_path…），且必须写在 SOTABAND_USER_HOME 下（执行器注入
    的环境变量）。登记收在**平台出口**而不是逐个工具里改：

    - 存量与 AI 新生成的工具零改动——它们继续返回 ``*_path``，平台负责换成
      浏览器可用的 file_id；
    - 指向用户目录外（或不存在）的路径不登记也不报错：工具输出不可信，
      但前端只认注入的 ``<字段名>_id`` / ``<字段名>Id``，路径字段本身
      已无访问能力。

    返回登记成功的记录列表（供调用方放进 ``fileIds`` 聚合字段）。
    """

    def scan(node, depth: int) -> list[dict]:
        found: list[dict] = []
        if depth > _SCAN_MAX_DEPTH:
            return found
        if isinstance(node, dict):
            for key, val in list(node.items()):
                if isinstance(val, str) and key.endswith("_path"):
                    rec = _try_register(val, kind)
                    if rec is not None:
                        node[f"{key}_id"] = rec["file_id"]
                        # 驼峰别名：前端统一按 xxxId 读（image_path → imageId）
                        head = key[: -len("_path")]
                        camel = head.split("_")[0] + "".join(w.title() for w in head.split("_")[1:])
                        node[f"{camel}Id"] = rec["file_id"]
                        found.append(rec)
                elif isinstance(val, (dict, list)):
                    found.extend(scan(val, depth + 1))
        elif isinstance(node, list):
            for item in node:
                if isinstance(item, (dict, list)):
                    found.extend(scan(item, depth + 1))
        return found

    return scan(obj, 0)


def _try_register(value: str, kind: str) -> dict | None:
    try:
        p = Path(value).expanduser()
        if not p.is_absolute() or not p.is_file():
            return None
        rel = to_rel(p)
        k = "plot" if rel.startswith("plots/") else kind
        return register(p, kind=k)
    except (ValueError, OSError):
        return None


# ── 工具参数中的 file_id 解析（与出口登记对称的入口转换） ──

_FILE_ID_RE = re.compile(r"^f_[0-9a-f]{12}$")

# 数据集 id 语义的参数名（与交互 Agent 的路径参数判定保持同一口径）：
# 这些参数要逻辑 id，dataset:<id> 只剥前缀，绝不换成磁盘路径。
_DATASET_ID_PARAMS = frozenset({"dataset_id", "dataset", "data_id", "dir_id"})


def looks_like_file_id(value: str) -> bool:
    return bool(_FILE_ID_RE.fullmatch(value or ""))


def resolve_params(params: dict) -> dict:
    """把参数值里的 file_id / 数据集凭证 / 文件名换成工具可用的绝对路径（就地修改并返回）。

    前端界面只持有凭证；但工具参数的语义就是路径（AI 生成的工具按
    路径写死逻辑）。平台在调用前做这一层替换：

    - 整串恰好是 file_id 形态（f_+12hex，高熵随机，业务字符串不可能撞上）
      且能在**当前用户**库中解析成功的值 → 替换为真实路径；
    - 整串是数据集引用凭证（dataset:<id>[/<rel>]，前端拖拽/附件使用）→
      数据集目录或目录内文件路径；但 dataset_id 这类参数要的是逻辑 id，
      只剥前缀、不换路径（换成目录会让工具按 id 查库失败）；
    - 对话里附加文件时只显示名字，参数里可能写的是**文件名**（含扩展名）——
      唯一匹配时同样解析；解析不到就原样传递（工具拿到无效值与拿到无效
      路径的失败面相同，不额外造错）。
    """
    if not isinstance(params, dict):
        return params
    for key, val in list(params.items()):
        if not isinstance(val, str) or not val:
            continue
        if looks_like_file_id(val):
            try:
                params[key] = str(resolve(val))
                continue
            except FileNotFoundError:
                pass
        # 数据集凭证：先判前缀再碰注册表，普通参数零开销
        if val.startswith("dataset:"):
            from core.resource.registry.data_registry import (
                parse_dataset_ref,
                resolve_dataset_ref,
            )
            ref = parse_dataset_ref(val)
            if ref is not None:
                ds_id, rel = ref
                if key.lower() in _DATASET_ID_PARAMS:
                    # 只是平台前缀，不是用户猜的名字：剥掉即可。带文件相对
                    # 路径的凭证不映射到父数据集（避免静默把"某个文件"
                    # 升级成"整个数据集"）。
                    if not rel:
                        params[key] = ds_id
                    continue
                resolved_ref = resolve_dataset_ref(val)
                if resolved_ref is not None:
                    params[key] = str(resolved_ref)
                    continue
        resolved = _resolve_by_name(val)
        if resolved is not None:
            params[key] = str(resolved)
    return params


_NAME_SUFFIX_RE = re.compile(r"\.[A-Za-z0-9]{1,8}$")


def _resolve_by_name(name: str) -> Path | None:
    """按文件名精确匹配当前用户登记文件；同名多个不解析（避免歧义）。

    只处理含扩展名的名字：普通字符串（"hello"、"10"）不该被拖进文件解析，
    否则用户输入恰好等于某个文件名时会被误伤。
    """
    if not _NAME_SUFFIX_RE.search(name):
        return None
    with _lock():
        rows = _db().execute(
            "SELECT file_id FROM user_files WHERE name=?", (name,)
        ).fetchall()
    if len(rows) != 1:
        return None
    try:
        return resolve(rows[0]["file_id"])
    except FileNotFoundError:
        return None


# ── 引用文件内容提取（聊天附件与工具生成链路共用）──────────────────

_TEXT_PREVIEW_EXTS = frozenset({
    ".md", ".txt", ".csv", ".tsv", ".json", ".jsonl", ".log", ".py",
    ".js", ".ts", ".yaml", ".yml", ".html", ".xml", ".sql",
    ".sh", ".rst", ".ini", ".toml",
})
_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp"})
_EXCEL_EXTS = frozenset({".xlsx", ".xlsm"})
INLINE_IMAGE_MAX_BYTES = 2 * 1024 * 1024
EXCEL_MAX_SHEETS = 5
EXCEL_MAX_ROWS = 20
PDF_MAX_PAGES = 30
DOCX_MAX_XML_BYTES = 8 * 1024 * 1024
DOCX_MAX_TEXT_CHARS = 200_000


def resolve_ref(token: str) -> Path | None:
    """引用凭证 → 磁盘路径：平台文件（f_<id>）优先，数据集凭证兜底。

    与 InteractiveAgent 附件解析同一口径；任何失败返回 None（不抛错）。
    """
    if not token:
        return None
    try:
        return resolve(str(token))
    except Exception:
        pass
    try:
        from core.resource.registry.data_registry import (
            parse_dataset_ref,
            resolve_dataset_ref,
        )

        if parse_dataset_ref(str(token)) is None:
            return None
        return resolve_dataset_ref(str(token))
    except Exception:
        return None


def read_text_preview(token: str, limit: int = 100_000, head: int = 10_000) -> str | None:
    """读取文本文件内容预览（供 LLM 理解文件）；非文本返回 None。

    - 小文件（≤1MB）：读全文，超 limit 截断；
    - 大文件（>1MB）：只读头部 head 字符，让 LLM 看到表头/结构，
      完整内容交给工具处理（避免撑爆上下文）。
    只读用户登记表里的文件或数据集内文件（file_id / dataset:<id>），
    不碰任意路径。
    """
    try:
        path = resolve_ref(token)
        if path is None or not path.is_file():
            return None
        if path.suffix.lower() not in _TEXT_PREVIEW_EXTS:
            return None
        size = path.stat().st_size
        if size > 1024 * 1024:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                text = f.read(head)
            return f"{text}\n…（大文件 {size // 1024}KB，仅显示前 {head // 1024}KB，完整内容请用工具处理）"
        text = path.read_text(encoding="utf-8", errors="replace")
        if len(text) > limit:
            text = text[:limit] + "\n…（内容过长，已截断）"
        return text
    except Exception:
        return None


def inline_image_url(token: str, max_bytes: int = INLINE_IMAGE_MAX_BYTES) -> str | None:
    """小图片转 data URL 随消息发送；超过上限或非图片返回 None。"""
    try:
        path = resolve_ref(token)
        if path is None or not path.is_file():
            return None
        return _image_data_url(path, max_bytes=max_bytes)
    except Exception:
        return None


def _image_data_url(path: Path, max_bytes: int = INLINE_IMAGE_MAX_BYTES) -> str | None:
    try:
        if path.stat().st_size > max_bytes:
            return None
        import base64

        data = base64.b64encode(path.read_bytes()).decode("ascii")
        mime = mimetypes.guess_type(str(path))[0] or "image/png"
        return f"data:{mime};base64,{data}"
    except Exception:
        return None


def _clip_content(text: str, budget: int) -> str:
    """按剩余字符预算裁剪提取内容，并在截断处追加说明。"""
    if budget <= 0:
        return ""
    if len(text) <= budget:
        return text
    return text[:budget] + "\n…（内容过长，已截断）"


def _format_cell(value) -> str:
    if value is None:
        return ""
    if hasattr(value, "isoformat"):
        try:
            return value.isoformat()
        except Exception:
            pass
    text = str(value).replace("\r\n", " ").replace("\n", " ").strip()
    if len(text) > 200:
        text = text[:200] + "…"
    return text


def _excel_extract(path: Path) -> tuple[str | None, str]:
    """读取 xlsx/xlsm：每个 sheet 输出名称、行列数与前若干行样例。"""
    try:
        import openpyxl
    except ImportError:
        return None, "缺少 openpyxl 依赖，无法读取 Excel 内容"

    def _read(data_only: bool):
        wb = openpyxl.load_workbook(path, read_only=True, data_only=data_only)
        try:
            out = []
            for idx, ws in enumerate(wb.worksheets):
                if idx >= EXCEL_MAX_SHEETS:
                    break
                rows: list[list[str]] = []
                for row in ws.iter_rows(values_only=True):
                    rows.append([_format_cell(v) for v in row])
                    if len(rows) >= EXCEL_MAX_ROWS:
                        break
                out.append((ws.title, rows, ws.max_row, ws.max_column))
            return out, len(wb.worksheets)
        finally:
            wb.close()

    try:
        sheets, total_sheets = _read(True)
        has_value = any(
            cell for _, rows, _, _ in sheets for row in rows for cell in row
        )
        if not has_value:
            # 公式工作簿用 openpyxl 生成时可能没有缓存值：回退读公式文本
            try:
                alt, _ = _read(False)
                if alt:
                    sheets = alt
            except Exception:
                pass
    except Exception as e:
        return None, f"Excel 解析失败: {type(e).__name__}"

    if not sheets:
        return None, "Excel 中没有工作表"

    parts: list[str] = []
    for title, rows, max_row, max_col in sheets:
        dim = ""
        if max_row and max_col:
            dim = f"（共 {max_row} 行 × {max_col} 列）"
        shown = ""
        if rows:
            if max_row and max_row > len(rows):
                shown = f"，展示前 {len(rows)} 行"
            else:
                shown = f"，共 {len(rows)} 行"
        lines = [f"### 工作表: {title}{dim}{shown}"]
        for row in rows:
            cells = list(row)
            while cells and cells[-1] == "":
                cells.pop()
            if not cells:
                continue
            lines.append(" | ".join(cells))
        if len(lines) == 1:
            lines.append("（空表）")
        parts.append("\n".join(lines))

    text = "\n\n".join(parts)
    if total_sheets > EXCEL_MAX_SHEETS:
        text += f"\n…（共 {total_sheets} 个工作表，仅读取前 {EXCEL_MAX_SHEETS} 个）"
    return text, ""


def _pdf_extract(path: Path, budget: int) -> tuple[str | None, str]:
    """提取 PDF 文本层（限页数与字符预算）；扫描件返回说明。"""
    try:
        from pypdf import PdfReader
    except ImportError:
        return None, "缺少 pypdf 依赖，无法读取 PDF 内容"
    try:
        reader = PdfReader(str(path))
        if getattr(reader, "is_encrypted", False):
            try:
                reader.decrypt("")
            except Exception:
                return None, "PDF 已加密，无法读取内容"
        pages = reader.pages
        total_pages = len(pages)
        parts: list[str] = []
        used = 0
        truncated = False
        for idx in range(min(total_pages, PDF_MAX_PAGES)):
            try:
                raw = pages[idx].extract_text() or ""
            except Exception:
                raw = ""
            raw = raw.strip()
            if not raw:
                continue
            block = f"[第 {idx + 1} 页]\n{raw}"
            remaining = budget - used
            if remaining <= 0:
                truncated = True
                break
            if len(block) > remaining:
                parts.append(block[:remaining])
                truncated = True
                break
            parts.append(block)
            used += len(block)
        text = "\n\n".join(parts).strip()
        if not text:
            return None, "扫描型 PDF 无文本层，暂无法读取（可能需要 OCR/视觉识别）"
        notes: list[str] = []
        if total_pages > PDF_MAX_PAGES:
            notes.append(f"共 {total_pages} 页，仅读取前 {PDF_MAX_PAGES} 页")
        if truncated:
            notes.append("内容过长，已截断")
        if notes:
            text += "\n…（" + "；".join(notes) + "）"
        return text, ""
    except Exception as e:
        return None, f"PDF 解析失败: {type(e).__name__}"


def _docx_extract(path: Path, limit: int = DOCX_MAX_TEXT_CHARS) -> tuple[str | None, str]:
    """用标准库（zipfile + XML）提取 docx 段落与表格文本。

    增加解压体积、XML 实体声明与输出字符上限，防止恶意 zip 炸弹 /
    XML 膨胀耗尽共享后端进程内存。
    """
    try:
        import zipfile
        from xml.etree import ElementTree as ET

        with zipfile.ZipFile(path) as z:
            if "word/document.xml" not in z.namelist():
                return None, "DOCX 缺少正文内容"
            info = z.getinfo("word/document.xml")
            if info.file_size > DOCX_MAX_XML_BYTES:
                return None, "DOCX 正文体积过大，已跳过"
            with z.open(info) as fh:
                xml_content = fh.read(DOCX_MAX_XML_BYTES + 1)
        if len(xml_content) > DOCX_MAX_XML_BYTES:
            return None, "DOCX 正文体积过大，已跳过"
        raw_upper = xml_content.upper()
        if b"<!DOCTYPE" in raw_upper or b"<!ENTITY" in raw_upper:
            return None, "DOCX 含有不允许的 XML 实体声明，已拒绝解析"
        root = ET.fromstring(xml_content)
        ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
        lines: list[str] = []
        used = 0
        truncated = False

        def _add_line(line: str) -> None:
            nonlocal used, truncated
            if truncated or not line:
                return
            left = limit - used
            if left <= 0:
                truncated = True
                return
            if len(line) > left:
                lines.append(line[:left])
                used = limit
                truncated = True
                return
            lines.append(line)
            used += len(line) + 1
            if used >= limit:
                truncated = True

        body = root.find("w:body", ns)
        nodes = list(body) if body is not None else root.findall(".//w:p", ns)
        for node in nodes:
            if truncated:
                break
            tag = node.tag.rsplit("}", 1)[-1]
            if tag == "p":
                line = "".join(
                    (t.text or "") for t in node.findall(".//w:t", ns)
                ).strip()
                _add_line(line)
            elif tag == "tbl":
                for tr in node.findall(".//w:tr", ns):
                    if truncated:
                        break
                    cells: list[str] = []
                    for tc in tr.findall("w:tc", ns):
                        cell = "".join(
                            (t.text or "") for t in tc.findall(".//w:t", ns)
                        ).strip()
                        cells.append(cell)
                    while cells and not cells[-1]:
                        cells.pop()
                    if any(cells):
                        _add_line(" | ".join(cells))
        text = "\n".join(lines).strip()
        if not text:
            return None, "DOCX 未提取到文本内容"
        if truncated:
            text += "\n…（内容过长，已截断）"
        return text, ""
    except Exception as e:
        return None, f"DOCX 解析失败: {type(e).__name__}"


def extract_ref_content(
    token: str,
    *,
    budget_chars: int = 100_000,
    image_max_bytes: int = INLINE_IMAGE_MAX_BYTES,
) -> dict:
    """按引用凭证提取可送入 LLM 的文件内容。

    返回 ``{token, name, size, suffix, kind, text, images, note}``：
    - ``text``：提取文本（受 budget_chars 约束，截断处带说明）
    - ``images``：图片 data URL 列表（≤ image_max_bytes 才内联）
    - ``note``：无法提取 / 未内联的原因（成功为空串）
    """
    budget = max(0, int(budget_chars))
    rec = None
    try:
        if looks_like_file_id(str(token)):
            rec = get(str(token))
    except Exception:
        rec = None
    path = resolve_ref(str(token))
    out: dict = {
        "token": str(token),
        "name": (rec or {}).get("name") or (path.name if path else str(token)),
        "size": (rec or {}).get("size") or 0,
        "suffix": "",
        "kind": "unavailable",
        "text": None,
        "images": [],
        "note": "",
    }
    if path is None:
        out["note"] = "引用文件不可用（可能已删除或无权限）"
        return out
    try:
        if path.is_dir():
            out["kind"] = "dataset-dir"
            out["name"] = path.name
            out["note"] = "数据集目录，未内联文件内容"
            return out
        if not path.is_file():
            out["note"] = "引用文件不可用（可能已删除或无权限）"
            return out
        size = path.stat().st_size
        suffix = path.suffix.lower()
        out.update({"size": size, "suffix": suffix})

        if suffix in _IMAGE_EXTS:
            out["kind"] = "image"
            data_url = _image_data_url(path, max_bytes=image_max_bytes)
            if data_url:
                out["images"] = [data_url]
            else:
                out["note"] = (
                    f"图片较大（{size // 1024}KB），超过 "
                    f"{max(1, image_max_bytes // (1024 * 1024))}MB 上限，未发送给模型"
                )
            return out

        if budget <= 0:
            out["kind"] = "skipped"
            out["note"] = "总内容预算已用尽，未展开"
            return out

        if suffix in _TEXT_PREVIEW_EXTS:
            out["kind"] = "text"
            text = read_text_preview(str(token))
            if text is None:
                out["note"] = "文件内容读取失败"
            else:
                out["text"] = _clip_content(text, budget)
            return out

        if suffix in _EXCEL_EXTS:
            out["kind"] = "excel"
            text, note = _excel_extract(path)
            if text is None:
                out["note"] = note or "Excel 内容提取失败"
            else:
                out["text"] = _clip_content(text, budget)
            return out

        if suffix == ".pdf":
            out["kind"] = "pdf"
            text, note = _pdf_extract(path, budget)
            if text is None:
                out["note"] = note or "PDF 内容提取失败"
            else:
                out["text"] = text
            return out

        if suffix == ".docx":
            out["kind"] = "docx"
            text, note = _docx_extract(path)
            if text is None:
                out["note"] = note or "DOCX 内容提取失败"
            else:
                out["text"] = _clip_content(text, budget)
            return out

        out["kind"] = "other"
        if suffix == ".xls":
            out["note"] = "旧版 .xls 暂不支持，请另存为 .xlsx 后重试"
        elif suffix == ".doc":
            out["note"] = "旧版 .doc 暂不支持，请另存为 .docx 后重试"
        else:
            out["note"] = f"暂不支持提取 {suffix or '该'} 格式的正文内容"
        return out
    except Exception as e:
        out["note"] = f"内容提取失败: {type(e).__name__}"
        return out
