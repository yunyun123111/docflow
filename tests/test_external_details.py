"""外部明细导入（xlsx/csv，只读参考，不参与差异判定）。"""
from __future__ import annotations

import io

import openpyxl

XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _xlsx_bytes(sheets: dict[str, list[list]]) -> bytes:
    wb = openpyxl.Workbook()
    first = True
    for title, rows in sheets.items():
        ws = wb.active if first else wb.create_sheet(title)
        ws.title = title
        first = False
        for r in rows:
            ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_external_import_xlsx_batches_items_delete(client):
    content = _xlsx_bytes({
        "银行流水": [
            ["合同号", "户名", "交易金额", "交易日期", "摘要"],
            ["XS-2026-8001", "客户A", 12345.67, "2026-08-01", "货款"],
            ["", "客户B", 500, "2026-08-02", "退款"],
        ],
        "开票": [
            ["编号", "客户", "发生额", "日期"],
            ["XS-2026-8001", "客户A", 1000, "2026-08-03"],
        ],
    })
    r = client.post("/api/reconciliation/external-details/import",
                    files={"file": ("明细.xlsx", content, XLSX_MIME)})
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["rows"] == 3
    assert data["total_amount"] == 13845.67
    assert set(data["sheets"]) == {"银行流水", "开票"}
    batch = data["batch_no"]

    batches = client.get("/api/reconciliation/external-details/batches").json()
    assert len(batches) == 1 and batches[0]["batch_no"] == batch and batches[0]["rows"] == 3

    items = client.get("/api/reconciliation/external-details/items", params={"batch_no": batch}).json()
    assert len(items) == 3
    first = next(i for i in items if i["contract_no"] == "XS-2026-8001" and i["amount"] == 12345.67)
    assert first["customer"] == "客户A" and first["biz_date"] == "2026-08-01" and first["summary"] == "货款"
    assert first["sheet"] == "银行流水" and "交易金额" in first["raw"]

    # 删除批次
    d = client.delete(f"/api/reconciliation/external-details/batches/{batch}")
    assert d.status_code == 200 and d.json()["deleted"] == 3
    assert client.get("/api/reconciliation/external-details/batches").json() == []


def test_external_import_csv_and_column_map(client):
    csv_text = "合同编号,客户名称,金额,日期,摘要\nXS-2026-8002,客户C,888,2026-08-05,往来\n"
    r = client.post("/api/reconciliation/external-details/import",
                    files={"file": ("流水.csv", csv_text.encode("utf-8-sig"), "text/csv")})
    assert r.status_code == 200, r.text
    assert r.json()["rows"] == 1 and r.json()["total_amount"] == 888.0

    # 自定义表头靠 column_map 映射
    csv2 = "合同尾号,付款方,打款数\nXS-2026-8003,客户D,666.5\n".encode("utf-8")
    r2 = client.post("/api/reconciliation/external-details/import",
                     files={"file": ("自定义.csv", csv2, "text/csv")},
                     data={"column_map": '{"contract_no":"合同尾号","customer":"付款方","amount":"打款数"}'})
    assert r2.status_code == 200, r2.text
    batch = r2.json()["batch_no"]
    item = client.get("/api/reconciliation/external-details/items", params={"batch_no": batch}).json()[0]
    assert item["contract_no"] == "XS-2026-8003" and item["customer"] == "客户D" and item["amount"] == 666.5


def test_external_import_rejects_bad_input(client):
    r = client.post("/api/reconciliation/external-details/import",
                    files={"file": ("bad.pdf", b"%PDF", "application/pdf")})
    assert r.status_code == 400
    r2 = client.post("/api/reconciliation/external-details/import",
                     files={"file": ("empty.csv", b"foo,bar\n1,2\n", "text/csv")})
    assert r2.status_code == 400
    r3 = client.post("/api/reconciliation/external-details/import",
                     files={"file": ("x.csv", b"a,b\n1,2\n", "text/csv")},
                     data={"column_map": "not-json"})
    assert r3.status_code == 400