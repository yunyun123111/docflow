"""2.9 第六步回归：由档案生成业务台账（五表+汇总+Excel模板导出），统一口径与全链路核对。"""
from __future__ import annotations

import io
from pathlib import Path

import openpyxl
from sqlalchemy import text

from backend.config import settings
from backend.models import Bundle, BundleItem, Document, DocumentField
from backend.services import archive_ledger, bundles, entity_matcher, reconciliation
from tests.test_smart_search import _add_doc


def test_archive_ledger_batches_partial_invoice_refunds_duplicates_and_unknown_direction(client, db, tmp_path, monkeypatch):
    for key in ("INBOX_ROOT", "DOCUMENT_ROOT", "RECYCLE_ROOT", "BACKUP_ROOT", "SAMPLE_ROOT", "LEDGER_ROOT"):
        monkeypatch.setattr(settings, key, str(tmp_path / key))
    settings.ensure_dirs()

    # 业务 A：销售合同 10000，分批履约 4000+6000，结算 10000，部分开票 7000，多笔收款 6000+5000 含退款 1000 => 净收 10000
    b = Bundle(name="分批与退款", contract_key="XS8801", customer="北方钢铁", direction="sale")
    db.add(b)
    db.flush()

    c_doc = _add_doc(db, name="合同_XS8801.pdf", doc_type="销售合同", amount="10000",
                     contract_no="XS-8801", counterparty="北方钢铁", biz_date="2026-08-01")
    formula_filename = ' =HYPERLINK("https://example.invalid","合同").pdf'
    c_doc.current_filename = formula_filename
    db.add(DocumentField(document_id=c_doc.id, name="货名", value="=1+1", source="manual"))
    d1 = _add_doc(db, name="出货1_XS8801.pdf", doc_type="出货单", amount="4000",
                  contract_no="XS-8801", counterparty="北方钢铁", biz_date="2026-08-03")
    d2 = _add_doc(db, name="出货2_XS8801.pdf", doc_type="出货单", amount="6000",
                  contract_no="XS-8801", counterparty="北方钢铁", biz_date="2026-08-04")
    s1 = _add_doc(db, name="结算_XS8801.pdf", doc_type="结算单", amount="10000",
                  contract_no="XS-8801", counterparty="北方钢铁", biz_date="2026-08-05")
    iv1 = _add_doc(db, name="发票_XS8801.pdf", doc_type="发票", amount="7000",
                   contract_no="XS-8801", counterparty="北方钢铁", biz_date="2026-08-06")
    p1 = _add_doc(db, name="回单1_XS8801.pdf", doc_type="银行回单", amount="6000",
                  contract_no="XS-8801", counterparty="北方钢铁", biz_date="2026-08-07")
    p2 = _add_doc(db, name="回单2_XS8801.pdf", doc_type="银行回单", amount="5000",
                  contract_no="XS-8801", counterparty="北方钢铁", biz_date="2026-08-08")
    p_ref = _add_doc(db, name="退款回单_XS8801.pdf", doc_type="银行回单", amount="1000",
                     contract_no="XS-8801", counterparty="北方钢铁", biz_date="2026-08-09")
    # 重复件（不应计入任何明细和汇总金额）
    dup = _add_doc(db, name="结算_XS8801_副本.pdf", doc_type="结算单", amount="10000",
                   contract_no="XS-8801", counterparty="北方钢铁", status="duplicate")
    dup.duplicate_primary_id = s1.id

    for doc, role in [
        (c_doc, "销售合同"), (d1, "出货单"), (d2, "出货单"), (s1, "结算单"),
        (iv1, "发票"), (p1, "银行回单"), (p2, "银行回单"), (p_ref, "银行回单"), (dup, "结算单"),
    ]:
        db.add(BundleItem(bundle_id=b.id, document_id=doc.id, role=role, contract_no="XS-8801"))

    # 业务 B：缺结算单，明确按合同金额估算
    _add_doc(db, name="采购合同_CG8802.pdf", doc_type="采购合同", amount="5000",
             contract_no="CG-8802", counterparty="华东矿业", biz_date="2026-08-10")

    # 未知方向收付（无合同/无方向线索）：必须单列
    unk = _add_doc(db, name="银行回单_未知方向.pdf", doc_type="银行回单", amount="888",
                   counterparty="未知往来", biz_date="2026-08-11")
    db.commit()
    entity_matcher.sync_companies_from_data(db)

    ledger = client.get("/api/reconciliation/archive-ledger").json()
    assert len(ledger["contracts"]) == 2
    assert len(ledger["deliveries"]) == 2
    assert len(ledger["settlements"]) == 1  # 重复件被排除
    assert len(ledger["invoices"]) == 1
    assert len(ledger["payments"]) == 4
    assert len(ledger["unknown_payments"]) == 1 and ledger["unknown_payments"][0]["document_id"] == unk.id

    by_cno = {s["contract_no"]: s for s in ledger["summaries"]}
    xs = by_cno["XS-8801"]
    assert xs["contract_amount"] == 10000
    assert xs["delivery_amount"] == 10000
    assert xs["settled_amount"] == 10000
    assert xs["invoiced_amount"] == 7000
    assert xs["due_amount"] == 10000 and xs["due_basis"] == "settled" and not xs["is_estimated"]
    assert xs["received_amount"] == 10000  # 6000 + 5000 - 1000(退款)
    assert xs["outstanding_amount"] == 0
    assert any(g["code"] == "invoice_due_gap" and g["field"] == "金额" for g in xs["discrepancies"])

    cg = by_cno["CG-8802"]
    assert cg["due_amount"] == 5000
    assert cg["due_basis"] == "contract_estimated" and cg["is_estimated"] is True
    assert "估算" in cg["due_basis_label"]

    # 未知收付方向单列，不污染已收/已付
    assert ledger["totals"]["received_amount"] == 10000
    assert ledger["totals"]["paid_amount"] == 0
    assert ledger["totals"]["unknown_direction_payment"] == 888

    # 业务包、SQL 查询视图、对账与 Excel 导出逐笔一致
    brep = bundles.bundle_report(db, b)["groups"][0]
    assert brep["delivery_amount"] == xs["delivery_amount"]
    assert brep["settled_amount"] == xs["settled_amount"]
    assert brep["invoiced_amount"] == xs["invoiced_amount"]
    assert brep["pay_sum"] == xs["received_amount"] == 10000

    v_xs = db.execute(text(
        "SELECT contract_amount, delivery_amount, settled_amount, invoiced_amount FROM v_contract_summary WHERE contract_no='XS-8801'"
    )).one()
    assert v_xs == (10000, 10000, 10000, 7000)

    # Excel 模板导出与回读保存为台账
    xlsx_resp = client.get("/api/reconciliation/archive-ledger/export", params={"fmt": "xlsx"})
    assert xlsx_resp.status_code == 200
    wb = openpyxl.load_workbook(io.BytesIO(xlsx_resp.content))
    assert set(["业务台账汇总", "合同明细", "履约明细", "结算明细", "开票明细", "收付明细", "未知方向收付"]) <= set(wb.sheetnames)
    assert wb["业务台账汇总"].max_row == 3  # 表头 + XS-8801 + CG-8802
    assert wb["未知方向收付"].max_row == 2
    contract_row = next(
        row for row in wb["合同明细"].iter_rows(min_row=2)
        if row[1].value == "XS-8801"
    )
    assert contract_row[3].value == formula_filename and contract_row[3].data_type == "s"
    assert contract_row[6].value == "=1+1" and contract_row[6].data_type == "s"
    assert wb["合同明细"]["L2"].data_type == "n"

    injected = {**ledger, "summaries": [dict(ledger["summaries"][0], counterparty="=1+1"), *ledger["summaries"][1:]]}
    monkeypatch.setattr(archive_ledger, "generate", lambda _db: injected)
    csv_resp = client.get("/api/reconciliation/archive-ledger/export", params={"fmt": "csv"})
    assert csv_resp.status_code == 200
    assert "'=1+1" in csv_resp.content.decode("utf-8-sig")

    saved = client.post("/api/reconciliation/archive-ledger/save", params={"name": "自动生成台账"}).json()
    assert saved["rows"] == 2
    run = reconciliation.run_reconciliation(db, ledger_id=saved["id"], source="ledger")
    assert "payment_shortfall" not in (run.counts or {})


def test_archive_ledger_separates_same_contract_no_with_different_parties(client, db):
    _add_doc(db, name="c_a.pdf", doc_type="销售合同", amount="10000",
             contract_no="HT-DUP-01", counterparty="甲公司", biz_date="2026-08-01")
    _add_doc(db, name="s_a.pdf", doc_type="结算单", amount="9500",
             contract_no="HT-DUP-01", counterparty="甲公司", biz_date="2026-08-05")
    _add_doc(db, name="c_b.pdf", doc_type="销售合同", amount="20000",
             contract_no="HT-DUP-01", counterparty="乙公司", biz_date="2026-08-02")
    _add_doc(db, name="s_b.pdf", doc_type="结算单", amount="20000",
             contract_no="HT-DUP-01", counterparty="乙公司", biz_date="2026-08-06")
    db.commit()

    ledger = client.get("/api/reconciliation/archive-ledger").json()
    rows = {s["counterparty"]: s for s in ledger["summaries"] if s["contract_key"] == "HTDUP01"}
    assert set(rows) == {"甲公司", "乙公司"}
    assert rows["甲公司"]["contract_amount"] == 10000 and rows["甲公司"]["settled_amount"] == 9500
    assert rows["乙公司"]["contract_amount"] == 20000 and rows["乙公司"]["settled_amount"] == 20000
    assert rows["甲公司"]["same_no_diff_party"] is True
    assert any(d["code"] == "same_no_diff_party" and d["field"] == "合同编号" for d in rows["甲公司"]["discrepancies"])
