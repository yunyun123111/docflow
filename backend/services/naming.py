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
from backend.services.fields import (
    FIELD_AMOUNT, FIELD_COMPANY, FIELD_CONTRACT_NO, FIELD_COUNTERPARTY,
    FIELD_DATE, FIELD_DOC_NO, FIELD_GOODS, FIELD_QUANTITY, FIELD_QUANTITY_UNIT, FIELD_VESSEL,
)
from backend.utils.fs import safe_filename

_FIELD_KEYS = {
    "company": FIELD_COMPANY, "counterparty": FIELD_COUNTERPARTY,
    "contract_no": FIELD_CONTRACT_NO, "amount": FIELD_AMOUNT, "doc_no": FIELD_DOC_NO,
    "vessel": FIELD_VESSEL, "goods": FIELD_GOODS,
    "quantity": FIELD_QUANTITY, "quantity_unit": FIELD_QUANTITY_UNIT,
}


# 公司简称：去掉组织形式后缀、括号里的行政区划、以及分支机构尾巴，只留字号+行业。
# 城市字号前缀（青岛中资…）保留：它是字号的一部分，去掉会和别的公司撞名。
_COMPANY_SUFFIX_RE = re.compile(
    r"(?:股份有限公司|有限责任公司|有限公司|股份公司|集团公司|集团|公司|厂|商行|商店|经营部)$")
# 组织形式词不锚定：「中国建设银行股份有限公司太原分行」里它在城市名前面，锚定后缀够不着
_COMPANY_FORM_RE = re.compile(r"股份有限公司|有限责任公司|有限公司|股份公司|集团公司")
_COMPANY_BRANCH_RE = re.compile(r"(?:分行|支行|分公司|支公司|办事处|营业部)$")
_COMPANY_REGION_RE = re.compile(r"[（(][^（）()]{1,12}[)）]")
_CN_DATE_RE = re.compile(r"^\s*(\d{4})\s*[-/.年_]\s*(\d{1,2})\s*[-/.月_]\s*(\d{1,2})?")
# 标题位开头残留的日期串：扫描件原名常是 20260305_xxx，日期已单独成段就别再拖进标题
_LEADING_DATE_RE = re.compile(r"^\s*(?:20\d{2}[-/年._]?\d{1,2}[-/月._]?\d{1,2}日?|20\d{6})\s*[_\-.\s]*")
_EXT_RESIDUE_RE = re.compile(
    r"\.(pdf|jpe?g|png|gif|bmp|tiff?|webp|docx?|xlsx?|pptx?|txt|csv|ofd)(-\d+)?\s*$", re.I)
# 扫描 App 自动起的名字：「扫描全能王 2026-12-10 16.36」既没有业务标题，
# 还会把 App 名和拍摄时间拖进文件名；去掉这些噪声后标题位为空就自动跳过该段。
_SCANNER_PREFIX_RE = re.compile(
    r"^\s*(?:扫描全能王|全能扫描王|夸克扫描王|扫描王|CamScanner)\s*[_\-.\s]*", re.I)
_TITLE_DATETIME_RE = re.compile(
    r"(?<!\d)20\d{2}\s*[-/.年_]\s*\d{1,2}\s*[-/.月_]\s*\d{1,2}(?:\s*日)?"
    r"|(?<!\d)\d{1,2}[:：]\d{2}(?:[:：]\d{2})?(?!\d)"
    r"|(?:^|\s)(?:[01]?\d|2[0-3])\.[0-5]\d(?:\.\d{2})?(?!\d)")
# 扫描件常见的「纯时间戳」标题：去掉日期时间后只剩这些就算没有标题
_SCANNER_STEM_RE = re.compile(
    r"^(?:扫描全能王|全能扫描王|夸克扫描王|扫描王|CamScanner|img|image|scan)[_\-\s]*\d*$", re.I)


def company_short(value: str) -> str:
    """公司全称 → 简称。渲染与命名格式反推共用同一套规则，两边才不会打架。"""
    raw = (value or "").strip()
    stripped = _COMPANY_REGION_RE.sub("", raw)
    stripped = _COMPANY_FORM_RE.sub("", stripped)
    stripped = _COMPANY_BRANCH_RE.sub("", stripped.strip())
    stripped = _COMPANY_SUFFIX_RE.sub("", stripped.strip()).strip()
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


def _title_value(original: str, contract_no: str, used: tuple = ()) -> str:
    """{title} 去掉已经单独成段的值（合同号/日期/公司…），也丢掉 .pdf-1 这类上传残留。

    扫描件的文件名往往就是「日期_合同号_描述」，原样拼进模板会得到
    20260512_HSYCXS（DD）-2026-0236_20260512_销售合同.pdf 这种日期重复两次的名字。
    used 是本次渲染里已经用掉的段值，标题位不该再把它们重复一遍。
    """
    t = original or ""
    if contract_no and contract_no in t:
        t = t.replace(contract_no, "")
    for v in used:
        if v and v in t:
            t = t.replace(v, "")
    # 扫描 App 名/开头日期都是「系统自动起的名字」的信号；这种文件名里成串的日期时间
    # 不是业务标题，才清掉。普通业务名里的「12.09」这类数字要保持原样。
    auto_name = bool(_SCANNER_PREFIX_RE.match(t) or _LEADING_DATE_RE.match(t))
    t = _LEADING_DATE_RE.sub("", t)
    t = _EXT_RESIDUE_RE.sub("", t).strip(" _.-")
    t = _SCANNER_PREFIX_RE.sub("", t)
    if auto_name:
        t = _TITLE_DATETIME_RE.sub(" ", t)
    t = re.sub(r"\s+", " ", t).strip(" _.-（）()【】")
    if (not t or _SCANNER_STEM_RE.match(t)
            or re.fullmatch(r"(?:pdf|jpg|jpeg|png|gif|bmp|webp|tiff|docx?|xlsx?|pptx?|txt|csv|pdf-\d+|\d+)[- _]?\d*", t, re.I)):
        return ""
    return t


def _conf_gate() -> float:
    return float(getattr(settings, "NAMING_MIN_FIELD_CONFIDENCE", 0.6))


def _segment_value(key: str, fields: dict, doc_type: str, category_path: str, now: datetime,
                   original: str, func: str = "", used: tuple = (),
                   aliases: dict[str, str] | None = None) -> tuple[str, str]:
    """返回 (段值, 原因)。原因让界面能说清「这一段为什么是空的」，而不是静默塌掉。

    契约：
    - {date}/{year:doc}/{month:doc}/{day:doc} 取文档日期；缺失就空着，绝不冒充处理当天。
      想要处理时间请显式写 {date:archived}/{year}/{month}/{day}。
    - 字段置信度低于 NAMING_MIN_FIELD_CONFIDENCE 的值不入名：猜测不该和确证同权。
    """
    gate = _conf_gate()
    # 占位符名（company/date/amount）和库里的中文字段名是两套标识，先分清再取值
    if key == "date":
        if func == "archived":
            return _date_value(now.strftime("%Y-%m-%d"), ""), "ok"
        entry = fields.get(FIELD_DATE)
        if not entry or not str(entry[0]).strip():
            return "", "no_doc_date"
        if float(entry[1]) < gate:
            return "", "low_confidence"
        return _date_value(str(entry[0]), func), "ok"
    if key in ("year", "month", "day"):
        if func == "doc":
            entry = fields.get(FIELD_DATE)
            if not entry or not str(entry[0]).strip():
                return "", "no_doc_date"
            if float(entry[1]) < gate:
                return "", "low_confidence"
            m = _CN_DATE_RE.match(str(entry[0]))
            if not m:
                return "", "no_doc_date"
            y, mo, d = m.group(1), int(m.group(2)), int(m.group(3) or 1)
            return {"year": y, "month": f"{mo:02d}", "day": f"{d:02d}"}[key], "ok"
        return now.strftime({"year": "%Y", "month": "%m", "day": "%d"}[key]), "ok"
    if key in _FIELD_KEYS:
        entry = fields.get(_FIELD_KEYS[key])
        if not entry or not str(entry[0]).strip():
            return "", "missing"
        if float(entry[1]) < gate:
            return "", "low_confidence"
        value = str(entry[0])
        if key in ("company", "counterparty") and func == "short":
            value = company_short(value)
        if key == "amount":
            value = _amount_value(value, func)
        return value, ("ok" if value else "missing")
    if key == "field":
        # 通用自定义字段占位符：{field:船名} 或配置别名 {field:船舶名称}。
        if not func:
            return "", "unknown"
        entry = fields.get(func)
        if not entry:
            from backend.services import field_defs

            amap = aliases if aliases is not None else field_defs.alias_map(None, doc_type)
            canon = amap.get(func)
            if canon:
                entry = fields.get(canon)
        if not entry or not str(entry[0]).strip():
            return "", "missing"
        if float(entry[1]) < gate:
            return "", "low_confidence"
        return str(entry[0]), "ok"
    if key == "type":
        return (doc_type or ""), ("ok" if doc_type else "missing")
    if key == "category":
        leaf = (category_path or "").split("/")[-1] if category_path else ""
        value = leaf if func != "root" else (category_path or "").split("/")[0]
        return value, ("ok" if value else "missing")
    if key == "title":
        value = _title_value(original, _field_str(fields, FIELD_CONTRACT_NO), used)
        return value, ("ok" if value else "missing")
    if key == "orig":
        return (original or ""), ("ok" if original else "missing")
    if key == "underscore":
        return "_", "ok"
    return "", "unknown"  # 未知占位符按空处理


def _render(pattern: str, fields: dict, doc_type: str, category_path: str,
            now: datetime, original: str, aliases: dict[str, str] | None = None) -> tuple[str, list[dict]]:
    out: list[str] = []
    infos: list[dict] = []
    used: list[str] = []
    rest = pattern
    while "{" in rest:
        head, _, tail = rest.partition("{")
        out.append(head)
        seg, _, rest = tail.partition("}")
        key, sep, func = seg.partition(":")
        value, reason = _segment_value(key.strip(), fields, doc_type, category_path, now, original,
                                       func.strip() if sep else "", tuple(used), aliases=aliases)
        out.append(value)
        if value:
            used.append(value)
        infos.append({"token": seg.strip(), "value": value, "reason": reason})
    out.append(rest)
    return "".join(out), infos


def explain(pattern: str, fields: dict, doc_type: str = "", category_path: str = "",
            now: datetime | None = None, original: str = "",
            aliases: dict[str, str] | None = None) -> list[dict]:
    """逐段说明这个模板会取到什么、为什么空着——命名契约对用户可见的那一面。"""
    _, infos = _render(pattern, fields, doc_type, category_path, now or datetime.now(), original, aliases=aliases)
    return infos


def render_name(pattern: str, fields: dict, ext: str, doc_type: str = "", category_path: str = "",
                now: datetime | None = None, original: str = "",
                aliases: dict[str, str] | None = None) -> str:
    now = now or datetime.now()
    rendered, _ = _render(pattern, fields, doc_type, category_path, now, original, aliases=aliases)
    base = re.sub(r"_{2,}", "_", rendered).strip("_.- ")
    if not base:
        base = original or "文档"
    return safe_filename(base, ext)


def render_path(template: str, fields: dict, doc_type: str, category_path: str,
                 now: datetime | None = None, original: str = "",
                 aliases: dict[str, str] | None = None) -> list[str]:
    """归档目录模板逐段渲染；渲染后为空的段跳过。"""
    now = now or datetime.now()
    segments: list[str] = []
    for raw in (template or "").split("/"):
        raw = raw.strip()
        if not raw:
            continue
        seg_raw, _ = _render(raw, fields, doc_type, category_path, now, original, aliases=aliases)
        seg = re.sub(r"_{2,}", "_", seg_raw).strip("_.- ")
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