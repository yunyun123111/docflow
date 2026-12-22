"""跨端利息勾稽：同一业务线销售/采购并存时，结算差 vs 台账利息。"""
from __future__ import annotations

import openpyxl

from backend.config import settings
from backend.services import reconciliation as svc


def _ledger(db, name, rows, headers=None):
    p = settings.ledger_root / f"{name}.xlsx"
    p.parent.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "合同台账"
    ws.append(headers or ["合同编号", "客户名称", "合同金额", "结算金额", "签订日期",
                          "业务类别", "业务线", "应收利息", "实收利息"])
    for r in rows:
        ws.append(r)
    wb.save(p)
    return svc.save_ledger(db, name, str(p), svc.read_ledger_file(p))


def _diffs(db, ledger, diff_type="interest_mismatch"):
    run = svc.run_reconciliation(db, ledger.id, source="ledger")
    return [d for d in run.diffs if d.diff_type == diff_type], run


def test_interest_mismatch_flagged_and_matched(db):
    # 销售结算 1,000,000 − 采购结算 940,000 = 60,000；台账利息 50,000 → 差 10,000 > 1%
    led = _ledger(db, "利息不符", [
        ["XS-2026-5001", "甲", 1000000, 1000000, "2026-07-01", "销售", "钢材线", 50000, None],
        ["CG-2026-5002", "甲", 940000, 940000, "2026-07-01", "采购", "钢材线", None, None],
    ])
    mism, _ = _diffs(db, led)
    assert len(mism) == 1
    d = mism[0]
    assert d.contract_no == "钢材线"
    assert d.detail["business_line"] == "钢材线"
    assert d.detail["spread"] == 60000.0
    assert d.detail["interests"] == {"interest_receivable": 50000.0}
    assert set(d.detail["contracts"]) == {"XS-2026-5001", "CG-2026-5002"}
    assert "60,000.00" in d.expected and "50,000.00" in d.actual
    assert svc.DIFF_TYPE_LABEL["interest_mismatch"] == "跨端利息不符"

    # 利息改成 60,000（实收利息列命中即可）→ 不再告警
    led2 = _ledger(db, "利息相符", [
        ["XS-2026-5101", "乙", 1000000, 1000000, "2026-07-01", "销售", "煤炭线", None, 60000],
        ["CG-2026-5102", "乙", 940000, 940000, "2026-07-01", "采购", "煤炭线", None, None],
    ])
    mism2, _ = _diffs(db, led2)
    assert mism2 == []


def test_interest_within_tolerance_and_single_direction_skipped(db):
    # 差额 60,000 vs 利息 59,600 → 差 400，在 1%（600）容差内 → 跳过
    led = _ledger(db, "利息容差", [
        ["XS-2026-5201", "丙", 1000000, 1000000, "2026-07-01", "销售", "容差线", 59600, None],
        ["CG-2026-5202", "丙", 940000, 940000, "2026-07-01", "采购", "容差线", None, None],
    ])
    assert _diffs(db, led)[0] == []

    # 只有销售方向（无采购）→ 跳过
    led2 = _ledger(db, "仅销售", [
        ["XS-2026-5301", "丁", 1000000, 1000000, "2026-07-01", "销售", "单边线", 12345, None],
    ])
    assert _diffs(db, led2)[0] == []

    # 没有利息列 → 静默跳过
    led3 = _ledger(db, "无利息列", [
        ["XS-2026-5401", "戊", 1000000, 1000000, "2026-07-01", "销售", "无线", None, None],
        ["CG-2026-5402", "戊", 900000, 900000, "2026-07-01", "采购", "无线", None, None],
    ], headers=["合同编号", "客户名称", "合同金额", "结算金额", "签订日期", "业务类别", "业务线"])
    assert _diffs(db, led3)[0] == []


def test_interest_extra_saved_on_ledger_row(db):
    led = _ledger(db, "利息落库", [
        ["XS-2026-5501", "己", 500000, 500000, "2026-07-01", "销售", "落库线", 1234.5, 1200],
    ])
    row = led.rows[0]
    assert row.extra["interest_receivable"] == 1234.5
    assert row.extra["interest_received"] == 1200