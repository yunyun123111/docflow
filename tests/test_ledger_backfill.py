"""识别期台账补字段：合同/协议识别时用最新启用台账校正关键字段。"""
from __future__ import annotations

from pathlib import Path

from backend.config import settings
from backend.models import Company, Document, DocumentField, Ledger, LedgerRow, STATUS_PENDING
from backend.services import reconciliation as svc
from backend.services.classifier import Classification
from backend.services.parser import ParseResult


def _make_ledger(db, contracts: list[dict], *, enabled: bool = True) -> Ledger:
    ledger = Ledger(name="补字段台账", path=str(settings.ledger_root / "补字段台账.xlsx"),
                    enabled=enabled, is_current=enabled, sheet_map={})
    db.add(ledger)
    db.flush()
    for c in contracts:
        db.add(LedgerRow(ledger_id=ledger.id, contract_no=c.get("contract_no", ""),
                         customer=c.get("customer", ""), amount=c.get("amount"),
                         sign_date=c.get("sign_date", ""), features=c.get("features") or {}))
    db.commit()
    return ledger


def _std_row() -> dict:
    return {"contract_no": "XS-2026-1000", "customer": "客户一有限公司", "amount": 100000.0,
            "sign_date": "2026-03-05", "features": {"goods": "铁矿粉", "quantity": "5000", "quantity_unit": "吨"}}


def test_wrong_contract_no_fixed_by_customer_amount(db):
    _make_ledger(db, [_std_row()])
    hit = svc.match_ledger_for_doc(db, {"合同编号": "XS-2026-9999", "对方单位": "客户一有限公司", "金额": "100000.00"}, "销售合同")
    assert hit is not None and hit["method"] == "customer_amount"
    assert hit["fields"]["合同编号"] == "XS-2026-1000"
    overrides = svc.ledger_overrides(hit, {"合同编号": "XS-2026-9999", "对方单位": "客户一有限公司",
                                           "金额": "100000.00", "日期": "2026-03-05"})
    names = [o["name"] for o in overrides]
    assert names == ["合同编号"]
    assert overrides[0]["value"] == "XS-2026-1000"
    assert overrides[0]["evidence"]["source"] == "ledger"
    assert overrides[0]["evidence"]["ocr_value"] == "XS-2026-9999"
    assert overrides[0]["evidence"]["row_id"] == hit["row_id"]


def test_customer_goods_quantity_match(db):
    _make_ledger(db, [_std_row()])
    hit = svc.match_ledger_for_doc(db, {"合同编号": "WRONG", "对方单位": "客户一", "货名": "铁矿粉",
                                        "数量": "5000", "数量单位": "吨"}, "合同")
    assert hit is not None and hit["method"] == "customer_goods_qty" and hit["score"] == 0.9


def test_settlement_doc_type_does_not_trigger(db):
    _make_ledger(db, [_std_row()])
    values = {"合同编号": "XS-2026-9999", "对方单位": "客户一有限公司", "金额": "100000.00"}
    assert svc.match_ledger_for_doc(db, values, "结算单") is None
    assert svc.match_ledger_for_doc(db, values, "发票") is None
    assert svc.match_ledger_for_doc(db, values, "采购协议") is not None


def test_company_alias_normalization(db):
    db.add(Company(standard_name="客户一有限公司", normalized_name="客户一有限公司", aliases="客户一,客户壹"))
    db.commit()
    _make_ledger(db, [_std_row()])
    hit = svc.match_ledger_for_doc(db, {"对方单位": "客户壹", "金额": "100000"}, "合同")
    assert hit is not None and hit["contract_no"] == "XS-2026-1000"


def test_no_ledger_or_disabled_or_no_match_returns_none(db):
    values = {"合同编号": "XS-2026-1000"}
    assert svc.match_ledger_for_doc(db, values, "合同") is None
    _make_ledger(db, [_std_row()], enabled=False)
    assert svc.match_ledger_for_doc(db, values, "合同") is None
    _make_ledger(db, [{**_std_row(), "contract_no": "OTHER-001", "customer": "别的公司", "amount": 1}])
    assert svc.match_ledger_for_doc(db, {"合同编号": "XS-2026-9999", "对方单位": "无关系公司", "金额": "12"}, "合同") is None


def test_amount_zero_and_empty_boundaries(db):
    _make_ledger(db, [{"contract_no": "HT-ZERO", "customer": "零元公司", "amount": 0.0, "sign_date": ""}])
    hit = svc.match_ledger_for_doc(db, {"合同编号": "HT-ZERO"}, "合同")
    assert hit is not None
    assert hit["fields"]["金额"] == "0.00"
    assert "日期" not in hit["fields"]  # 台账空值不补
    # OCR 有值且一致（0 与 0.00）→ 不覆盖
    assert svc.ledger_overrides(hit, {"合同编号": "HT-ZERO", "对方单位": "零元公司", "金额": "0"}) == []
    # OCR 空 → 补 0.00
    ovs = svc.ledger_overrides(hit, {"合同编号": "HT-ZERO", "对方单位": "零元公司"})
    assert [o["name"] for o in ovs] == ["金额"]
    assert ovs[0]["value"] == "0.00" and ovs[0]["evidence"]["ocr_value"] == ""


def _prepare_pipeline_doc(db, name: str = "待校正合同.txt") -> Document:
    p = settings.inbox_root / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("dummy", encoding="utf8")
    doc = Document(original_filename=name, current_filename=name, original_path=str(p),
                   current_path=str(p), file_type="txt", file_size=5, status=STATUS_PENDING)
    db.add(doc)
    db.commit()
    db.refresh(doc)
    return doc


def _patch_pipeline(monkeypatch, doc_type: str = "销售合同"):
    import backend.services.pipeline as pipeline_module

    text = "销售合同\n合同编号：XS-2026-9999\n客户名称：客户一有限公司\n合同金额：100000元\n签订日期：2026-03-05"
    monkeypatch.setattr(pipeline_module, "parse_file", lambda _p: ParseResult(
        text=text, pages=1, ocr_used=False, warnings=[], page_starts=[0], needs_review=False))
    monkeypatch.setattr(pipeline_module, "classify", lambda *a, **k: Classification(
        document_type=doc_type, category_id=None, category_path="合同/销售合同", confidence=0.95, detail={}))


def test_pipeline_recognize_applies_ledger_field_with_evidence(db, monkeypatch):
    from backend.services.pipeline import pipeline

    _make_ledger(db, [_std_row()])
    doc = _prepare_pipeline_doc(db, "台账校正_真实.txt")
    _patch_pipeline(monkeypatch)
    pipeline.recognize(db, db.get(Document, doc.id))
    db.expire_all()
    fields = {f.name: f for f in db.query(DocumentField).filter(DocumentField.document_id == doc.id).all()}
    f_no = fields["合同编号"]
    assert f_no.value == "XS-2026-1000"
    assert f_no.source == "ledger" and abs(f_no.confidence - 0.95) < 1e-6
    assert f_no.evidence["source"] == "ledger" and f_no.evidence["ocr_value"] == "XS-2026-9999"
    fresh = db.get(Document, doc.id)
    assert fresh.confidence_detail["ledger"]["matched"] is True
    assert fresh.confidence_detail["ledger"]["applied"] == ["合同编号"]


def test_pipeline_recognize_keeps_manual_field(db, monkeypatch):
    from backend.services.pipeline import pipeline

    _make_ledger(db, [_std_row()])
    doc = _prepare_pipeline_doc(db, "台账校正_人工.txt")
    db.add(DocumentField(document_id=doc.id, name="合同编号", value="MAN-001", source="manual", confidence=1.0))
    db.commit()
    _patch_pipeline(monkeypatch)
    pipeline.recognize(db, db.get(Document, doc.id))
    db.expire_all()
    f_no = db.query(DocumentField).filter(DocumentField.document_id == doc.id, DocumentField.name == "合同编号").one()
    assert f_no.value == "MAN-001" and f_no.source == "manual"
    fresh = db.get(Document, doc.id)
    assert "合同编号" in fresh.confidence_detail["ledger"]["skipped_manual"]
    assert fresh.confidence_detail["ledger"]["applied"] == []


def test_dry_run_applies_same_ledger_correction(db, tmp_base, monkeypatch):
    import backend.services.dry_run as dry_run_module

    _make_ledger(db, [_std_row()])
    src = Path(tmp_base) / "dry_src"
    src.mkdir(parents=True, exist_ok=True)
    (src / "待校正合同.txt").write_text("dummy", encoding="utf8")
    _patch_pipeline(monkeypatch)
    monkeypatch.setattr(dry_run_module, "parse_file", lambda _p: ParseResult(
        text="销售合同\n合同编号：XS-2026-9999\n客户名称：客户一有限公司\n合同金额：100000元\n签订日期：2026-03-05",
        pages=1, ocr_used=False, warnings=[], page_starts=[0], needs_review=False))
    monkeypatch.setattr(dry_run_module, "classify", lambda *a, **k: Classification(
        document_type="销售合同", category_id=None, category_path="合同/销售合同", confidence=0.95, detail={}))
    out = dry_run_module.preview_dir(db, str(src), recursive=False)
    item = out["items"][0]
    ledger_info = item["evidence"]["ledger"]
    assert ledger_info and ledger_info["matched"] is True and ledger_info["applied"] == ["合同编号"]
    ev_fields = {f["name"]: f for f in item["evidence"]["fields"]}
    assert ev_fields["合同编号"]["value"] == "XS-2026-1000"
    assert ev_fields["合同编号"]["where"] == "ledger" and ev_fields["合同编号"]["source"] == "ledger"
    assert "XS-2026-1000" in item["suggested_name"]