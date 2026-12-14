"""对账三态与账期：匹配依据可见、猜测降级、数据不足明说、账期未到不报未回款。"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

import openpyxl

from backend.config import settings
from backend.models import Category, Document, DocumentField, STATUS_ARCHIVED
from backend.services import reconciliation as svc

PAY = ("missing_payment", "payment_mismatch", "payment_shortfall")


def _cat(db, leaf):
    row = db.query(Category).filter(Category.name == leaf).first()
    if row is None:
        row = Category(name=leaf, path=leaf)
        db.add(row)
        db.commit()
    return row


def _doc(db, name, doc_type, leaf, cno, customer, amount=None, date="2026-03-05", seal=True):
    cat = _cat(db, leaf)
    doc = Document(original_filename=name, current_filename=name,
                   original_path=str(settings.document_root / name),
                   current_path=str(settings.document_root / name),
                   file_type="txt", document_type=doc_type, status=STATUS_ARCHIVED,
                   archived_category_id=cat.id, suggested_category_id=cat.id,
                   has_seal=seal, processed_at=datetime.now(), archived_at=datetime.now())
    db.add(doc)
    db.flush()
    fields = {"合同编号": cno, "对方单位": customer, "日期": date}
    if amount is not None:
        fields["金额"] = f"{amount:.2f}"
    for k, v in fields.items():
        db.add(DocumentField(document_id=doc.id, name=k, value=v, source="rule", confidence=0.9))
    db.commit()
    return doc


def _ledger(db, tmp_base, rows, headers=None, name="prov.xlsx"):
    p = Path(tmp_base) / name
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "合同台账"
    ws.append(headers or ["合同编号", "客户名称", "合同金额", "签订日期"])
    for r in rows:
        ws.append(r)
    wb.save(p)
    return svc.save_ledger(db, name, str(p), svc.read_ledger_file(p))


def _types(run):
    return [d.diff_type for d in run.diffs]


# ---------------- 匹配依据 ----------------

def test_exact_match_provenance_keeps_full_severity(db, tmp_base):
    _doc(db, "确证.txt", "销售合同", "销售合同", "XS-2026-0088", "北方钢铁贸易有限公司", 350000)
    ledger = _ledger(db, tmp_base, [["XS-2026-0088", "北方钢铁贸易有限公司", 350000, "2026-03-05"]])
    run = svc.run_reconciliation(db, ledger.id, "ledger")
    md = next(d for d in run.diffs if d.diff_type == "missing_required")
    assert md.detail["match_method"] == "contract_no"
    assert md.detail["match_confidence"] == 1.0
    assert md.severity == "error"          # 确证不降级
    assert not md.detail.get("match_weak")


def test_name_fallback_provenance_downgrades_and_flags(db, tmp_base):
    """编号对不上、靠客户名+金额猜到的证据：降一级严重度并标记 match_weak。"""
    _doc(db, "猜测.txt", "销售合同", "销售合同", "XS-OTHER-1", "北方钢铁贸易有限公司", 350000)
    ledger = _ledger(db, tmp_base, [["XS-2026-0088", "北方钢铁贸易有限公司", 350000, "2026-03-05"]])
    run = svc.run_reconciliation(db, ledger.id, "ledger")
    md = next(d for d in run.diffs if d.diff_type == "missing_required")
    assert md.detail["match_method"] == "name_amount"
    assert md.detail["match_weak"] is True
    assert md.severity == "warn", md.severity   # error → warn


def test_no_match_provenance_is_none(db, tmp_base):
    ledger = _ledger(db, tmp_base, [["XS-2026-0088", "北方钢铁贸易有限公司", 350000, "2026-03-05"]])
    run = svc.run_reconciliation(db, ledger.id, "ledger")
    md = next(d for d in run.diffs if d.diff_type == "missing_doc")
    assert md.detail["match_method"] == "none"


# ---------------- 三态：数据不足 ----------------

def test_insufficient_data_when_no_basis_and_no_diffs(db, tmp_base):
    """一条差异都没报、但金额/回款依据缺失 → 明说数据不足，不显示成「无差异」。"""
    _doc(db, "无金额.txt", "合同", "合同", "XS-2026-0088", "北方钢铁贸易有限公司", None)
    ledger = _ledger(db, tmp_base, [["XS-2026-0088", "北方钢铁贸易有限公司", None, "2026-03-05"]])
    run = svc.run_reconciliation(db, ledger.id, "ledger")
    assert "insufficient_data" in _types(run), _types(run)
    ins = next(d for d in run.diffs if d.diff_type == "insufficient_data")
    assert ins.severity == "info"
    assert "合同金额" in ins.detail["lacking"]


def test_sufficient_basis_does_not_emit_insufficient(db, tmp_base):
    _doc(db, "有金额.txt", "合同", "合同", "XS-2026-0088", "北方钢铁贸易有限公司", 350000)
    ledger = _ledger(db, tmp_base, [["XS-2026-0088", "北方钢铁贸易有限公司", 350000, "2026-03-05"]])
    run = svc.run_reconciliation(db, ledger.id, "ledger")
    assert "insufficient_data" not in _types(run)


# ---------------- 账期 / 截止日 ----------------

def test_term_days_from_ledger_column_suppresses_premature_payment(db, tmp_base):
    _doc(db, "账期.txt", "合同", "合同", "XS-2026-0088", "北方钢铁贸易有限公司", 350000)
    ledger = _ledger(db, tmp_base,
                     [["XS-2026-0088", "北方钢铁贸易有限公司", 350000, "2026-03-05", 60]],
                     headers=["合同编号", "客户名称", "合同金额", "签订日期", "账期"])
    run = svc.run_reconciliation(db, ledger.id, "ledger", as_of="2026-04-01")
    assert "not_yet_due" in _types(run), _types(run)
    assert not [t for t in _types(run) if t in PAY], _types(run)
    nd = next(d for d in run.diffs if d.diff_type == "not_yet_due")
    assert nd.detail["due_date"] == "2026-05-04"


def test_past_due_reports_payment_again(db, tmp_base):
    _doc(db, "到期.txt", "合同", "合同", "XS-2026-0088", "北方钢铁贸易有限公司", 350000)
    ledger = _ledger(db, tmp_base,
                     [["XS-2026-0088", "北方钢铁贸易有限公司", 350000, "2026-03-05", 60]],
                     headers=["合同编号", "客户名称", "合同金额", "签订日期", "账期"])
    run = svc.run_reconciliation(db, ledger.id, "ledger", as_of="2026-06-01")
    assert "missing_payment" in _types(run), _types(run)
    assert "not_yet_due" not in _types(run)


def test_default_term_from_config_in_archive_mode(db, tmp_base, monkeypatch):
    from backend.services import bundles as bundle_service

    monkeypatch.setattr(settings, "RECON_DEFAULT_TERM_DAYS", 60)
    doc = _doc(db, "默认账期.txt", "合同", "合同", "XS-2026-0088", "北方钢铁贸易有限公司", 350000)
    bundle_service.attach_document(db, doc)   # 自对账以业务包为锚，先建包
    run = svc.run_reconciliation(db, None, "archive", as_of="2026-04-01")
    assert "not_yet_due" in _types(run), _types(run)


def test_as_of_persisted_and_returned(db, tmp_base):
    _doc(db, "截止.txt", "合同", "合同", "XS-2026-0088", "北方钢铁贸易有限公司", 350000)
    ledger = _ledger(db, tmp_base, [["XS-2026-0088", "北方钢铁贸易有限公司", 350000, "2026-03-05"]])
    run = svc.run_reconciliation(db, ledger.id, "ledger", as_of="2026-04-01")
    assert run.as_of == "2026-04-01"
    db.refresh(run)
    assert run.as_of == "2026-04-01"


def test_as_of_defaults_to_today(db, tmp_base):
    from datetime import date

    _doc(db, "今天.txt", "合同", "合同", "XS-2026-0088", "北方钢铁贸易有限公司", 350000)
    ledger = _ledger(db, tmp_base, [["XS-2026-0088", "北方钢铁贸易有限公司", 350000, "2026-03-05"]])
    run = svc.run_reconciliation(db, ledger.id, "ledger")
    assert run.as_of == date.today().isoformat()