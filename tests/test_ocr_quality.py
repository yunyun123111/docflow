"""OCR 质量：保留框与置信度、阅读顺序重排、噪声过滤、DPI、告警落地与上界面。

不依赖真实 OCR 引擎：用合成检测框/假引擎验证排序与过滤逻辑，
用打桩验证解析器告警链路（conftest 默认关 OCR）。
"""
from __future__ import annotations

from pathlib import Path

from backend.services import ocr


def _box(x, y, w=80, h=12):
    return [[x, y], [x + w, y], [x + w, y + h], [x, y + h]]


def _line(text, x, y, score=0.9):
    return ocr.OcrLine(text=text, score=score, box=_box(x, y))


# ---------------- 阅读顺序 ----------------

def test_sort_lines_fixes_column_major_detection():
    """检测按列返回（左栏整列再右栏整列）时，重排要回到逐行阅读顺序。"""
    lines = [_line("合同编号：", 0, 0), _line("金额：", 0, 40),
             _line("HSYCXS-1", 200, 0), _line("350000", 200, 40)]
    out = ocr.sort_lines(lines)
    assert [l.text for l in out] == ["合同编号：", "HSYCXS-1", "金额：", "350000"]


def test_sort_lines_keeps_row_order_when_already_row_major():
    lines = [_line("a", 0, 0), _line("b", 200, 0), _line("c", 0, 40)]
    assert [l.text for l in ocr.sort_lines(lines)] == ["a", "b", "c"]


def test_sort_lines_empty():
    assert ocr.sort_lines([]) == []


# ---------------- 过滤与质量 ----------------

def _fake_engine(result):
    return lambda img: (result, None)


def test_recognize_filters_noise_and_reports_quality(monkeypatch):
    import numpy as np

    result = [
        [_box(0, 0), "合同编号：HSYCXS-1", 0.95],
        [_box(0, 40), "金额：350000", 0.9],
        [_box(0, 80), "噪声", 0.1],
    ]
    monkeypatch.setattr(ocr, "_get_engine", lambda: _fake_engine(result))
    # 造一张真实可解码的图，走完整 recognize 路径
    import cv2

    img = np.zeros((120, 300, 3), dtype=np.uint8)
    ok, buf = cv2.imencode(".png", img)
    assert ok
    res = ocr.recognize(buf.tobytes())
    assert "噪声" not in res.text
    assert res.quality["kept"] == 2 and res.quality["lines"] == 3
    assert res.quality["avg_score"] == 0.925
    q = ocr.take_quality()
    assert q and q["kept"] == 2
    assert ocr.take_quality() is None      # 取走即清空，不串到下一页


def test_recognize_degrades_without_engine(monkeypatch):
    monkeypatch.setattr(ocr, "_get_engine", lambda: None)
    res = ocr.recognize(b"whatever")
    assert res.text == "" and res.quality == {}


# ---------------- DPI ----------------

def test_ocr_page_image_uses_configured_dpi(monkeypatch):
    from backend.config import settings
    from backend.services import parser

    captured = {}

    class FakePixmap:
        def tobytes(self, fmt):
            return b"png"

    class FakePage:
        def get_pixmap(self, matrix=None):
            captured["matrix"] = matrix
            return FakePixmap()

    monkeypatch.setattr(settings, "OCR_DPI", 300)
    monkeypatch.setattr(ocr, "ocr_pixmap", lambda pix: "text")
    assert parser.ocr_page_image(FakePage()) == "text"
    assert abs(captured["matrix"].a - 300 / 72) < 1e-6


# ---------------- 告警链路 ----------------

def _wait(client, job_id, timeout=20):
    import time

    for _ in range(timeout * 10):
        j = client.get(f"/api/processing/jobs/{job_id}").json()
        if j["status"] != "running":
            return j
        time.sleep(0.1)
    raise AssertionError("任务超时")


def test_low_quality_and_truncation_warnings_persist_and_surface(client, db, tmp_base, monkeypatch):
    import pymupdf

    from backend.config import settings
    from backend.models import Document
    from backend.services import parser

    pdf = Path(tmp_base) / "lowq.pdf"
    with pymupdf.open() as d:
        for _ in range(3):
            d.new_page()
        d.save(pdf)

    monkeypatch.setattr(settings, "OCR_ENABLED", True)
    monkeypatch.setattr(settings, "OCR_MAX_PAGES", 1)
    monkeypatch.setattr(parser, "ocr_page_image", lambda page: "扫描文本")
    monkeypatch.setattr(ocr, "take_quality", lambda: {"avg_score": 0.4, "kept": 1, "lines": 1})

    src = settings.inbox_root / "lowq.pdf"
    src.write_bytes(pdf.read_bytes())
    # OCR engine/quality monkeypatches live in this process; the persistent queue
    # intentionally runs recognition in a child process, so exercise this parser
    # warning chain directly while queue behavior is covered by queue tests.
    from backend.services.pipeline import pipeline
    pipeline.process_file(db, src)
    db.expire_all()
    doc = db.query(Document).filter(Document.original_filename == "lowq.pdf").first()
    assert doc is not None
    assert any("上限" in w for w in doc.parse_warnings), doc.parse_warnings
    assert any("置信度" in w for w in doc.parse_warnings), doc.parse_warnings

    body = client.get(f"/api/documents/{doc.id}").json()
    assert body["parse_warnings"] == doc.parse_warnings


def test_clean_parse_has_no_warnings(client, db, tmp_base):
    from backend.config import settings
    from backend.models import Document

    (settings.inbox_root / "clean.txt").write_text(
        "销售合同\n合同编号：XS-1\n签订日期：2026-03-05\n", encoding="utf-8")
    _wait(client, client.post("/api/processing/jobs",
                              json={"source_dir": str(settings.inbox_root), "recursive": True}).json()["id"])
    db.expire_all()
    doc = db.query(Document).filter(Document.original_filename == "clean.txt").first()
    assert doc.parse_warnings == []


# ---------------- Word ----------------

def test_docx_header_footer_are_read(tmp_base):
    import docx

    from backend.services.parser import parse_file

    p = Path(tmp_base) / "header.docx"
    d = docx.Document()
    d.sections[0].header.paragraphs[0].text = "合同编号：HT-HEADER-1"
    d.add_paragraph("正文内容")
    d.save(p)
    res = parse_file(p)
    assert "HT-HEADER-1" in res.text


def test_legacy_doc_gives_actionable_error(tmp_base):
    from backend.services.parser import parse_file

    p = Path(tmp_base) / "old.doc"
    p.write_bytes(b"\xd0\xcf\x11\xe0fake")
    try:
        parse_file(p)
        raise AssertionError("应当报错")
    except ValueError as e:
        assert ".docx" in str(e)


# ---------------- 扫描页静默空文本必须告警 ----------------

def _scanned_pdf(path):
    import pymupdf

    with pymupdf.open() as d:
        pg = d.new_page()
        pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 200, 200))
        pix.clear_with(128)
        pg.insert_image(pymupdf.Rect(0, 0, 200, 200), pixmap=pix)
        d.save(path)


def test_scanned_page_with_ocr_off_warns_instead_of_silent_empty(tmp_base, monkeypatch):
    from backend.config import settings
    from backend.services.parser import parse_file

    p = Path(tmp_base) / "scan_off.pdf"
    _scanned_pdf(p)
    monkeypatch.setattr(settings, "OCR_ENABLED", False)
    res = parse_file(p)
    assert res.text.strip() == ""
    assert any("OCR 未启用" in w for w in res.warnings), res.warnings


def test_scanned_page_with_broken_engine_warns(tmp_base, monkeypatch):
    from backend.config import settings
    from backend.services.parser import parse_file

    p = Path(tmp_base) / "scan_broken.pdf"
    _scanned_pdf(p)
    monkeypatch.setattr(settings, "OCR_ENABLED", True)
    monkeypatch.setattr(ocr, "_get_engine", lambda: None)
    res = parse_file(p)
    assert res.text.strip() == ""
    assert any("引擎" in w for w in res.warnings), res.warnings
