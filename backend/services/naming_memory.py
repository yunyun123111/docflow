"""命名格式学习（命名记忆）。

痛点：同一类型几十份文件，内容各不相同，但命名习惯是固定的
（比如 青岛中资钢联_XS202608001_销售合同.pdf）。用户手工改一次文件名，
系统就应当把这个「格式」记下来，后面同类型的文件照这个格式命名。

做法（纯本地、零 token）：
1. 反推 —— 拿最终文件名 + 这份文档已识别的字段值，把文件名里能被字段值解释掉的
   片段换成 {contract_no}/{date:cn}/{company:short} 等占位符，剩下的原样留成字面量，
   得到一条候选 DSL；再用它反渲染一次，必须能还原出这个名字才收（防止学出脏格式）。
2. 计票 —— 同类型下按「贡献过这条格式的不同文档数」累计 support，票数最高的胜出。
3. 生效 —— 见 naming.resolve_choice：学到的 > 按类型配的模板 > 设置页默认。

与另外两张「记性」表的分工：
- DocumentSample      版式记性：长什么样 → 归到哪
- RecognitionTemplate 字段记性：什么类型 → 归到哪
- NamingPattern       命名记性：什么类型 → 叫什么名
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path

from sqlalchemy.orm import Session

from backend.config import settings
from backend.models import Category, Document, DocumentText, NamingPattern
from backend.services.fields import FIELD_AMOUNT, FIELD_COMPANY, FIELD_CONTRACT_NO, FIELD_COUNTERPARTY, FIELD_DATE
from backend.services import naming
from backend.utils.logger import get_logger

logger = get_logger("services.naming_memory")

# 重名时 unique_filename 追加的 _001：不是命名习惯的一部分，反推前先剥掉
_DEDUP_RE = re.compile(r"_\d{3,4}$")
# 基名里又出现扩展名，说明这个名字本身是脏的（合同.pdf-1.pdf）——
# 从它学出来的格式会把 .pdf-1 当固定字面量，必须拒收
_EXT_IN_STEM_RE = re.compile(
    r"\.(pdf|jpe?g|png|gif|bmp|tiff?|webp|docx?|xlsx?|pptx?|txt|csv|ofd|xml|zip|rar|7z|eml|msg)\b",
    re.I)
_DIGIT_RE = re.compile(r"[0-9０-９]")
_MAX_EVIDENCE = 8
_MAX_DOCS = 200

SOURCE_RENAME = "rename"
SOURCE_BACKFILL = "backfill"
SOURCE_MANUAL = "manual"


def _dumps(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _loads(raw: str, default):
    try:
        data = json.loads(raw or "")
    except (ValueError, TypeError):
        return default
    return data if isinstance(data, list) else default


# ---------------------------------------------------------------- 反推
def _values(fields_map: dict, doc_type: str, category_path: str, original_stem: str,
            now: datetime | None = None) -> dict[str, str]:
    """占位符 → 这份文档对应的值（映射口径与 naming._segment_value 保持一致）。"""
    def get(key: str) -> str:
        name = naming._FIELD_KEYS.get(key)
        entry = fields_map.get(name) if name else None
        return str(entry[0] if entry else "").strip()

    contract_no = get("contract_no")
    # date 不在 _FIELD_KEYS 里（占位符 {date} 取的是中文字段「日期」），单独取
    date_entry = fields_map.get(FIELD_DATE)
    values = {
        "company": get("company"),
        "counterparty": get("counterparty"),
        "contract_no": contract_no,
        "doc_no": get("doc_no"),
        "amount": get("amount"),
        "date": str(date_entry[0] if date_entry else "").strip(),
        "type": (doc_type or "").strip(),
        "category": (category_path or "").split("/")[-1] if category_path else "",
        "title": naming._title_value(original_stem or "", contract_no),
        "orig": (original_stem or "").strip(),
    }
    # 自定义补录字段也参与反推：手改名字里用到船名/吨数时，学成 {field:船名} 而非字面量
    known_names = {naming.FIELD_COMPANY, naming.FIELD_COUNTERPARTY, naming.FIELD_CONTRACT_NO,
                   naming.FIELD_DOC_NO, naming.FIELD_AMOUNT, FIELD_DATE}
    for name, entry in fields_map.items():
        if name in known_names:
            continue
        val = str(entry[0] if entry else "").strip()
        if val:
            values[f"field:{name}"] = val
    return values


def _variants(key: str, value: str) -> list[tuple[str, str]]:
    """一个值在文件名里可能的写法 → 对应占位符（含函数变形）。

    同一个写法只留一个占位符：两种写法撞车时（如 350000 既是 :int 也是 :round），
    留第一个，否则候选打分会被并列项搅乱，选出一个渲染不回去的占位符。
    """
    raw = (value or "").strip()
    if not raw:
        return []
    seen: dict[str, str] = {}

    def add(text: str, placeholder: str) -> None:
        if text and text not in seen:
            seen[text] = placeholder

    if key == "date":
        m = naming._CN_DATE_RE.match(raw)
        if not m:
            return []   # 解析不出年月日就没法保证 {date} 能渲染回这个名字
        year, month, day = m.group(1), int(m.group(2)), int(m.group(3) or 1)
        add(f"{year}{month:02d}{day:02d}", "{date}")
        add(f"{year}-{month:02d}-{day:02d}", "{date:dashed}")
        add(f"{year}年{month:02d}月{day:02d}日", "{date:cn}")
        return list(seen.items())

    add(raw, "{%s}" % key)
    add(re.sub(r"\s+", "", raw), "{%s}" % key)
    if key in ("company", "counterparty"):
        add(naming.company_short(raw), "{%s:short}" % key)
    if key == "amount":
        digits = re.sub(r"[^0-9.\-]", "", raw)
        try:
            num = float(digits)
        except ValueError:
            num = None
        if num is not None:
            add(str(int(num)), "{amount:int}")
            add(str(round(num)), "{amount:round}")
    return list(seen.items())


def _usable(text: str) -> bool:
    """太短或纯数字太短的片段容易误配，直接丢弃。"""
    if len(text) < 2:
        return False
    return not (text.isdigit() and len(text) < 3)


def _spans(stem: str, values: dict[str, str]) -> list[tuple[int, int, str]]:
    """在文件名里为各占位符的取值找位置：长匹配优先、互不重叠、大小写不敏感。"""
    low = stem.lower()
    cands: list[tuple[int, int, str]] = []
    for key, value in values.items():
        for text, placeholder in _variants(key, value):
            needle = text.lower()
            if not _usable(needle):
                continue
            pos = low.find(needle)
            while pos != -1:
                cands.append((pos, pos + len(needle), placeholder))
                pos = low.find(needle, pos + 1)
    cands.sort(key=lambda c: (-(c[1] - c[0]), c[0]))
    taken = bytearray(len(low))
    chosen: list[tuple[int, int, str]] = []
    for start, end, placeholder in cands:
        if any(taken[start:end]):
            continue
        taken[start:end] = b"\x01" * (end - start)
        chosen.append((start, end, placeholder))
    return sorted(chosen)


def _assemble(stem: str, spans: list[tuple[int, int, str]]) -> tuple[str | None, float]:
    """把命中的片段换成占位符拼回模板；返回 (模板, 覆盖率)。"""
    if not spans:
        return None, 0.0
    parts: list[str] = []
    pos = 0
    for start, end, placeholder in spans:
        literal = stem[pos:start]
        if "{" in literal or "}" in literal:
            return None, 0.0
        parts.append(literal)
        parts.append(placeholder)
        pos = end
    tail = stem[pos:]
    if "{" in tail or "}" in tail:
        return None, 0.0
    parts.append(tail)
    literals = [x for x in parts if "{" not in x]
    if any(_EXT_IN_STEM_RE.search(x) for x in literals):
        return None, 0.0
    # 字面量里不许有数字：名字里剩下的数字（35万、2026年、第3季度）几乎都来自这一份的
    # 内容而不是格式，焊进模板就等于给整类文件都冠上这一份的数字。
    if any(_DIGIT_RE.search(x) for x in literals):
        return None, 0.0
    covered = sum(end - start for start, end, _ in spans)
    template = "".join(parts)
    if not template.strip():
        return None, 0.0
    return template, covered / max(1, len(stem))


def derive_template(final_filename: str, fields_map: dict, doc_type: str = "",
                    category_path: str = "", original_stem: str = "",
                    now: datetime | None = None) -> str | None:
    """从「最终文件名 + 已知字段」反推命名 DSL；推不出来返回 None。

    推不出来的典型情况：文件名里没有任何字段值能解释（报销单-最终版.pdf）。
    这种临时起意的名字不该固化成整类的命名格式。
    """
    stem = Path(final_filename or "").stem
    if not stem:
        return None
    if _EXT_IN_STEM_RE.search(stem):
        return None   # 合同.pdf-1.pdf 这种脏名：从它学出来的格式带着 .pdf-1 字面量
    values = _values(fields_map, doc_type, category_path, original_stem, now)
    min_cov = float(settings.NAMING_LEARN_MIN_COVERAGE)
    candidates = [stem]
    stripped = _DEDUP_RE.sub("", stem)
    if stripped and stripped != stem:
        candidates.append(stripped)

    ext = Path(final_filename).suffix
    best: tuple[int, float, str] | None = None
    for cand, want in zip(candidates, (Path(final_filename).name, f"{stripped}{ext}")):
        template, coverage = _assemble(cand, _spans(cand, values))
        if template is None or coverage < min_cov or template.count("{") < 1:
            continue
        # 反渲染必须能还原出这个名字：占位符拼错、字面量丢了、safe_filename 改过字符，
        # 都会在这里露出来。宁可学不到，也不能把日期当字面量焊死进整类的格式里。
        rebuilt = naming.render_name(template, fields_map, ext, doc_type, category_path,
                                     now or datetime.now(), original_stem)
        if rebuilt.lower() != want.lower():
            continue
        score = (template.count("{"), round(coverage, 4))
        if best is None or score > (best[0], best[1]):
            best = (score[0], score[1], template)
    return best[2] if best else None


# ---------------------------------------------------------------- 计票
def _record(db: Session, doc_type: str, pattern: str, doc_id: int | None,
            filename: str, source: str, note: str = "") -> NamingPattern:
    """累计一票；同一份文档对同一格式只算一票，重复回填不会把票数刷高。"""
    row = (db.query(NamingPattern)
           .filter(NamingPattern.document_type == doc_type, NamingPattern.pattern == pattern).first())
    if row is None:
        row = NamingPattern(document_type=doc_type, pattern=pattern, source=source,
                            evidence=_dumps([]), doc_ids=_dumps([]), note=note[:500])
        db.add(row)
        db.flush()
    ids = _loads(row.doc_ids, [])
    evidence = _loads(row.evidence, [])
    if doc_id is not None and doc_id not in ids:
        ids.append(doc_id)
    if filename and filename not in evidence:
        evidence.append(filename)
    row.doc_ids = _dumps(ids[:_MAX_DOCS])
    row.evidence = _dumps(evidence[-_MAX_EVIDENCE:])
    row.support = len(ids) if ids else (row.support or 1)
    row.enabled = True
    db.commit()
    return row


def category_path_for(db: Session, doc: Document) -> str:
    cat_id = doc.archived_category_id or doc.suggested_category_id
    if not cat_id:
        return ""
    cat = db.get(Category, cat_id)
    return cat.path if cat else ""


def learn(db: Session, doc: Document, final_filename: str, *, source: str = SOURCE_RENAME,
          category_path: str | None = None, note: str = "") -> NamingPattern | None:
    """用户手改出来的名字 = 一次命名习惯的标注，反推并投一票。"""
    if not settings.NAMING_LEARN_ENABLED or not final_filename:
        return None
    doc_type = (doc.document_type or "").strip()
    if not doc_type:
        return None
    fields_map = fields_map_of(db, doc)   # 直查库：同 session 刚写的字段不在关系缓存里
    cat_path = category_path if category_path is not None else category_path_for(db, doc)
    original = Path(doc.original_filename or "").stem
    ext = Path(final_filename).suffix or Path(doc.current_path or doc.original_path).suffix
    template = derive_template(final_filename, fields_map, doc_type, cat_path, original)
    if template is None:
        return None
    baseline = naming.baseline_pattern(db, doc_type)
    if baseline == template:
        return None   # 和现有模板同一条，学不到新东西
    rendered = naming.render_name(baseline, fields_map, ext, doc_type, cat_path,
                                  original=original)
    if rendered.lower() == Path(final_filename).name.lower():
        return None   # 现有模板本来就会取这个名字：没有信息量
    return _record(db, doc_type, template, doc.id, Path(final_filename).name, source, note)


def learn_from_doc(db: Session, doc: Document, *, source: str = SOURCE_RENAME,
                   note: str = "") -> NamingPattern | None:
    """以文档当前文件名为准学习（改名/确认归档后调用）。"""
    current = doc.current_filename or Path(doc.current_path or "").name
    return learn(db, doc, current, source=source, note=note)


def backfill(db: Session, limit: int = 2000) -> dict:
    """从已归档文件现名反推历史命名习惯，让老库第一次用就有格式可用。"""
    from backend.models import STATUS_ARCHIVED

    rows = (db.query(Document).filter(Document.status == STATUS_ARCHIVED)
            .order_by(Document.archived_at.desc(), Document.id.desc())
            .limit(limit).all())
    scanned = learned = 0
    skipped: dict[str, int] = {}
    for doc in rows:
        scanned += 1
        before = (db.query(NamingPattern)
                  .filter(NamingPattern.document_type == (doc.document_type or "")).count())
        pattern = learn_from_doc(db, doc, source=SOURCE_BACKFILL, note="历史归档文件名回填")
        if pattern is None:
            key = "无文档类型" if not doc.document_type else "推不出格式"
            skipped[key] = skipped.get(key, 0) + 1
            continue
        after = (db.query(NamingPattern)
                 .filter(NamingPattern.document_type == (doc.document_type or "")).count())
        learned += 1 if after > before else 0
    return {"scanned": scanned, "patterns": (db.query(NamingPattern).count()),
            "created": learned, "skipped": skipped}


def text_of(db: Session, doc: Document) -> str:
    row = db.get(DocumentText, doc.id)
    return row.text if row else ""


def fields_map_of(db: Session, doc: Document) -> dict:
    """与归档命名同口径：直接查库，刚写进 session 的字段不会自动进关系缓存。"""
    from backend.models import DocumentField

    rows = db.query(DocumentField).filter(DocumentField.document_id == doc.id).all()
    return {f.name: (f.value, f.confidence) for f in rows}


def preview(db: Session, pattern: NamingPattern) -> str:
    """用这条格式最近一次依据的文档，渲染一个示例名字给界面看。"""
    ids = _loads(pattern.doc_ids, [])
    if not ids:
        return ""
    doc = db.get(Document, ids[-1])
    if doc is None:
        return ""
    ext = Path(doc.current_path or doc.original_path).suffix
    return naming.render_name(pattern.pattern, fields_map_of(db, doc), ext,
                              pattern.document_type or doc.document_type,
                              category_path_for(db, doc),
                              original=Path(doc.original_filename or "").stem)
