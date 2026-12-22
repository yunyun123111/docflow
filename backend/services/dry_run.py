"""整理前预演（试运行）：零副作用预览 + 确认前二次复查 + 按批次撤销。"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

from sqlalchemy.orm import Session

from backend.config import settings
from backend.models import (
    Category, Document, DocumentField, DocumentText, OperationLog, ProcessingJob,
    STATUS_ARCHIVED, STATUS_DUPLICATE, STATUS_NEED_REVIEW, STATUS_RECYCLED, space_cjk,
)
from backend.schemas import DryRunConfirmItem
from backend.services import fields as fields_service, naming
from backend.services.archive import log_operation, move_file, os_remove, place_file, sha256_file, should_preserve_source
from backend.services.classifier import classify
from backend.services.fingerprint import fingerprint as make_fp
from backend.services.naming import render_name, render_path
from backend.services.parser import ParseResult, get_file_type, page_at, parse_file
from backend.services import rules as rules_service
from backend.services.pipeline import _is_stable, _iter_candidates, _mime, pipeline
from backend.services.seal import check as seal_check
from backend.services.undo import UndoError, undo_document
from backend.utils.fs import safe_filename, safe_join, unique_filename
from backend.utils.logger import get_logger

logger = get_logger("dry_run")


def _apply_ledger_fields(db: Session, doc_type: str, values: dict, evidence: dict) -> dict | None:
    """与真实流程同口径：合同/协议命中台账时用台账字段覆盖不一致的取值（原地改 values/evidence）。"""
    if not doc_type:
        return None
    try:
        from backend.services.reconciliation import ledger_overrides, match_ledger_for_doc

        hit = match_ledger_for_doc(db, values, doc_type)
    except Exception as exc:  # noqa: BLE001
        logger.warning("预演台账比对失败（忽略）: %s", exc)
        return None
    if not hit:
        return None
    applied: list[str] = []
    for ov in ledger_overrides(hit, values):
        values[ov["name"]] = (ov["value"], 0.95)
        evidence[ov["name"]] = dict(ov["evidence"])
        applied.append(ov["name"])
    return {"matched": True, "row_id": hit["row_id"], "ledger_id": hit["ledger_id"],
            "method": hit["method"], "score": hit["score"], "applied": applied}


def _unique_planned(directory: Path, name: str, reserved: set[Path]) -> Path:
    """同时避开磁盘已有文件与同批次先前条目已占用的目标路径。"""
    candidate = directory / name
    if not candidate.exists() and candidate.resolve() not in reserved:
        return candidate
    stem = Path(name).stem
    ext = Path(name).suffix
    for i in range(1, 10000):
        cand = directory / f"{stem}_{i:03d}{ext}"
        if not cand.exists() and cand.resolve() not in reserved:
            return cand
    return unique_filename(directory, name)


def _review_reasons(parsed_warnings: list[str], needs_review: bool, confidence: float,
                    threshold: float, explain_items: list[dict], duplicate_of: dict | None,
                    parse_error: str) -> list[str]:
    reasons: list[str] = []
    if parse_error:
        reasons.append(f"解析失败：{parse_error}")
    if duplicate_of:
        reasons.append(f"内容重复（{duplicate_of['label']}）")
    if needs_review:
        reasons.extend(parsed_warnings or ["识别质量或内容需人工复核"])
    elif parsed_warnings:
        reasons.extend(parsed_warnings)
    if not parse_error and not duplicate_of and confidence < threshold:
        reasons.append(f"置信度 {round(confidence * 100)}% 低于自动归档阈值 {round(threshold * 100)}%")
    missing_segs = [e["token"] for e in explain_items if not e.get("value")]
    if missing_segs:
        reasons.append("缺失命名字段：" + "、".join(missing_segs))
    return reasons


def _analyze_file(db: Session, p: Path, now: datetime,
                  batch_hashes: dict[str, str], reserved_targets: set[Path]) -> dict:
    st = p.stat()
    digest = sha256_file(p)
    ftype = get_file_type(p)
    preserve = should_preserve_source(p)
    transfer_mode = "copy" if preserve else "move"

    # 1. 去重判断（仅查库与同批次已见摘要，不写入）
    twin = (db.query(Document).filter(Document.sha256 == digest)
            .filter(Document.status.notin_([STATUS_RECYCLED]))
            .order_by(Document.status.in_([STATUS_ARCHIVED, STATUS_NEED_REVIEW]).desc(),
                      Document.id.desc()).first())
    duplicate_of: dict | None = None
    if twin:
        duplicate_of = {
            "kind": "existing",
            "id": twin.id,
            "label": f"与 #{twin.id} {twin.current_filename or twin.original_filename} 相同",
        }
    elif digest in batch_hashes:
        duplicate_of = {
            "kind": "batch",
            "id": None,
            "label": f"与本批 {batch_hashes[digest]} 相同",
        }
    else:
        batch_hashes[digest] = p.name

    # 2. 解析、字段与分类（零写入，不触发学习计数）
    parse_error = ""
    parsed_warnings: list[str] = []
    needs_review = False
    extracted_values: dict[str, tuple[str, float]] = {}
    extracted_evidence: dict[str, dict] = {}
    doc_type = ""
    category_id: int | None = None
    category_path = ""
    confidence = 0.0
    rule_hits: list[dict] = []
    memory_info: dict = {}
    ledger_info: dict | None = None

    if not duplicate_of:
        try:
            # 与真实流程同一口径：先清洗文件名，再看是否命中直达规则（命中即不解析/OCR）
            probe_name = rules_service.apply_filename_rules(db, p.name)
            direct = rules_service.match_direct_rule(db, probe_name)
            direct_ok = bool(direct and direct.confidence >= settings.AUTO_ARCHIVE_THRESHOLD)
            if direct_ok:
                parsed = ParseResult(text="", pages=0, ocr_used=False, warnings=[],
                                     page_starts=[], needs_review=False)
            else:
                parsed = parse_file(p)
            parsed_warnings = list(parsed.warnings or [])
            needs_review = bool(parsed.needs_review)
            extracted = fields_service.extract(probe_name, parsed.text, db=db)
            cls = classify(db, probe_name, parsed.text, extracted.values)
            doc_type = cls.document_type
            if doc_type:
                extracted = fields_service.extract(probe_name, parsed.text, db=db, document_type=doc_type)
            extracted_values = dict(extracted.values)
            for fname, ev in (extracted.evidence or {}).items():
                item_ev = dict(ev or {})
                if item_ev.get("where") == "text":
                    pg = page_at(parsed.page_starts, item_ev.get("start", -1))
                    if pg:
                        item_ev["page"] = pg
                extracted_evidence[fname] = item_ev
            category_id = cls.category_id
            category_path = cls.category_path
            confidence = cls.confidence
            rule_hits = list(cls.rule_hits or [])
            memory_info = dict((cls.detail or {}).get("memory") or {})
            for fname, (val, conf) in (cls.ai_fields or {}).items():
                if fname not in extracted_values:
                    extracted_values[fname] = (str(val), float(conf))
            if not direct_ok:
                ledger_info = _apply_ledger_fields(db, doc_type, extracted_values, extracted_evidence)
            from backend.services import field_defs

            field_issues = [] if direct_ok else field_defs.validate_fields(
                db, doc_type, extracted_values, target_status="archived", evidences=extracted_evidence,
            )
            if field_issues:
                needs_review = True
                for issue in field_issues:
                    if issue["message"] not in parsed_warnings:
                        parsed_warnings.append(issue["message"])
        except Exception as exc:  # noqa: BLE001
            probe_name = p.name
            parse_error = str(exc)[:200]
            needs_review = True
    else:
        probe_name = rules_service.apply_filename_rules(db, p.name)

    # 3. 命名与路径计算 + 冲突探测（兜底原名用清洗后的名字，与 archive_auto 一致）
    probe_stem = Path(probe_name).stem or p.stem
    choice = naming.resolve_choice(db, doc_type)
    suggested_name = render_name(choice.pattern, extracted_values, p.suffix, doc_type,
                                 category_path, now, probe_stem)
    segments = render_path(settings.ARCHIVE_TEMPLATE, extracted_values, doc_type,
                           category_path, now, probe_stem)
    explain_items = naming.explain(choice.pattern, extracted_values, doc_type,
                                   category_path, now, probe_stem)

    target_dir = Path(settings.document_root, *segments)
    raw_target = target_dir / suggested_name
    conflict = "none"
    conflict_detail = ""
    actual_target = raw_target

    if not duplicate_of and not parse_error:
        if raw_target.exists() and raw_target.resolve() != p.resolve():
            conflict = "disk_exists"
            actual_target = _unique_planned(target_dir, suggested_name, reserved_targets)
            conflict_detail = f"目标同名文件已存在，已自动顺延为 {actual_target.name}"
        elif raw_target.resolve() in reserved_targets:
            conflict = "batch_collision"
            actual_target = _unique_planned(target_dir, suggested_name, reserved_targets)
            conflict_detail = f"与本批前项重名，已自动顺延为 {actual_target.name}"
        reserved_targets.add(actual_target.resolve())

    # 4. 建议动作与待审核原因
    reasons = _review_reasons(
        parsed_warnings, needs_review, confidence,
        settings.AUTO_ARCHIVE_THRESHOLD, explain_items, duplicate_of, parse_error,
    )
    if duplicate_of:
        action = "duplicate"
        selected = False
    elif parse_error or needs_review or confidence < settings.AUTO_ARCHIVE_THRESHOLD:
        action = "need_review"
        selected = True
    else:
        action = "archive"
        selected = True

    evidence_fields = []
    for fname, (val, conf) in extracted_values.items():
        ev = extracted_evidence.get(fname, {})
        evidence_fields.append({
            "name": fname,
            "value": str(val),
            "confidence": round(float(conf), 2),
            "page": ev.get("page"),
            "snippet": ev.get("snippet", ""),
            "where": ev.get("where", "") or ("ledger" if ev.get("source") == "ledger" else ""),
            "source": ev.get("source", ""),
        })

    return {
        "source_path": str(p),
        "original_filename": p.name,
        "file_type": ftype,
        "source_size": st.st_size,
        "source_mtime_ns": st.st_mtime_ns,
        "source_sha256": digest,
        "transfer_mode": transfer_mode,
        "external_source": preserve,
        "action": action,
        "selected": selected,
        "document_type": doc_type,
        "category_id": category_id,
        "category_path": category_path,
        "confidence": round(confidence, 4),
        "suggested_name": actual_target.name if not duplicate_of else p.name,
        "raw_suggested_name": suggested_name,
        "target_dir": str(target_dir),
        "target_path": str(actual_target) if not duplicate_of else "",
        "segments": segments,
        "naming_pattern": choice.pattern,
        "naming_source": choice.source,
        "conflict": conflict,
        "conflict_detail": conflict_detail,
        "duplicate_of": duplicate_of,
        "parse_error": parse_error,
        "review_reasons": reasons,
        "evidence": {
            "fields": evidence_fields,
            "rule_hits": rule_hits[:3],
            "memory": memory_info,
            "ledger": ledger_info,
            "naming_explain": explain_items,
        },
    }


def preview_dir(db: Session, source_dir: str | None = None, recursive: bool = True) -> dict:
    """试运行扫描与预演计算：不落库、不写操作日志、不改学习记录、不移动原文件。"""
    src = Path(source_dir).resolve() if source_dir else settings.inbox_root
    recycle = settings.recycle_root.resolve()
    if src == recycle or recycle in src.parents:
        raise ValueError("回收站目录不能作为整理源")
    if not src.is_dir():
        raise FileNotFoundError(f"目录不存在: {src}")

    candidates = [p for p in _iter_candidates(src, recursive) if _is_stable(p)]
    files = pipeline._drop_known(db, candidates)
    now = datetime.now()
    batch_hashes: dict[str, str] = {}
    reserved_targets: set[Path] = set()

    items = [_analyze_file(db, p, now, batch_hashes, reserved_targets) for p in files]
    summary = {
        "total": len(items),
        "archive": sum(1 for x in items if x["action"] == "archive"),
        "need_review": sum(1 for x in items if x["action"] == "need_review"),
        "duplicate": sum(1 for x in items if x["action"] == "duplicate"),
        "conflicts": sum(1 for x in items if x["conflict"] != "none"),
        "external": sum(1 for x in items if x["external_source"]),
        "skipped_known": len(candidates) - len(files),
    }
    return {"source_dir": str(src), "summary": summary, "items": items}


def _target_for_confirm(db: Session, src: Path, item: DryRunConfirmItem, now: datetime,
                        extracted_values: dict, original_stem: str | None = None) -> tuple[Path, list[str]]:
    cat = db.get(Category, item.category_id) if item.category_id else None
    if item.category_id and cat is None:
        raise ValueError("归档分类已不存在，请重新预演")
    cat_path = cat.path if cat else ""
    dtype = (item.document_type or "").strip()
    ext = src.suffix
    stem = original_stem or src.stem
    segments = render_path(settings.ARCHIVE_TEMPLATE, extracted_values, dtype, cat_path, now, stem)
    if item.filename and item.filename.strip():
        fname = safe_filename(item.filename.strip(), ext)
    else:
        choice = naming.resolve_choice(db, dtype)
        fname = render_name(choice.pattern, extracted_values, ext, dtype, cat_path, now, stem)
    target_dir = safe_join(settings.document_root, *segments) if segments else settings.document_root.resolve()
    return target_dir / fname, segments


def preview_target(db: Session, item: DryRunConfirmItem) -> dict:
    src = Path(item.source_path)
    if not src.is_file() or sha256_file(src) != item.source_sha256:
        raise ValueError("源文件已变化，请重新预演")
    parsed = parse_file(src)
    probe_name = rules_service.apply_filename_rules(db, src.name)
    extracted = fields_service.extract(probe_name, parsed.text, db=db, document_type=(item.document_type or "").strip())
    cls = classify(db, probe_name, parsed.text, extracted.values)
    dtype_pt = (item.document_type or "").strip() or cls.document_type
    if dtype_pt:
        extracted = fields_service.extract(probe_name, parsed.text, db=db, document_type=dtype_pt)
    values = {**cls.ai_fields, **extracted.values}
    ev_pt = {k: dict(v or {}) for k, v in (extracted.evidence or {}).items()}
    _apply_ledger_fields(db, dtype_pt, values, ev_pt)
    target, _ = _target_for_confirm(db, src, item, datetime.now(), values,
                                    original_stem=Path(probe_name).stem)
    return {"target_path": str(target), "transfer_mode": "copy" if should_preserve_source(src) else "move"}


def confirm_batch(db: Session, source_dir: str | None, items: list[DryRunConfirmItem]) -> dict:
    """确认执行已选预演项：二次复查源文件内容与目标占用，变化项退出本批并提示复核。"""
    if pipeline.has_running():
        raise RuntimeError("已有整理任务在运行，请等待完成后再确认")
    if not items:
        raise ValueError("未勾选任何待执行文件")

    job = ProcessingJob(
        source=str(source_dir or settings.inbox_root),
        kind="dry_run",
        total=len(items),
        status="running",
    )
    db.add(job)
    db.commit()
    db.refresh(job)

    executed: list[dict] = []
    skipped_changed: list[dict] = []
    errors: list[dict] = []
    batch_targets: set[Path] = set()
    cnt_archived = cnt_review = cnt_dup = cnt_failed = 0
    now = datetime.now()

    for item in items:
        src = Path(item.source_path)
        if not pipeline._drop_known(db, [src]):
            skipped_changed.append({"source_path": str(src), "reason": "源文件已在其他批次处理，已退出本批"})
            continue
        if not src.is_file():
            skipped_changed.append({
                "source_path": item.source_path,
                "reason": "源文件已不存在，已退出本批，请复核",
            })
            continue
        try:
            cur_sha = sha256_file(src)
        except OSError as exc:
            skipped_changed.append({
                "source_path": item.source_path,
                "reason": f"源文件无法读取（{exc}），已退出本批",
            })
            continue
        if cur_sha != item.source_sha256:
            skipped_changed.append({
                "source_path": item.source_path,
                "reason": "源文件内容已变化，已退出本批，请重新预演或复核",
            })
            continue

        action = item.action if item.action in ("archive", "need_review", "duplicate") else "need_review"

        if action == "duplicate":
            twin = (db.query(Document).filter(Document.sha256 == cur_sha,
                                             Document.status.notin_((STATUS_RECYCLED, "processing")))
                    .order_by((Document.status == STATUS_ARCHIVED).desc(), Document.id).first())
            dup = Document(
                original_filename=src.name,
                current_filename=src.name,
                original_path=str(src),
                current_path=str(src),
                file_type=get_file_type(src),
                mime_type=_mime(get_file_type(src)),
                file_size=src.stat().st_size,
                sha256=cur_sha,
                status=STATUS_DUPLICATE,
                duplicate_primary_id=(twin.duplicate_primary_id or twin.id) if twin else None,
                duplicate_kind="exact" if twin else "",
                job_id=job.id,
                error=item.duplicate_reason or "预演确认为重复件",
            )
            db.add(dup)
            db.commit()
            cnt_dup += 1
            executed.append({"document_id": dup.id, "source_path": str(src),
                             "target_path": str(src), "status": STATUS_DUPLICATE,
                             "transfer_mode": "skip"})
            continue

        try:
            probe_name = rules_service.apply_filename_rules(db, src.name)
            direct = rules_service.match_direct_rule(db, probe_name)
            direct_ok = bool(action == "archive" and direct
                             and direct.confidence >= settings.AUTO_ARCHIVE_THRESHOLD)
            if direct_ok:
                parsed = ParseResult(text="", pages=0, ocr_used=False, warnings=[],
                                     page_starts=[], needs_review=False)
            else:
                parsed = parse_file(src)
            extracted = fields_service.extract(probe_name, parsed.text, db=db)
            cls = classify(db, probe_name, parsed.text, extracted.values)
            dtype = (item.document_type or "").strip() or cls.document_type
            if dtype:
                extracted = fields_service.extract(probe_name, parsed.text, db=db, document_type=dtype)
            extracted_values = dict(extracted.values)
            ev_map: dict[str, dict] = {}
            for fname, ev in (extracted.evidence or {}).items():
                item_ev = dict(ev or {})
                if item_ev.get("where") == "text":
                    pg = page_at(parsed.page_starts, item_ev.get("start", -1))
                    if pg:
                        item_ev["page"] = pg
                ev_map[fname] = item_ev
            for fname, (val, conf) in (cls.ai_fields or {}).items():
                if fname not in extracted_values:
                    extracted_values[fname] = (str(val), float(conf))
            ledger_info = (_apply_ledger_fields(db, dtype, extracted_values, ev_map)
                           if not direct_ok else None)
        except Exception as exc:  # noqa: BLE001
            errors.append({"source_path": str(src), "error": f"解析失败: {exc}"})
            cnt_failed += 1
            continue

        dtype = (item.document_type or "").strip() or cls.document_type
        cat_id = item.category_id if item.category_id is not None else cls.category_id

        # 目标占用复查（仅归档动作需要占用目标路径）
        dst: Path | None = None
        segments: list[str] = []
        if action == "archive":
            try:
                dst, segments = _target_for_confirm(db, src, item, now, extracted_values,
                                                    original_stem=Path(probe_name).stem)
            except ValueError as exc:
                errors.append({"source_path": str(src), "error": str(exc)})
                cnt_failed += 1
                continue
            dst_resolved = dst.resolve()
            mode = "copy" if should_preserve_source(src) else "move"
            if ((item.target_path and dst_resolved != Path(item.target_path).resolve())
                    or (item.transfer_mode and item.transfer_mode != mode)):
                skipped_changed.append({"source_path": str(src), "reason": "目标路径或复制移动方式已变化，请重新预演"})
                continue
            if (dst.exists() and dst_resolved != src.resolve()) or dst_resolved in batch_targets:
                skipped_changed.append({
                    "source_path": item.source_path,
                    "target_path": str(dst),
                    "reason": "目标路径已被占用，已退出本批，请重新预演或复核",
                })
                continue

        if sha256_file(src) != cur_sha:
            skipped_changed.append({"source_path": str(src), "reason": "源文件内容已变化，请重新预演"})
            continue

        ftype = get_file_type(src)
        doc = Document(
            original_filename=src.name,
            current_filename=src.name,
            original_path=str(src),
            current_path=str(src),
            file_type=ftype,
            mime_type=_mime(ftype),
            file_size=src.stat().st_size,
            sha256=cur_sha,
            fingerprint=make_fp(parsed.text),
            document_type=dtype,
            title=src.stem,
            suggested_category_id=cat_id,
            confidence=cls.confidence,
            confidence_detail=({**dict(cls.detail or {}), **({"ledger": ledger_info} if ledger_info else {})}),
            parse_warnings=list(parsed.warnings or []),
            has_seal=seal_check(src, ftype),
            status=STATUS_NEED_REVIEW,
            job_id=job.id,
            processed_at=now,
        )
        db.add(doc)
        db.flush()
        db.merge(DocumentText(document_id=doc.id, text=parsed.text, text_spaced=space_cjk(parsed.text)))
        ai_extra = {k for k in (cls.ai_fields or {}) if k not in extracted.values}
        for fname, (val, conf) in extracted_values.items():
            ev = dict(ev_map.get(fname) or {})
            source = "ledger" if ev.get("source") == "ledger" else ("ai" if fname in ai_extra else "rule")
            db.add(DocumentField(document_id=doc.id, name=fname, value=str(val)[:500],
                                 source=source, confidence=float(conf), evidence=ev))

        log_operation(db, "import", document_id=doc.id, old_path=str(src), new_path=str(src),
                      detail=f"预演批次 #{job.id}")

        if action == "archive" and dst is not None:
            try:
                _, copied = place_file(src, dst, allow_overwrite=False)
            except Exception as exc:  # noqa: BLE001
                db.rollback()
                errors.append({"source_path": str(src), "error": str(exc)})
                cnt_failed += 1
                continue
            batch_targets.add(dst.resolve())
            doc.current_path = str(dst)
            doc.current_filename = dst.name
            doc.archived_category_id = cat_id
            doc.status = STATUS_ARCHIVED
            doc.archived_at = now
            detail = "/".join(segments) + ("（复制，原文件保留）" if copied else "")
            log_operation(db, "archive", document_id=doc.id, old_path=str(src), new_path=str(dst),
                          detail=detail)
            try:
                db.commit()
            except Exception as exc:  # noqa: BLE001
                db.rollback()
                recovery_error = ""
                try:
                    if dst.resolve() != src.resolve():
                        if copied:
                            os_remove(dst)
                        else:
                            move_file(dst, src, allow_overwrite=False)
                except Exception as recovery_exc:  # noqa: BLE001
                    recovery_error = f"，文件回退失败，请核对 {dst}: {recovery_exc}"
                errors.append({"source_path": str(src), "error": f"保存失败: {exc}{recovery_error}"})
                cnt_failed += 1
                continue
            try:
                from backend.services import bundles as bundle_service

                bundle_service.attach_document(db, doc)
            except Exception as exc:  # noqa: BLE001
                db.rollback()
                logger.warning("预演归档入包失败 doc=%s: %s", doc.id, exc)
            cnt_archived += 1
            executed.append({
                "document_id": doc.id,
                "source_path": str(src),
                "target_path": str(dst),
                "filename": dst.name,
                "status": STATUS_ARCHIVED,
                "transfer_mode": "copy" if copied else "move",
            })
        else:
            db.commit()
            cnt_review += 1
            executed.append({
                "document_id": doc.id,
                "source_path": str(src),
                "target_path": str(src),
                "filename": doc.current_filename,
                "status": STATUS_NEED_REVIEW,
                "transfer_mode": "none",
            })

    job_row = db.get(ProcessingJob, job.id)
    if job_row:
        job_row.archived = cnt_archived
        job_row.need_review = cnt_review
        job_row.duplicate = cnt_dup
        job_row.failed = cnt_failed
        job_row.processed = cnt_archived + cnt_review + cnt_dup + cnt_failed
        job_row.status = "completed"
        job_row.ended_at = datetime.now()
        job_row.message = (f"执行 {len(executed)} 项"
                           + (f"，{len(skipped_changed)} 项因变化退出本批" if skipped_changed else ""))
        db.commit()
    return {
        "job_id": job.id,
        "total": len(items),
        "executed": executed,
        "skipped_changed": skipped_changed,
        "errors": errors,
    }


def undo_batch(db: Session, job_id: int) -> dict:
    """按批次撤销某次整理任务里全部可逆的已归档文档。"""
    job = db.get(ProcessingJob, job_id)
    if not job:
        raise ValueError("任务不存在")
    docs = db.query(Document).filter(Document.job_id == job_id).order_by(Document.id.desc()).all()
    undone: list[dict] = []
    skipped: list[dict] = []
    for doc in docs:
        has_ops = (db.query(OperationLog)
                   .filter(OperationLog.document_id == doc.id,
                           OperationLog.op.in_(("archive", "rename", "move")),
                           OperationLog.result == "ok",
                           OperationLog.undone_at.is_(None))
                   .count() > 0)
        if not has_ops:
            skipped.append({"id": doc.id, "filename": doc.current_filename, "reason": "未产生可撤销的文件移动"})
            continue
        try:
            steps = undo_document(db, doc)
            undone.append({"id": doc.id, "filename": doc.current_filename, "steps": steps})
        except UndoError as exc:
            db.rollback()
            skipped.append({"id": doc.id, "filename": doc.current_filename, "reason": str(exc)})
    return {"job_id": job_id, "undone": undone, "skipped": skipped}
