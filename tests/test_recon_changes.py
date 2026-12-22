"""巡检变化提醒：新一期相比上一期新增 / 消失的差异、已读标记。"""
from __future__ import annotations

import openpyxl

from backend.config import settings
from backend.models import LedgerRow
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


def test_changes_diff_between_runs_and_ack(client, db):
    ledger = _ledger(db, "变化台账", [
        ["XS-2026-6001", "变化客户", 100000, "2026-06-01", "销售"],
    ])
    run1 = svc.run_reconciliation(db, ledger.id, source="ledger")
    assert run1.changes["new_count"] == 0 and run1.changes["gone_count"] == 0
    assert run1.changes["ack"] is False

    # 同一份台账再跑：无新增无消失
    run2 = svc.run_reconciliation(db, ledger.id, source="ledger")
    assert run2.changes["new_count"] == 0 and run2.changes["gone_count"] == 0
    status = client.get("/api/reconciliation/scheduler/status").json()
    ch = status["changes"]
    assert ch is not None and ch["run_id"] == run2.id and ch["ack"] is False

    # 台账新增一条合同 → 新一期出现新增差异
    db.add(LedgerRow(ledger_id=ledger.id, contract_no="XS-2026-6002", customer="变化客户",
                     amount=50000, sign_date="2026-06-10", direction="sale"))
    db.commit()
    db.expire_all()
    run3 = svc.run_reconciliation(db, ledger.id, source="ledger")
    assert run3.changes["new_count"] > 0
    assert any("6002" in str(k) for k in run3.changes["by_contract"].keys())
    assert any("6002" in str(k) for k in run3.changes["new"])
    assert run3.changes["gone_count"] == 0

    # 已读
    ack = client.post("/api/reconciliation/scheduler/changes/ack").json()
    assert ack["acked"] is True and ack["run_id"] == run3.id
    assert client.get("/api/reconciliation/scheduler/status").json()["changes"]["ack"] is True

    # 台账删掉一条合同 → 上一期该合同的差异消失
    db.query(LedgerRow).filter(LedgerRow.ledger_id == ledger.id, LedgerRow.contract_no == "XS-2026-6002").delete()
    db.commit()
    db.expire_all()
    run4 = svc.run_reconciliation(db, ledger.id, source="ledger")
    assert run4.changes["gone_count"] > 0
    assert any("6002" in str(k) for k in run4.changes["by_contract"].keys())


def test_changes_ack_none_when_no_run(client, db):
    assert client.get("/api/reconciliation/scheduler/status").json()["changes"] is None
    assert client.post("/api/reconciliation/scheduler/changes/ack").json()["acked"] is False