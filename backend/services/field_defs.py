"""按单据类型配置字段：定义解析、别名映射、规则校验与跨字段一致性核对。"""
from __future__ import annotations

import re
from decimal import Decimal
from typing import Any

from sqlalchemy.orm import Session

from backend.models import FieldDefinition
from backend.services import quantities
from backend.services.defaults import DEFAULT_FIELD_DEFINITIONS

FIELD_TYPES = ("text", "number", "quantity", "money", "date", "identifier")
REQUIRED_MODES = ("none", "always", "on_archive", "when_unit_price")
EXTRACT_MODES = ("builtin", "label", "regex", "manual")
CONTRACT_SUBTYPES = {"销售合同", "采购合同", "框架合同", "补充协议"}

_PRICE_UNIT_RE = re.compile(
    r"(?:元|人民币|圆)\s*[/·每]\s*(湿吨|干吨|千克|公斤|立方米|吨|克|方|箱|件|台|张|套|个|袋|包|米|升|WMT|DMT|KG|TON|T|M[³3])",
    re.I,
)


def serialize(row: FieldDefinition) -> dict:
    return {
        "id": row.id,
        "document_type": row.document_type,
        "name": row.name,
        "aliases": list(row.aliases or []),
        "field_type": row.field_type,
        "unit": row.unit,
        "required_when": row.required_when,
        "extract_mode": row.extract_mode,
        "extract_pattern": row.extract_pattern,
        "validation_rule": dict(row.validation_rule or {}),
        "sort_order": row.sort_order,
        "enabled": bool(row.enabled),
        "is_builtin": bool(row.is_builtin),
    }


def _scope_chain(document_type: str) -> list[str]:
    dtype = (document_type or "").strip()
    chain = [""]
    if dtype in CONTRACT_SUBTYPES:
        chain.append("合同")
    if dtype and dtype not in chain:
        chain.append(dtype)
    return chain


def definition_states(db: Session | None, document_type: str = "") -> list[dict]:
    """返回合并后的字段配置，保留停用项供内置提取逻辑识别。"""
    if db is None:
        return [dict(item, enabled=True) for item in DEFAULT_FIELD_DEFINITIONS]

    scopes = _scope_chain(document_type)
    rows = (db.query(FieldDefinition)
            .filter(FieldDefinition.document_type.in_(scopes))
            .order_by(FieldDefinition.sort_order, FieldDefinition.id)
            .all())
    if not rows:
        return [dict(item, enabled=True) for item in DEFAULT_FIELD_DEFINITIONS]

    rank = {s: idx for idx, s in enumerate(scopes)}
    merged: dict[str, dict] = {}
    for row in sorted(rows, key=lambda r: (rank.get(r.document_type, 0), r.sort_order, r.id)):
        merged[row.name] = serialize(row)
    result = list(merged.values())
    result.sort(key=lambda x: (int(x.get("sort_order", 100)), x.get("id", 0)))
    return result


def effective_definitions(db: Session | None, document_type: str = "") -> list[dict]:
    """合并字段配置并排除停用项。"""
    return [item for item in definition_states(db, document_type) if item.get("enabled", True)]


def alias_map(db: Session | None, document_type: str = "") -> dict[str, str]:
    """返回 {别名/原名: 规范字段名} 映射，便于模板、筛选与跨写法对齐。"""
    mapping: dict[str, str] = {}
    for item in effective_definitions(db, document_type):
        canon = item["name"]
        mapping[canon] = canon
        for alias in item.get("aliases") or []:
            a = str(alias or "").strip()
            if a and a not in mapping:
                mapping[a] = canon
    return mapping


def _validate_definition_payload(data: dict) -> dict:
    name = str(data.get("name") or "").strip()[:80]
    if not name:
        raise ValueError("字段名称不能为空")
    dtype = str(data.get("document_type") or "").strip()[:200]
    ftype = str(data.get("field_type") or "text").strip()
    if ftype not in FIELD_TYPES:
        raise ValueError(f"不支持的字段类型: {ftype}")
    req = str(data.get("required_when") or "none").strip()
    if req not in REQUIRED_MODES:
        raise ValueError(f"不支持的必填条件: {req}")
    mode = str(data.get("extract_mode") or "label").strip()
    if mode not in EXTRACT_MODES:
        raise ValueError(f"不支持的提取方式: {mode}")
    pattern = str(data.get("extract_pattern") or "").strip()
    if mode == "regex" and pattern:
        try:
            re.compile(pattern)
        except re.error as exc:
            raise ValueError(f"提取正则不合法: {exc}") from exc
    vrule = dict(data.get("validation_rule") or {})
    if vrule.get("regex"):
        try:
            re.compile(str(vrule["regex"]))
        except re.error as exc:
            raise ValueError(f"校验正则不合法: {exc}") from exc
    aliases = [str(a).strip() for a in (data.get("aliases") or []) if str(a).strip()]
    dedup_aliases: list[str] = []
    for a in aliases:
        if a != name and a not in dedup_aliases:
            dedup_aliases.append(a)
    return {
        "document_type": dtype,
        "name": name,
        "aliases": dedup_aliases,
        "field_type": ftype,
        "unit": str(data.get("unit") or "").strip()[:40],
        "required_when": req,
        "extract_mode": mode,
        "extract_pattern": pattern,
        "validation_rule": vrule,
        "sort_order": int(data.get("sort_order") or 100),
        "enabled": bool(data.get("enabled", True)),
    }


def list_definitions(db: Session, document_type: str | None = None) -> list[dict]:
    q = db.query(FieldDefinition)
    if document_type is not None:
        q = q.filter(FieldDefinition.document_type == document_type.strip())
    rows = q.order_by(FieldDefinition.document_type, FieldDefinition.sort_order, FieldDefinition.id).all()
    return [serialize(r) for r in rows]


def create_definition(db: Session, data: dict) -> dict:
    clean = _validate_definition_payload(data)
    exists = (db.query(FieldDefinition)
              .filter(FieldDefinition.document_type == clean["document_type"],
                      FieldDefinition.name == clean["name"])
              .first())
    if exists:
        raise ValueError(f"单据类型「{clean['document_type'] or '通用'}」下已存在字段「{clean['name']}」")
    row = FieldDefinition(**clean, is_builtin=False)
    db.add(row)
    db.commit()
    db.refresh(row)
    return serialize(row)


def update_definition(db: Session, def_id: int, data: dict) -> dict:
    row = db.get(FieldDefinition, def_id)
    if not row:
        raise KeyError("字段配置不存在")
    clean = _validate_definition_payload(data)
    dup = (db.query(FieldDefinition)
           .filter(FieldDefinition.document_type == clean["document_type"],
                   FieldDefinition.name == clean["name"],
                   FieldDefinition.id != def_id)
           .first())
    if dup:
        raise ValueError(f"单据类型「{clean['document_type'] or '通用'}」下已存在字段「{clean['name']}」")
    for key, val in clean.items():
        setattr(row, key, val)
    db.commit()
    db.refresh(row)
    return serialize(row)


def delete_definition(db: Session, def_id: int) -> None:
    row = db.get(FieldDefinition, def_id)
    if not row:
        raise KeyError("字段配置不存在")
    db.delete(row)
    db.commit()


def _val(fields_map: dict[str, Any], name: str) -> str:
    entry = fields_map.get(name)
    if entry is None:
        return ""
    if isinstance(entry, (tuple, list)):
        return str(entry[0] or "").strip()
    return str(entry or "").strip()


def _price_unit_from_evidence(evidences: dict[str, dict] | None) -> str:
    ev = (evidences or {}).get("单价") or {}
    if ev.get("unit"):
        return str(ev["unit"]).strip()
    snippet = str(ev.get("snippet") or "")
    m = _PRICE_UNIT_RE.search(snippet)
    return m.group(1) if m else ""


def _align_qty_for_price(qty_val: Decimal, qty_unit: str, price_unit: str) -> Decimal | None:
    """当数量与单价单位属同一质量/体积量纲时换算口径（如 5000kg × 800元/吨 -> 5吨）。"""
    if not qty_unit or not price_unit:
        return qty_val
    return quantities.convert_for_price(str(qty_val), qty_unit, price_unit)


def validate_fields(
    db: Session | None,
    document_type: str,
    fields_map: dict[str, Any],
    *,
    target_status: str = "archived",
    evidences: dict[str, dict] | None = None,
) -> list[dict]:
    """校验必填条件、格式/范围规则及「数量 × 单价 vs 金额」一致性。"""
    defs = effective_definitions(db, document_type)
    issues: list[dict] = []
    has_unit_price = bool(_val(fields_map, "单价"))

    for item in defs:
        name = item["name"]
        val = _val(fields_map, name)
        req = item.get("required_when", "none")
        if not val:
            need = (
                req == "always"
                or (req == "on_archive" and target_status == "archived")
                or (req == "when_unit_price" and has_unit_price)
            )
            if need:
                issues.append({
                    "field": name,
                    "code": "missing_required",
                    "message": f"缺少必填字段「{name}」",
                })
            continue

        ftype = item.get("field_type", "text")
        vrule = item.get("validation_rule") or {}
        if ftype in ("number", "money", "quantity"):
            num = quantities.number(val)
            if num is None:
                issues.append({
                    "field": name,
                    "code": "invalid_format",
                    "message": f"字段「{name}」数值格式异常: {val}",
                })
                continue
            if vrule.get("min") is not None and num < Decimal(str(vrule["min"])):
                issues.append({
                    "field": name,
                    "code": "out_of_range",
                    "message": f"字段「{name}」({val}) 小于下限 {vrule['min']}",
                })
            if vrule.get("max") is not None and num > Decimal(str(vrule["max"])):
                issues.append({
                    "field": name,
                    "code": "out_of_range",
                    "message": f"字段「{name}」({val}) 大于上限 {vrule['max']}",
                })

        if vrule.get("regex"):
            try:
                if not re.search(str(vrule["regex"]), val):
                    issues.append({
                        "field": name,
                        "code": "invalid_format",
                        "message": f"字段「{name}」不符合校验规则",
                    })
            except re.error:
                pass

        allowed_units = vrule.get("allowed_units") or []
        if ftype == "quantity" and allowed_units:
            qunit = _val(fields_map, "数量单位")
            if qunit and qunit not in allowed_units:
                issues.append({
                    "field": "数量单位",
                    "code": "invalid_unit",
                    "message": f"数量单位「{qunit}」不在允许范围（{', '.join(allowed_units)}）",
                })

    # 数量 × 单价 与 金额 冲突检查
    qty_def = next((d for d in defs if d["name"] == "数量"), None)
    qty_rule = (qty_def or {}).get("validation_rule") or {}
    if qty_rule.get("check_qty_price_total", True):
        qty_str = _val(fields_map, "数量")
        price_str = _val(fields_map, "单价")
        total_str = _val(fields_map, "金额")
        qty_num = quantities.number(qty_str) if qty_str else None
        price_num = quantities.number(price_str) if price_str else None
        total_num = quantities.number(total_str) if total_str else None
        if qty_num and price_num and total_num and qty_num > 0 and price_num > 0 and total_num > 0:
            qty_unit = _val(fields_map, "数量单位")
            price_unit = _price_unit_from_evidence(evidences)
            aligned_qty = _align_qty_for_price(qty_num, qty_unit, price_unit)
            if aligned_qty is None:
                if qty_unit and price_unit:
                    issues.append({
                        "field": "数量单位",
                        "code": "incompatible_price_unit",
                        "message": f"数量单位「{qty_unit}」与单价单位「{price_unit}」无法换算",
                    })
                return issues
            expected = aligned_qty * price_num
            tol_pct = Decimal(str(qty_rule.get("tolerance_pct", 1.0)))
            tolerance = max(Decimal("1"), expected * tol_pct / Decimal("100"))
            if abs(expected - total_num) > tolerance:
                issues.append({
                    "field": "金额",
                    "code": "qty_price_total_mismatch",
                    "message": (
                        f"数量({quantities.format_number(aligned_qty)}{price_unit or qty_unit}) "
                        f"× 单价({price_str}) = {expected:.2f} 与金额({total_str}) 不一致"
                    ),
                })
    return issues
