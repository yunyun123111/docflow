from __future__ import annotations

import io

import openpyxl

from backend.utils.spreadsheet import append_text_safe, csv_safe_row


def test_spreadsheet_exports_escape_formula_text_and_keep_numbers():
    wb = openpyxl.Workbook()
    ws = wb.active
    append_text_safe(ws, ["=1+1", "  @SUM(A1:A2)", "-125.50", -25.5, "ordinary text"])

    saved = io.BytesIO()
    wb.save(saved)
    row = next(openpyxl.load_workbook(saved, data_only=False).active.iter_rows())
    assert row[0].value == "=1+1" and row[0].data_type == "s"
    assert row[1].value == "  @SUM(A1:A2)" and row[1].data_type == "s"
    assert row[2].value == -125.5 and row[2].data_type == "n"
    assert row[3].value == -25.5 and row[3].data_type == "n"

    assert csv_safe_row(["=1+1", "  +SUM(A1:A2)", "-125.50", -25.5, "ordinary text"]) == [
        "'=1+1", "'  +SUM(A1:A2)", "-125.50", -25.5, "ordinary text",
    ]
