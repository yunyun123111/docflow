"""往来单位实体同步与本地消歧（先本地归一化匹配，再决定是否进大模型）。"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass

from sqlalchemy.orm import Session

from backend.models import (
    Bundle, Company, Document, DocumentField, Ledger, LedgerRow,
    STATUS_DUPLICATE, STATUS_RECYCLED, normalize_company_name,
)
from backend.services.fields import FIELD_COUNTERPARTY

_ALIAS_SPLIT_RE = re.compile(r"[,，、;\n；]+")
_LEGAL_SUFFIX_RE = re.compile(r"(?:有限责任公司|股份有限公司|集团有限公司|有限公司|集团公司|分公司|公司)$")
_NOISE_WORDS = (
    "帮我查一下", "帮我查下", "查一下", "查下", "请问", "统计一下", "统计", "查询", "汇总", "合计", "一共", "总共", "多少",
    "什么时候", "什么", "哪些", "几个", "几份", "几张", "几笔", "有没有", "是否", "关于", "以及", "或者", "最近", "近期",
    "今年", "去年", "本月", "上月", "本年", "合同", "协议", "结算单", "结算", "银行回单", "回单", "回款", "收款", "付款",
    "开票", "收票", "发票", "单据", "原件", "台账", "业务包", "金额", "总额", "总金额", "余额", "欠款", "未付", "已付",
    "未收", "已收", "未结清", "已结清", "执行中", "作废", "盖章", "违约金", "违约", "交货期", "交货", "质量", "条款", "单价",
    "数量", "有限公司", "有限责任", "股份", "集团", "公司", "和", "与", "跟", "对", "给", "向", "的", "了", "吗", "呢", "啊",
    "在", "有", "是", "签", "了",
)
_CHUNK_RE = re.compile(r"[\u4e00-\u9fffA-Za-z0-9]{2,}")


def parse_aliases(raw: str | list[str] | None) -> list[str]:
    if not raw:
        return []
    if isinstance(raw, list):
        items = raw
    else:
        s = str(raw).strip()
        if s.startswith("["):
            try:
                parsed = json.loads(s)
                if isinstance(parsed, list):
                    items = [str(x) for x in parsed]
                else:
                    items = _ALIAS_SPLIT_RE.split(s)
            except ValueError:
                items = _ALIAS_SPLIT_RE.split(s)
        else:
            items = _ALIAS_SPLIT_RE.split(s)
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        clean = str(item or "").strip()
        if clean and clean not in seen:
            seen.add(clean)
            out.append(clean)
    return out


def format_aliases(items: list[str] | str | None) -> str:
    return ",".join(parse_aliases(items))


def _core_name(norm_name: str) -> str:
    return _LEGAL_SUFFIX_RE.sub("", norm_name or "").strip()


def _infer_role(directions: set[str]) -> str:
    has_sale = "sale" in directions
    has_purchase = "purchase" in directions
    if has_sale and has_purchase:
        return "双边"
    if has_sale:
        return "下游客户"
    if has_purchase:
        return "上游供应商"
    return "双边"


def sync_companies_from_data(db: Session) -> int:
    """从现有业务包、台账与归档字段中幂等发现往来单位，补入 companies 表。"""
    existing = {c.normalized_name: c for c in db.query(Company).all() if c.normalized_name}
    discovered: dict[str, tuple[str, set[str]]] = {}

    def _collect(name: str | None, direction: str = "") -> None:
        raw = (name or "").strip()
        norm = normalize_company_name(raw)
        if not raw or not norm or len(norm) < 2:
            return
        cur = discovered.get(norm)
        if cur is None:
            dirs = {direction} if direction in ("sale", "purchase") else set()
            discovered[norm] = (raw, dirs)
        else:
            if direction in ("sale", "purchase"):
                cur[1].add(direction)

    for customer, direction in db.query(Bundle.customer, Bundle.direction).all():
        _collect(customer, direction or "")

    latest_ledger_id = db.query(Ledger.id).order_by(Ledger.id.desc()).limit(1).scalar()
    if latest_ledger_id:
        for customer, direction in (
            db.query(LedgerRow.customer, LedgerRow.direction)
            .filter(LedgerRow.ledger_id == latest_ledger_id)
            .all()
        ):
            _collect(customer, direction or "")

    for val, in (
        db.query(DocumentField.value)
        .join(Document, Document.id == DocumentField.document_id)
        .filter(
            DocumentField.name == FIELD_COUNTERPARTY,
            Document.status.notin_([STATUS_RECYCLED, STATUS_DUPLICATE]),
        )
        .all()
    ):
        _collect(val)

    added = 0
    for norm, (raw_name, dirs) in discovered.items():
        if norm in existing:
            comp = existing[norm]
            if comp.role == "双边" and dirs:
                inferred = _infer_role(dirs)
                if inferred != "双边":
                    comp.role = inferred
            continue
        # 若已存在同名标准名则跳过
        if db.query(Company).filter(Company.standard_name == raw_name).first():
            continue
        comp = Company(
            standard_name=raw_name,
            normalized_name=norm,
            aliases="",
            role=_infer_role(dirs),
            source="auto",
        )
        db.add(comp)
        existing[norm] = comp
        added += 1
    if added:
        db.commit()
    return added


def _extract_query_terms(query: str) -> list[str]:
    """提取查询中可能指代公司名的片段（去掉高频业务词与助词）。"""
    cleaned = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]+", " ", query or "")
    for w in sorted(_NOISE_WORDS, key=len, reverse=True):
        cleaned = cleaned.replace(w, " ")
    terms: list[str] = []
    seen: set[str] = set()
    for m in _CHUNK_RE.finditer(cleaned):
        t = m.group(0).strip()
        if len(t) >= 2 and t not in seen:
            seen.add(t)
            terms.append(t)
    return terms


@dataclass
class MatchResult:
    status: str                  # matched | ambiguous | none
    company: Company | None = None
    candidates: list[Company] | None = None


def match_companies_in_query(db: Session, query: str) -> MatchResult:
    """本地实体消歧：优先全称/别名精确包含，其次核心词片段模糊匹配多子公司。"""
    companies = db.query(Company).order_by(Company.id).all()
    if not companies:
        return MatchResult(status="none")

    norm_query = normalize_company_name(query).lower()
    if not norm_query:
        return MatchResult(status="none")

    # 1. 标准全称直接命中（按长度降序，优先最长精准匹配）
    exact_hits: list[Company] = []
    for c in companies:
        norm = (c.normalized_name or normalize_company_name(c.standard_name)).lower()
        if norm and norm in norm_query:
            exact_hits.append(c)
    if len(exact_hits) == 1:
        return MatchResult(status="matched", company=exact_hits[0])
    if len(exact_hits) > 1:
        # 若其中一条严格包含其他命中项，选最长全称
        exact_hits.sort(key=lambda x: len(x.normalized_name or x.standard_name), reverse=True)
        top = exact_hits[0]
        top_norm = (top.normalized_name or normalize_company_name(top.standard_name)).lower()
        if all((x.normalized_name or normalize_company_name(x.standard_name)).lower() in top_norm for x in exact_hits[1:]):
            return MatchResult(status="matched", company=top)
        return MatchResult(status="ambiguous", candidates=exact_hits)

    # 2. 显式别名命中
    alias_hits: list[Company] = []
    for c in companies:
        for alias in parse_aliases(c.aliases):
            na = normalize_company_name(alias).lower()
            if len(na) >= 2 and na in norm_query:
                alias_hits.append(c)
                break
    if len(alias_hits) == 1:
        return MatchResult(status="matched", company=alias_hits[0])
    if len(alias_hits) > 1:
        return MatchResult(status="ambiguous", candidates=alias_hits)

    # 3. 无别名命中时，用查询中的实体片段匹配公司核心名（解决“华润”匹配多家子公司）
    terms = _extract_query_terms(query)
    if not terms:
        return MatchResult(status="none")

    fuzzy_hits: list[Company] = []
    for c in companies:
        norm = (c.normalized_name or normalize_company_name(c.standard_name)).lower()
        core = _core_name(norm)
        for t in terms:
            tl = t.lower()
            if (len(tl) >= 2 and (tl in norm or (core and (tl in core or (len(core) >= 2 and core in tl))))):
                fuzzy_hits.append(c)
                break

    if len(fuzzy_hits) == 1:
        return MatchResult(status="matched", company=fuzzy_hits[0])
    if len(fuzzy_hits) > 1:
        return MatchResult(status="ambiguous", candidates=fuzzy_hits)
    return MatchResult(status="none")
