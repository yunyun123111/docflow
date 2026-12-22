"""分类聚合：规则命中 + 分类关键词打分 + 样例指纹匹配 + AI 兜底 → 最终建议。

理念沿用旧版：规则优先、AI 只在不确定时介入；样例匹配是本地零 token 通道。
学习记忆（格式样本 / 识别模板）见 services/memory.py，它是不确定时才该让位的本地通道。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache

from sqlalchemy.orm import Session

from backend.config import settings
from backend.models import Category, CategoryKeyword, RecognitionTemplate
from backend.services import ai as ai_service
from backend.services.confidence import combine, field_coverage
from backend.services.fields import FIELD_COMPANY, FIELD_CONTRACT_NO, FIELD_COUNTERPARTY, _same_company
from backend.services.memory import (field_names, loads, match_sample, match_template,
                                     record_sample_usage, record_template_usage)
from backend.services.rules import DirectHit, RuleHit, evaluate, header_span, match_direct_rule
from backend.services.text_norm import normalize_for_match

DOC_STOP = {"其他"}


@dataclass
class Classification:
    document_type: str = ""
    category_id: int | None = None
    category_path: str = ""
    confidence: float = 0.0
    detail: dict = field(default_factory=dict)
    rule_hits: list[dict] = field(default_factory=list)
    ai_used: bool = False
    sample_used: bool = False
    ai_fields: dict[str, tuple[str, float]] = field(default_factory=dict)


@lru_cache(maxsize=1024)
def _norm_kw(kw: str) -> str:
    return normalize_for_match(kw)


def _keyword_score(db: Session, text: str, filename: str) -> tuple[float, int | None]:
    """分类关键词打分：命中越集中、次数越多分越高。"""
    body = normalize_for_match((filename + " " + (text or ""))[:4000])
    stat: dict[int, int] = {}
    for kw, cat_id in db.query(CategoryKeyword.keyword, CategoryKeyword.category_id).all():
        nkw = _norm_kw(kw)
        if not nkw:
            continue
        c = body.count(nkw)
        if c:
            stat[cat_id] = stat.get(cat_id, 0) + min(c, 5)
    if not stat:
        return 0.0, None
    cat_id = max(stat, key=stat.get)
    return min(1.0, stat[cat_id] / 6.0), cat_id


def _category_by_name(db: Session, name: str) -> int | None:
    """类型名 → 同名分类叶子（发票→财务/发票，提货单→业务/提货单）。

    种子规则的 category_id 全是空的，于是分类只能靠关键词计数——合同正文里
    「付款」「发票」出现得比「合同」还密，合同就被归到了「财务」。类型既然已经
    判定为发票/提货单/入库单，归档目录就该落回它自己的叶子分类。
    """
    if not name:
        return None
    rows = db.query(Category).filter(Category.name == name).all()
    if not rows:
        return None
    return max(rows, key=lambda c: (c.path or c.name or "").count("/")).id


def _category_by_title(db: Session, filename: str, head: str) -> int | None:
    """类型只到「合同」时按抬头细分销售/采购/框架/补充协议，与归集角色同一口径。

    分不到叶子，业务包就没有合同锚，缺发票/缺提货单这类必备单据检查一条都对不上。
    """
    from backend.services.bundles import TITLE_ROLE_WORDS

    probe = f"{filename}\n{head}"
    for role, words in TITLE_ROLE_WORDS:
        if any(w in probe for w in words):
            return _category_by_name(db, role)
    return None


class SampleHit:
    """样本通道结果：kind 为 exact（同内容）/ layout（同版式不同内容）/ ""（未命中）。"""

    __slots__ = ("score", "document_type", "category_id", "kind", "sample_id")

    def __init__(self, score: float, document_type: str = "", category_id: int | None = None,
                 kind: str = "", sample_id: int | None = None):
        self.score, self.document_type, self.category_id = score, document_type, category_id
        self.kind, self.sample_id = kind, sample_id


def _sample_match(db: Session, text: str, anchors: set[str]) -> SampleHit:
    """样例库命中（零 token）：精确指纹优先，其次版式指纹。"""
    sample, score, kind = match_sample(db, text, anchors)
    if sample is None:
        return SampleHit(score)
    return SampleHit(score, sample.document_type, sample.category_id, kind, sample.id)


def _template_match(db: Session, doc_type: str, anchors: set[str]) -> RecognitionTemplate | None:
    """识别模板命中：同类型且关键字段齐全（用户已经确认过这个类型怎么归档）。"""
    return match_template(db, doc_type, anchors)


def _merge_ai_fields(local: dict, ai_fields: dict) -> dict:
    """并入 AI 字段，但公司/对方两个字段绝不覆盖本地判定。

    模型只会把文中第一家公司塞进「公司名称」，而本地是按 OUR_COMPANY 严格区分我方/对方的；
    直接覆盖会同时污染 {field:公司名称} 归档名与业务包的我方/对方配对。故：
    - 本地已判定的公司类字段一律保留；
    - AI 只能补位：公司名称必须是本公司，对方单位必须不是本公司。
    """
    from backend.config import settings
    from backend.services.fields import is_our_company

    ours = settings.our_companies
    merged = {k: v for k, v in ai_fields.items() if k not in (FIELD_COMPANY, FIELD_COUNTERPARTY)}
    comp = (ai_fields.get(FIELD_COMPANY) or "").strip()
    if FIELD_COMPANY not in local and comp and ours and is_our_company(comp, ours):
        merged[FIELD_COMPANY] = comp
    cp = (ai_fields.get(FIELD_COUNTERPARTY) or "").strip()
    if FIELD_COUNTERPARTY not in local and cp and not (ours and is_our_company(cp, ours)):
        merged[FIELD_COUNTERPARTY] = cp
    return merged


def _direct_classification(db: Session, filename: str, text: str, direct: DirectHit) -> Classification:
    """文件名直达规则命中：用户显式约定的最短通道，不再看关键词/样例/AI。"""
    cat = db.get(Category, direct.category_id) if direct.category_id else None
    doc_type = direct.document_type or (cat.name if cat else "")
    category_id = (cat.id if cat else None) or _category_by_name(db, doc_type)
    if category_id is None and doc_type:
        head, _end = header_span(text or "")
        category_id = _category_by_title(db, filename, head)
    path_name = ""
    if category_id:
        c = db.get(Category, category_id)
        path_name = c.path if c else ""
    detail = {"where": "filename_rule", "rule_id": direct.rule.id,
              "rule_name": direct.rule.name, "rule_pattern": direct.rule.regex}
    return Classification(
        document_type=doc_type or "其他", category_id=category_id, category_path=path_name,
        confidence=round(direct.confidence, 4), detail=detail,
        rule_hits=[{"rule_id": direct.rule.id, "name": direct.rule.name,
                    "score": direct.confidence, "where": "title"}],
        ai_used=False, sample_used=False, ai_fields={},
    )


def classify(db: Session, filename: str, text: str, extracted: dict, *,
             rules_override=None, allow_ai: bool = True) -> Classification:
    if rules_override is None:
        # 直达规则最先生效：命中即定性，不进入下面的评分/AI 通道
        direct = match_direct_rule(db, filename)
        if direct is not None:
            return _direct_classification(db, filename, text, direct)
    hits = evaluate(db, filename, text, rules_override=rules_override)
    rule_hit: RuleHit | None = hits[0] if hits else None
    rule_score = rule_hit.score if rule_hit else 0.0

    kw_score, kw_cat = _keyword_score(db, text, filename)
    f_score = field_coverage(extracted)

    anchors = field_names(extracted)
    hit = _sample_match(db, text, anchors)
    sample_score, sample_type, sample_cat = hit.score, hit.document_type, hit.category_id

    rule_type = rule_hit.rule.document_type if rule_hit else ""
    cat_from_rule = rule_hit.rule.category_id if rule_hit else None
    # 样例是用户逐份确认过的同模板文档，命中即最强证据。从前它永远排在规则后面，
    # 于是「把被判成发票的结算单改回来」这种纠正只学进库、从不生效，下一份照样错。
    sample_wins = bool(sample_type) and sample_score > rule_score
    doc_type = sample_type if sample_wins else (rule_type or sample_type)
    head, _head_end = header_span(text)
    if sample_wins:
        category_id = sample_cat or cat_from_rule or _category_by_name(db, doc_type)
    else:
        category_id = (cat_from_rule or sample_cat or _category_by_title(db, filename, head)
                       or _category_by_name(db, doc_type) or kw_cat)

    # 模板是「用户已经确认过这个类型怎么归档」的记忆：命中就不必再问 AI
    tpl = _template_match(db, doc_type, anchors)

    ai_score, ai_type, ai_cat, ai_used = 0.0, "", None, False
    merged_ai_fields: dict[str, tuple[str, float]] = {}
    uncertain = not hit.kind and tpl is None and max(rule_score, sample_score) < 0.75
    if allow_ai and uncertain and ai_service.ai_enabled():
        data = ai_service.classify(text, filename)
        if data:
            ai_used = True
            ai_score = data["confidence"]
            if data.get("document_type") and data["document_type"] not in DOC_STOP:
                ai_type = data["document_type"]
            cat_name = data.get("category", "")
            if cat_name and cat_name not in DOC_STOP:
                c = (db.query(Category).filter(Category.name == cat_name).first()
                     or db.query(Category).filter(Category.path.like(f"%{cat_name}%")).first())
                ai_cat = c.id if c else None
            ai_fields = {str(k): str(v) for k, v in (data.get("fields") or {}).items() if v}
            merged_ai_fields = {k: (v, 0.7) for k, v in _merge_ai_fields(extracted, ai_fields).items()}
            if merged_ai_fields:
                extracted = {**extracted, **merged_ai_fields}
                f_score = field_coverage(extracted)
                anchors = field_names(extracted)

    confidence, detail = combine(max(rule_score, sample_score), f_score, kw_score, ai_score)
    if not ai_used and ai_score == 0.0 and confidence < 1.0:
        # AI 通道缺席：按剩余权重归一化，否则纯规则场景永远到不了自动归档阈值
        from backend.config import settings as _s

        w = _s.confidence_weights()
        denom = 1.0 - w["ai"]
        if denom > 0:
            confidence = round(min(1.0, confidence / denom), 4)
    if rule_score >= 0.8 and f_score >= 0.5:
        # 规则与字段提取双通道一致 → 视为高确定
        confidence = max(confidence, 0.86)
    if rule_score >= 0.85 and (extracted.get(FIELD_CONTRACT_NO) or ("", 0))[1] >= 0.6:
        # 单据自带合同编号：它是某笔已有业务的附件证据，规则命中就该归档进包，
        # 否则提货单/入库单这类没有金额的单据全堆在待审核，齐备度永远补不齐。
        confidence = max(confidence, 0.86)

    final_type = doc_type or ai_type or "其他"
    final_cat = category_id or ai_cat or _category_by_name(db, final_type)
    if tpl is None:
        tpl = _template_match(db, final_type, anchors)   # 类型来自 AI 时再补一次

    memory: dict = {}
    if hit.kind:
        memory = {"sample_id": hit.sample_id, "sample_kind": hit.kind, "sample_score": sample_score}
        detail["sample"] = sample_score
        if sample_wins:
            # 版式命中只要过了阈值就是「用户亲手教过的同一类单据」，直接给到自动归档档；
            # 精确命中本来就是最强证据，按原分走。
            confidence = max(confidence, sample_score if hit.kind == "exact"
                             else settings.SAMPLE_AUTO_CONFIDENCE)
    if tpl is not None:
        if tpl.category_id:
            final_cat = tpl.category_id
        confidence = max(confidence, settings.TEMPLATE_CONFIDENCE)
        memory = {**memory, "template_id": tpl.id,
                  "template_fields": loads(tpl.require_fields, [])}
    if memory:
        detail["memory"] = memory

    path_name = ""
    if final_cat:
        cat = db.get(Category, final_cat)
        path_name = cat.path if cat else ""
    return Classification(
        document_type=final_type, category_id=final_cat, category_path=path_name,
        confidence=round(confidence, 4), detail=detail,
        rule_hits=[{"rule_id": h.rule.id, "name": h.rule.name, "score": h.score,
                     "where": h.where} for h in hits],
        ai_used=ai_used, sample_used=sample_wins,
        ai_fields=merged_ai_fields,
    )