"""引用文件内容提取测试（core.user_files.extract_ref_content）

覆盖：文本、Excel（sheet/表头/样例）、PDF（文本层与扫描件）、DOCX
（段落/表格）、图片 data URL 与大小上限、缺失/旧格式/损坏降级、字符预算截断。
"""

from __future__ import annotations

import base64
import zipfile
from pathlib import Path

import pytest

from core import user_files, user_paths

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    root = tmp_path / "SB-USER"
    for uid in ("0", "1000"):
        (root / uid).mkdir(parents=True)
    monkeypatch.setattr(user_paths, "USER_HOME_ROOT", root)
    monkeypatch.delenv("SOTABAND_USER_ID", raising=False)
    user_files._pool.reset()
    yield
    user_files._pool.reset()


def _upload_path(name: str) -> Path:
    d = user_paths.user_home() / "uploads"
    d.mkdir(parents=True, exist_ok=True)
    return d / name


def _write_xlsx(path: Path) -> None:
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "指标表"
    ws.append(["指标", "权重"])
    ws.append(["质检得分", 0.4])
    ws.append(["交付准时率", 0.6])
    ws2 = wb.create_sheet("说明")
    ws2.append(["备注", "测试"])
    wb.save(path)


def _write_pdf(path: Path, text: str | None) -> None:
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    writer = PdfWriter()
    page = writer.add_blank_page(width=200, height=200)
    if text is not None:
        font = DictionaryObject({
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        })
        font_ref = writer._add_object(font)
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref}),
        })
        content = DecodedStreamObject()
        content.set_data(f"BT /F1 12 Tf 10 70 Td ({text}) Tj ET".encode())
        page[NameObject("/Contents")] = writer._add_object(content)
    with open(path, "wb") as f:
        writer.write(f)


def _write_docx(path: Path, xml: str | None = None) -> None:
    if xml is None:
        xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            "<w:body>"
            "<w:p><w:r><w:t>需求说明</w:t></w:r></w:p>"
            "<w:tbl><w:tr>"
            '<w:tc><w:p><w:r><w:t>字段</w:t></w:r></w:p></w:tc>'
            '<w:tc><w:p><w:r><w:t>类型</w:t></w:r></w:p></w:tc>'
            "</w:tr></w:tbl>"
            "</w:body></w:document>"
        )
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("word/document.xml", xml)


def test_extract_text_file_content():
    p = _upload_path("notes.md")
    p.write_text("# 需求\n需要读取实验数据并汇总", encoding="utf-8")
    rec = user_files.register(p)
    info = user_files.extract_ref_content(rec["file_id"])
    assert info["kind"] == "text"
    assert info["token"] == rec["file_id"]
    assert info["name"] == "notes.md"
    assert "需要读取实验数据并汇总" in info["text"]
    assert info["note"] == ""


def test_extract_xlsx_sheets_and_sample_rows():
    p = _upload_path("bench.xlsx")
    _write_xlsx(p)
    rec = user_files.register(p)
    info = user_files.extract_ref_content(rec["file_id"])
    assert info["kind"] == "excel"
    text = info["text"]
    assert "工作表: 指标表" in text
    assert "指标 | 权重" in text
    assert "质检得分 | 0.4" in text
    assert "工作表: 说明" in text
    assert info["note"] == ""


def test_extract_pdf_text_and_scanned_note():
    p = _upload_path("ref.pdf")
    _write_pdf(p, "hello ref pdf")
    rec = user_files.register(p)
    info = user_files.extract_ref_content(rec["file_id"])
    assert info["kind"] == "pdf"
    assert "[第 1 页]" in info["text"]
    assert "hello ref pdf" in info["text"]

    blank = _upload_path("scan.pdf")
    _write_pdf(blank, None)
    rec2 = user_files.register(blank)
    info2 = user_files.extract_ref_content(rec2["file_id"])
    assert info2["text"] is None
    assert "扫描型 PDF" in info2["note"]


def test_extract_docx_paragraphs_and_tables():
    p = _upload_path("req.docx")
    _write_docx(p)
    rec = user_files.register(p)
    info = user_files.extract_ref_content(rec["file_id"])
    assert info["kind"] == "docx"
    assert "需求说明" in info["text"]
    assert "字段 | 类型" in info["text"]


def test_docx_rejects_oversized_xml(monkeypatch):
    p = _upload_path("big.docx")
    _write_docx(p)
    rec = user_files.register(p)
    monkeypatch.setattr(user_files, "DOCX_MAX_XML_BYTES", 64)
    info = user_files.extract_ref_content(rec["file_id"])
    assert info["text"] is None
    assert "体积过大" in info["note"]


def test_docx_rejects_entity_declaration():
    xml = (
        '<?xml version="1.0"?>'
        '<!DOCTYPE foo [<!ENTITY xxe "boom">]>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body><w:p><w:r><w:t>&xxe;</w:t></w:r></w:p></w:body></w:document>"
    )
    p = _upload_path("entity.docx")
    _write_docx(p, xml=xml)
    rec = user_files.register(p)
    info = user_files.extract_ref_content(rec["file_id"])
    assert info["text"] is None
    assert "实体声明" in info["note"]


def test_docx_text_limit_truncates():
    p = _upload_path("long.docx")
    _write_docx(p)
    text, note = user_files._docx_extract(p, limit=2)
    assert note == ""
    assert "已截断" in text


def test_extract_image_data_url_and_size_limit():
    p = _upload_path("shot.png")
    p.write_bytes(b"\x89PNG\r\n\x1a\n" + b"x" * 32)
    rec = user_files.register(p)
    info = user_files.extract_ref_content(rec["file_id"])
    assert info["kind"] == "image"
    assert info["text"] is None
    assert len(info["images"]) == 1
    assert info["images"][0].startswith("data:image/png;base64,")
    decoded = base64.b64decode(info["images"][0].split(",", 1)[1])
    assert decoded.startswith(b"\x89PNG")

    too_big = user_files.extract_ref_content(rec["file_id"], image_max_bytes=4)
    assert too_big["images"] == []
    assert "图片较大" in too_big["note"]


def test_extract_missing_and_unsupported_formats():
    missing = user_files.extract_ref_content("f_000000000000")
    assert missing["text"] is None
    assert "不可用" in missing["note"]

    xls = _upload_path("old.xls")
    xls.write_bytes(b"xls")
    rec = user_files.register(xls)
    info = user_files.extract_ref_content(rec["file_id"])
    assert info["text"] is None and ".xlsx" in info["note"]

    blob = _upload_path("data.bin")
    blob.write_bytes(b"\x00\x01\x02")
    rec2 = user_files.register(blob)
    info2 = user_files.extract_ref_content(rec2["file_id"])
    assert info2["text"] is None and "暂不支持" in info2["note"]


def test_extract_budget_truncation():
    p = _upload_path("big.txt")
    p.write_text("A" * 1000, encoding="utf-8")
    rec = user_files.register(p)
    info = user_files.extract_ref_content(rec["file_id"], budget_chars=20)
    assert info["text"].startswith("A" * 20)
    assert "已截断" in info["text"]
    skipped = user_files.extract_ref_content(rec["file_id"], budget_chars=0)
    assert skipped["text"] is None
    assert "预算" in skipped["note"]


def test_extract_corrupted_xlsx_degrades():
    p = _upload_path("broken.xlsx")
    p.write_bytes(b"not a real xlsx")
    rec = user_files.register(p)
    info = user_files.extract_ref_content(rec["file_id"])
    assert info["text"] is None
    assert "Excel" in info["note"]
