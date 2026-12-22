"""OCR Provider 协议与选型：内置 rapidocr，未知值回退，自定义 Provider 可注册。"""
from __future__ import annotations

from backend.config import settings
from backend.services import ocr
from backend.services.ocr import OcrResult, OCRProvider, RapidOCRProvider


def test_rapidocr_provider_satisfies_protocol():
    p = RapidOCRProvider()
    assert isinstance(p, OCRProvider)
    assert p.name == "rapidocr"
    assert callable(p.recognize)


def test_get_provider_default_and_singleton(monkeypatch):
    monkeypatch.setattr(settings, "OCR_PROVIDER", "rapidocr")
    ocr.reset_provider()
    try:
        p1 = ocr.get_provider()
        p2 = ocr.get_provider()
        assert isinstance(p1, RapidOCRProvider)
        assert p1 is p2
    finally:
        ocr.reset_provider()


def test_unknown_provider_falls_back_to_rapidocr(monkeypatch):
    monkeypatch.setattr(settings, "OCR_PROVIDER", "no-such-engine")
    ocr.reset_provider()
    try:
        p = ocr.get_provider()
        assert isinstance(p, RapidOCRProvider)
    finally:
        ocr.reset_provider()


def test_custom_provider_registration_and_recognize_delegation(monkeypatch):
    class FakeProvider:
        name = "fake"

        def __init__(self):
            self.calls = 0

        def recognize(self, image_bytes: bytes) -> OcrResult:
            self.calls += 1
            return OcrResult(text=f"fake:{len(image_bytes)}")

    monkeypatch.setitem(ocr._PROVIDERS, "fake", FakeProvider)
    monkeypatch.setattr(settings, "OCR_PROVIDER", "fake")
    ocr.reset_provider()
    try:
        p = ocr.get_provider()
        assert isinstance(p, FakeProvider)
        res = ocr.recognize(b"12345")
        assert res.text == "fake:5"
        assert p.calls == 1
        # 缓存路径：同一个文件第二次不再调用 provider
        ocr._cache.clear()
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "a.png"
            f.write_bytes(b"12345")
            assert ocr.ocr_image(f) == "fake:5"
            assert ocr.ocr_image(f) == "fake:5"
        assert p.calls == 2
    finally:
        ocr._cache.clear()
        ocr.reset_provider()