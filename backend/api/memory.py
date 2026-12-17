"""自动学习管理 API：格式样本（版式记忆）与识别模板（字段记忆）。

样本可以「主动喂」：上传一份清晰典型的文档，本地提取版式指纹；
模板只能「自动攒」：人工审核确认归档时学出来，这里只负责查看/停用/删除。
"""
from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from sqlalchemy.orm import Session

from backend.config import settings
from backend.database import get_db
from backend.models import Category, ClassifyRule, DocumentSample, NamingPattern, RecognitionTemplate
from backend.schemas import (
    NamingPatternPatchRequest, RuleApplyRequest, RuleEvaluateRequest,
    SamplePatchRequest, SnapshotCreateRequest, TemplatePatchRequest,
)
from backend.services import fields as fields_service
from backend.services import learning_eval, memory, naming, naming_memory
from backend.services.parser import parse_file
from backend.services.uploads import stage_uploads

router = APIRouter(prefix="/api/memory", tags=["memory"])


def _sample_out(s: DocumentSample, db: Session | None = None) -> dict:
    fp = memory.sample_fingerprint(s)
    labels = fp.get("labels") or {}
    grams = fp.get("grams") or {}
    anchors = fp.get("anchors") or []
    return {
        "id": s.id, "name": s.name, "document_type": s.document_type,
        "category_id": s.category_id,
        "category_path": memory.category_path(db, s.category_id) if db else "",
        "enabled": bool(s.enabled), "usage_count": s.usage_count or 0,
        "note": s.note or "", "learned": bool(fp), "path": s.path or "",
        "created_at": s.created_at.isoformat(timespec="seconds") if s.created_at else "",
        "summary": {"labels": len(labels), "grams": len(grams), "fields": anchors,
                    "stats": fp.get("stats") or {}},
    }


def _template_out(t: RecognitionTemplate, db: Session) -> dict:
    return {
        "id": t.id, "document_type": t.document_type, "category_id": t.category_id,
        "category_path": memory.category_path(db, t.category_id),
        "require_fields": memory.loads(t.require_fields, []),
        "usage_count": t.usage_count or 0, "enabled": bool(t.enabled),
        "note": t.note or "",
        "created_at": t.created_at.isoformat(timespec="seconds") if t.created_at else "",
    }


# ---------- 格式样本 ----------
@router.get("/samples", summary="格式样本列表")
def list_samples(db: Session = Depends(get_db)):
    rows = db.query(DocumentSample).order_by(DocumentSample.id.desc()).all()
    return [_sample_out(x, db) for x in rows]


@router.post("/samples", summary="上传样本学习版式")
async def create_sample(file: UploadFile = File(...), document_type: str = Form(...),
                        category_id: int | None = Form(None), db: Session = Depends(get_db)):
    doc_type = (document_type or "").strip()
    if not doc_type:
        raise HTTPException(400, "请填写文档类型")
    if category_id is not None and not db.get(Category, category_id):
        raise HTTPException(400, "归档分类不存在")
    saved, rejected = await stage_uploads([file], dest_dir=settings.sample_root)
    if rejected:
        raise HTTPException(400, rejected[0]["reason"])
    if not saved:
        raise HTTPException(400, "样本未能保存")
    path = saved[0]
    try:
        parsed = parse_file(path)
    except Exception as exc:  # noqa: BLE001
        path.unlink(missing_ok=True)
        raise HTTPException(400, f"样本解析失败，无法学习版式：{exc}") from exc
    text = (parsed.text or "").strip()
    if len(text) < 40:
        path.unlink(missing_ok=True)
        raise HTTPException(400, "样本正文太短（可能是扫描件没识别出文字），无法学习版式")
    anchors = memory.field_names(fields_service.extract(path.name, text).values)
    sample = memory.learn_from_upload(db, name=path.name, path=path, text=text,
                                      document_type=doc_type, category_id=category_id,
                                      anchors=anchors, note="手动上传学习")
    return {"ok": True, "sample": _sample_out(sample, db)}


@router.patch("/samples/{sample_id}", summary="启用停用/改名")
def patch_sample(sample_id: int, req: SamplePatchRequest, db: Session = Depends(get_db)):
    s = db.get(DocumentSample, sample_id)
    if not s:
        raise HTTPException(404, "样本不存在")
    data = req.model_dump(exclude_unset=True)
    if "category_id" in data and data["category_id"] is not None \
            and not db.get(Category, data["category_id"]):
        raise HTTPException(400, "归档分类不存在")
    for key in ("document_type", "category_id", "enabled", "note"):
        if key in data and data[key] is not None:
            setattr(s, key, data[key])
    learning_eval.capture_snapshot(db, label=f"调整样本「{s.name}」前", reason="auto_sample",
                                 target_kind="sample", target_id=s.id, commit=False)
    db.commit()
    return _sample_out(s, db)


@router.delete("/samples/{sample_id}", summary="删除样本")
def delete_sample(sample_id: int, db: Session = Depends(get_db)):
    s = db.get(DocumentSample, sample_id)
    if not s:
        raise HTTPException(404, "样本不存在")
    if s.path:
        try:
            Path(s.path).unlink(missing_ok=True)
        except OSError:
            pass
    db.delete(s)
    db.commit()
    return {"ok": True}


@router.get("/samples/{sample_id}/features", summary="版式特征明细")
def sample_features(sample_id: int, db: Session = Depends(get_db)):
    s = db.get(DocumentSample, sample_id)
    if not s:
        raise HTTPException(404, "样本不存在")
    fp = memory.sample_fingerprint(s)
    labels = fp.get("labels") or {}
    grams = fp.get("grams") or {}
    return {
        "id": s.id, "name": s.name,
        "labels": [{"word": w, "count": c} for w, c in
                   sorted(labels.items(), key=lambda kv: (-kv[1], kv[0]))[:40]],
        "grams": [{"gram": g, "count": c} for g, c in
                  sorted(grams.items(), key=lambda kv: (-kv[1], kv[0]))[:40]],
        "anchors": fp.get("anchors") or [],
        "stats": fp.get("stats") or {},
    }


@router.post("/samples/backfill", summary="给老样本补版式特征")
def backfill_samples(db: Session = Depends(get_db)):
    """升级前的样本只有精确指纹；逐个重新解析自带副本补上三层特征。"""
    done, skipped = 0, []
    for s in db.query(DocumentSample).order_by(DocumentSample.id).all():
        if memory.sample_fingerprint(s):
            continue
        path = Path(s.path or "")
        if not path.is_file():
            skipped.append({"id": s.id, "name": s.name, "reason": "样本文件已不在"})
            continue
        try:
            text = parse_file(path).text or ""
        except Exception as exc:  # noqa: BLE001
            skipped.append({"id": s.id, "name": s.name, "reason": f"解析失败：{exc}"})
            continue
        if not text.strip():
            skipped.append({"id": s.id, "name": s.name, "reason": "读不出正文"})
            continue
        anchors = memory.field_names(fields_service.extract(s.name, text).values)
        memory.rebuild_fingerprint(db, s, text, anchors)
        done += 1
    return {"ok": True, "updated": done, "skipped": skipped}


# ---------- 识别模板 ----------
@router.get("/templates", summary="已学习的识别模板")
def list_templates(db: Session = Depends(get_db)):
    rows = db.query(RecognitionTemplate).order_by(RecognitionTemplate.id.desc()).all()
    return [_template_out(t, db) for t in rows]


@router.patch("/templates/{template_id}", summary="启用停用/改字段")
def patch_template(template_id: int, req: TemplatePatchRequest, db: Session = Depends(get_db)):
    t = db.get(RecognitionTemplate, template_id)
    if not t:
        raise HTTPException(404, "模板不存在")
    data = req.model_dump(exclude_unset=True)
    if "category_id" in data and data["category_id"] is not None \
            and not db.get(Category, data["category_id"]):
        raise HTTPException(400, "归档分类不存在")
    if data.get("require_fields") is not None:
        keep = [f for f in memory.CORE_FIELDS if f in data["require_fields"]]
        if not keep:
            raise HTTPException(400, "关键字段至少要选一个已支持的字段")
        t.require_fields = memory.dumps(keep)
    learning_eval.capture_snapshot(db, label=f"调整模板「{t.document_type}」前", reason="auto_template",
                                 target_kind="template", target_id=t.id, commit=False)
    for key in ("category_id", "enabled", "note"):
        if key in data and data[key] is not None:
            setattr(t, key, data[key])
    db.commit()
    return _template_out(t, db)


@router.delete("/templates/{template_id}", summary="删除模板")
def delete_template(template_id: int, db: Session = Depends(get_db)):
    t = db.get(RecognitionTemplate, template_id)
    if not t:
        raise HTTPException(404, "模板不存在")
    db.delete(t)
    db.commit()
    return {"ok": True}


# ---------- 命名格式 ----------
def _pattern_out(p: NamingPattern, db: Session, active_id: int | None) -> dict:
    return {
        "id": p.id, "document_type": p.document_type or "",
        "pattern": p.pattern, "support": p.support or 0,
        "usage_count": p.usage_count or 0, "source": p.source or "rename",
        "enabled": bool(p.enabled), "note": p.note or "",
        "evidence": memory.loads(p.evidence, []),
        "is_active": p.id == active_id,
        "preview": naming_memory.preview(db, p),
        "created_at": p.created_at.isoformat(timespec="seconds") if p.created_at else "",
    }


@router.get("/naming", summary="已学到的命名格式")
def list_naming_patterns(db: Session = Depends(get_db)):
    rows = db.query(NamingPattern).order_by(NamingPattern.support.desc(),
                                            NamingPattern.document_type,
                                            NamingPattern.id).all()
    # 每种类型只会生效一条（票数最高），界面要标出到底是哪条在起作用
    active: set[int] = set()
    for scope in {r.document_type or "" for r in rows}:
        hit = naming.best_pattern(db, scope)
        if hit is not None:
            active.add(hit.id)
    return [_pattern_out(p, db, p.id if p.id in active else None) for p in rows]


@router.patch("/naming/{pattern_id}", summary="改写/停用命名格式")
def patch_naming_pattern(pattern_id: int, req: NamingPatternPatchRequest, db: Session = Depends(get_db)):
    p = db.get(NamingPattern, pattern_id)
    if not p:
        raise HTTPException(404, "命名格式不存在")
    data = req.model_dump(exclude_unset=True)
    if data.get("pattern") is not None:
        cleaned = str(data["pattern"]).strip()
        if not cleaned:
            raise HTTPException(400, "命名格式不能为空")
        clash = (db.query(NamingPattern)
                 .filter(NamingPattern.document_type == (data.get("document_type") or p.document_type),
                         NamingPattern.pattern == cleaned, NamingPattern.id != p.id).first())
        if clash is not None:
            raise HTTPException(400, f"这条类型上已经有同样的格式（#{clash.id}）")
        p.pattern = cleaned[:300]
        p.source = "manual"
    if data.get("document_type") is not None:
        p.document_type = str(data["document_type"]).strip()[:200]
    for key in ("enabled", "note"):
        if data.get(key) is not None:
            setattr(p, key, data[key])
    db.commit()
    hit = naming.best_pattern(db, p.document_type or "")
    return _pattern_out(p, db, hit.id if hit else None)


@router.delete("/naming/{pattern_id}", summary="删除命名格式")
def delete_naming_pattern(pattern_id: int, db: Session = Depends(get_db)):
    p = db.get(NamingPattern, pattern_id)
    if not p:
        raise HTTPException(404, "命名格式不存在")
    db.delete(p)
    db.commit()
    return {"ok": True}


@router.post("/naming/backfill", summary="回填历史命名格式")
def backfill_naming(db: Session = Depends(get_db)):
    """扫已归档文件的现名反推格式：老库第一次用就能拿到你以往的命名习惯。"""
    return {"ok": True, **naming_memory.backfill(db)}


@router.get("/fields", summary="可配置的关键字段")
def list_fields():
    return [{"name": name, "priority": i + 1} for i, name in enumerate(memory.CORE_FIELDS)]


@router.get("/thresholds", summary="当前学习阈值")
def list_thresholds():
    return {"sample_match_threshold": settings.SAMPLE_MATCH_THRESHOLD,
            "sample_auto_confidence": settings.SAMPLE_AUTO_CONFIDENCE,
            "template_confidence": settings.TEMPLATE_CONFIDENCE,
            "auto_archive_threshold": settings.AUTO_ARCHIVE_THRESHOLD}


@router.post("/evaluate", summary="在历史审核样本上试算规则影响")
def evaluate_rule(req: RuleEvaluateRequest, db: Session = Depends(get_db)):
    try:
        return learning_eval.evaluate_rule(
            db,
            candidate_rule=req.candidate_rule.model_dump() if req.candidate_rule else None,
            rule_id=req.rule_id,
            action=req.action,
            doc_ids=req.doc_ids,
            document_type=req.document_type,
            limit=req.limit,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/evaluate/apply", summary="保存配置快照并应用候选/启用规则")
def apply_evaluated_rule(req: RuleApplyRequest, db: Session = Depends(get_db)):
    summary = req.eval_summary
    if summary is None and (req.candidate_rule or req.rule_id is not None):
        summary = learning_eval.evaluate_rule(
            db,
            candidate_rule=req.candidate_rule.model_dump() if req.candidate_rule else None,
            rule_id=req.rule_id,
            action=req.action,
        )
        summary = {
            "total_tested": summary["total_tested"],
            "hit_count": summary["hit_count"],
            "changed_count": summary["changed_count"],
            "regressed_count": summary["regressed_count"],
        }

    snap = learning_eval.capture_snapshot(
        db,
        label=req.label or (req.candidate_rule.name if req.candidate_rule else f"变更规则 #{req.rule_id}"),
        reason="auto_eval",
        target_kind="classify_rule",
        target_id=req.rule_id,
        eval_summary=summary,
        commit=False,
    )

    if req.rule_id is not None:
        rule = db.get(ClassifyRule, req.rule_id)
        if not rule:
            raise HTTPException(404, "规则不存在")
        if req.action == "disable":
            rule.enabled = False
        elif req.action == "enable":
            rule.enabled = True
        elif req.candidate_rule:
            for k, v in req.candidate_rule.model_dump().items():
                setattr(rule, k, v)
        else:
            rule.enabled = True
    elif req.candidate_rule is not None:
        rule = ClassifyRule(**req.candidate_rule.model_dump())
        db.add(rule)
    else:
        raise HTTPException(400, "缺少规则参数")

    db.commit()
    db.refresh(rule)
    return {
        "ok": True,
        "snapshot_id": snap.id,
        "rule": {
            "id": rule.id, "name": rule.name, "pattern": rule.pattern,
            "match_type": rule.match_type, "field": rule.field,
            "category_id": rule.category_id, "document_type": rule.document_type,
            "confidence": rule.confidence, "priority": rule.priority, "enabled": rule.enabled,
        },
        "eval_summary": summary,
    }


@router.get("/metrics", summary="按单据类型统计学习质量")
def learning_metrics(db: Session = Depends(get_db)):
    return learning_eval.quality_metrics(db)


@router.get("/snapshots", summary="配置快照列表")
def list_snapshots(limit: int = 30, db: Session = Depends(get_db)):
    return learning_eval.list_snapshots(db, limit=limit)


@router.post("/snapshots", summary="保存当前配置快照")
def create_snapshot(req: SnapshotCreateRequest, db: Session = Depends(get_db)):
    snap = learning_eval.capture_snapshot(db, label=req.label, reason="manual")
    return {"ok": True, "id": snap.id, "label": snap.label}


@router.post("/snapshots/{snapshot_id}/restore", summary="撤回并恢复旧配置快照")
def restore_snapshot(snapshot_id: int, db: Session = Depends(get_db)):
    try:
        return learning_eval.restore_snapshot(db, snapshot_id)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc
