"""合同进度与工作台待办 API。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import Response
from sqlalchemy.orm import Session

from backend.database import get_db
from backend.models import Bundle, Category
from backend.schemas import (
    ContractTermPatchRequest, TodoCloseRequest, TodoRecheckRequest, TodoReopenRequest,
)
from backend.services import archive_ledger, contract_progress as svc
from backend.services.archive import log_operation
from backend.services.pipeline import pipeline
from backend.services.uploads import stage_uploads

router = APIRouter(prefix="/api/workspace", tags=["workspace"])


@router.get("/overview")
def overview(
    q: str = "",
    status: str = "",
    direction: str = "",
    as_of: str = "",
    include_closed: bool = True,
    db: Session = Depends(get_db),
):
    return svc.overview(
        db, q=q, status=status, direction=direction, as_of=as_of, include_closed=include_closed,
    )


@router.get("/contracts/progress")
def list_contracts_progress(
    q: str = "",
    status: str = "",
    direction: str = "",
    as_of: str = "",
    db: Session = Depends(get_db),
):
    data = svc.overview(db, q=q, status=status, direction=direction, as_of=as_of, include_closed=False)
    return {
        "as_of": data["as_of"],
        "summary": data["summary"],
        "items": data["contracts"],
        "note": data["note"],
    }


@router.get("/contracts/export")
def export_contracts_progress(
    fmt: str = "xlsx",
    q: str = "",
    status: str = "",
    direction: str = "",
    as_of: str = "",
    db: Session = Depends(get_db),
):
    data = svc.overview(db, q=q, status=status, direction=direction, as_of=as_of, include_closed=False)
    if fmt == "csv":
        content = svc.export_contracts_csv(data)
        media = "text/csv; charset=utf-8"
        fname = "合同进度台账.csv"
    else:
        content = svc.export_contracts_xlsx(data)
        media = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        fname = "合同进度台账.xlsx"
    return Response(
        content=content,
        media_type=media,
        headers={"Content-Disposition": archive_ledger.content_disposition(fname)},
    )


@router.patch("/bundles/{bundle_id}/term")
def update_bundle_term(bundle_id: int, req: ContractTermPatchRequest, db: Session = Depends(get_db)):
    bundle = db.get(Bundle, bundle_id)
    if not bundle:
        raise HTTPException(404, "业务包不存在")
    bundle.term_days = None if req.term_days == 0 else int(req.term_days)
    log_operation(
        db,
        "bundle_term",
        detail=f"业务包 #{bundle.id}（{bundle.name}）账期设为 {req.term_days} 天",
    )
    db.commit()
    return {"ok": True, "bundle_id": bundle.id, "term_days": bundle.term_days}


@router.post("/todos/recheck")
def recheck_todo(req: TodoRecheckRequest, db: Session = Depends(get_db)):
    keys = list(req.todo_keys or [])
    if req.todo_key:
        keys.append(req.todo_key)
    keys = [k for k in dict.fromkeys(keys) if k]
    if not keys:
        raise HTTPException(400, "缺少 todo_key")
    results = svc.recheck_todos(db, keys, as_of=req.as_of)
    if len(results) == 1:
        return {"ok": True, **results[0], "results": results}
    return {"ok": True, "results": results}


@router.post("/todos/close")
def close_todo(req: TodoCloseRequest, db: Session = Depends(get_db)):
    if not req.todo_key.strip():
        raise HTTPException(400, "缺少 todo_key")
    return svc.close_todo_manual(db, req.todo_key.strip(), note=req.note, as_of=req.as_of)


@router.post("/todos/reopen")
def reopen_todo(req: TodoReopenRequest, db: Session = Depends(get_db)):
    if not req.todo_key.strip():
        raise HTTPException(400, "缺少 todo_key")
    return svc.reopen_todo(db, req.todo_key.strip())


@router.post("/todos/upload")
async def upload_for_todo(
    todo_key: str = Form(""),
    role: str = Form(""),
    files: list[UploadFile] = File(...),
    db: Session = Depends(get_db),
):
    saved, rejected = await stage_uploads(files)
    if not saved:
        return {"todo_key": todo_key, "job_id": None, "saved": [], "rejected": rejected}
    hints: dict[str, str] = {}
    clean_role = (role or "").strip()
    if clean_role:
        cat = db.query(Category).filter(Category.name == clean_role).first()
        if cat:
            hints = {str(p): cat.name for p in saved}
    job = pipeline.start_files_job(db, saved, kind="upload", source="workspace_todo", hints=hints)
    return {
        "todo_key": todo_key,
        "job_id": job.id,
        "saved": [p.name for p in saved],
        "rejected": rejected,
        "hint_role": clean_role if hints else "",
        "job": {"id": job.id, "total": job.total},
    }
