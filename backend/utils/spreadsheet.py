"""导出表格时将业务文本与公式区分开。"""
from __future__ import annotations

import re

_NUMBER = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?\Z")
_FORMULA_PREFIXES = "=+-@"


def _needs_formula_escape(value: str) -> bool:
    stripped = value.lstrip()
    return bool(stripped and stripped[0] in _FORMULA_PREFIXES and not _NUMBER.fullmatch(stripped))


def append_text_safe(sheet, row) -> None:
    """将数值文本写为数字，并将可能触发公式的业务文本明确写为 Excel 文本。"""
    values = []
    for value in row:
        if isinstance(value, str) and _NUMBER.fullmatch(value.strip()):
            stripped = value.strip()
            # Keep integer identifiers such as 001234 as text so leading zeroes survive.
            if not re.fullmatch(r"[+-]?0\d+", stripped):
                try:
                    value = float(stripped)
                except ValueError:
                    pass
        values.append(value)
    sheet.append(values)
    for cell, value in zip(sheet[sheet.max_row], values):
        if isinstance(value, str) and _needs_formula_escape(value):
            cell.data_type = "s"


def csv_safe_row(row) -> list:
    """为可能被表格软件解释为公式的文本添加文本标记。"""
    def safe(value):
        if not isinstance(value, str) or not _needs_formula_escape(value):
            return value
        return "'" + value

    return [safe(value) for value in row]
