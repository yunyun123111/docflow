"""台账数据源管理：判重 / 同名更新 / sheet_map / column_map / 重载 / 试匹配 / 启停 / 限额 / peek。"""
from __future__ import annotations

from pathlib import Path

import openpyxl
import pytest

from backend.config import settings
from backend.models import Ledger, ReconRun

XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _save_wb(path: Path, sheets: dict[str, list[list]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()
    first = True
    for title, rows in sheets.items():
        ws = wb.active if first else wb.create_sheet(title)
        if first:
            ws.title = title
            first = False
        for row in rows:
            ws.append(row)
    wb.save(path)
    return path


def _std_sheets(rows: int = 2) -> dict[str, list[list]]:
    contract = [["合同编号", "客户名称", "合同金额", "签订日期", "业务类别"]]
    for i in range(rows):
        contract.append([f"XS-2026-10{i:02d}", f"客户{i}有限公司", 100000 + i, "2026-03-05", "销售"])
    return {
        "合同台账": contract,
        "结算明细": [["合同编号", "客户", "结算金额", "日期"], ["XS-2026-1000", "客户0", 100000, "2026-03-20"]],
        "回款记录": [["合同编号", "金额", "到账日期"], ["XS-2026-1000", 100000, "2026-04-02"]],
    }


def _upload(client, name: str, path: Path, filename: str = "台账.xlsx"):
    return client.post("/api/reconciliation/ledgers", data={"name": name},
                       files={"file": (filename, path.read_bytes(), XLSX_MIME)})


def _write(client, name: str, sheets: dict[str, list[list]], tmp_base, tag: str = "t"):
    p = _save_wb(Path(tmp_base) / f"src_{tag}.xlsx", sheets)
    return _upload(client, name, p)


def test_duplicate_hash_returns_existing(client, db, tmp_base):
    r1 = _write(client, "台账号甲", _std_sheets(), tmp_base, "dup1")
    assert r1.status_code == 200, r1.text
    assert r1.json()["duplicate"] is False
    r2 = _write(client, "台账号乙", _std_sheets(), tmp_base, "dup1")  # 同字节
    assert r2.status_code == 200
    body = r2.json()
    assert body["duplicate"] is True and body["id"] == r1.json()["id"]
    assert db.query(Ledger).count() == 1


def test_same_name_upload_updates_in_place(client, db, tmp_base):
    r1 = _write(client, "月报台账", _std_sheets(rows=2), tmp_base, "up1")
    lid = r1.json()["id"]
    r2 = _write(client, "月报台账", _std_sheets(rows=3), tmp_base, "up2")
    body = r2.json()
    assert body["updated"] is True and body["id"] == lid and body["rows"] == 3
    assert db.query(Ledger).count() == 1
    led = db.get(Ledger, lid)
    db.refresh(led)
    assert len(led.rows) == 3 and {r.contract_no for r in led.rows} == {"XS-2026-1000", "XS-2026-1001", "XS-2026-1002"}
    assert led.file_hash and len(led.file_hash) == 64
    assert led.original_filename == "台账.xlsx"


def test_manual_sheet_map_via_config(client, db, tmp_base):
    sheets = _std_sheets(rows=2)
    sheets["备注"] = [["合同编号", "金额"], ["XS-2026-9999", 1]]
    r = _write(client, "带备注台账", sheets, tmp_base, "sm1")
    assert r.json()["rows"] == 3  # 自动把备注也当合同表
    lid = r.json()["id"]
    cfg = client.put(f"/api/reconciliation/ledgers/{lid}/config",
                     json={"sheet_map": {"合同台账": "contract", "结算明细": "settlement",
                                         "回款记录": "payment", "备注": "ignore"}})
    assert cfg.status_code == 200, cfg.text
    assert cfg.json()["rows"] == 2
    db.expire_all()
    assert {r.contract_no for r in db.get(Ledger, lid).rows} == {"XS-2026-1000", "XS-2026-1001"}
    bad = client.put(f"/api/reconciliation/ledgers/{lid}/config", json={"sheet_map": {"合同台账": "bogus"}})
    assert bad.status_code == 400


def test_manual_column_map_recovers_nonstandard_headers(client, db, tmp_base):
    sheets = {"合同台账": [["编号", "客户", "总金额", "日期"],
                           ["HT-001", "某公司", 120000, "2026-01-02"]]}
    # 自动探测认不出总金额（不是 合同金额/金额 等别名），连合同表都判不出 → 需手工配置
    p = _save_wb(Path(tmp_base) / "odd.xlsx", sheets)
    r = _upload(client, "非标台账", p)
    assert r.status_code == 400
    from backend.services import reconciliation as svc

    target = settings.ledger_root / "非标台账.xlsx"
    target.write_bytes(p.read_bytes())
    parsed = svc.read_ledger_file(target, sheet_map={"合同台账": "contract"})
    assert len(parsed["contract"]) == 1 and parsed["contract"][0]["amount"] is None
    parsed2 = svc.read_ledger_file(
        target, sheet_map={"合同台账": "contract"},
        column_map={"合同台账": {"contract_no": "编号", "customer": "客户", "amount": "总金额", "sign_date": "日期"}})
    assert len(parsed2["contract"]) == 1
    row = parsed2["contract"][0]
    assert row["contract_no"] == "HT-001" and row["amount"] == 120000.0 and row["sign_date"] == "2026-01-02"

    led = svc.save_ledger(db, "非标台账", str(target), parsed2,
                          sheet_map={"合同台账": "contract"},
                          column_map={"合同台账": {"contract_no": "编号", "customer": "客户",
                                                   "amount": "总金额", "sign_date": "日期"}})
    assert led.rows[0].amount == 120000.0
    detail = client.get(f"/api/reconciliation/ledgers/{led.id}").json()
    assert detail["column_map"]["合同台账"]["amount"] == "总金额"
    assert any(o["key"] == "amount" for o in detail["field_options"])
    assert detail["sheets"][0]["headers"][2] == "总金额"


def test_reload_rereads_modified_file(client, db, tmp_base):
    r = _write(client, "可重载台账", _std_sheets(rows=2), tmp_base, "rl1")
    lid = r.json()["id"]
    led = db.get(Ledger, lid)
    path = Path(led.path)
    _save_wb(path, _std_sheets(rows=4))
    rr = client.post(f"/api/reconciliation/ledgers/{lid}/reload")
    assert rr.status_code == 200, rr.text
    assert rr.json()["rows"] == 4
    db.expire_all()
    assert len(db.get(Ledger, lid).rows) == 4


def test_test_match_hit_and_miss(client, db, tmp_base):
    r = _write(client, "试匹配台账", _std_sheets(rows=2), tmp_base, "tm1")
    lid = r.json()["id"]
    by_no = client.post(f"/api/reconciliation/ledgers/{lid}/test-match",
                        json={"contract_no": "xs 2026 1000"}).json()
    assert by_no["count"] >= 1
    top = by_no["matches"][0]
    assert top["contract_no"] == "XS-2026-1000" and top["method"] == "contract_no" and top["score"] == 1.0

    by_content = client.post(f"/api/reconciliation/ledgers/{lid}/test-match",
                             json={"customer": "客户1有限公司", "amount": 100001}).json()
    assert by_content["count"] >= 1
    top_c = by_content["matches"][0]
    assert top_c["contract_no"] == "XS-2026-1001" and top_c["method"] == "content"
    assert top_c["score"] == 1.0
    assert all(m["score"] < 1.0 for m in by_content["matches"][1:])

    miss = client.post(f"/api/reconciliation/ledgers/{lid}/test-match",
                       json={"customer": "完全不存在的公司", "amount": 1}).json()
    assert miss["count"] == 0


def test_disabled_ledger_not_selected_by_default(client, db, tmp_base):
    r1 = _write(client, "台账一", _std_sheets(rows=1), tmp_base, "en1")
    r2 = _write(client, "台账二", _std_sheets(rows=2), tmp_base, "en2")
    id1, id2 = r1.json()["id"], r2.json()["id"]
    # 停用最新的台账二 → 默认识别应落到台账一
    cfg = client.put(f"/api/reconciliation/ledgers/{id2}/config", json={"enabled": False})
    assert cfg.status_code == 200 and cfg.json()["enabled"] is False
    run = client.post("/api/reconciliation/runs", json={"source": "auto"})
    assert run.status_code == 200, run.text
    db.expire_all()
    assert db.get(ReconRun, run.json()["run_id"]).ledger_id == id1
    # 台账列表带启用状态
    listing = {l["id"]: l for l in client.get("/api/reconciliation/ledgers").json()}
    assert listing[id2]["enabled"] is False and listing[id1]["enabled"] is True
    assert listing[id1]["row_count"] == 1 and listing[id1]["updated_at"]
    # 全部停用 → 明确报错
    client.put(f"/api/reconciliation/ledgers/{id1}/config", json={"enabled": False})
    bad = client.post("/api/reconciliation/runs", json={"source": "ledger"})
    assert bad.status_code == 400 and "停用" in bad.json()["detail"]
    # 重新启用台账二 → 它成为当前台账
    client.put(f"/api/reconciliation/ledgers/{id2}/config", json={"enabled": True})
    run2 = client.post("/api/reconciliation/runs", json={"source": "ledger"})
    assert run2.status_code == 200
    db.expire_all()
    assert db.get(ReconRun, run2.json()["run_id"]).ledger_id == id2


def test_upload_size_limit_returns_413(client, db, tmp_base, monkeypatch):
    monkeypatch.setattr(settings, "MAX_UPLOAD_MB", 0)
    r = _write(client, "超大台账", _std_sheets(rows=1), tmp_base, "big1")
    assert r.status_code == 413


def test_peek_ledger_headers_and_samples(tmp_base):
    from backend.services import reconciliation as svc

    p = _save_wb(Path(tmp_base) / "peek.xlsx", _std_sheets(rows=2))
    peek = svc.peek_ledger(p)
    by_name = {s["name"]: s for s in peek["sheets"]}
    assert by_name["合同台账"]["headers"] == ["合同编号", "客户名称", "合同金额", "签订日期", "业务类别"]
    assert by_name["合同台账"]["auto_kind"] == "contract"
    assert by_name["结算明细"]["auto_kind"] == "settlement"
    assert by_name["回款记录"]["auto_kind"] == "payment"
    assert len(by_name["合同台账"]["sample_rows"]) == 2
    assert by_name["合同台账"]["sample_rows"][0][0] == "XS-2026-1000"


def test_config_rename_and_validation(client, db, tmp_base):
    r = _write(client, "旧名字台账", _std_sheets(rows=1), tmp_base, "rn1")
    lid = r.json()["id"]
    ok = client.put(f"/api/reconciliation/ledgers/{lid}/config", json={"name": "新名字台账"})
    assert ok.status_code == 200 and ok.json()["name"] == "新名字台账"
    bad = client.put(f"/api/reconciliation/ledgers/{lid}/config", json={"column_map": {"合同台账": {"no_such": "x"}}})
    assert bad.status_code == 400
    assert client.get("/api/reconciliation/ledgers/999999").status_code == 404