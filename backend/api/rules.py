"""规则管理：识别规则 / 重命名模板 / 文件名规则 / 规则模拟器 / 学习建议。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from backend.config import settings
from backend.database import get_db
from backend.models import Category, ClassifyRule, FilenameRule, RenameTemplate
from backend.schemas import (
    FieldDefinitionIn, FilenameRuleIn, HistorySimulateRequest, RenameTemplateIn, RuleIn, SimulateRequest,
)
from backend.services import field_defs, learning_eval, rules as rule_service
from backend.services.learning import adopt, suggestions
from backend.services.pipeline import pipeline

router = APIRouter(prefix="/api/rules", tags=["rules"])


def _rule_out(r: ClassifyRule) -> dict:
    return {"id": r.id, "name": r.name, "pattern": r.pattern, "match_type": r.match_type,
            "field": r.field, "category_id": r.category_id, "document_type": r.document_type,
            "confidence": r.confidence, "priority": r.priority, "enabled": r.enabled}


@router.get("")
def list_rules(db: Session = Depends(get_db)):
    return [_rule_out(r) for r in db.query(ClassifyRule).order_by(ClassifyRule.priority, ClassifyRule.id).all()]


@router.post("")
def create_rule(req: RuleIn, db: Session = Depends(get_db)):
    learning_eval.capture_snapshot(db, label=f"新增规则「{req.name}」前", reason="auto_rule",
                                 target_kind="classify_rule", commit=False)
    r = ClassifyRule(**req.model_dump())
    db.add(r)
    db.commit()
    return _rule_out(r)


@router.put("/{rule_id}")
def update_rule(rule_id: int, req: RuleIn, db: Session = Depends(get_db)):
    r = db.get(ClassifyRule, rule_id)
    if not r:
        raise HTTPException(404, "规则不存在")
    learning_eval.capture_snapshot(db, label=f"修改规则「{r.name}」前", reason="auto_rule",
                                 target_kind="classify_rule", target_id=r.id, commit=False)
    for k, v in req.model_dump().items():
        setattr(r, k, v)
    db.commit()
    return _rule_out(r)


@router.delete("/{rule_id}")
def delete_rule(rule_id: int, db: Session = Depends(get_db)):
    r = db.get(ClassifyRule, rule_id)
    if not r:
        raise HTTPException(404, "规则不存在")
    learning_eval.capture_snapshot(db, label=f"删除规则「{r.name}」前", reason="auto_rule",
                                 target_kind="classify_rule", target_id=r.id, commit=False)
    db.delete(r)
    db.commit()
    return {"ok": True}


# ---------- 重命名模板 ----------
@router.get("/templates/rename")
def list_templates(db: Session = Depends(get_db)):
    return [{"id": t.id, "name": t.name, "pattern": t.pattern, "document_type": t.document_type,
             "is_default": t.is_default} for t in db.query(RenameTemplate).all()]


@router.post("/templates/rename")
def create_template(req: RenameTemplateIn, db: Session = Depends(get_db)):
    if req.is_default:
        db.query(RenameTemplate).filter(RenameTemplate.is_default.is_(True)).update({"is_default": False})
    t = RenameTemplate(**req.model_dump())
    db.add(t)
    db.commit()
    return {"id": t.id}


@router.put("/templates/rename/{tpl_id}")
def update_template(tpl_id: int, req: RenameTemplateIn, db: Session = Depends(get_db)):
    t = db.get(RenameTemplate, tpl_id)
    if not t:
        raise HTTPException(404, "模板不存在")
    if req.is_default:
        db.query(RenameTemplate).filter(RenameTemplate.is_default.is_(True)).update({"is_default": False})
    for k, v in req.model_dump().items():
        setattr(t, k, v)
    db.commit()
    return {"ok": True}


@router.delete("/templates/rename/{tpl_id}")
def delete_template(tpl_id: int, db: Session = Depends(get_db)):
    t = db.get(RenameTemplate, tpl_id)
    if not t:
        raise HTTPException(404, "模板不存在")
    db.delete(t)
    db.commit()
    return {"ok": True}


# ---------- 文件名规则（清洗 clean / 直达 direct 共用一张表） ----------
def _fname_out(r: FilenameRule) -> dict:
    return {"id": r.id, "name": r.name, "kind": r.kind or "clean", "regex": r.regex,
            "replacement": r.replacement, "category_id": r.category_id,
            "document_type": r.document_type or "", "confidence": r.confidence,
            "priority": r.priority, "enabled": r.enabled}


def _validate_fname_rule(db: Session, req: FilenameRuleIn) -> None:
    import re

    kind = (req.kind or "clean").strip() or "clean"
    if kind not in ("clean", "direct"):
        raise HTTPException(400, "规则类型只能是 clean（清洗）或 direct（直达分类）")
    if not (req.regex or "").strip():
        raise HTTPException(400, "匹配式不能为空")
    try:
        re.compile(req.regex)
    except re.error as e:
        raise HTTPException(400, f"正则不合法: {e}") from e
    if kind == "direct":
        if not (req.document_type or "").strip() and not req.category_id:
            raise HTTPException(400, "直达规则需要指定单据类型或目标分类")
        if req.category_id is not None and db.get(Category, req.category_id) is None:
            raise HTTPException(400, "目标分类不存在")
        if req.confidence is not None and not (0 < float(req.confidence) <= 1):
            raise HTTPException(400, "置信度需在 0~1 之间")


@router.get("/filename")
def list_filename_rules(db: Session = Depends(get_db)):
    rows = db.query(FilenameRule).order_by(FilenameRule.priority, FilenameRule.id).all()
    return [_fname_out(r) for r in rows]


@router.post("/filename")
def create_filename_rule(req: FilenameRuleIn, db: Session = Depends(get_db)):
    _validate_fname_rule(db, req)
    data = req.model_dump()
    data["kind"] = (data.get("kind") or "clean").strip() or "clean"
    if data["kind"] == "direct":
        data["replacement"] = ""
    r = FilenameRule(**data)
    db.add(r)
    db.commit()
    return {"id": r.id}


@router.put("/filename/{rule_id}")
def update_filename_rule(rule_id: int, req: FilenameRuleIn, db: Session = Depends(get_db)):
    r = db.get(FilenameRule, rule_id)
    if not r:
        raise HTTPException(404, "规则不存在")
    _validate_fname_rule(db, req)
    data = req.model_dump()
    data["kind"] = (data.get("kind") or "clean").strip() or "clean"
    if data["kind"] == "direct":
        data["replacement"] = ""
    for k, v in data.items():
        setattr(r, k, v)
    db.commit()
    return {"ok": True}


@router.delete("/filename/{rule_id}")
def delete_filename_rule(rule_id: int, db: Session = Depends(get_db)):
    r = db.get(FilenameRule, rule_id)
    if not r:
        raise HTTPException(404, "规则不存在")
    db.delete(r)
    db.commit()
    return {"ok": True}


# ---------- 按单据类型配置字段 ----------
@router.get("/fields")
def list_field_definitions(document_type: str | None = None, db: Session = Depends(get_db)):
    return field_defs.list_definitions(db, document_type)


@router.get("/fields/effective")
def effective_field_definitions(document_type: str = "", db: Session = Depends(get_db)):
    return field_defs.effective_definitions(db, document_type)


@router.post("/fields")
def create_field_definition(req: FieldDefinitionIn, db: Session = Depends(get_db)):
    try:
        return field_defs.create_definition(db, req.model_dump())
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.put("/fields/{def_id}")
def update_field_definition(def_id: int, req: FieldDefinitionIn, db: Session = Depends(get_db)):
    try:
        return field_defs.update_definition(db, def_id, req.model_dump())
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.delete("/fields/{def_id}")
def delete_field_definition(def_id: int, db: Session = Depends(get_db)):
    try:
        field_defs.delete_definition(db, def_id)
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    return {"ok": True}


# ---------- 模拟器与学习 ----------
@router.post("/simulate")
def simulate(req: SimulateRequest, db: Session = Depends(get_db)):
    return _simulate_core(db, req.filename or "", req.text or "")


def _simulate_core(db: Session, filename_in: str, text: str) -> dict:
    """单份文档的规则试算（不调 AI、不落库）；模拟器与历史批量试算共用。"""
    from backend.services.classifier import classify
    from backend.services.fields import extract

    # 与真实流程同一口径：先清洗文件名，再看直达规则与识别规则
    filename = rule_service.apply_filename_rules(db, filename_in)
    direct = rule_service.match_direct_rule(db, filename)
    hits = rule_service.preview(db, filename, text)
    ex = extract(filename, text, db=db)
    cls = classify(db, filename, text, ex.values)
    if cls.document_type:
        ex = extract(filename, text, db=db, document_type=cls.document_type)
    merged_fields = {**ex.values, **{k: v for k, v in cls.ai_fields.items() if k not in ex.values}}
    direct_hit = (cls.detail or {}).get("where") == "filename_rule"
    # 直达规则是用户显式约定：不因必填字段缺失被拦回审核，与实际归档判定一致
    field_issues = [] if direct_hit else field_defs.validate_fields(
        db, cls.document_type, merged_fields, target_status="archived", evidences=ex.evidence,
    )
    decision = ("auto_archive" if cls.confidence >= settings.AUTO_ARCHIVE_THRESHOLD else
                "review" if cls.confidence >= settings.REVIEW_THRESHOLD else "manual")
    if not direct_hit and field_issues:
        decision = "review"
    return {"rule_hits": hits,
            "cleaned_filename": filename,
            "direct_rule": ({"id": direct.rule.id, "name": direct.rule.name, "regex": direct.rule.regex,
                             "category_id": direct.category_id, "document_type": direct.document_type,
                             "confidence": direct.confidence} if direct is not None else None),
            "extracted": {k: [v[0], v[1]] for k, v in merged_fields.items()},
            "field_issues": field_issues,
            "result": {"document_type": cls.document_type, "category_id": cls.category_id,
                       "category_path": cls.category_path, "confidence": cls.confidence,
                       "detail": cls.detail, "ai_used": cls.ai_used, "sample_used": cls.sample_used},
            "decision": decision}


@router.post("/simulate-history")
def simulate_history(req: HistorySimulateRequest | None = None, db: Session = Depends(get_db)):
    """用当前规则对历史文档做批量试算（只读、不调 AI）：看新规则会改变多少结论。"""
    from backend.models import Document, DocumentText

    req = req or HistorySimulateRequest()
    limit = max(1, min(int(req.limit or 200), 1000))
    statuses = req.statuses or ["need_review", "pending", "failed"]
    docs = (db.query(Document).filter(Document.status.in_(statuses))
            .order_by(Document.id.desc()).limit(limit).all())
    texts: dict[int, str] = {}
    if docs:
        for t in db.query(DocumentText).filter(DocumentText.document_id.in_([d.id for d in docs])).all():
            texts[t.document_id] = t.text or ""
    by_decision = {"auto": 0, "review": 0, "manual": 0}
    by_rule: dict[str, int] = {}
    mismatches: list[dict] = []
    for d in docs:
        res = _simulate_core(db, d.original_filename or "", texts.get(d.id, "")[:2000])
        decision = res["decision"]
        key = ("auto" if decision == "auto_archive"
               else "review" if decision == "review" else "manual")
        by_decision[key] += 1
        hits = res.get("rule_hits") or []
        if hits:
            name = hits[0].get("name") or f"规则#{hits[0].get('rule_id')}"
            by_rule[name] = by_rule.get(name, 0) + 1
        sim_type = (res.get("result") or {}).get("document_type") or ""
        if (d.document_type or "") != sim_type and len(mismatches) < 20:
            mismatches.append({"id": d.id, "filename": d.original_filename or "",
                               "current_type": d.document_type or "", "sim_type": sim_type,
                               "decision": decision})
    return {"total": len(docs), "by_decision": by_decision,
            "by_rule": [{"name": k, "count": v} for k, v in
                        sorted(by_rule.items(), key=lambda kv: -kv[1])],
            "mismatches": mismatches}


@router.get("/learning/suggestions")
def learning_suggestions(db: Session = Depends(get_db)):
    return suggestions(db)


@router.post("/learning/adopt")
def learning_adopt(payload: dict, db: Session = Depends(get_db)):
    required = {"keyword", "category_id", "confidence"}
    if not required <= set(payload):
        raise HTTPException(400, "缺少字段: keyword/category_id/confidence")
    learning_eval.capture_snapshot(db, label=f"采纳建议「{payload['keyword']}」前", reason="auto_adopt",
                                 target_kind="classify_rule", commit=False)
    rule = adopt(db, {"keyword": payload["keyword"], "category_id": payload["category_id"],
                      "document_type": payload.get("document_type", ""),
                      "confidence": payload["confidence"]})
    return _rule_out(rule)