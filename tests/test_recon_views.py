"""对账视角：按客户 / 期间聚合（合同数、合同额、差异计数、处理率、外部明细参考金额）。"""
from __future__ import annotations

from pathlib import Path

import openpyxl

from backend.config import settings
from backend.services import reconciliation as svc


def _ledger(db, name: str, rows: list[list], extra_sheets: dict | None = None):
    p = settings.ledger_root / f"{name}.xlsx"
    p.parent.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "合同台账"
    ws.append(["合同编号", "客户名称", "合同金额", "签订日期", "业务类别"])
    for r in rows:
        ws.append(r)
    for title, data in (extra_sheets or {}).items():
        s = wb.create_sheet(title)
        for row in data:
            s.append(row)
    wb.save(p)
    return svc.save_ledger(db, name, str(p), svc.read_ledger_file(p))


def test_summary_by_customer_and_month(client, db):
    ledger = _ledger(db, "视角台账", [
        ["XS-2026-2001", "客户甲有限公司", 100000, "2026-03-05", "销售"],
        ["XS-2026-2002", "客户甲有限公司", 50000, "2026-03-20", "销售"],
        ["XS-2026-2003", "客户乙有限公司", 80000, "2026-04-02", "采购"],
    ])
    run = svc.run_reconciliation(db, ledger.id, source="ledger")
    r = client.get(f"/api/reconciliation/runs/{run.id}/summary", params={"group": "customer"})
    assert r.status_code == 200, r.text
    items = {it["label"]: it for it in r.json()["items"]}
    assert set(items) == {"客户甲有限公司", "客户乙有限公司"}
    jia = items["客户甲有限公司"]
    assert jia["contracts"] == 2 and jia["amount"] == 150000.0
    assert jia["total_diffs"] == jia["open_diffs"] + jia["resolved_diffs"]
    assert jia["total_diffs"] > 0 and jia["open_diffs"] > 0
    assert sum(jia["by_type"].values()) == jia["total_diffs"]
    assert jia["resolution_rate"] == 0.0

    # 处理一条差异后处理率随之变化
    one = next(d for d in run.diffs if "2001" in (d.contract_no or ""))
    svc.resolve_diff(db, one, note="已补")
    r2 = client.get(f"/api/reconciliation/runs/{run.id}/summary", params={"group": "customer"}).json()
    jia2 = {it["label"]: it for it in r2["items"]}["客户甲有限公司"]
    assert jia2["resolved_diffs"] == 1 and jia2["open_diffs"] == jia["open_diffs"] - 1
    assert jia2["resolution_rate"] > 0

    by_month = client.get(f"/api/reconciliation/runs/{run.id}/summary", params={"group": "month"}).json()
    months = {it["label"]: it for it in by_month["items"]}
    assert months["2026-03"]["contracts"] == 2 and months["2026-03"]["amount"] == 150000.0
    assert months["2026-04"]["contracts"] == 1 and months["2026-04"]["amount"] == 80000.0

    bad = client.get(f"/api/reconciliation/runs/{run.id}/summary", params={"group": "bogus"})
    assert bad.status_code == 400
    assert client.get("/api/reconciliation/runs/999999/summary").status_code == 404


def test_summary_external_amount_is_reference_only(client, db, tmp_base):
    ledger = _ledger(db, "参考金额台账", [
        ["XS-2026-3001", "客户丙有限公司", 120000, "2026-05-01", "销售"],
    ])
    run = svc.run_reconciliation(db, ledger.id, source="ledger")
    before = run.counts
    # 导入外部明细：同一合同号 30000 + 同客户名 20000
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["合同编号", "客户名称", "金额", "日期", "摘要"])
    ws.append(["XS-2026-3001", "", 30000, "2026-05-08", "银行流水"])
    ws.append(["", "客户丙有限公司", 20000, "2026-05-09", "开票明细"])
    p = Path(tmp_base) / "ext_ref.xlsx"
    wb.save(p)
    r = client.post("/api/reconciliation/external-details/import",
                    files={"file": ("ext_ref.xlsx", p.read_bytes(),
                                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")})
    assert r.status_code == 200, r.text
    summary = client.get(f"/api/reconciliation/runs/{run.id}/summary", params={"group": "customer"}).json()
    item = next(it for it in summary["items"] if it["label"] == "客户丙有限公司")
    assert item["external_amount"] == 50000.0 and item["external_count"] == 2
    # 有外部明细汇总列（外加点选列）不影响判定：重跑结果与之前一致
    run2 = svc.run_reconciliation(db, ledger.id, source="ledger")
    assert run2.counts == before