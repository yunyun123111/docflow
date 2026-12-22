"""文档 API：上传/列表(搜索+过滤)/详情/取文件/修正/重命名/删除/批量/导出。"""
from __future__ import annotations

import csv
import io
import os
import re
import tempfile
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, Response, StreamingResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.config import settings
from backend.database import get_db
from backend.models import (
    Category, Document, DocumentField, DocumentText, OperationLog,
    STATUS_PROCESSING, STATUS_RECYCLED,
)
from backend.schemas import (
    BatchDeleteRequest, BatchIds, DocumentPatchRequest, ExportZipRequest, RelocateRequest,
    RenameRequest,
)
from backend.services import search as search_service
from backend.services.archive import operation_detail, sha256_file
from backend.services.parser import MIME, get_file_type
from backend.services.pipeline import pipeline
from backend.services.recycle import doc_file_missing, to_recycle
from backend.services.uploads import stage_uploads
from backend.services.undo import undo_document
from backend.utils.fs import fs_path, safe_filename, unique_filename
from backend.utils.spreadsheet import append_text_safe, csv_safe_row
from backend.utils.logger import get_logger

router = APIRouter(prefix="/api/documents", tags=["documents"])
logger = get_logger("api.documents")

CHUNK = 1 << 20


def _brief(d: Document) -> dict:
    return {
        "id": d.id, "original_filename": d.original_filename,
        "current_filename": d.current_filename or d.original_filename,
        "file_type": d.file_type, "file_size": d.file_size,
        "document_type": d.document_type, "title": d.title,
        "status": d.status, "confidence": d.confidence,
        "suggested_category_id": d.suggested_category_id,
        "archived_category_id": d.archived_category_id,
        "has_seal": d.has_seal, "fingerprint": d.fingerprint,
        "created_at": d.created_at.isoformat(timespec="seconds") if d.created_at else None,
        "processed_at": d.processed_at.isoformat(timespec="seconds") if d.processed_at else None,
        "archived_at": d.archived_at.isoformat(timespec="seconds") if d.archived_at else None,
        "error": d.error[:200] if d.error else "",
        "parse_warnings": d.parse_warnings or [],
        "duplicate_primary_id": d.duplicate_primary_id,
        "duplicate_kind": d.duplicate_kind,
        "file_exists": not doc_file_missing(d),
    }


@router.post("/upload")
async def upload_documents(request: Request, files: list[UploadFile] = File(...),
                           db: Session = Depends(get_db)):
    """流式写盘 + 大小上限 + 稳定性延迟；随后异步整理。"""
    saved, rejected = await stage_uploads(files)
    if not saved:
        return {"saved": [], "rejected": rejected, "job": None}
    # 稍等落盘稳定（MIN_FILE_AGE）后再入库；大文件由 stability 在 pipeline 处理时二次校验
    job = pipeline.start_files_job(db, saved, kind="upload", source="upload",
                                   hints={})
    return {"saved": [p.name for p in saved], "rejected": rejected,
            "job": {"id": job.id, "total": job.total}}


def _recycled_hidden(db: Session, common: list) -> int:
    """同一批筛选条件下被文档库隐藏掉的回收站记录数（让人知道东西没丢，只是搬家了）。"""
    from sqlalchemy import func

    return db.query(func.count(Document.id)).filter(*common,
                                                    Document.status == STATUS_RECYCLED).scalar() or 0


def _build_doc_query(
    db: Session,
    status: str | None = None,
    document_type: str | None = None,
    category_id: int | None = None,
    file_type: str | None = None,
    q: str = "",
    date_from: str = "",
    date_to: str = "",
    field_name: str | None = None,
    field_value: str | None = None,
):
    from backend.services import field_defs

    common = []
    q = (q or "").strip()
    if q:
        common.append(search_service.document_filter(db, q))
    if document_type:
        common.append(Document.document_type == document_type)
    if file_type:
        common.append(Document.file_type == file_type)
    if category_id:
        common.append((Document.archived_category_id == category_id)
                      | (Document.suggested_category_id == category_id))
    if date_from:
        common.append(Document.created_at >= f"{date_from} 00:00:00")
    if date_to:
        common.append(Document.created_at <= f"{date_to} 23:59:59")
    fname = (field_name or "").strip()
    fval = (field_value or "").strip()
    if fname or fval:
        conds = []
        if fname:
            amap = field_defs.alias_map(db, document_type or "")
            canon = amap.get(fname, fname)
            names = [k for k, v in amap.items() if v == canon]
            if canon not in names:
                names.append(canon)
            if fname not in names:
                names.append(fname)
            conds.append(DocumentField.name.in_(names))
        if fval:
            conds.append(DocumentField.value.like(f"%{fval}%"))
        else:
            conds.append(DocumentField.value != "")
        common.append(Document.id.in_(select(DocumentField.document_id).where(*conds)))

    wanted = [s for s in (status or "").split(",") if s]
    scoped = db.query(Document).filter(*common)
    query = scoped.filter(Document.status.in_(wanted)) if wanted else scoped.filter(Document.status != STATUS_RECYCLED)
    return query, common, wanted, q


@router.get("")
def list_documents(db: Session = Depends(get_db),
                   status: str | None = None, document_type: str | None = None,
                   category_id: int | None = None, file_type: str | None = None,
                   q: str = "", date_from: str = "", date_to: str = "",
                   field_name: str | None = None, field_value: str | None = None,
                   limit: int = Query(100, le=500), offset: int = 0):
    """文档库列表。已回收的记录默认不出现——回收站才是它们的家，恢复后自动回到这里；
    需要按状态看它们在库里长什么样时，显式传 `status=recycled`。"""
    snippets: dict[int, str] = {}
    query, common, wanted, q_clean = _build_doc_query(
        db, status=status, document_type=document_type, category_id=category_id,
        file_type=file_type, q=q, date_from=date_from, date_to=date_to,
        field_name=field_name, field_value=field_value,
    )
    total = query.count()
    rows = query.order_by(Document.id.desc()).offset(offset).limit(limit).all()
    if q_clean:
        snippets = search_service.fts_search(db, q_clean, page_ids=[d.id for d in rows])
    return {"items": [_brief(d) for d in rows], "total": total, "snippets": snippets,
            "recycled_hidden": 0 if STATUS_RECYCLED in wanted else _recycled_hidden(db, common)}


@router.get("/suggest")
def suggest(keyword: str, db: Session = Depends(get_db)):
    ids, _ = search_service.search_ids(db, keyword)
    rows = db.query(Document).filter(Document.id.in_(ids[:20]),
                                     Document.status != STATUS_RECYCLED).all() if ids else []
    return [{"id": d.id, "name": d.current_filename or d.original_filename,
             "type": d.document_type, "status": d.status} for d in rows]


@router.get("/types")
def list_types(db: Session = Depends(get_db)):
    rows = db.query(Document.document_type) \
        .filter(Document.document_type != "", Document.status != STATUS_RECYCLED) \
        .distinct().order_by(Document.document_type).all()
    return [r[0] for r in rows]


@router.get("/stats")
def status_stats(db: Session = Depends(get_db)):
    from sqlalchemy import func

    rows = db.query(Document.status, func.count(Document.id)).group_by(Document.status).all()
    return dict(rows)


@router.get("/export-table")
def export_table(
    db: Session = Depends(get_db),
    status: str | None = None,
    document_type: str | None = None,
    category_id: int | None = None,
    file_type: str | None = None,
    q: str = "",
    date_from: str = "",
    date_to: str = "",
    field_name: str | None = None,
    field_value: str | None = None,
    fmt: str = "csv",
):
    """按筛选条件导出文档及配置字段明细表（支持 csv / xlsx）。"""
    from backend.services import field_defs, quantities

    query, _, _, _ = _build_doc_query(
        db, status=status, document_type=document_type, category_id=category_id,
        file_type=file_type, q=q, date_from=date_from, date_to=date_to,
        field_name=field_name, field_value=field_value,
    )
    cats = {c.id: c.path for c in db.query(Category).all()}
    defs = field_defs.effective_definitions(db, document_type or "")
    field_cols: list[str] = [d["name"] for d in defs]
    ids = query.with_entities(Document.id).subquery()
    extra_fields = (db.query(DocumentField.name).filter(DocumentField.document_id.in_(select(ids.c.id)))
                    .distinct().order_by(DocumentField.name).all())
    for (name,) in extra_fields:
        if name not in field_cols:
            field_cols.append(name)

    headers = ["ID", "文件名", "单据类型", "状态", "归档分类", *field_cols, "折算数量", "折算单位"]
    def table_row(d: Document) -> list[str]:
        fmap = {f.name: f.value for f in d.fields}
        cat_id = d.archived_category_id or d.suggested_category_id
        norm = None
        if fmap.get("数量"):
            norm = quantities.normalized(fmap["数量"], fmap.get("数量单位", ""))
        return [
            str(d.id),
            d.current_filename or d.original_filename,
            d.document_type,
            d.status,
            cats.get(cat_id, "") if cat_id else "",
            *[fmap.get(col, "") for col in field_cols],
            quantities.format_number(norm[0]) if norm else "",
            norm[1] if norm else "",
        ]

    from sqlalchemy.orm import selectinload

    rows = query.options(selectinload(Document.fields)).order_by(Document.id.desc()).limit(5000).yield_per(100)

    if fmt == "xlsx":
        from openpyxl import Workbook

        wb = Workbook(write_only=True)
        ws = wb.create_sheet()
        ws.title = "文档字段明细"
        append_text_safe(ws, headers)
        for d in rows:
            append_text_safe(ws, table_row(d))
        fd, name = tempfile.mkstemp(prefix="documents-fields-", suffix=".xlsx", dir=settings.temp_dir)
        os.close(fd)
        export_path = Path(name)
        wb.save(export_path)

        def xlsx_stream():
            try:
                with export_path.open("rb") as f:
                    while chunk := f.read(CHUNK):
                        yield chunk
            finally:
                export_path.unlink(missing_ok=True)

        return StreamingResponse(
            xlsx_stream(),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": "attachment; filename=\"documents_fields.xlsx\""},
        )

    def csv_stream():
        yield "\ufeff".encode("utf-8")
        for row in [headers]:
            buffer = io.StringIO(newline="")
            csv.writer(buffer).writerow(csv_safe_row(row))
            yield buffer.getvalue().encode("utf-8")
        for d in rows:
            buffer = io.StringIO(newline="")
            csv.writer(buffer).writerow(csv_safe_row(table_row(d)))
            yield buffer.getvalue().encode("utf-8")
    return StreamingResponse(
        csv_stream(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename=\"documents_fields.csv\""},
    )


@router.get("/relocate/status")
def relocate_status(db: Session = Depends(get_db)):
    """磁盘上找不到文件的文档清单（重定位前的体检）。"""
    from backend.services import relocate as relocate_service

    docs = relocate_service.missing_documents(db)
    return {"missing_count": len(docs), "missing": [
        {"id": d.id, "original_filename": d.original_filename, "current_filename": d.current_filename,
         "current_path": d.current_path, "status": d.status} for d in docs[:200]]}


@router.post("/relocate")
def relocate_documents(req: RelocateRequest, db: Session = Depends(get_db)):
    """按文件名 + 大小（可选内容哈希）找回被挪走/改名的文件并更新库内路径。"""
    from backend.services import relocate as relocate_service

    roots = [r for r in (req.search_roots or []) if r and r.strip()]
    for r in roots:
        if not Path(r).is_dir():
            raise HTTPException(400, f"扫描目录不存在：{r}")
    return relocate_service.relocate(db, roots=roots or None, by_hash=req.by_hash, dry_run=req.dry_run)


@router.get("/{doc_id}")
def get_document(doc_id: int, db: Session = Depends(get_db)):
    from backend.services import field_defs, quantities

    doc = db.get(Document, doc_id)
    if not doc:
        raise HTTPException(404, "文档不存在")
    out = _brief(doc)
    out["fields"] = [{"name": f.name, "value": f.value, "source": f.source,
                      "confidence": f.confidence, "evidence": f.evidence or {}} for f in doc.fields]
    out["field_definitions"] = field_defs.effective_definitions(db, doc.document_type)
    fmap = {f.name: (f.value, f.confidence) for f in doc.fields}
    evmap = {f.name: (f.evidence or {}) for f in doc.fields}
    out["field_issues"] = field_defs.validate_fields(
        db, doc.document_type, fmap, target_status="archived", evidences=evmap,
    )
    qty_val = fmap.get("数量", ("", 0))[0]
    qty_unit = fmap.get("数量单位", ("", 0))[0]
    if qty_val:
        norm = quantities.normalized(qty_val, qty_unit)
        if norm is not None:
            out["normalized_quantity"] = {"value": quantities.format_number(norm[0]), "unit": norm[1]}
    text_row = db.get(DocumentText, doc_id)
    body = text_row.text if text_row else ""
    out["text_preview"] = body[:4000]
    out["text_length"] = len(body)
    out["confidence_detail"] = doc.confidence_detail
    out["path"] = doc.current_path or doc.original_path
    out["operations"] = [
        {"id": r.id, "op": r.op, "detail": operation_detail(r), "result": r.result,
         "created_at": r.created_at.isoformat(timespec="seconds"), "undone": bool(r.undone_at)}
        for r in db.query(OperationLog).filter(OperationLog.document_id == doc_id)
        .order_by(OperationLog.id.desc()).limit(30).all()
    ]
    if doc.suggested_category_id:
        cat = db.get(Category, doc.suggested_category_id)
        out["suggested_category_path"] = cat.path if cat else ""
    out["naming"] = _naming_info(db, doc)
    from backend.services.duplicates import relations

    out["related_documents"] = relations(db, doc)
    return out


def _naming_info(db: Session, doc: Document) -> dict:
    """当前模板会取什么名字、每一段为什么是空的——让用户改名之前先看见结果。"""
    from backend.services import field_defs, naming as naming_service

    fields_map = {f.name: (f.value, f.confidence) for f in doc.fields}
    aliases = field_defs.alias_map(db, doc.document_type)
    cat_id = doc.archived_category_id or doc.suggested_category_id
    cat = db.get(Category, cat_id) if cat_id else None
    cat_path = cat.path if cat else ""
    ext = Path(doc.current_path or doc.original_path or "").suffix
    original = Path(doc.original_filename or "").stem
    choice = naming_service.resolve_choice(db, doc.document_type)
    return {"pattern": choice.pattern, "source": choice.source,
            "preview": naming_service.render_name(choice.pattern, fields_map, ext,
                                                  doc.document_type, cat_path, original=original, aliases=aliases),
            "explain": naming_service.explain(choice.pattern, fields_map, doc.document_type,
                                              cat_path, original=original, aliases=aliases)}


@router.get("/{doc_id}/preview")
def preview_document(doc_id: int, db: Session = Depends(get_db)):
    """兼容旧路径：预览逻辑已统一到 /api/preview（services/preview.py 负责渲染与守卫）。"""
    from backend.api.preview import preview_meta

    return preview_meta(doc_id, db)


@router.get("/{doc_id}/file")
def get_document_file(doc_id: int, db: Session = Depends(get_db), inline: bool = False):
    doc = db.get(Document, doc_id)
    if not doc:
        raise HTTPException(404, "文档不存在")
    from backend.api.preview import _media_type
    from backend.services import preview as pv
    from backend.services.preview import PreviewError

    try:
        p = pv.resolve_path(doc.current_path or doc.original_path, db)
    except PreviewError as exc:
        raise HTTPException(404, str(exc)) from exc
    disp = "inline" if inline else "attachment"
    return FileResponse(fs_path(p), filename=doc.current_filename or p.name, content_disposition_type=disp,
                        media_type=_media_type(doc, p))


def _editable(db: Session, doc_id: int) -> Document:
    doc = db.get(Document, doc_id)
    if not doc:
        raise HTTPException(404, "文档不存在")
    if doc.status == STATUS_RECYCLED:
        raise HTTPException(400, "文档在回收站中，请先恢复")
    if doc.status == STATUS_PROCESSING:
        raise HTTPException(409, "文档正在识别中")
    return doc


@router.patch("/{doc_id}")
def patch_document(doc_id: int, req: DocumentPatchRequest, db: Session = Depends(get_db)):
    doc = _editable(db, doc_id)
    old_type = doc.document_type or ""
    old_cat = doc.suggested_category_id
    if req.document_type is not None:
        doc.document_type = req.document_type
    if req.title is not None:
        doc.title = req.title[:500]
    cat_changed = False
    if req.suggested_category_id is not None:
        cat_changed = (old_cat != req.suggested_category_id)
        doc.suggested_category_id = req.suggested_category_id
        from backend.services.learning import record_correction

        record_correction(db, doc, old_cat, req.suggested_category_id)
    if req.document_type is not None and req.document_type != old_type and not cat_changed:
        from backend.models import LearnCorrection
        from backend.services.learning import _keyword_hint

        db.add(LearnCorrection(
            document_id=doc.id, from_category_id=old_cat,
            to_category_id=doc.suggested_category_id,
            document_type=req.document_type,
            keyword_hint=_keyword_hint(db, doc),
        ))
    fields_changed = False
    for name, value in (req.fields or {}).items():
        f = db.query(DocumentField).filter(DocumentField.document_id == doc_id,
                                           DocumentField.name == name).first()
        if f and f.value == value[:500]:
            continue
        fields_changed = True
        if f:
            f.value = value[:500]
            f.source = "manual"
            f.confidence = 1.0
            f.evidence = {}   # 值已被人工改写，原来的出处不再对应这个值
        else:
            db.add(DocumentField(document_id=doc_id, name=name[:80], value=value[:500],
                                 source="manual", confidence=1.0))
    if req.filename:
        pipeline.rename(db, doc, req.filename)
    if fields_changed or req.document_type is not None or req.suggested_category_id is not None:
        from backend.services.recognition_metrics import record_confirmation

        record_confirmation(db, doc)
    db.commit()
    if fields_changed or req.document_type is not None or req.suggested_category_id is not None:
        if fields_changed and not req.filename:
            # 改对了合同号/日期，归档名要跟着重算，否则文件名留着错的旧值
            pipeline.rerender_name(db, doc)
        try:
            from backend.services import bundles as bundle_service

            bundle_service.attach_document(db, doc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("修正后重新入包失败 doc=%s: %s", doc_id, exc)
    logger.info("修正文档 #%s", doc_id)
    return get_document(doc_id, db)


@router.post("/{doc_id}/rename")
def rename_document(doc_id: int, req: RenameRequest, db: Session = Depends(get_db)):
    doc = _editable(db, doc_id)
    new_name = pipeline.rename(db, doc, req.filename)
    return {"ok": True, "filename": new_name, "path": doc.current_path}


@router.post("/{doc_id}/reprocess")
def reprocess_document(doc_id: int, db: Session = Depends(get_db)):
    doc = _editable(db, doc_id)
    p = Path(doc.current_path or doc.original_path)
    if not p.is_file():
        raise HTTPException(400, "磁盘文件不存在，无法重新识别")
    job = pipeline.start_files_job(db, [p], kind="reprocess", source=f"doc:{doc_id}",
                                   document_ids=[doc_id])
    return {"ok": True, "job_id": job.id}


@router.delete("/{doc_id}")
def delete_document(doc_id: int, db: Session = Depends(get_db)):
    """软删除 → 回收站（绝不物理删除）。"""
    doc = db.get(Document, doc_id)
    if not doc:
        raise HTTPException(404, "文档不存在")
    from backend.models import STATUS_RECYCLED

    if doc.status == STATUS_RECYCLED:
        raise HTTPException(400, "已在回收站")
    from backend.services.recycle import RecycleError

    try:
        item = to_recycle(db, doc, reason="手动删除")
    except RecycleError as e:
        raise HTTPException(400, str(e)) from e
    return {"ok": True, "recycle_id": item.id, "file_missing": not item.recycled_path,
            "expires_at": item.expires_at.isoformat(timespec="seconds") if item.expires_at else None}


@router.post("/batch-reprocess")
def batch_reprocess(req: BatchIds, db: Session = Depends(get_db)):
    """批量重新识别：过滤可编辑且磁盘存在者，合并成一个后台任务（上限 200 份）。"""
    ids = list(dict.fromkeys(req.ids or []))
    if not ids:
        raise HTTPException(400, "未选择文档")
    if len(ids) > 200:
        raise HTTPException(400, f"一次最多重新识别 200 份文档（当前 {len(ids)} 份），请分批操作")
    paths: list[Path] = []
    doc_ids: list[int] = []
    skipped: list[dict] = []
    for doc_id in ids:
        doc = db.get(Document, doc_id)
        if not doc:
            skipped.append({"id": doc_id, "reason": "文档不存在"})
            continue
        if doc.status == STATUS_RECYCLED:
            skipped.append({"id": doc_id, "reason": "文档在回收站中"})
            continue
        if doc.status == STATUS_PROCESSING:
            skipped.append({"id": doc_id, "reason": "文档正在识别中"})
            continue
        p = Path(doc.current_path or doc.original_path)
        if not p.is_file():
            skipped.append({"id": doc_id, "reason": "磁盘文件不存在"})
            continue
        paths.append(p)
        doc_ids.append(doc_id)
    if not paths:
        raise HTTPException(400, "所选文档都不可重新识别（在回收站 / 识别中 / 文件缺失）")
    job = pipeline.start_files_job(db, paths, kind="reprocess", source="batch", document_ids=doc_ids)
    return {"ok": True, "job_id": job.id, "count": len(paths), "skipped": skipped}


@router.post("/batch-undo")
def batch_undo(req: BatchIds, db: Session = Depends(get_db)):
    done, errors = [], []
    for doc_id in req.ids:
        doc = db.get(Document, doc_id)
        if not doc:
            errors.append({"id": doc_id, "error": "不存在"})
            continue
        try:
            n = undo_document(db, doc)
            done.append({"id": doc_id, "steps": n})
        except Exception as e:  # noqa: BLE001
            db.rollback()
            errors.append({"id": doc_id, "error": str(e)})
    return {"done": done, "errors": errors}


@router.post("/batch-delete")
def batch_delete(req: BatchDeleteRequest, db: Session = Depends(get_db)):
    from backend.services.recycle import RecycleError, to_recycle as _tr

    done, errors, missing = [], [], []
    for doc_id in req.ids:
        doc = db.get(Document, doc_id)
        if not doc or doc.status == "recycled":
            errors.append({"id": doc_id, "error": "不存在或已在回收站"})
            continue
        try:
            item = _tr(db, doc, reason=req.reason)
            done.append(doc_id)
            if not item.recycled_path:
                missing.append(doc_id)
        except RecycleError as e:
            errors.append({"id": doc_id, "error": str(e)})
    return {"done": done, "errors": errors, "file_missing": missing}


@router.post("/export-zip")
def export_zip(req: ExportZipRequest, db: Session = Depends(get_db)):
    """流式打包到临时文件再下发，避免整包进内存。"""
    import zipfile

    safe_zip = re.sub(r'[^0-9a-zA-Z\u4e00-\u9fff_\-. ]', "_", req.zip_name or "documents")[:60]
    tmp = settings.temp_dir / f"export_{datetime.now().strftime('%Y%m%d%H%M%S')}_{safe_zip}.zip"
    tmp.parent.mkdir(parents=True, exist_ok=True)
    written = 0
    seen_names: set[str] = set()
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zf:
        for doc_id in req.ids:
            doc = db.get(Document, doc_id)
            if not doc:
                continue
            p = Path(doc.current_path or doc.original_path)
            if not p.is_file():
                continue
            arc = doc.current_filename or p.name
            while arc in seen_names:
                arc = f"({written})_{arc}"
            seen_names.add(arc)
            zf.write(p, arc)
            written += 1
    if not written:
        tmp.unlink(missing_ok=True)
        raise HTTPException(404, "没有可导出的文件")

    def _stream():
        try:
            with open(tmp, "rb") as f:
                for chunk in iter(lambda: f.read(CHUNK), b""):
                    yield chunk
        finally:
            tmp.unlink(missing_ok=True)

    from urllib.parse import quote

    headers = {
        "Content-Disposition": (
            f"attachment; filename=\"documents.zip\"; filename*=UTF-8''{quote(f'{safe_zip}.zip')}"
        )
    }
    return StreamingResponse(_stream(), media_type="application/zip", headers=headers)
