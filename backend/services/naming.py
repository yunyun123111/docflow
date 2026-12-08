"""命名：重命名模板 + 归档路径模板。

占位符：{date} {company} {counterparty} {contract_no} {amount} {type} {category}
{year} {month} {day} {title} {orig}；{date} 优先取文档字段日期，缺失时用处理当天。
{year} {month} {day} 取的是归档处理时间，不是文档日期。
分隔符直接写进模板即可（如 {date}_{title}），{underscore} 为兼容旧配置保留。
字段缺失导致段为空时自动跳过该段，连续下划线折叠，首尾的 _ . - 裁掉。
未知占位符按空渲染。

占位符可以带函数（老模板不带函数，行为完全不变）：
{date:dashed} 2026-03-05 / {date:cn} 2026年03月05日 / {date} 或 {date:compact} 20260305；
{company:short} {counterparty:short} 去行政区划与「有限公司」等后缀的公司简称；
{amount:int} 取整数部分 / {amount:round} 四舍五入到整数。未知函数按默认写法渲染。
"""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from backend.config import settings
from backend.models import RenameTemplate
from backend.services.fields import FIELD_AMOUNT, FIELD_COMPANY, FIELD_CONTRACT_NO, FIELD_COUNTERPARTY, FIELD_DATE
from backend.utils.fs import safe_filename

_FIELD_KEYS = {
    "company": FIELD_COMPANY, "counterparty": FIELD_COUNTERPARTY,
    "contract_no": FIELD_CONTRACT_NO, "amount": FIELD_AMOUNT,
}


# 公司简称：去掉行政区划前缀里用不上的部分和一堆组织形式后缀，只留字号+行业
_COMPANY_SUFFIX_RE = re.compile(
    r"(?:股份有限公司|有限责任公司|有限公司|股份公司|集团公司|集团|公司|厂|商行|商行$|商店|经营部)$")
_CN_DATE_RE = re.compile(r"^\s*(\d{4})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})?")


def company_short(value: str) -> str:
    """公司全称 → 简称。渲染与命名格式反推共用同一套规则，两边才不会打架。"""
    raw = (value or "").strip()
    stripped = _COMPANY_SUFFIX_RE.sub("", raw).strip()
    return stripped or raw


def _date_value(raw: str, func: str) -> str:
    """日期段：默认紧凑式（历史行为），:dashed/:cn 出别的写法。"""
    m = _CN_DATE_RE.match(raw or "")
    if not m:
        return (raw or "").replace("-", "")
    year, month, day = m.group(1), int(m.group(2)), m.group(3)
    if func == "dashed":
        return f"{year}-{month:02d}-{int(day or 1):02d}"
    if func == "cn":
        return f"{year}年{month:02d}月{int(day or 1):02d}日"
    return f"{year}{month:02d}{int(day or 1):02d}"


def _amount_value(raw: str, func: str) -> str:
    if not func:
        return raw
    digits = re.sub(r"[^0-9.\-]", "", raw or "")
    if not digits:
        return raw
    try:
        num = float(digits)
    except ValueError:
        return raw
    return str(int(num)) if func == "int" else str(round(num))


def _field_str(fields: dict[str, tuple[Any, float]], name: str) -> str:
    v = fields.get(name)
    return str(v[0]) if v else ""


def _title_value(original: str, contract_no: str) -> str:
    """{title} 去掉已经单独成段的合同号，也丢掉 .pdf-1 这类上传残留。

    扫描件的文件名往往就是合同号，原样拼进模板会得到
    20260512_HSYCXS（DD）-2026-0236_HSYCXS（DD）-2026-0236.pdf-1.pdf 这种名字。
    """
    t = original or ""
    if contract_no and contract_no in t:
        t = t.replace(contract_no, "")
    t = t.strip(" _.-（）()【】")
    if not t or re.fullmatch(r"(?:pdf|jpg|jpeg|png|gif|bmp|webp|tiff|docx?|xlsx?|pptx?|txt|csv|pdf-\d+|\d+)[- _]?\d*", t, re.I):
        return ""
    return t


def _segment_value(key: str, fields: dict, doc_type: str, category_path: str, now: datetime,
                   original: str, func: str = "") -> str:
    # 占位符名（company/date/amount）和库里的中文字段名是两套标识，先分清再取值
    if key == "date":
        return _date_value(_field_str(fields, FIELD_DATE) or now.strftime("%Y-%m-%d"), func)
    if key in _FIELD_KEYS:
        value = _field_str(fields, _FIELD_KEYS[key])
        if key in ("company", "counterparty") and func == "short":
            return company_short(value)
        if key == "amount":
            return _amount_value(value, func)
        return value
    if key == "year":
        return now.strftime("%Y")
    if key == "month":
        return now.strftime("%m")
    if key == "day":
        return now.strftime("%d")
    if key == "type":
        return doc_type or ""
    if key == "category":
        leaf = (category_path or "").split("/")[-1] if category_path else ""
        return leaf if func != "root" else (category_path or "").split("/")[0]
    if key == "title":
        return _title_value(original, _field_str(fields, FIELD_CONTRACT_NO))
    if key == "orig":
        return original or ""
    if key == "underscore":
        return "_"
    return ""  # 未知占位符按空处理


def _render(pattern: str, fields: dict, doc_type: str, category_path: str,
            now: datetime, original: str) -> str:
    out: list[str] = []
    rest = pattern
    while "{" in rest:
        head, _, tail = rest.partition("{")
        out.append(head)
        seg, _, rest = tail.partition("}")
        key, sep, func = seg.partition(":")
        out.append(_segment_value(key.strip(), fields, doc_type, category_path, now, original,
                                  func.strip() if sep else ""))
    out.append(rest)
    return "".join(out)


def render_name(pattern: str, fields: dict, ext: str, doc_type: str = "", category_path: str = "",
                now: datetime | None = None, original: str = "") -> str:
    now = now or datetime.now()
    base = re.sub(r"_{2,}", "_", _render(pattern, fields, doc_type, category_path, now, original)).strip("_.- ")
    if not base:
        base = original or "文档"
    return safe_filename(base, ext)


def render_path(template: str, fields: dict, doc_type: str, category_path: str,
                 now: datetime | None = None, original: str = "") -> list[str]:
    """归档目录模板逐段渲染；渲染后为空的段跳过。"""
    now = now or datetime.now()
    segments: list[str] = []
    for raw in (template or "").split("/"):
        raw = raw.strip()
        if not raw:
            continue
        seg = re.sub(r"_{2,}", "_", _render(raw, fields, doc_type, category_path, now, original)).strip("_.- ")
        if seg:
            segments.append(seg)
    return segments


SOURCE_LEARNED = "learned"        # 从用户手改的文件名学出来的格式
SOURCE_TEMPLATE = "template"      # 规则中心里按类型配的模板
SOURCE_DEFAULT = "default"        # 设置页的默认重命名模板


class TemplateChoice:
    """一次「这个类型该按什么格式命名」的结论，调用方据此记账与提示来源。"""

    __slots__ = ("pattern", "source", "pattern_id")

    def __init__(self, pattern: str, source: str, pattern_id: int | None = None):
        self.pattern, self.source, self.pattern_id = pattern, source, pattern_id


def configured_template(db: Session, doc_type: str) -> RenameTemplate | None:
    """规则中心里按单据类型定制的那条模板；老库里 document_type 为空的“通用”行不参与：
    两处都能改、却只有一处生效，用户在设置页改完模板发现文件名没变，比模板本身更难排查。
    """
    if not doc_type:
        return None
    return db.query(RenameTemplate).filter(RenameTemplate.document_type == doc_type).first()


def baseline_pattern(db: Session, doc_type: str) -> str:
    """没学到东西时本来会用的格式——学习时用它判断「这条名字有没有新信息」。"""
    t = configured_template(db, doc_type)
    return t.pattern if t else settings.RENAME_TEMPLATE


def best_pattern(db: Session, doc_type: str):
    """票数最高的已学命名格式：先看本类型，再看全类型通用（document_type 为空）。"""
    from backend.models import NamingPattern

    q = db.query(NamingPattern).filter(NamingPattern.enabled.is_(True))
    if doc_type:
        hit = (q.filter(NamingPattern.document_type == doc_type)
                .order_by(NamingPattern.support.desc(), NamingPattern.id.asc()).first())
        if hit is not None:
            return hit
    return (q.filter(NamingPattern.document_type == "")
            .order_by(NamingPattern.support.desc(), NamingPattern.id.asc()).first())


def resolve_choice(db: Session, doc_type: str) -> TemplateChoice:
    """学到的 > 按类型配的 > 设置页默认。

    学到的排在配置之前，是因为它来自用户亲手改过的文件名——比一条从没动过的模板记录
    更能代表真实习惯；不认可的话在「自动学习 → 命名格式」里停用或删除即可。
    """
    if settings.NAMING_LEARN_ENABLED and doc_type:
        p = best_pattern(db, doc_type)
        if p is not None:
            return TemplateChoice(p.pattern, SOURCE_LEARNED, p.id)
    t = configured_template(db, doc_type)
    if t is not None:
        return TemplateChoice(t.pattern, SOURCE_TEMPLATE)
    return TemplateChoice(settings.RENAME_TEMPLATE, SOURCE_DEFAULT)


def record_usage(db: Session, choice: TemplateChoice) -> None:
    """按学到的格式命命过一次名就记一票，学习页据此显示哪条格式在真正干活。"""
    if choice.source != SOURCE_LEARNED or choice.pattern_id is None:
        return
    from backend.models import NamingPattern

    p = db.get(NamingPattern, choice.pattern_id)
    if p is not None:
        p.usage_count = (p.usage_count or 0) + 1
        db.commit()


def template_for(db: Session, doc_type: str) -> RenameTemplate:
    """兼容旧调用：只关心模板本身时用这个，需要来源/记账请走 resolve_choice。"""
    choice = resolve_choice(db, doc_type)
    return RenameTemplate(name={"learned": "学到的命名格式", "template": "类型模板"}.get(choice.source, "默认"),
                          document_type=doc_type if choice.source == SOURCE_TEMPLATE else "",
                          pattern=choice.pattern, is_default=choice.source == SOURCE_DEFAULT)