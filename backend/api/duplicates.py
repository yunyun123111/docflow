"""人工确认重复件及版本关联，保留原文件和可撤回的处理记录。"""
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from backend.database import get_db
from backend.services import duplicates

router = APIRouter(prefix="/api/duplicates", tags=["duplicates"])


class PrimaryRequest(BaseModel):
    primary_id: int
    hashes: dict[int, str]
    kind: str = "exact"


@router.get("")
def scan(db: Session = Depends(get_db)):
    return duplicates.scan(db)


@router.post("/primary")
def primary(req: PrimaryRequest, db: Session = Depends(get_db)):
    try:
        return duplicates.choose_primary(db, req.primary_id, req.hashes, req.kind)
    except duplicates.DuplicateError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/undo/{operation_id}")
def undo(operation_id: int, db: Session = Depends(get_db)):
    try:
        return duplicates.undo(db, operation_id)
    except (duplicates.DuplicateError, OSError) as exc:
        raise HTTPException(409, str(exc)) from exc
