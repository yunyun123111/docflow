"""回收站 API：列表 / 恢复 / 彻底删除（需显式确认）/ 清空。"""
from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from backend.database import get_db
from backend.models import RecycleItem
from backend.schemas import RecycleBatchPurgeRequest, RecycleBatchRequest
from backend.services import recycle as svc
from backend.services.recycle import RecycleError

router = APIRouter(prefix="/api/recycle", tags=["recycle"])


def _out(i: RecycleItem) -> dict:
    from backend.services.parser import get_file_type

    return {"id": i.id, "document_id": i.document_id, "name": i.name, "reason": i.reason,
             "file_type": get_file_type(Path(i.name)) if i.name else "",
             "original_path": i.original_path, "file_missing": svc.item_file_missing(i),
             "prev_status": i.prev_status or "",
             "created_at": i.created_at.isoformat(timespec="seconds"),
             "expires_at": i.expires_at.isoformat(timespec="seconds") if i.expires_at else None}


@router.get("")
def listing(db: Session = Depends(get_db)):
    return [_out(i) for i in db.query(RecycleItem).order_by(RecycleItem.id.desc()).all()]


@router.post("/batch-restore")
def batch_restore(req: RecycleBatchRequest, db: Session = Depends(get_db)):
    """批量恢复：逐条复用单条 restore 逻辑，失败项不阻断其他项。"""
    done: list[int] = []
    errors: list[dict] = []
    for item_id in dict.fromkeys(req.item_ids or []):
        item = db.get(RecycleItem, item_id)
        if not item:
            errors.append({"id": item_id, "error": "回收项不存在"})
            continue
        try:
            svc.restore(db, item)
            done.append(item_id)
        except RecycleError as e:
            db.rollback()
            errors.append({"id": item_id, "error": str(e)})
        except Exception as e:  # noqa: BLE001
            db.rollback()
            errors.append({"id": item_id, "error": str(e)[:160]})
    return {"done": done, "errors": errors}


@router.post("/batch-purge")
def batch_purge(req: RecycleBatchPurgeRequest, db: Session = Depends(get_db)):
    """批量彻底删除：必须显式 confirm=true；逐条执行并汇报失败原因。"""
    if not req.confirm:
        raise HTTPException(400, "批量彻底删除需要 confirm=true")
    done: list[int] = []
    errors: list[dict] = []
    for item_id in dict.fromkeys(req.item_ids or []):
        item = db.get(RecycleItem, item_id)
        if not item:
            errors.append({"id": item_id, "error": "回收项不存在"})
            continue
        try:
            svc.purge(db, item)
            done.append(item_id)
        except RecycleError as e:
            db.rollback()
            errors.append({"id": item_id, "error": str(e)})
        except Exception as e:  # noqa: BLE001
            db.rollback()
            errors.append({"id": item_id, "error": str(e)[:160]})
    return {"done": done, "errors": errors}


@router.post("/{item_id}/restore")
def restore(item_id: int, db: Session = Depends(get_db)):
    item = db.get(RecycleItem, item_id)
    if not item:
        raise HTTPException(404, "回收项不存在")
    try:
        doc = svc.restore(db, item)
    except RecycleError as e:
        raise HTTPException(400, str(e)) from e
    return {"ok": True, "document_id": doc.id if doc else None}


@router.post("/{item_id}/purge")
def purge(item_id: int, confirm: bool = False, db: Session = Depends(get_db)):
    if not confirm:
        raise HTTPException(400, "彻底删除需要 confirm=true")
    item = db.get(RecycleItem, item_id)
    if not item:
        raise HTTPException(404, "回收项不存在")
    try:
        svc.purge(db, item)
    except RecycleError as e:
        raise HTTPException(409, str(e)) from e
    return {"ok": True}


@router.post("/empty")
def empty(confirm: bool = False, db: Session = Depends(get_db)):
    if not confirm:
        raise HTTPException(400, "清空回收站需要 confirm=true")
    n = 0
    errors = []
    for item in db.query(RecycleItem).all():
        try:
            svc.purge(db, item)
            n += 1
        except Exception as exc:  # noqa: BLE001
            errors.append({"id": item.id, "error": str(exc)})
            db.rollback()
    return {"purged": n, "errors": errors}
