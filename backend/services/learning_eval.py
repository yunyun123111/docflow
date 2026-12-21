"""学习效果评估与配置撤回：历史审核样本试算、分类型质量统计、配置快照与恢复。"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime

from sqlalchemy.orm import Session

from backend.config import settings
from backend.models import (
    Category, ClassifyRule, ConfigSnapshot, Document, DocumentField, DocumentSample, RecognitionRun,
    DocumentText, FieldDefinition, LearnCorrection, NamingPattern, OperationLog,
    RecognitionTemplate, STATUS_ARCHIVED, STATUS_DUPLICATE, STATUS_RECYCLED,
)
from backend.services import fields as fields_service, memory, rules as rule_engine
from backend.services.archive import log_operation
from backend.services.classifier import classify
from backend.utils.logger import get_logger

logger = get_logger("learning_eval")
_MAX_SNAPSHOTS = 50


def _clone_rule(r: ClassifyRule) -> ClassifyRule:
    return ClassifyRule(
        id=r.id, name=r.name, pattern=r.pattern, match_type=r.match_type,
        field=r.field, category_id=r.category_id, document_type=r.document_type,
        confidence=float(r.confidence or 0.0), priority=int(r.priority or 100),
        enabled=bool(r.enabled),
    )


def _rule_from_dict(data: dict, rule_id: int = -1) -> ClassifyRule:
    return ClassifyRule(
        id=rule_id,
        name=str(data.get("name") or f"候选:{data.get('pattern', '')}")[:120],
        pattern=str(data.get("pattern") or ""),
        match_type=str(data.get("match_type") or "keyword"),
        field=str(data.get("field") or "any"),
        category_id=data.get("category_id"),
        document_type=str(data.get("document_type") or ""),
        confidence=float(data.get("confidence") if data.get("confidence") is not None else 0.75),
        priority=int(data.get("priority") if data.get("priority") is not None else 100),
        enabled=bool(data.get("enabled", True)),
    )


def _direct_hit(rule: ClassifyRule, filename: str, text: str) -> str:
    raw = text or ""
    body = rule_engine.evidence_text(raw)
    head_raw, head_end = rule_engine.header_span(raw)
    head = rule_engine.evidence_text(head_raw)
    return rule_engine._where(rule.match_type, rule.pattern, rule.field, filename, raw, head, body, head_end)


def evaluate_rule(
    db: Session,
    *,
    candidate_rule: dict | None = None,
    rule_id: int | None = None,
    action: str = "test",
    doc_ids: list[int] | None = None,
    document_type: str = "",
    limit: int = 200,
) -> dict:
    """在历史已归档/已审核样本上只读试算规则改动的影响，绝不改写旧档案。"""
    db_rules = db.query(ClassifyRule).order_by(ClassifyRule.priority, ClassifyRule.id).all()
    rules_before = [_clone_rule(r) for r in db_rules]
    rules_after = [_clone_rule(r) for r in db_rules]
    target_rule: ClassifyRule | None = None

    if rule_id is not None:
        idx = next((i for i, r in enumerate(rules_after) if r.id == rule_id), None)
        if idx is None:
            raise ValueError("规则不存在")
        if action == "disable":
            rules_after[idx].enabled = False
            target_rule = rules_before[idx]
        elif action == "enable":
            rules_after[idx].enabled = True
            target_rule = rules_after[idx]
        elif action == "delete":
            target_rule = rules_before[idx]
            rules_after.pop(idx)
        elif candidate_rule:
            updated = _rule_from_dict(candidate_rule, rule_id=rule_id)
            rules_after[idx] = updated
            target_rule = updated
        else:
            rules_after[idx].enabled = True
            target_rule = rules_after[idx]
    elif candidate_rule is not None:
        target_rule = _rule_from_dict(candidate_rule, rule_id=-1)
        rules_after.append(target_rule)
    else:
        raise ValueError("请提供候选规则或规则 ID")

    q = (db.query(Document)
         .filter(Document.status == STATUS_ARCHIVED)
         .order_by(Document.id.desc()))
    if doc_ids:
        q = q.filter(Document.id.in_(doc_ids))
    if document_type:
        q = q.filter(Document.document_type == document_type)
    docs = q.limit(max(1, min(limit, 500))).all()

    text_map = {
        r.document_id: r.text
        for r in db.query(DocumentText).filter(DocumentText.document_id.in_([d.id for d in docs])).all()
    } if docs else {}
    cat_map = {c.id: c.path for c in db.query(Category).all()}
    threshold = settings.AUTO_ARCHIVE_THRESHOLD

    hit_count = 0
    changed_count = 0
    improved_count = 0
    regressed_count = 0
    hit_by_type: dict[str, int] = defaultdict(int)
    diffs: list[dict] = []
    misjudgments: list[dict] = []

    for doc in docs:
        body = text_map.get(doc.id, "")
        probe = doc.original_filename or doc.current_filename or ""
        extracted = fields_service.extract(probe, body, db=db, document_type=doc.document_type or "")
        before = classify(db, probe, body, extracted.values, rules_override=rules_before, allow_ai=False)
        after = classify(db, probe, body, extracted.values, rules_override=rules_after, allow_ai=False)

        where = _direct_hit(target_rule, probe, body) if target_rule else ""
        hit = bool(where)
        if hit:
            hit_count += 1
            hit_by_type[doc.document_type or "未分类"] += 1

        gt_type = doc.document_type or ""
        gt_cat = doc.archived_category_id or doc.suggested_category_id
        before_ok = (before.document_type == gt_type) and (not gt_cat or before.category_id == gt_cat)
        after_ok = (after.document_type == gt_type) and (not gt_cat or after.category_id == gt_cat)

        dec_before = "auto_archive" if before.confidence >= threshold else "need_review"
        dec_after = "auto_archive" if after.confidence >= threshold else "need_review"
        changed = (
            before.document_type != after.document_type
            or before.category_id != after.category_id
            or dec_before != dec_after
        )
        is_regression = before_ok and not after_ok
        is_improvement = (not before_ok) and after_ok
        is_misjudgment = bool(is_regression or (hit and changed and not after_ok))

        if changed:
            changed_count += 1
        if is_improvement:
            improved_count += 1
        if is_regression:
            regressed_count += 1

        if changed or is_misjudgment:
            item = {
                "document_id": doc.id,
                "filename": doc.current_filename or doc.original_filename,
                "hit": hit,
                "hit_where": where,
                "ground_truth": {
                    "document_type": gt_type,
                    "category_id": gt_cat,
                    "category_path": cat_map.get(gt_cat, "") if gt_cat else "",
                },
                "before": {
                    "document_type": before.document_type,
                    "category_id": before.category_id,
                    "category_path": before.category_path,
                    "confidence": before.confidence,
                    "decision": dec_before,
                },
                "after": {
                    "document_type": after.document_type,
                    "category_id": after.category_id,
                    "category_path": after.category_path,
                    "confidence": after.confidence,
                    "decision": dec_after,
                },
                "is_improvement": is_improvement,
                "is_regression": is_regression,
                "is_misjudgment": is_misjudgment,
            }
            if len(diffs) < 100:
                diffs.append(item)
            if is_misjudgment and len(misjudgments) < 50:
                misjudgments.append(item)

    total = len(docs)
    return {
        "total_tested": total,
        "hit_count": hit_count,
        "hit_rate": round(hit_count / total, 4) if total else 0.0,
        "hit_by_type": dict(hit_by_type),
        "changed_count": changed_count,
        "improved_count": improved_count,
        "regressed_count": regressed_count,
        "misjudgment_count": len(misjudgments),
        "diffs": diffs,
        "misjudgments": misjudgments,
    }


def quality_metrics(db: Session) -> dict:
    """按单据类型统计自动归档错误率、关键字段正确率与人工修正次数。"""
    docs = (db.query(Document)
            .filter(Document.status.notin_((STATUS_RECYCLED, STATUS_DUPLICATE)))
            .all())
    doc_ids = {d.id for d in docs}
    doc_type_of = {d.id: (d.document_type or "未识别") for d in docs}

    approved_ids: set[int] = set()
    archived_ids: set[int] = set()
    undone_ids: set[int] = set()
    for op in db.query(OperationLog).all():
        if not op.document_id or op.document_id not in doc_ids:
            continue
        if op.op == "approve":
            approved_ids.add(op.document_id)
        elif op.op == "archive":
            archived_ids.add(op.document_id)
            if op.undone_at is not None:
                undone_ids.add(op.document_id)
        elif op.op == "undo":
            undone_ids.add(op.document_id)

    correction_by_doc: dict[int, int] = defaultdict(int)
    correction_by_type: dict[str, int] = defaultdict(int)
    for lc in db.query(LearnCorrection).all():
        dtype = (lc.document_type or "").strip()
        if lc.document_id and lc.document_id in doc_type_of:
            dtype = doc_type_of[lc.document_id]
            correction_by_doc[lc.document_id] += 1
        correction_by_type[dtype or "未识别"] += 1

    manual_fields_by_doc: dict[int, int] = defaultdict(int)
    total_fields_by_type: dict[str, int] = defaultdict(int)
    manual_fields_by_type: dict[str, int] = defaultdict(int)
    for df in db.query(DocumentField).all():
        if df.document_id not in doc_type_of:
            continue
        dtype = doc_type_of[df.document_id]
        if df.value or df.source == "manual":
            total_fields_by_type[dtype] += 1
        if df.source == "manual":
            manual_fields_by_doc[df.document_id] += 1
            manual_fields_by_type[dtype] += 1

    stats: dict[str, dict] = {}
    for d in docs:
        dtype = d.document_type or "未识别"
        row = stats.setdefault(dtype, {
            "document_type": dtype,
            "doc_count": 0,
            "auto_archived_total": 0,
            "auto_archived_errors": 0,
            "category_corrections": 0,
            "field_corrections": 0,
            "undo_count": 0,
        })
        row["doc_count"] += 1
        is_auto_archived = (
            (d.id in archived_ids or d.status == STATUS_ARCHIVED)
            and d.id not in approved_ids
        )
        if is_auto_archived:
            row["auto_archived_total"] += 1
            has_error = (
                d.id in undone_ids
                or d.id in correction_by_doc
                or d.id in manual_fields_by_doc
            )
            if has_error:
                row["auto_archived_errors"] += 1
        if d.id in undone_ids:
            row["undo_count"] += 1

    run_stats: dict[str, dict] = defaultdict(lambda: {
        "recognition_runs": 0, "recognition_failures": 0, "ocr_attempted": 0,
        "ocr_failures": 0, "duration_ms_total": 0, "human_confirmed": 0,
        "human_corrected": 0,
    })
    runs = (db.query(RecognitionRun).join(Document, Document.id == RecognitionRun.document_id)
            .filter(Document.status.notin_((STATUS_RECYCLED, STATUS_DUPLICATE))).all())
    for run in runs:
        dtype = run.document_type or "未识别"
        row = run_stats[dtype]
        row["recognition_runs"] += 1
        row["recognition_failures"] += int(run.status == "failed")
        row["ocr_attempted"] += int(bool(run.ocr_attempted))
        row["ocr_failures"] += int(bool(run.ocr_failed))
        row["duration_ms_total"] += int(run.duration_ms or 0)
        row["human_confirmed"] += int(bool(run.human_confirmed))
        row["human_corrected"] += int(bool(run.human_confirmed and run.corrected))
        stats.setdefault(dtype, {
            "document_type": dtype, "doc_count": 0, "auto_archived_total": 0,
            "auto_archived_errors": 0, "category_corrections": 0,
            "field_corrections": 0, "undo_count": 0,
        })

    items: list[dict] = []
    sum_auto_total = sum_auto_err = sum_fields_total = sum_fields_manual = sum_manual = 0
    for dtype, row in stats.items():
        row["category_corrections"] = correction_by_type.get(dtype, 0)
        row["field_corrections"] = manual_fields_by_type.get(dtype, 0)
        manual_total = row["category_corrections"] + row["field_corrections"] + row["undo_count"]
        ftot = total_fields_by_type.get(dtype, 0)
        fmanual = row["field_corrections"]
        fcorrect = max(0, ftot - fmanual)
        auto_tot = row["auto_archived_total"]
        auto_err = row["auto_archived_errors"]

        items.append({
            **row,
            "auto_archive_error_rate": round(auto_err / auto_tot, 4) if auto_tot else 0.0,
            "key_fields_total": ftot,
            "key_fields_correct": fcorrect,
            "key_field_accuracy": round(fcorrect / ftot, 4) if ftot else None,
            "manual_correction_count": manual_total,
            "recognition_runs": run_stats[dtype]["recognition_runs"],
            "recognition_failures": run_stats[dtype]["recognition_failures"],
            "recognition_failure_rate": round(run_stats[dtype]["recognition_failures"] /
                                                   run_stats[dtype]["recognition_runs"], 4)
                                          if run_stats[dtype]["recognition_runs"] else 0.0,
            "ocr_attempted": run_stats[dtype]["ocr_attempted"],
            "ocr_failures": run_stats[dtype]["ocr_failures"],
            "ocr_failure_rate": round(run_stats[dtype]["ocr_failures"] /
                                          run_stats[dtype]["ocr_attempted"], 4)
                                 if run_stats[dtype]["ocr_attempted"] else 0.0,
            "avg_duration_ms": round(run_stats[dtype]["duration_ms_total"] /
                                        run_stats[dtype]["recognition_runs"])
                                 if run_stats[dtype]["recognition_runs"] else 0,
            "human_confirmed": run_stats[dtype]["human_confirmed"],
            "human_corrected": run_stats[dtype]["human_corrected"],
            "human_confirmed_accuracy": round(1 - run_stats[dtype]["human_corrected"] /
                                                   run_stats[dtype]["human_confirmed"], 4)
                                          if run_stats[dtype]["human_confirmed"] else None,
            "manual_correction_rate": round(run_stats[dtype]["human_corrected"] /
                                                run_stats[dtype]["recognition_runs"], 4)
                                       if run_stats[dtype]["recognition_runs"] else 0.0,
        })
        sum_auto_total += auto_tot
        sum_auto_err += auto_err
        sum_fields_total += ftot
        sum_fields_manual += fmanual
        sum_manual += manual_total

    items.sort(key=lambda x: (-x["doc_count"], x["document_type"]))
    sum_fields_correct = max(0, sum_fields_total - sum_fields_manual)
    return {
        "summary": {
            "total_docs": len(docs),
            "auto_archived_total": sum_auto_total,
            "auto_archived_errors": sum_auto_err,
            "auto_archive_error_rate": round(sum_auto_err / sum_auto_total, 4) if sum_auto_total else 0.0,
            "key_fields_total": sum_fields_total,
            "key_fields_correct": sum_fields_correct,
            "key_field_accuracy": round(sum_fields_correct / sum_fields_total, 4) if sum_fields_total else None,
            "manual_correction_count": sum_manual,
            "recognition_runs": len(runs),
            "recognition_failures": sum(v["recognition_failures"] for v in run_stats.values()),
            "ocr_attempted": sum(v["ocr_attempted"] for v in run_stats.values()),
            "ocr_failures": sum(v["ocr_failures"] for v in run_stats.values()),
            "human_confirmed": sum(v["human_confirmed"] for v in run_stats.values()),
            "human_corrected": sum(v["human_corrected"] for v in run_stats.values()),
            "avg_duration_ms": round(sum(v["duration_ms_total"] for v in run_stats.values()) / len(runs))
                                 if runs else 0,
            "ocr_failure_rate": round(sum(v["ocr_failures"] for v in run_stats.values()) /
                                          sum(v["ocr_attempted"] for v in run_stats.values()), 4)
                                 if sum(v["ocr_attempted"] for v in run_stats.values()) else 0.0,
            "human_confirmed_accuracy": round(1 - sum(v["human_corrected"] for v in run_stats.values()) /
                                                   sum(v["human_confirmed"] for v in run_stats.values()), 4)
                                          if sum(v["human_confirmed"] for v in run_stats.values()) else None,
        },
        "by_type": items,
    }


def _snapshot_payload(db: Session) -> dict:
    return {
        "classify_rules": [
            {
                "id": r.id, "name": r.name, "pattern": r.pattern, "match_type": r.match_type,
                "field": r.field, "category_id": r.category_id, "document_type": r.document_type,
                "confidence": float(r.confidence or 0.0), "priority": int(r.priority or 100),
                "enabled": bool(r.enabled),
            }
            for r in db.query(ClassifyRule).order_by(ClassifyRule.id).all()
        ],
        "samples": [
            {
                "id": s.id, "enabled": bool(s.enabled), "document_type": s.document_type,
                "category_id": s.category_id, "note": s.note or "",
            }
            for s in db.query(DocumentSample).order_by(DocumentSample.id).all()
        ],
        "templates": [
            {
                "id": t.id, "enabled": bool(t.enabled), "document_type": t.document_type,
                "category_id": t.category_id, "require_fields": memory.loads(t.require_fields, []),
                "note": t.note or "",
            }
            for t in db.query(RecognitionTemplate).order_by(RecognitionTemplate.id).all()
        ],
        "naming_patterns": [
            {
                "id": p.id, "enabled": bool(p.enabled), "document_type": p.document_type or "",
                "pattern": p.pattern, "note": p.note or "",
            }
            for p in db.query(NamingPattern).order_by(NamingPattern.id).all()
        ],
        "field_definitions": [
            {
                "id": fd.id, "document_type": fd.document_type, "name": fd.name,
                "aliases": list(fd.aliases or []), "field_type": fd.field_type,
                "unit": fd.unit, "required_when": fd.required_when,
                "extract_mode": fd.extract_mode, "extract_pattern": fd.extract_pattern,
                "validation_rule": dict(fd.validation_rule or {}),
                "sort_order": fd.sort_order, "enabled": bool(fd.enabled),
                "is_builtin": bool(fd.is_builtin),
            }
            for fd in db.query(FieldDefinition).order_by(FieldDefinition.id).all()
        ],
    }


def capture_snapshot(
    db: Session,
    *,
    label: str = "",
    reason: str = "manual",
    target_kind: str = "all",
    target_id: int | None = None,
    eval_summary: dict | None = None,
    commit: bool = True,
) -> ConfigSnapshot:
    snap = ConfigSnapshot(
        label=(label or "配置快照")[:200],
        reason=reason[:40],
        target_kind=target_kind[:40],
        target_id=target_id,
        payload=_snapshot_payload(db),
        eval_summary=eval_summary,
    )
    db.add(snap)
    db.flush()
    old_rows = (db.query(ConfigSnapshot)
                .order_by(ConfigSnapshot.id.desc())
                .offset(_MAX_SNAPSHOTS)
                .all())
    for old in old_rows:
        db.delete(old)
    if commit:
        db.commit()
        db.refresh(snap)
    return snap


def list_snapshots(db: Session, limit: int = 30) -> list[dict]:
    rows = db.query(ConfigSnapshot).order_by(ConfigSnapshot.id.desc()).limit(limit).all()
    return [
        {
            "id": r.id,
            "label": r.label,
            "reason": r.reason,
            "target_kind": r.target_kind,
            "target_id": r.target_id,
            "rule_count": len((r.payload or {}).get("classify_rules") or []),
            "eval_summary": r.eval_summary,
            "reverted_at": r.reverted_at.isoformat(timespec="seconds") if r.reverted_at else None,
            "created_at": r.created_at.isoformat(timespec="seconds") if r.created_at else "",
        }
        for r in rows
    ]


def restore_snapshot(db: Session, snapshot_id: int) -> dict:
    """恢复规则与学习配置快照；旧档案库与原文件均不被改写。"""
    snap = db.get(ConfigSnapshot, snapshot_id)
    if not snap or not snap.payload:
        raise ValueError("配置快照不存在")

    backup = capture_snapshot(
        db, label=f"撤回到 #{snap.id} 前自动保存",
        reason="pre_rollback", target_kind=snap.target_kind, target_id=snap.id, commit=False,
    )
    payload = snap.payload

    # 1. 恢复识别规则（按快照完整还原，新增的规则删除，删掉的规则重建）
    snap_rules = {r["id"]: r for r in (payload.get("classify_rules") or [])}
    existing_rules = {r.id: r for r in db.query(ClassifyRule).all()}
    for rid, r in existing_rules.items():
        if rid not in snap_rules:
            db.delete(r)
    db.flush()

    for rid, item in snap_rules.items():
        obj = db.get(ClassifyRule, rid)
        if obj is None:
            obj = ClassifyRule(id=rid)
            db.add(obj)
        obj.name = item["name"]
        obj.pattern = item["pattern"]
        obj.match_type = item["match_type"]
        obj.field = item["field"]
        obj.category_id = item["category_id"]
        obj.document_type = item["document_type"]
        obj.confidence = item["confidence"]
        obj.priority = item["priority"]
        obj.enabled = bool(item["enabled"])

    # 2. 恢复样本 / 模板 / 命名格式状态（只回滚状态与映射，不破坏已存样本文件）
    for item in payload.get("samples") or []:
        s = db.get(DocumentSample, item["id"])
        if s:
            s.enabled = bool(item["enabled"])
            s.document_type = item["document_type"]
            s.category_id = item["category_id"]
            s.note = item.get("note", "")

    for item in payload.get("templates") or []:
        t = db.get(RecognitionTemplate, item["id"])
        if t:
            t.enabled = bool(item["enabled"])
            t.document_type = item["document_type"]
            t.category_id = item["category_id"]
            t.require_fields = memory.dumps(item.get("require_fields") or [])
            t.note = item.get("note", "")

    for item in payload.get("naming_patterns") or []:
        p = db.get(NamingPattern, item["id"])
        if p:
            p.enabled = bool(item["enabled"])
            p.document_type = item["document_type"]
            p.pattern = item["pattern"]
            p.note = item.get("note", "")

    # 3. 恢复按单据类型字段配置
    if "field_definitions" in payload:
        snap_fds = {fd["id"]: fd for fd in (payload.get("field_definitions") or [])}
        for fdid, fd in list({x.id: x for x in db.query(FieldDefinition).all()}.items()):
            if fdid not in snap_fds:
                db.delete(fd)
        db.flush()
        for fdid, item in snap_fds.items():
            fd_obj = db.get(FieldDefinition, fdid)
            if fd_obj is None:
                fd_obj = FieldDefinition(id=fdid)
                db.add(fd_obj)
            for k in ("document_type", "name", "aliases", "field_type", "unit",
                      "required_when", "extract_mode", "extract_pattern",
                      "validation_rule", "sort_order", "enabled", "is_builtin"):
                setattr(fd_obj, k, item[k])

    snap.reverted_at = datetime.now()
    log_operation(db, "config_restore", detail=f"恢复配置快照 #{snap.id}（{snap.label}）")
    db.commit()
    logger.info("已恢复配置快照 #%s（%s）", snap.id, snap.label)
    return {
        "ok": True,
        "snapshot_id": snap.id,
        "backup_snapshot_id": backup.id,
        "restored_rules": len(snap_rules),
    }
