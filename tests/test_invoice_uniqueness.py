"""发票号跨合同 / 跨业务包唯一性校验。"""
from __future__ import annotations

from datetime import datetime

from backend.config import settings
from backend.models import (
    Bundle, BundleItem, Document, DocumentField, DocumentText, STATUS_ARCHIVED,
)


def _doc(db, name, doc_type="发票", contract_no="", invoice="", text="") -> Document:
    doc = Document(original_filename=name, current_filename=name,
                   original_path=str(settings.document_root / name),
                   current_path=str(settings.document_root / name),
                   file_type="txt", document_type=doc_type, status=STATUS_ARCHIVED,
                   processed_at=datetime.now(), archived_at=datetime.now())
    db.add(doc)
    db.flush()
    for k, v in (("合同编号", contract_no), ("单据编号", invoice)):
        if v:
            db.add(DocumentField(document_id=doc.id, name=k, value=v, source="rule", confidence=0.9))
    if text:
        db.add(DocumentText(document_id=doc.id, text=text))
    db.commit()
    return doc


def test_invoice_uniqueness_flags_cross_contract_and_bundle(client, db):
    _doc(db, "发票A.txt", contract_no="XS-2026-9001", invoice="INV-20260001")
    _doc(db, "发票B.txt", contract_no="XS-2026-9002", invoice="INV-20260001")
    # 同合同重复不算异常
    _doc(db, "发票C.txt", contract_no="XS-2026-9001", invoice="INV-20260002")
    _doc(db, "发票D.txt", contract_no="XS-2026-9001", invoice="INV-20260002")
    # 非发票单据不参与
    _doc(db, "结算单.txt", doc_type="结算单", contract_no="XS-2026-9001", invoice="INV-20260001")
    # 跨业务包（同合同号但不同包）也列出
    b1 = Bundle(name="包1"); b2 = Bundle(name="包2")
    db.add_all([b1, b2]); db.flush()
    x1 = _doc(db, "发票E.txt", contract_no="CG-2026-9003", invoice="INV-20260003")
    x2 = _doc(db, "发票F.txt", contract_no="", invoice="INV-20260003")
    db.add_all([BundleItem(bundle_id=b1.id, document_id=x1.id, role="发票"),
                BundleItem(bundle_id=b2.id, document_id=x2.id, role="发票")])
    db.commit()

    r = client.get("/api/reconciliation/invoice-uniqueness")
    assert r.status_code == 200, r.text
    data = r.json()
    groups = {g["invoice_no"]: g for g in data["groups"]}
    inv1 = next(v for k, v in groups.items() if "20260001" in k)
    assert inv1["count"] == 2 and len(inv1["contract_nos"]) == 2
    assert len(inv1["documents"]) == 2
    inv3 = next(v for k, v in groups.items() if "20260003" in k)
    assert len(inv3["bundle_ids"]) == 2
    assert not any("20260002" in k for k in groups)
    assert data["duplicate_groups"] == 2
    assert data["checked"] == 6  # 6 张发票（非发票不计）


def test_invoice_uniqueness_regex_fallback(client, db):
    d1 = _doc(db, "扫描件1.txt", contract_no="XS-2026-9101", text="增值税发票  发票号码：88776655  金额 1000")
    d2 = _doc(db, "扫描件2.txt", contract_no="XS-2026-9102", invoice="88776655")
    data = client.get("/api/reconciliation/invoice-uniqueness").json()
    g = next((x for x in data["groups"] if x["invoice_no"] == "88776655"), None)
    assert g is not None and g["count"] == 2
    assert {d["id"] for d in g["documents"]} == {d1.id, d2.id}
    # 无发票号的不计入 checked
    _doc(db, "无号发票.txt", contract_no="XS-2026-9103")
    assert client.get("/api/reconciliation/invoice-uniqueness").json()["checked"] == 2