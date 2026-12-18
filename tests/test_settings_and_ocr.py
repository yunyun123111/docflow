"""设置项贯通与 OCR 页数上限/缓存指纹回归测试。"""
from __future__ import annotations

import os
from pathlib import Path

from backend.config import BASE_DIR, settings


def test_settings_max_upload_and_ocr_max_pages_roundtrip(client, tmp_path, monkeypatch):
    from backend import config

    monkeypatch.setattr(config, "BASE_DIR", tmp_path)
    monkeypatch.setattr(settings, "MAX_UPLOAD_MB", settings.MAX_UPLOAD_MB)
    monkeypatch.setattr(settings, "OCR_MAX_PAGES", settings.OCR_MAX_PAGES)
    r = client.put("/api/settings", json={"max_upload_mb": 42, "ocr_max_pages": 7})
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["max_upload_mb"] == 42
    assert data["ocr_max_pages"] == 7
    got = client.get("/api/settings").json()
    assert got["max_upload_mb"] == 42
    assert got["ocr_max_pages"] == 7


def test_pdf_ocr_respects_ocr_max_pages(tmp_base, monkeypatch):
    import pymupdf
    from backend.services import parser

    pdf_path = Path(tmp_base) / "scan_3pages.pdf"
    doc = pymupdf.open()
    for _ in range(3):
        doc.new_page()
    doc.save(str(pdf_path))
    doc.close()

    calls: list[int] = []
    monkeypatch.setattr(settings, "OCR_ENABLED", True)
    monkeypatch.setattr(settings, "OCR_MAX_PAGES", 1)
    monkeypatch.setattr(parser, "ocr_page_image", lambda page: (calls.append(1) or "扫描文本"))

    res = parser.parse_file(pdf_path)
    assert len(calls) == 1
    assert any("上限" in w for w in res.warnings)


def test_ocr_image_cache_invalidates_on_file_change(tmp_base, monkeypatch):
    from backend.services import ocr

    img = Path(tmp_base) / "sample_ocr.png"
    img.write_bytes(b"v1-bytes")

    calls = 0

    def fake_run(data: bytes) -> str:
        nonlocal calls
        calls += 1
        return f"text-{calls}-{data.decode('ascii', 'ignore')}"

    monkeypatch.setattr(ocr, "_run", fake_run)
    with ocr._cache_lock:
        ocr._cache.clear()

    assert ocr.ocr_image(img) == "text-1-v1-bytes"
    assert ocr.ocr_image(img) == "text-1-v1-bytes"
    assert calls == 1

    img.write_bytes(b"v2-bytes-longer")
    st = img.stat()
    os.utime(img, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    assert ocr.ocr_image(img) == "text-2-v2-bytes-longer"
    assert calls == 2
