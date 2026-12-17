"""数量单位换算与归集汇总，保留干湿基及未知单位口径。"""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

_UNITS = {
    "吨": ("吨", "1"), "t": ("吨", "1"), "ton": ("吨", "1"),
    "公斤": ("吨", "0.001"), "千克": ("吨", "0.001"), "kg": ("吨", "0.001"),
    "克": ("吨", "0.000001"), "g": ("吨", "0.000001"),
    "湿吨": ("湿吨", "1"), "wmt": ("湿吨", "1"),
    "干吨": ("干吨", "1"), "dmt": ("干吨", "1"),
    "立方米": ("立方米", "1"), "方": ("立方米", "1"), "m3": ("立方米", "1"), "m³": ("立方米", "1"),
}


def number(value: str) -> Decimal | None:
    try:
        result = Decimal(str(value).replace(",", "").replace("，", "").strip())
        return result if result.is_finite() and result >= 0 else None
    except (InvalidOperation, ValueError):
        return None


def format_number(value: Decimal) -> str:
    return format(value.normalize(), "f")


def normalized(value: str, unit: str) -> tuple[Decimal, str] | None:
    amount = number(value)
    if amount is None:
        return None
    raw_unit = re.sub(r"\s+", "", unit or "").lower()
    base, factor = _UNITS.get(raw_unit, (raw_unit, "1"))
    return amount * Decimal(factor), base


def convert(value: str, from_unit: str, to_unit: str) -> tuple[Decimal, str] | None:
    """将可换算单位转换为目标单位；干湿基或不同量纲之间不强行换算。"""
    src = normalized(value, from_unit)
    if src is None:
        return None
    raw_to = re.sub(r"\s+", "", to_unit or "").lower()
    if not raw_to:
        return src
    target_base, target_factor = _UNITS.get(raw_to, (raw_to, "1"))
    if src[1] != target_base:
        return None
    return src[0] / Decimal(target_factor), (to_unit.strip() or target_base)


def convert_for_price(value: str, from_unit: str, to_unit: str) -> Decimal | None:
    """按单价口径换算。普通吨可对应干吨或湿吨，干湿吨之间不可互换。"""
    if not from_unit or not to_unit:
        return None
    converted = convert(value, from_unit, to_unit)
    if converted is not None:
        return converted[0]
    src = normalized(value, from_unit)
    dst = normalized("1", to_unit)
    if src and dst and src[1] in ("吨", "湿吨", "干吨") and dst[1] in ("吨", "湿吨", "干吨"):
        if "吨" in (src[1], dst[1]):
            return src[0] / dst[0]
    return None


def summarize(rows: list[dict]) -> list[dict]:
    totals: dict[str, Decimal] = {}
    for row in rows:
        if row["status"] != "archived" or row.get("quantity") is None:
            continue
        value = normalized(row["quantity"], row.get("quantity_unit", ""))
        if value is not None:
            amount, unit = value
            totals[unit] = totals.get(unit, Decimal(0)) + amount
    return [{"value": format_number(amount), "unit": unit} for unit, amount in totals.items()]


def matches(left: dict, right: dict) -> bool | None:
    a = normalized(left.get("quantity", ""), left.get("quantity_unit", ""))
    b = normalized(right.get("quantity", ""), right.get("quantity_unit", ""))
    if a is None or b is None or not a[1] or a[1] != b[1]:
        return None
    return abs(a[0] - b[0]) <= Decimal("0.000001")
