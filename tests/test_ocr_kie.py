"""视觉 KIE 兜底：触发条件、vision_extract 解析、静默降级、识别链路落字段。"""
from __future__ import annotations

from types import SimpleNamespace

from backend.config import settings
from backend.models import Document, DocumentField, STATUS_PENDING
from backend.services import ai, ocr_kie
from backend.services.parser import ParseResult


def _enable_kie(monkeypatch, *, ai_on: bool = True):
    monkeypatch.setattr(settings, "OCR_KIE_ENABLED", True)
    monkeypatch.setattr(settings, "OCR_ENABLED", True)
    monkeypatch.setattr(settings, "AI_ENABLED", ai_on)
    monkeypatch.setattr(settings, "AI_BASE_URL", "https://ai.example.com/v1" if ai_on else "")
    monkeypatch.setattr(settings, "AI_MODEL", "vision-test" if ai_on else "")
    monkeypatch.setattr(settings, "OCR_KIE_MIN_SCORE", 0.7)
    monkeypatch.setattr(settings, "OCR_WARN_SCORE", 0.6)
    monkeypatch.setattr(settings, "AI_MAX_RETRIES", 0)


def test_kie_needed_disabled_and_ai_off(monkeypatch):
    monkeypatch.setattr(settings, "OCR_KIE_ENABLED", False)
    parsed = SimpleNamespace(ocr_used=True, quality={"avg_score": 0.2})
    assert ocr_kie.kie_needed(parsed, {}) == (False, "disabled")

    _enable_kie(monkeypatch, ai_on=False)
    assert ocr_kie.kie_needed(parsed, {}) == (False, "ai_disabled")

    # 非 OCR 文本（纯文字 PDF / Word）不触发
    _enable_kie(monkeypatch)
    plain = SimpleNamespace(ocr_used=False, quality=None)
    assert ocr_kie.kie_needed(plain, {})[0] is False


def test_kie_needed_by_quality_and_weak_fields(monkeypatch):
    _enable_kie(monkeypatch)
    good_values = {"合同编号": ("XS-2026-0001", 0.95), "金额": ("100000", 0.92)}
    # OCR 均分低于告警线 → 触发
    low_q = SimpleNamespace(ocr_used=True, quality={"avg_score": 0.41})
    assert ocr_kie.kie_needed(low_q, good_values) == (True, "low_quality")
    # 质量正常且关键字段都有把握 → 不触发
    ok_q = SimpleNamespace(ocr_used=True, quality={"avg_score": 0.88})
    assert ocr_kie.kie_needed(ok_q, good_values) == (False, "ok")
    # 合同编号缺失 → 触发 weak
    need, reason = ocr_kie.kie_needed(ok_q, {"金额": ("100000", 0.92)})
    assert need and reason.startswith("weak:") and "合同编号" in reason
    # 金额置信度低于阈值 → 触发
    low_conf = {"合同编号": ("XS-2026-0001", 0.95), "金额": ("100000", 0.4)}
    need2, reason2 = ocr_kie.kie_needed(ok_q, low_conf)
    assert need2 and "金额" in reason2


def test_vision_extract_parses_and_caps_confidence(monkeypatch):
    _enable_kie(monkeypatch)
    reply = '好的，结果如下：{"fields": {"合同编号": "KIE-2026-001", "金额": "¥1,234.50", "日期": "2026-09-01", "对方单位": "客户甲公司", "未知字段": "x"}, "confidence": 0.97}'
    monkeypatch.setattr(ai, "_chat_messages", lambda messages, max_tokens=0: reply)
    out = ai.vision_extract(b"\xff\xd8\xff\xe0fakejpeg", "prompt", ocr_kie.KIE_SCHEMA)
    assert out is not None
    assert out["confidence"] == 0.9  # 封顶 0.9
    assert out["fields"]["合同编号"] == "KIE-2026-001"
    assert out["fields"]["金额"] == 1234.5
    assert "未知字段" not in out["fields"]
    # 空字段不写入
    reply2 = '{"fields": {"合同编号": "", "金额": "", "日期": ""}}'
    monkeypatch.setattr(ai, "_chat_messages", lambda messages, max_tokens=0: reply2)
    assert ai.vision_extract(b"\xff\xd8\xff\xe0x", "prompt", ocr_kie.KIE_SCHEMA) is None


def test_vision_extract_disabled_and_bad_json(monkeypatch):
    monkeypatch.setattr(settings, "AI_ENABLED", False)
    assert ai.vision_extract(b"img", "prompt", ocr_kie.KIE_SCHEMA) is None

    _enable_kie(monkeypatch)
    monkeypatch.setattr(ai, "_chat_messages", lambda messages, max_tokens=0: "我不知道，图片看不清")
    assert ai.vision_extract(b"img", "prompt", ocr_kie.KIE_SCHEMA) is None
    # 图片过大直接跳过
    assert ai.vision_extract(b"0" * (15 * 1024 * 1024 + 1), "prompt", ocr_kie.KIE_SCHEMA) is None


def test_run_kie_graceful_when_extract_fails(monkeypatch):
    _enable_kie(monkeypatch)
    parsed = SimpleNamespace(ocr_used=True, quality={"avg_score": 0.3})
    monkeypatch.setattr(ocr_kie, "first_page_image_bytes", lambda path, ft: b"\xff\xd8\xff\xe0img")
    monkeypatch.setattr(ai, "vision_extract", lambda *a, **k: None)
    out = ocr_kie.run_kie("x.txt", "image", parsed, {})
    assert out is not None and out["ok"] is False and out["fields"] == {}
    # 未触发时返回 None，不碰图片/模型
    ok_parsed = SimpleNamespace(ocr_used=True, quality={"avg_score": 0.9})
    assert ocr_kie.run_kie("x.txt", "image", ok_parsed, {"合同编号": ("A", 0.9), "金额": ("1", 0.9)}) is None


def test_pipeline_recognize_applies_kie_fields(db, monkeypatch):
    import backend.services.pipeline as pipeline_module
    from backend.services.classifier import Classification
    from backend.services.pipeline import pipeline

    _enable_kie(monkeypatch)
    p = settings.inbox_root / "KIE扫描件_真实.jpg"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"\xff\xd8\xff\xe0dummy")
    doc = Document(original_filename="KIE扫描件_真实.jpg", current_filename="KIE扫描件_真实.jpg",
                   original_path=str(p), current_path=str(p), file_type="image", file_size=9,
                   status=STATUS_PENDING)
    db.add(doc)
    db.commit()
    db.refresh(doc)
    parsed = ParseResult(text="合同\n合同编号：\n合同金额：100000元\n签订日期：2026-09-01",
                         pages=1, ocr_used=True, needs_review=True,
                         warnings=["图片 OCR 识别质量差，请核对字段"],
                         quality={"avg_score": 0.35, "pages": 1, "min_score": 0.2})
    monkeypatch.setattr(pipeline_module, "parse_file", lambda _p: parsed)
    monkeypatch.setattr(pipeline_module, "classify", lambda *a, **k: Classification(
        document_type="销售合同", category_id=None, category_path="合同/销售合同", confidence=0.4, detail={}))
    calls = []

    def fake_extract(image_bytes, prompt, schema=None, max_tokens=0):
        calls.append(len(image_bytes))
        return {"fields": {"合同编号": "KIE-2026-001", "对方单位": "KIE客户有限公司",
                           "金额": 999999, "日期": "2026-09-02"}, "confidence": 0.9}

    monkeypatch.setattr(ai, "vision_extract", fake_extract)
    pipeline.recognize(db, db.get(Document, doc.id))
    db.expire_all()
    assert calls == [9]
    fields = {f.name: f for f in db.query(DocumentField).filter(DocumentField.document_id == doc.id).all()}
    # 缺失的合同编号 / 对方单位 / 日期由 KIE 补上，置信度 0.9
    assert fields["合同编号"].value == "KIE-2026-001" and fields["合同编号"].source == "kie"
    assert abs(fields["合同编号"].confidence - 0.9) < 1e-6
    assert fields["对方单位"].value == "KIE客户有限公司" and fields["对方单位"].source == "kie"
    # 规则已高置信度抽到的日期/金额不被 KIE 覆盖
    assert fields["日期"].value == "2026-09-01" and fields["日期"].source != "kie"
    assert float(fields["金额"].value.replace(",", "")) == 100000 and fields["金额"].source != "kie"
    fresh = db.get(Document, doc.id)
    kie_detail = fresh.confidence_detail["kie"]
    assert kie_detail["triggered"] is True and kie_detail["ok"] is True
    assert set(kie_detail["applied"]) == {"合同编号", "对方单位"}