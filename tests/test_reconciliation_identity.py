"""对账身份与呈现回归：合同号变体碰撞、台账表类型判定、差异严重度排序。

这三处都是「看起来在正常工作、实际口径已经错了」的缺陷，用真实台账布局复现。
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

import openpyxl

from backend.config import settings
from backend.models import (
    Document, DocumentField, Ledger, LedgerRow, ReconDiff, ReconRun, STATUS_ARCHIVED,
)


def _sheet_kind(headers):
    from backend.services.reconciliation import _detect_sheet_kind

    return _detect_sheet_kind(headers)


# ---------------- ⑦ 合同号身份：裸数字尾号会让不同系列撞车 ----------------

def test_variants_do_not_collide_across_series():
    """XS202608001（销售）与 CG202608001（采购）是两笔业务，不能共享身份。"""
    from backend.services.reconciliation import contract_variants

    a = contract_variants("XS202608001")
    b = contract_variants("CG202608001")
    assert not (a & b), (sorted(a), sorted(b))


def test_variants_do_not_collide_contract_vs_invoice():
    from backend.services.reconciliation import contract_variants

    assert not (contract_variants("HT-2026-0001") & contract_variants("FP-2026-0001"))


def test_short_form_still_matches_full_number():
    """台账写短号、档案写全号是真实存在的写法，去掉碰撞不能把这条召回也砍掉。"""
    from backend.services.reconciliation import same_contract

    assert same_contract("20260236", "HSYCXS（DD）-2026-0236")
    assert same_contract("HSYCXS（DD）-2026-0236", "HSYCXS(DD)-2026-0236")


def test_same_contract_rejects_conflicting_prefix():
    from backend.services.reconciliation import same_contract

    assert not same_contract("XS202608001", "CG202608001")
    assert not same_contract("HT-2026-0001", "FP-2026-0001")


def _archive_doc(db, contract_no, customer, amount, doc_type, name):
    doc = Document(original_filename=name, current_filename=name,
                   original_path=str(settings.document_root / name),
                   current_path=str(settings.document_root / name),
                   file_type="txt", document_type=doc_type, status=STATUS_ARCHIVED,
                   processed_at=datetime.now(), archived_at=datetime.now())
    db.add(doc)
    db.flush()
    for k, v in (("合同编号", contract_no), ("对方单位", customer),
                 ("金额", f"{amount:.2f}"), ("日期", "2026-03-20")):
        db.add(DocumentField(document_id=doc.id, name=k, value=v, source="rule", confidence=0.9))
    db.commit()
    return doc


def test_match_row_does_not_cross_series(db):
    """只归档了采购合同的单据，销售合同那行不该拿到它当依据。"""
    from backend.services.reconciliation import build_doc_index, match_row

    _archive_doc(db, "CG-2026-0088", "华东电子有限公司", 88000, "结算单", "采购结算单.txt")
    docs = build_doc_index(db)
    row = LedgerRow(contract_no="XS-2026-0088", customer="北方钢铁贸易有限公司",
                    amount=350000, direction="销售")
    m = match_row(docs, row)
    assert not m.all, [d.filename for d in m.all]


def _mk_colliding_ledger() -> Path:
    """销售与采购共用同一串流水号——真实台账里很常见。"""
    p = settings.ledger_root / "撞号台账.xlsx"
    p.parent.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "合同台账"
    ws.append(["合同编号", "客户名称", "合同金额", "签订日期", "业务类别"])
    ws.append(["XS-2026-0088", "北方钢铁贸易有限公司", 350000, "2026-03-05", "销售"])
    ws.append(["CG-2026-0088", "华东电子有限公司", 88000, "2026-04-01", "采购"])
    pay = wb.create_sheet("回款记录")
    pay.append(["合同编号", "金额", "到账日期"])
    pay.append(["XS-2026-0088", 350000, "2026-04-02"])
    pay.append(["CG-2026-0088", 88000, "2026-04-03"])
    wb.save(p)
    return p


def test_ledger_payment_not_mixed_across_series(db):
    """回款汇总按变体累加时，两笔不同合同的到账金额会被加到一起。"""
    from backend.services import reconciliation as svc

    p = _mk_colliding_ledger()
    parsed = svc.read_ledger_file(p)
    ledger = svc.save_ledger(db, "撞号台账", str(p), parsed)
    got = {r.contract_no: r.received_total for r in ledger.rows}
    assert got["XS-2026-0088"] == 350000, got
    assert got["CG-2026-0088"] == 88000, got


# ---------------- ⑥ 台账表类型：带汇总列的合同台账仍是合同台账 ----------------

def test_contract_sheet_with_received_column():
    assert _sheet_kind(["合同编号", "客户名称", "合同金额", "签订日期", "已回款金额"]) == "contract"


def test_contract_sheet_with_settlement_and_received_columns():
    assert _sheet_kind(["合同编号", "客户名称", "合同金额", "签订日期",
                        "结算金额", "回款金额"]) == "contract"


def test_contract_sheet_with_received_amount_only():
    assert _sheet_kind(["合同编号", "客户名称", "签约金额", "签约日期", "已收金额"]) == "contract"


def test_contract_sheet_with_payment_date_column():
    assert _sheet_kind(["合同编号", "客户名称", "合同金额", "签订日期", "到账日期"]) == "contract"


def test_pure_payment_sheet_still_payment():
    assert _sheet_kind(["合同编号", "付款金额", "到账日期"]) == "payment"
    assert _sheet_kind(["合同编号", "金额", "到账日期"]) == "payment"


def test_pure_settlement_sheet_still_settlement():
    assert _sheet_kind(["合同编号", "客户", "结算金额", "日期"]) == "settlement"


def test_plain_contract_sheet_still_contract():
    assert _sheet_kind(["合同编号", "客户名称", "合同金额", "签订日期", "业务类别"]) == "contract"


def test_ledger_with_summary_columns_is_uploadable(client, db):
    """带「已回款金额」汇总列的合同台账从前被判成回款表，上传直接报「未识别到合同台账工作表」。"""
    p = settings.ledger_root / "汇总列台账.xlsx"
    p.parent.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "合同台账"
    ws.append(["合同编号", "客户名称", "合同金额", "签订日期", "已回款金额"])
    ws.append(["XS-2026-0088", "北方钢铁贸易有限公司", 350000, "2026-03-05", 350000])
    wb.save(p)

    r = client.post("/api/reconciliation/ledgers", data={"name": "汇总列台账"},
                    files={"file": ("台账.xlsx", p.read_bytes(),
                                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")})
    assert r.status_code == 200, r.text
    assert r.json()["rows"] == 1


def test_contract_sign_date_not_read_from_payment_date(db):
    """合同行的签订日期不该从「到账日期」列读出来——那会让日期可疑检查失去意义。"""
    from backend.services import reconciliation as svc

    p = settings.ledger_root / "日期列台账.xlsx"
    p.parent.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "合同台账"
    ws.append(["合同编号", "客户名称", "合同金额", "到账日期"])
    ws.append(["XS-2026-0088", "北方钢铁贸易有限公司", 350000, "2026-04-02"])
    wb.save(p)
    parsed = svc.read_ledger_file(p)
    assert parsed["sheets"]["合同台账"] == "contract"
    assert parsed["contract"][0]["sign_date"] == "", parsed["contract"]


# ---------------- ⑤ 差异排序：error 不能垫底 ----------------

def test_diffs_sorted_error_first(db):
    """severity 是字符串，直接 desc() 会得到 warn > info > error，最严重的反而排最后。"""
    from backend.services.reconciliation import diffs_query

    run = ReconRun(status="completed", total_rows=0, total_docs=0, source="ledger")
    db.add(run)
    db.flush()
    for sev in ("info", "warn", "error"):
        db.add(ReconDiff(run_id=run.id, key=f"k-{sev}", diff_type="missing_doc",
                         severity=sev, contract_no=f"XS-{sev}", customer="客户"))
    db.commit()
    order = [d.severity for d in diffs_query(db, run.id)]
    assert order == ["error", "warn", "info"], order