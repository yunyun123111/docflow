"""默认种子数据：分类树 + 关键词 + 基础规则 + 重命名模板。首次启动写入。"""
from __future__ import annotations

from sqlalchemy.orm import Session

from backend.models import (
    Category, CategoryKeyword, ClassifyRule, DocRequirement, FieldDefinition, FilenameRule, RenameTemplate,
)

DEFAULT_TREE: dict[str, tuple[list[str], list[str]]] = {
    "合同": (["采购合同", "销售合同", "框架合同", "补充协议", "结算单", "货权转移"],
             ["合同", "协议", "签署"]),
    "财务": (["发票", "银行回单", "对账单", "收付款凭证"], ["发票", "回单", "转账", "付款", "收款"]),
    "业务": (["报价单", "订单", "出货单", "入库单", "提货单"],
             ["报价", "订单", "出货", "入库", "提货"]),
    "项目资料": ([], ["方案", "验收", "投标"]),
    "证照": ([], ["执照", "许可", "资质"]),
    "其他": ([], []),
}

DEFAULT_TYPE_RULES = [
    ("发票识别", "发票", "keyword", "发票", 0.92),
    ("银行回单", "银行回单", "keyword", "回单", 0.9),
    ("结算单", "结算单", "keyword", "结算", 0.88),
    ("合同识别", "合同", "keyword", "合同", 0.9),
    ("订单识别", "订单", "keyword", "订单", 0.85),
    ("报价单", "报价单", "keyword", "报价", 0.85),
    ("出货单", "出货单", "keyword", "出货", 0.85),
    ("提货单", "提货单", "keyword", "提货", 0.86),
    ("入库单", "入库单", "keyword", "入库", 0.88),   # 采购合同必备单据，缺了规则就永远识别不出来
    ("收付款凭证", "收付款凭证", "regex",
     "收款凭证|付款凭证|转账凭证|进账单|电子回单|支付凭证", 0.88),
]

# 文件名直达规则（旧版沿用）：业务编码前缀 → 合同叶子分类。
# 命中即直接归档，不解析 / 不 OCR / 不调 AI；用户可在「规则中心 → 文件名规则」里停用或修改。
DEFAULT_DIRECT_FILENAME_RULES: list[tuple[str, str, str, str]] = [
    # (文件名匹配正则, 目标分类路径, 单据类型, 备注)；类型写「合同」、细分交给分类叶子，与识别链口径一致
    ("SJWLXS", "合同/销售合同", "合同", "SJWLXS=销售合同"),
    ("HSYCXS", "合同/销售合同", "合同", "HSYCXS=销售合同"),
    ("SJWLCG", "合同/采购合同", "合同", "SJWLCG=采购合同"),
    ("HSYCCG", "合同/采购合同", "合同", "HSYCCG=采购合同"),
]

# 必备单据清单：决定“缺发票/缺提货单”这类可上传补齐的差异。
# 回款凭证不在此表（已有 missing_payment 管），避免同一件事报两条。
DEFAULT_REQUIREMENTS: dict[str, list[str]] = {
    "销售合同": ["发票", "结算单", "提货单"],
    "采购合同": ["发票", "结算单", "入库单"],
}

# 默认业务字段定义（document_type="" 为通用默认，按单据类型可覆盖必填/别名/提取/校验）
DEFAULT_FIELD_DEFINITIONS: list[dict] = [
    {
        "document_type": "", "name": "船名", "field_type": "text", "unit": "",
        "aliases": ["船舶名称", "船只", "轮船", "船号", "Vessel", "M/V"],
        "required_when": "none", "extract_mode": "builtin", "extract_pattern": "",
        "validation_rule": {}, "sort_order": 10, "is_builtin": True,
    },
    {
        "document_type": "", "name": "货名", "field_type": "text", "unit": "",
        "aliases": ["货物名称", "货物或应税劳务名称", "品名", "品种", "矿种", "标的物", "标的", "商品名称"],
        "required_when": "none", "extract_mode": "builtin", "extract_pattern": "",
        "validation_rule": {}, "sort_order": 20, "is_builtin": True,
    },
    {
        "document_type": "", "name": "数量", "field_type": "quantity", "unit": "吨",
        "aliases": ["合同数量", "约定数量", "结算数量", "结算重量", "结算量", "交货数量", "提货数量",
                    "出库数量", "入库数量", "实收数量", "实发数量", "实提数量", "净重", "重量", "吨数"],
        "required_when": "none", "extract_mode": "builtin", "extract_pattern": "",
        "validation_rule": {"min": 0, "check_qty_price_total": True, "tolerance_pct": 1.0},
        "sort_order": 30, "is_builtin": True,
    },
    {
        "document_type": "", "name": "数量单位", "field_type": "text", "unit": "",
        "aliases": ["计量单位", "单位"],
        "required_when": "none", "extract_mode": "builtin", "extract_pattern": "",
        "validation_rule": {}, "sort_order": 35, "is_builtin": True,
    },
    {
        "document_type": "", "name": "单价", "field_type": "money", "unit": "元",
        "aliases": ["含税单价", "结算单价", "合同单价", "成交单价"],
        "required_when": "none", "extract_mode": "builtin", "extract_pattern": "",
        "validation_rule": {"min": 0}, "sort_order": 40, "is_builtin": True,
    },
    {
        "document_type": "", "name": "金额", "field_type": "money", "unit": "元",
        "aliases": ["合同总金额", "价税合计", "合计金额", "结算金额", "总金额"],
        "required_when": "none", "extract_mode": "builtin", "extract_pattern": "",
        "validation_rule": {"min": 0}, "sort_order": 50, "is_builtin": True,
    },
    {
        "document_type": "", "name": "日期", "field_type": "date", "unit": "",
        "aliases": ["签订日期", "签约时间", "开票日期", "结算日期", "出单日期", "交易日期"],
        "required_when": "none", "extract_mode": "builtin", "extract_pattern": "",
        "validation_rule": {}, "sort_order": 60, "is_builtin": True,
    },
    {
        "document_type": "", "name": "合同编号", "field_type": "identifier", "unit": "",
        "aliases": ["合同号", "协议编号", "订单编号"],
        "required_when": "none", "extract_mode": "builtin", "extract_pattern": "",
        "validation_rule": {}, "sort_order": 70, "is_builtin": True,
    },
    {
        "document_type": "", "name": "单据编号", "field_type": "identifier", "unit": "",
        "aliases": ["发票号码", "提单号", "结算单号", "入库单号", "出库单号", "回单号"],
        "required_when": "none", "extract_mode": "builtin", "extract_pattern": "",
        "validation_rule": {}, "sort_order": 80, "is_builtin": True,
    },
    {
        "document_type": "", "name": "公司名称", "field_type": "text", "unit": "",
        "aliases": ["我方单位", "我方公司"],
        "required_when": "none", "extract_mode": "builtin", "extract_pattern": "",
        "validation_rule": {}, "sort_order": 90, "is_builtin": True,
    },
    {
        "document_type": "", "name": "对方单位", "field_type": "text", "unit": "",
        "aliases": ["客户", "客户名称", "购买方", "销售方", "供方", "需方", "往来单位"],
        "required_when": "none", "extract_mode": "builtin", "extract_pattern": "",
        "validation_rule": {}, "sort_order": 100, "is_builtin": True,
    },
    {
        "document_type": "", "name": "装货港", "field_type": "text", "unit": "",
        "aliases": ["装港", "装货港", "起运港", "发货港"],
        "required_when": "none", "extract_mode": "label", "extract_pattern": "",
        "validation_rule": {}, "sort_order": 110, "is_builtin": True,
    },
    {
        "document_type": "", "name": "卸货港", "field_type": "text", "unit": "",
        "aliases": ["卸港", "卸货港", "目的港", "到货港"],
        "required_when": "none", "extract_mode": "label", "extract_pattern": "",
        "validation_rule": {}, "sort_order": 120, "is_builtin": True,
    },
    {
        "document_type": "", "name": "交货地点", "field_type": "text", "unit": "",
        "aliases": ["交货地", "交货地点", "目的地"],
        "required_when": "none", "extract_mode": "label", "extract_pattern": "",
        "validation_rule": {}, "sort_order": 130, "is_builtin": True,
    },
]


def seed_defaults(db: Session) -> None:
    if db.query(Category).count():
        return
    order = 0
    for parent_name, (children, keywords) in DEFAULT_TREE.items():
        parent = Category(name=parent_name, path=parent_name, sort_order=order)
        db.add(parent)
        db.flush()
        for kw in keywords:
            db.add(CategoryKeyword(category_id=parent.id, keyword=kw))
        order += 1
        for child in children:
            db.add(Category(name=child, path=f"{parent_name}/{child}", parent_id=parent.id, sort_order=order))
            order += 1
    for name, doc_type, mt, pattern, conf in DEFAULT_TYPE_RULES:
        db.add(ClassifyRule(name=name, pattern=pattern, match_type=mt, field="any",
                            document_type=doc_type, confidence=conf))
    db.add(RenameTemplate(name="发票", document_type="发票", pattern="发票_{date}_{amount}元"))
    # 不再种子“通用”模板：通用默认由设置页的 RENAME_TEMPLATE 提供，
    # 库里再留一条 document_type 为空的行只会变成“改了不生效”的第二真源。
    db.commit()


def _find_cat(db: Session, name: str, parent_id: int | None):
    q = db.query(Category).filter(Category.name == name)
    return q.filter(Category.parent_id == parent_id if parent_id is not None
                    else Category.parent_id.is_(None)).first()


def seed_missing(db: Session) -> None:
    """幂等补齐：老库也要拿到新增的分类/关键词/规则/必备清单。

    seed_defaults 只在空表时写入，所以已升级的库永远没有“提货单”这类新类型；
    这里按名称逐项补，已存在的一律跳过，不覆盖用户自己改过的东西。
    """
    added = False
    order = (db.query(Category).count() or 0) + 100
    for parent_name, (children, keywords) in DEFAULT_TREE.items():
        parent = _find_cat(db, parent_name, None)
        if parent is None:
            parent = Category(name=parent_name, path=parent_name, sort_order=order)
            db.add(parent)
            db.flush()
            order += 1
            added = True
        have_kw = {k.keyword for k in parent.keywords}
        for kw in keywords:
            if kw not in have_kw:
                db.add(CategoryKeyword(category_id=parent.id, keyword=kw))
                added = True
        for child in children:
            if _find_cat(db, child, parent.id) is None:
                db.add(Category(name=child, path=f"{parent_name}/{child}",
                                parent_id=parent.id, sort_order=order))
                order += 1
                added = True

    have_rule = {r.name for r in db.query(ClassifyRule).all()}
    for name, doc_type, mt, pattern, conf in DEFAULT_TYPE_RULES:
        if name not in have_rule:
            db.add(ClassifyRule(name=name, pattern=pattern, match_type=mt, field="any",
                                document_type=doc_type, confidence=conf))
            added = True

    have_req = {(r.contract_role, r.required_role) for r in db.query(DocRequirement).all()}
    for contract_role, req_roles in DEFAULT_REQUIREMENTS.items():
        for req_role in req_roles:
            if (contract_role, req_role) not in have_req:
                db.add(DocRequirement(contract_role=contract_role, required_role=req_role))
                added = True

    have_fields = {(r.document_type, r.name) for r in db.query(FieldDefinition).all()}
    for item in DEFAULT_FIELD_DEFINITIONS:
        key = (item.get("document_type", ""), item["name"])
        if key not in have_fields:
            db.add(FieldDefinition(**item))
            added = True

    # 文件名直达规则：只补缺，不动用户改过的规则；目标分类不存在则跳过
    have_direct = {(r.regex or "").lower() for r in db.query(FilenameRule)
                   .filter(FilenameRule.kind == "direct").all()}
    for pattern, path, doc_type, note in DEFAULT_DIRECT_FILENAME_RULES:
        if pattern.lower() in have_direct:
            continue
        cat = db.query(Category).filter(Category.path == path).first()
        if cat is None:
            continue
        db.add(FilenameRule(name=note, kind="direct", regex=pattern, replacement="",
                            category_id=cat.id, document_type=doc_type, confidence=0.99,
                            priority=100, enabled=True))
        added = True

    if added:
        db.commit()
