"""2.9 第七步回归：合同进度与待办（分批交付、部分付款、逾期、补件、复核关闭及撤销后状态回退）。"""
from __future__ import annotations

import io
from pathlib import Path

import openpyxl

from backend.config import settings
from backend.models import (
    Bundle, BundleItem, Category, Document, DocumentField, DocumentText,
    STATUS_ARCHIVED, STATUS_NEED_REVIEW,
)
from backend.services import archive, recycle, undo
from tests.test_smart_search import _add_doc


def _set_field(db, doc_id: int, name: str, value: str) -> None:
    row = (
        db.query(DocumentField)
        .filter(DocumentField.document_id == doc_id, DocumentField.name == name)
        .first()
    )
    if row:
        row.value = value
    else:
        db.add(DocumentField(document_id=doc_id, name=name, value=value, source="rule", confidence=0.9))


def _attach_qty(db, doc: Document, qty: str, unit: str) -> None:
    _set_field(db, doc.id, "数量", qty)
    _set_field(db, doc.id, "数量单位", unit)


def test_contract_progress_batches_partial_pay_overdue_recheck_and_undo(client, db, tmp_path, monkeypatch):
    for key in ("INBOX_ROOT", "DOCUMENT_ROOT", "RECYCLE_ROOT", "BACKUP_ROOT", "SAMPLE_ROOT", "LEDGER_ROOT"):
        monkeypatch.setattr(settings, key, str(tmp_path / key))
    settings.ensure_dirs()

    b = Bundle(name="HT202601 北方钢铁", contract_key="HT202601", customer="北方钢铁", direction="sale", term_days=30)
    db.add(b)
    db.flush()

    c_doc = _add_doc(
        db, name="销售合同_HT202601.pdf", doc_type="销售合同", amount="100000",
        contract_no="HT-2026-01", counterparty="北方钢铁", biz_date="2026-09-01",
    )
    _attach_qty(db, c_doc, "100", "吨")
    db.add(BundleItem(bundle_id=b.id, document_id=c_doc.id, role="销售合同", contract_no="HT-2026-01"))
    db.commit()

    # 1. 初始状态：逾期（2026-09-01 + 30天 = 2026-10-01，以 2026-10-15 检查逾期 14 天）+ 缺三件必备单据
    ws = client.get("/api/workspace/overview", params={"as_of": "2026-10-15"}).json()
    assert ws["summary"]["overdue_count"] == 1
    assert "毛利" in ws["note"]
    c = ws["contracts"][0]
    assert c["contract_no"] == "HT-2026-01"
    assert c["delivery_batches"] == 0
    assert c["delivery_progress"]["contracted"] == 100.0
    assert c["delivery_progress"]["delivered"] == 0.0
    assert c["delivery_progress"]["pct"] == 0.0
    assert c["due_date"] == "2026-10-01"
    assert c["due_status"] == "overdue"
    assert c["overdue_days"] == 14
    assert set(c["missing_roles"]) == {"发票", "结算单", "提货单"}

    # 未补齐前点击复核关闭，不能误关
    bad_chk = client.post("/api/workspace/todos/recheck", json={
        "todo_key": "missing:HT202601:发票", "as_of": "2026-10-15",
    }).json()
    assert bad_chk["closed"] is False

    # 2. 分批交付（40 吨 + 60000 公斤=60 吨）
    d1 = _add_doc(
        db, name="提货单1.pdf", doc_type="提货单", amount="40000",
        contract_no="HT-2026-01", counterparty="北方钢铁", biz_date="2026-09-05",
    )
    _attach_qty(db, d1, "40", "吨")
    db.add(BundleItem(bundle_id=b.id, document_id=d1.id, role="提货单", contract_no="HT-2026-01"))
    db.commit()

    ws1 = client.get("/api/workspace/overview", params={"as_of": "2026-10-15"}).json()
    c1 = ws1["contracts"][0]
    assert c1["delivery_batches"] == 1
    assert c1["delivery_progress"]["delivered"] == 40.0
    assert c1["delivery_progress"]["remaining"] == 60.0
    assert c1["delivery_progress"]["pct"] == 40.0
    assert c1["delivery_progress"]["state"] == "partial"

    d2 = _add_doc(
        db, name="提货单2.pdf", doc_type="提货单", amount="60000",
        contract_no="HT-2026-01", counterparty="北方钢铁", biz_date="2026-09-08",
    )
    _attach_qty(db, d2, "60000", "公斤")
    db.add(BundleItem(bundle_id=b.id, document_id=d2.id, role="提货单", contract_no="HT-2026-01"))
    db.commit()

    ws2 = client.get("/api/workspace/overview", params={"as_of": "2026-10-15"}).json()
    c2 = ws2["contracts"][0]
    assert c2["delivery_batches"] == 2
    assert c2["delivery_progress"]["delivered"] == 100.0
    assert c2["delivery_progress"]["pct"] == 100.0
    assert c2["delivery_progress"]["state"] == "complete"

    # 3. 补齐结算单与发票，再进行部分回款 60000
    s1 = _add_doc(
        db, name="结算单.pdf", doc_type="结算单", amount="95000",
        contract_no="HT-2026-01", counterparty="北方钢铁", biz_date="2026-09-12",
    )
    iv1_src = settings.inbox_root / "发票_HT202601.pdf"
    iv1_src.write_bytes(b"%PDF-1.4 invoice")
    iv1_arch = settings.document_root / "财务" / "发票_HT202601.pdf"
    iv1_arch.parent.mkdir(parents=True, exist_ok=True)
    iv1_arch.write_bytes(iv1_src.read_bytes())
    iv1 = _add_doc(
        db, name="发票_HT202601.pdf", doc_type="发票", amount="95000",
        contract_no="HT-2026-01", counterparty="北方钢铁", biz_date="2026-09-13",
    )
    iv1.current_path = str(iv1_arch)
    iv1.original_path = str(iv1_src)
    iv1.sha256 = archive.sha256_file(iv1_arch)

    p1 = _add_doc(
        db, name="回单1.pdf", doc_type="银行回单", amount="60000",
        contract_no="HT-2026-01", counterparty="北方钢铁", biz_date="2026-09-20",
    )
    for doc, role in [(s1, "结算单"), (iv1, "发票"), (p1, "银行回单")]:
        db.add(BundleItem(bundle_id=b.id, document_id=doc.id, role=role, contract_no="HT-2026-01"))
    db.commit()

    ws3 = client.get("/api/workspace/overview", params={"as_of": "2026-10-15"}).json()
    c3 = ws3["contracts"][0]
    assert c3["due_basis"] == "settled"
    assert c3["due_amount"] == 95000
    assert c3["invoiced_amount"] == 95000
    assert c3["net_paid"] == 60000
    assert c3["outstanding_amount"] == 35000
    assert c3["payment_state"] == "partial"
    assert c3["missing_roles"] == []

    # 补件复核关闭通过；部分付款状态下到期与收付差额仍不能关闭
    for key in ("missing:HT202601:发票", "missing:HT202601:结算单", "missing:HT202601:提货单"):
        res = client.post("/api/workspace/todos/recheck", json={"todo_key": key, "as_of": "2026-10-15"}).json()
        assert res["closed"] is True
        assert res["closed_by_docs"]
    due_fail = client.post("/api/workspace/todos/recheck", json={"todo_key": "due:HT202601", "as_of": "2026-10-15"}).json()
    assert due_fail["closed"] is False

    # 4. 补齐尾款 35000（准备真实可撤销原件与操作日志），结清并复核关闭到期与差额待办
    p2_src = settings.inbox_root / "回单2_尾款.pdf"
    p2_bytes = b"%PDF-1.4 pay2"
    p2_src.write_bytes(p2_bytes)
    p2_arch = settings.document_root / "财务" / "回单2_尾款.pdf"
    p2_arch.parent.mkdir(parents=True, exist_ok=True)
    p2_arch.write_bytes(p2_bytes)
    cat_fin = db.query(Category).filter(Category.name == "财务").first()

    p2 = _add_doc(
        db, name="回单2_尾款.pdf", doc_type="银行回单", amount="35000",
        contract_no="HT-2026-01", counterparty="北方钢铁", biz_date="2026-10-12",
    )
    p2.original_path = str(p2_src)
    p2.current_path = str(p2_arch)
    p2.sha256 = archive.sha256_file(p2_arch)
    p2.archived_category_id = cat_fin.id if cat_fin else None
    db.add(BundleItem(bundle_id=b.id, document_id=p2.id, role="银行回单", contract_no="HT-2026-01"))
    archive.log_operation(
        db, "archive", document_id=p2.id, old_path=str(p2_src), new_path=str(p2_arch), detail="归档尾款回单",
    )
    db.commit()

    ws4 = client.get("/api/workspace/overview", params={"as_of": "2026-10-15"}).json()
    c4 = ws4["contracts"][0]
    assert c4["net_paid"] == 95000
    assert c4["outstanding_amount"] == 0
    assert c4["payment_state"] == "settled"
    assert c4["due_status"] == "settled"

    assert client.post("/api/workspace/todos/recheck", json={"todo_key": "due:HT202601", "as_of": "2026-10-15"}).json()["closed"] is True
    assert client.post("/api/workspace/todos/recheck", json={"todo_key": "discrepancy:HT202601:payment_gap", "as_of": "2026-10-15"}).json()["closed"] is True

    # 5. 撤销回单2 + 移入回收站发票 → 进度回退，待审核新增回单2，已关闭的到期/缺件/差额待办必须自动重开
    steps = undo.undo_document(db, p2)
    assert steps == 1
    recycle.to_recycle(db, iv1, reason="测试撤销/删除补件")

    ws5 = client.get("/api/workspace/overview", params={"as_of": "2026-10-15"}).json()
    c5 = ws5["contracts"][0]
    assert c5["net_paid"] == 60000
    assert c5["outstanding_amount"] == 35000
    assert c5["payment_state"] == "partial"
    assert c5["due_status"] == "overdue"
    assert "发票" in c5["missing_roles"]
    assert p2.id in c5["review_doc_ids"]

    open_by_key = {t["todo_key"]: t for t in ws5["todos"]}
    assert f"review:{p2.id}" in open_by_key
    assert open_by_key["due:HT202601"]["reopened"] is True
    assert open_by_key["discrepancy:HT202601:payment_gap"]["reopened"] is True
    assert open_by_key["missing:HT202601:发票"]["reopened"] is True

    # 6. 调整账期（延长到 60 天 => 到期日 2026-10-31 => 在 2026-10-15 变为未到期）+ 导出进度 Excel
    term_resp = client.patch(f"/api/workspace/bundles/{b.id}/term", json={"term_days": 60}).json()
    assert term_resp["term_days"] == 60
    ws6 = client.get("/api/workspace/overview", params={"as_of": "2026-10-15"}).json()
    assert ws6["contracts"][0]["due_date"] == "2026-10-31"
    assert ws6["contracts"][0]["due_status"] == "not_due"

    xlsx = client.get("/api/workspace/contracts/export", params={"fmt": "xlsx", "as_of": "2026-10-15"})
    assert xlsx.status_code == 200
    wb = openpyxl.load_workbook(io.BytesIO(xlsx.content))
    assert "合同进度汇总" in wb.sheetnames
    assert wb["合同进度汇总"].max_row == 2


def test_workspace_manual_close_reopen_and_same_no_diff_party(client, db):
    c_a = _add_doc(db, name="c_a.pdf", doc_type="销售合同", amount="10000",
                   contract_no="HT-MIX-01", counterparty="甲公司", biz_date="2026-08-01")
    c_b = _add_doc(db, name="c_b.pdf", doc_type="销售合同", amount="20000",
                   contract_no="HT-MIX-01", counterparty="乙公司", biz_date="2026-08-01")
    rev = _add_doc(db, name="待审合同.pdf", doc_type="采购合同", amount="3000",
                   contract_no="CG-REV-1", counterparty="丙公司", status=STATUS_NEED_REVIEW)
    db.commit()

    ws = client.get("/api/workspace/overview").json()
    contracts = {c["counterparty"]: c for c in ws["contracts"]}
    assert set(contracts) == {"甲公司", "乙公司"}
    assert contracts["甲公司"]["scope_key"] != contracts["乙公司"]["scope_key"]

    open_keys = {t["todo_key"] for t in ws["todos"]}
    assert f"review:{rev.id}" in open_keys
    inv_a = f"missing:{contracts['甲公司']['scope_key']}:发票"
    assert inv_a in open_keys

    # 手动忽略后转入已关闭；点击重新打开后回到开放队列
    client.post("/api/workspace/todos/close", json={"todo_key": inv_a, "note": "对方免开"})
    ws_after_close = client.get("/api/workspace/overview").json()
    assert inv_a not in {t["todo_key"] for t in ws_after_close["todos"]}
    assert inv_a in {t["todo_key"] for t in ws_after_close["closed_todos"]}

    client.post("/api/workspace/todos/reopen", json={"todo_key": inv_a})
    ws_after_reopen = client.get("/api/workspace/overview").json()
    assert inv_a in {t["todo_key"] for t in ws_after_reopen["todos"]}
