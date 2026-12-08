"""自动学习记忆：格式样本（版式记忆）+ 识别模板（字段记忆）。

两条零 token 的本地通道，目的都是「用户只确认一次，同类文件以后不用再确认」：

1. 格式样本 document_samples —— 用户主动喂一份清晰典型的文档，系统本地提取版式指纹：
   业务标签词 + 相邻中文 2-gram + 字段锚点。之后遇到**名字完全模糊、但版式相同**的文件，
   按覆盖率打分过阈值就直接自动归档。
2. 识别模板 recognition_templates —— 人工审核确认归档时自动积累：
   记住「这个文档类型 → 归到这个分类，且必须带这几个关键字段」。下次同类型且字段齐全，
   直接按模板归档，不进人工审核、不耗 AI。

精确指纹（document_samples.text_norm）仍是第 1 层的特例：同模板同内容命中即最强证据。
"""
from __future__ import annotations

import json
import re
import threading
from collections import Counter, OrderedDict
from pathlib import Path

from sqlalchemy.orm import Session

from backend.config import settings
from backend.models import Category, Document, DocumentSample, DocumentText, RecognitionTemplate
from backend.services.fields import (FIELD_AMOUNT, FIELD_COMPANY, FIELD_CONTRACT_NO,
                                     FIELD_COUNTERPARTY, FIELD_DATE, FIELD_UNIT_PRICE)
from backend.services.fingerprint import fingerprint as make_fp
from backend.utils.logger import get_logger

logger = get_logger("services.memory")

# 不学习的类型：「其他」是兜底桶，学进去只会把垃圾分类固化
SKIP_TYPES = {"", "其他", "未识别"}

# 模板要求的关键字段按这个优先级取前 N 个：合同号是最强的「这是一份完整单据」证据
CORE_FIELDS = [FIELD_CONTRACT_NO, FIELD_DATE, FIELD_AMOUNT, FIELD_COMPANY,
               FIELD_COUNTERPARTY, FIELD_UNIT_PRICE]
MAX_REQUIRE = 3

# 业务标签词：版式识别用的高区分度词（覆盖合同/发票/出入库/回单这几类单据）
LABEL_WORDS: list[str] = [
    "合同编号", "合同号", "订单号", "发票号码", "发票代码", "开票日期", "提单号", "单据编号",
    "甲方", "乙方", "供方", "需方", "买方", "卖方", "签订日期", "签约地点", "签署",
    "数量", "单价", "金额", "总价", "合计", "小计", "大写", "税额", "税率", "价税合计",
    "规格型号", "货物名称", "产地", "单位", "吨", "湿吨", "船名", "航次", "水分", "扣重",
    "交货地点", "交货方式", "结算方式", "付款方式", "开户行", "账号", "备注",
    "质量", "验收", "违约责任", "化学成分", "含量",
    "销售合同", "采购合同", "框架协议", "补充协议", "结算单", "对账单", "提货单",
    "入库单", "出货单", "报价单", "银行回单", "转账", "收款", "付款",
]

# 纯停用字：由它们组成的 2-gram 没有区分度
_STOP_GRAM_CHARS = set("的了是在和有就都而及与或一个也不并且如果因为所以通过对于从中为")
_CN_RE = re.compile(r"[\u4e00-\u9fff]")

# 指纹特征数上限：控制单行体积（每条约 8KB 以内）
_MAX_GRAMS = 200
# 参与建指纹/打分的文本长度上限：版式特征集中在头部，长文截断不影响判定
_MAX_TEXT = 20000


def _probe(text: str) -> str:
    return (text or "")[:_MAX_TEXT]


def dumps(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def loads(raw: str, default):
    try:
        data = json.loads(raw or "")
    except (ValueError, TypeError):
        return default
    return data if isinstance(data, type(default)) else default


def field_names(values: dict) -> set[str]:
    """从 extracted.values 取「真的提到值」的字段名；空值不算锚点。"""
    out: set[str] = set()
    for name, entry in (values or {}).items():
        value = entry[0] if isinstance(entry, (tuple, list)) else entry
        if str(value or "").strip():
            out.add(str(name))
    return out


def build_fingerprint(text: str, anchors: set[str] | None = None) -> dict:
    """提取版式指纹：标签词 / 2-gram / 字段锚点 / 粗统计。"""
    body = _probe(text)
    labels: dict[str, int] = {}
    for word in LABEL_WORDS:
        hit = body.count(word)
        if hit:
            labels[word] = hit

    grams: Counter = Counter()
    chars = _CN_RE.findall(body)
    for i in range(len(chars) - 1):
        a, b = chars[i], chars[i + 1]
        if a in _STOP_GRAM_CHARS or b in _STOP_GRAM_CHARS:
            continue
        grams[a + b] += 1
    top = {g: c for g, c in grams.items() if c >= 2}
    top = dict(sorted(top.items(), key=lambda kv: (-kv[1], kv[0]))[:_MAX_GRAMS])

    stats = {
        "chars": len(body),
        "lines": len([ln for ln in body.splitlines() if ln.strip()]),
        "digit_ratio": round(len(re.findall(r"[0-9]", body)) / max(1, len(re.sub(r"\s", "", body))), 3),
    }
    return {"labels": labels, "grams": top, "anchors": sorted(anchors or set()), "stats": stats}


def _blend(sample: dict, other: dict) -> float:
    """一层特征的相似度：一半看「样本特征是否都在文档里」，一半看集合重合度。

    只看包含率会把所有中文商务单据都判成同版式——金额/合计/单价/日期这些词到处都有；
    只看 Jaccard 又会把同一张表的长版本判成不同版式。两个各占一半，谁也不许单独放行。
    """
    if not sample or not other:
        return 0.0
    hit = sum(c for key, c in sample.items() if key in other) / sum(sample.values())
    inter = sum(min(c, other.get(key, 0)) for key, c in sample.items())
    union = sum(sample.values()) + sum(other.values()) - inter
    jaccard = inter / union if union else 0.0
    return 0.5 * hit + 0.5 * jaccard


def match_score(fp: dict, target: dict) -> float:
    """文档指纹对样本指纹的版式相似度（0~1）。

    标签词 0.30 + 2-gram 0.45 + 字段锚点 0.25。缺层按可得权重归一后再压一档，
    宁可不命中，也不要靠残缺特征把文件误归档。
    """
    parts: list[tuple[float, float]] = [
        (0.30, _blend(fp.get("labels") or {}, target.get("labels") or {})),
        (0.45, _blend(fp.get("grams") or {}, target.get("grams") or {})),
    ]
    want, got = fp.get("anchors") or [], set(target.get("anchors") or [])
    if want:
        parts.append((0.25, len([f for f in want if f in got]) / len(want)))
    covered = sum(weight for weight, _ in parts)
    if covered <= 0:
        return 0.0
    score = sum(weight * s for weight, s in parts) / covered
    if covered < 1.0:
        score *= 0.9   # 缺层的样本证据更单薄：按可得权重归一后再压一档
    return round(min(score, 1.0), 4)


_FP_CACHE: OrderedDict[tuple[int | None, str, str, str], dict] = OrderedDict()
_FP_LOCK = threading.Lock()
_FP_CACHE_MAX = 512


def sample_fingerprint(sample: DocumentSample) -> dict:
    """还原样本行里的版式指纹；升级前的老样本没有这些列，返回空表示不参与版式匹配。"""
    key = (sample.id, sample.labels or "", sample.grams or "", sample.anchors or "")
    with _FP_LOCK:
        hit = _FP_CACHE.get(key)
        if hit is not None:
            _FP_CACHE.move_to_end(key)
            return hit
    fp = {"labels": loads(sample.labels, {}), "grams": loads(sample.grams, {}),
          "anchors": loads(sample.anchors, [])}
    res = fp if (fp["labels"] or fp["grams"]) else {}
    with _FP_LOCK:
        _FP_CACHE[key] = res
        _FP_CACHE.move_to_end(key)
        while len(_FP_CACHE) > _FP_CACHE_MAX:
            _FP_CACHE.popitem(last=False)
    return res


# ---------- 样本：命中 ----------
def exact_match(db: Session, text: str) -> tuple[DocumentSample | None, float]:
    """精确指纹命中：同一份模板同一批内容（同模板重复上传）。"""
    fp = make_fp(text)
    if not fp:
        return None, 0.0
    row = db.query(DocumentSample).filter(DocumentSample.text_norm == fp,
                                          DocumentSample.enabled.is_(True)).first()
    return (row, 0.95) if row else (None, 0.0)


def layout_match(db: Session, text: str, anchors: set[str] | None = None
                 ) -> tuple[DocumentSample | None, float]:
    """版式命中：同版式不同内容。文档指纹只算一次，再逐个样本比。"""
    target = build_fingerprint(text, anchors)
    if not target["labels"] and not target["grams"]:
        return None, 0.0
    best: DocumentSample | None = None
    best_score = 0.0
    for sample in db.query(DocumentSample).filter(DocumentSample.enabled.is_(True)).all():
        fp = sample_fingerprint(sample)
        if not fp:
            continue
        score = match_score(fp, target)
        if score > best_score:
            best, best_score = sample, score
    return best, round(best_score, 4)


def match_sample(db: Session, text: str, anchors: set[str] | None = None
                 ) -> tuple[DocumentSample | None, float, str]:
    """样本通道统一入口：精确优先，其次版式。返回 (样本, 分数, 命中方式)。"""
    row, score = exact_match(db, text)
    if row is not None:
        return row, score, "exact"
    row, score = layout_match(db, text, anchors)
    if row is not None and score >= settings.SAMPLE_MATCH_THRESHOLD:
        return row, score, "layout"
    return None, score, ""


# ---------- 样本：学习 ----------
def store_copy(doc: Document, *, copy_file: bool = True) -> tuple[str, str]:
    """把样本文件复制进样本区，返回 (存放路径, 展示名)。

    归档区里的文件会被改名/移动，样本必须自带一份副本才认得出指纹。
    """
    import shutil

    src = Path(doc.current_path or doc.original_path)
    settings.sample_root.mkdir(parents=True, exist_ok=True)
    target = settings.sample_root / f"sample_{doc.id}_{src.name}"
    if copy_file and src.is_file() and not target.exists():
        try:
            shutil.copy2(str(src), str(target))
        except OSError as exc:  # noqa: BLE001
            logger.warning("样本副本保存失败 doc=%s: %s", doc.id, exc)
            return "", src.name
    return (str(target) if target.exists() else ""), src.name


def _fp_columns(fp: dict) -> dict:
    return {"labels": dumps(fp["labels"]), "grams": dumps(fp["grams"]), "anchors": dumps(fp["anchors"])}


def learn_from_document(db: Session, doc: Document, *, text: str | None = None,
                        anchors: set[str] | None = None, note: str = "",
                        copy_file: bool = True) -> DocumentSample | None:
    """把一份已入库文档记为格式样本（同精确指纹只更新版式特征，不重复存）。"""
    if text is None:
        row = db.get(DocumentText, doc.id)
        text = row.text if row else ""
    if anchors is None:
        anchors = {f.name for f in doc.fields if str(f.value or "").strip()}
    doc_type = (doc.document_type or "").strip()
    if not doc_type:
        return None
    norm = make_fp(text)
    if not norm:
        return None
    path, name = store_copy(doc, copy_file=copy_file)
    fp = build_fingerprint(text, anchors)
    sample = db.query(DocumentSample).filter(DocumentSample.text_norm == norm,
                                             DocumentSample.document_type == doc_type).first()
    if sample is not None:
        cols = _fp_columns(fp)
        for key, value in cols.items():
            setattr(sample, key, value)
        sample.enabled = True
        if note and not sample.note:
            sample.note = note
        db.commit()
        return sample
    sample = DocumentSample(name=name, path=path, document_type=doc_type,
                            category_id=doc.suggested_category_id or doc.archived_category_id,
                            text_norm=norm, note=note[:500], **_fp_columns(fp))
    db.add(sample)
    db.commit()
    return sample


def learn_from_upload(db: Session, *, name: str, path, text: str, document_type: str,
                      category_id: int | None, anchors: set[str], note: str = "") -> DocumentSample:
    """用户上传清晰样本：直接落版式指纹（同精确指纹的样本覆盖特征）。"""
    norm = make_fp(text)
    sample = db.query(DocumentSample).filter(DocumentSample.text_norm == norm,
                                             DocumentSample.document_type == document_type).first()
    if sample is not None:
        for key, value in _fp_columns(build_fingerprint(text, anchors)).items():
            setattr(sample, key, value)
        sample.category_id = category_id
        sample.enabled = True
        db.commit()
        return sample
    sample = DocumentSample(name=name, path=str(path), document_type=document_type,
                            category_id=category_id, text_norm=norm, note=note[:500],
                            **_fp_columns(build_fingerprint(text, anchors)))
    db.add(sample)
    db.commit()
    return sample


def rebuild_fingerprint(db: Session, sample: DocumentSample, text: str,
                        anchors: set[str] | None = None) -> None:
    """给老样本补版式特征（升级前的样本只有精确指纹）。"""
    for key, value in _fp_columns(build_fingerprint(text, anchors or set())).items():
        setattr(sample, key, value)
    db.commit()


def record_sample_usage(db: Session, sample: DocumentSample) -> None:
    sample.usage_count = (sample.usage_count or 0) + 1
    db.commit()


# ---------- 识别模板：学习 ----------
def learn_template(db: Session, doc: Document, *, category_id: int | None = None,
                   anchors: set[str] | None = None) -> RecognitionTemplate | None:
    """确认归档后记住该类型的归档方式。

    关键字段取 CORE_FIELDS 里这份文档真有的前 MAX_REQUIRE 个；已有模板时取交集，
    交集为空才换成新的一组——只增不减会让要求越来越苛刻，最后一条也命中不了。
    """
    doc_type = (doc.document_type or "").strip()
    if doc_type in SKIP_TYPES:
        return None
    if anchors is None:
        anchors = {f.name for f in doc.fields if str(f.value or "").strip()}
    picked = [f for f in CORE_FIELDS if f in anchors][:MAX_REQUIRE]
    if not picked:
        return None
    cat_id = category_id if category_id is not None else (doc.suggested_category_id
                                                          or doc.archived_category_id)
    tpl = db.query(RecognitionTemplate).filter(
        RecognitionTemplate.document_type == doc_type).first()
    if tpl is not None:
        old = loads(tpl.require_fields, [])
        keep = [f for f in old if f in picked]
        tpl.require_fields = dumps(keep or picked)
        if cat_id:
            tpl.category_id = cat_id
        tpl.enabled = True
        db.commit()
        return tpl
    tpl = RecognitionTemplate(document_type=doc_type, category_id=cat_id,
                              require_fields=dumps(picked),
                              note=f"由 {doc.original_filename} 确认归档时学习"[:500])
    db.add(tpl)
    db.commit()
    return tpl


def match_template(db: Session, doc_type: str, anchors: set[str] | None = None
                   ) -> RecognitionTemplate | None:
    """同类型且关键字段齐全 → 命中模板。"""
    doc_type = (doc_type or "").strip()
    if doc_type in SKIP_TYPES:
        return None
    tpl = db.query(RecognitionTemplate).filter(
        RecognitionTemplate.document_type == doc_type,
        RecognitionTemplate.enabled.is_(True)).first()
    if tpl is None:
        return None
    require = loads(tpl.require_fields, [])
    if not require:
        return None
    if anchors is None or not all(f in anchors for f in require):
        return None
    return tpl


def record_template_usage(db: Session, tpl: RecognitionTemplate) -> None:
    tpl.usage_count = (tpl.usage_count or 0) + 1
    db.commit()


# ---------- 命中记账 ----------
def record_hit(db: Session, detail: dict | None) -> None:
    """自动归档成功后给命中的样本/模板计一次票（学习页据此排优先级）。"""
    memory = (detail or {}).get("memory") or {}
    sample_id = memory.get("sample_id")
    tpl_id = memory.get("template_id")
    if sample_id:
        sample = db.get(DocumentSample, sample_id)
        if sample is not None:
            record_sample_usage(db, sample)
    if tpl_id:
        tpl = db.get(RecognitionTemplate, tpl_id)
        if tpl is not None:
            record_template_usage(db, tpl)


def category_path(db: Session, category_id: int | None) -> str:
    if not category_id:
        return ""
    cat = db.get(Category, category_id)
    return cat.path if cat else ""
