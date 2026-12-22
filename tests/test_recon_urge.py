"""缺件催办：记录一次催办、按合同聚合、带出未关闭的缺件角色。"""
from __future__ import annotations

import openpyxl

from backend.config import settings
from backend.services import reconciliation as svc


def _ledger(db, name, rows):
    p = settings.ledger_root / f"{name}.xlsx"
    p.parent.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "合同台账"
    ws.append(["合同编号", "客户名称", "合同金额", "签订日期", "业务类别"])
    for r in rows:
        ws.append(r)
    wb.save(p)
    return svc.save_ledger(db, name, str(p), svc.read_ledger_file(p))


def test_urge_record_and_list(client, db):
    ledger = _ledger(db, "催办台账", [
        ["XS-2026-7001", "催办客户甲", 100000, "2026-05-01", "销售"],
    ])
    svc.run_reconciliation(db, ledger.id, source="ledger")

    r1 = client.post("/api/reconciliation/urges", json={"contract_no": "XS-2026-7001", "role": "发票", "note": "微信催办"})
    assert r1.status_code == 200, r1.text
    r2 = client.post("/api/reconciliation/urges", json={"contract_no": "XS-2026-7001", "role": "银行回单", "note": "电话催办"})
    assert r2.status_code == 200
    assert client.post("/api/reconciliation/urges", json={"contract_no": "  "}).status_code == 400

    lst = client.get("/api/reconciliation/urge-list").json()
    g = next(x for x in lst if x["contract_no"] == "XS-2026-7001")
    assert g["urge_count"] == 2
    assert g["last_note"] == "电话催办" and g["last_role"] == "银行回单"
    assert g["last_at"]
    assert set(g["roles"]) == {"发票", "银行回单"}
    assert "银行回单/回款" in g["missing_roles"] or "结算单/发票" in g["missing_roles"]
    assert g["missing_roles"] and g["open_diffs"] > 0
    assert g["customer"] == "催办客户甲"


def test_urge_list_only_records_with_urges(client, db):
    # 没有催办记录时为空
    assert client.get("/api/reconciliation/urge-list").json() == []