"""备份与换机恢复 API：盘点、打包、预检、恢复。"""
from __future__ import annotations

import json
import secrets

from fastapi import APIRouter, Body, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from backend.config import settings
from backend.database import get_db
from backend.schemas import BackupCreateRequest, BackupInspectRequest, BackupRestoreRequest
from backend.services import backup as svc
from backend.services.backup import BackupError
from backend.utils.fs import safe_filename

router = APIRouter(prefix="/api/backup", tags=["backup"])


@router.get("/inventory")
def inventory(db: Session = Depends(get_db)):
    return svc.get_inventory(db)


@router.get("/list")
def listing():
    return svc.list_backups()


@router.post("/create")
def create(req: BackupCreateRequest):
    try:
        return svc.create_backup(include_documents=req.include_documents)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(500, f"备份失败: {e}") from e


@router.get("/download/{filename}")
def download(filename: str):
    try:
        path = svc.get_backup_path(filename)
    except BackupError as e:
        raise HTTPException(400, str(e)) from e
    return FileResponse(str(path), filename=path.name, media_type="application/zip")


@router.delete("/{filename}")
def remove(filename: str):
    try:
        svc.delete_backup(filename)
    except BackupError as e:
        raise HTTPException(400, str(e)) from e
    return {"ok": True}


def _parse_roots(raw: str | None) -> dict[str, str] | None:
    if not raw or not raw.strip():
        return None
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise HTTPException(400, f"目标目录参数格式错误: {exc}") from exc
    if not isinstance(data, dict):
        raise HTTPException(400, "目标目录参数必须是对象")
    return {str(k): str(v) for k, v in data.items() if v is not None}


async def _stage_upload_zip(file: UploadFile):
    if not (file.filename or "").lower().endswith(".zip"):
        raise HTTPException(400, "请上传 .zip 备份包")
    safe_name = safe_filename(f"restore_{secrets.token_hex(4)}_{file.filename or 'backup'}", ".zip")
    tmp = settings.temp_dir / safe_name
    settings.temp_dir.mkdir(parents=True, exist_ok=True)
    limit = settings.MAX_UPLOAD_MB * 1024 * 1024
    size = 0
    with open(tmp, "wb") as out:
        while chunk := await file.read(1 << 20):
            size += len(chunk)
            if size > limit:
                tmp.unlink(missing_ok=True)
                raise HTTPException(413, "备份包过大")
            out.write(chunk)
    return tmp


@router.post("/inspect/{filename}")
def inspect_existing(filename: str, req: BackupInspectRequest | None = Body(default=None)):
    try:
        path = svc.get_backup_path(filename)
        r = req or BackupInspectRequest()
        return svc.inspect_backup(path, include_documents=r.include_documents, target_roots=r.target_roots)
    except BackupError as e:
        raise HTTPException(400, str(e)) from e
    except Exception as e:  # noqa: BLE001
        raise HTTPException(500, f"校验失败: {e}") from e


@router.post("/inspect")
async def inspect_upload(
    file: UploadFile = File(...),
    include_documents: bool = Form(True),
    target_roots: str | None = Form(None),
):
    roots = _parse_roots(target_roots)
    tmp = await _stage_upload_zip(file)
    try:
        return svc.inspect_backup(tmp, include_documents=include_documents, target_roots=roots)
    except BackupError as e:
        raise HTTPException(400, str(e)) from e
    except Exception as e:  # noqa: BLE001
        raise HTTPException(500, f"校验失败: {e}") from e
    finally:
        tmp.unlink(missing_ok=True)


@router.post("/restore/{filename}")
def restore_existing(
    filename: str,
    include_documents: bool = False,
    req: BackupRestoreRequest | None = Body(default=None),
):
    """从已有备份文件恢复（默认只恢复库与配置；传 body 可启用完整恢复与目录重选）。"""
    try:
        path = svc.get_backup_path(filename)
        if req is not None:
            return svc.restore_backup(
                path,
                include_documents=req.include_documents,
                target_roots=req.target_roots,
                conflict_mode=req.conflict_mode,
            )
        return svc.restore_backup(path, include_documents=include_documents)
    except BackupError as e:
        raise HTTPException(400, str(e)) from e
    except Exception as e:  # noqa: BLE001
        raise HTTPException(500, f"恢复失败: {e}") from e


@router.post("/restore")
async def restore(
    file: UploadFile = File(...),
    include_documents: bool = Form(True),
    target_roots: str | None = Form(None),
    conflict_mode: str = Form("overwrite"),
    db: Session = Depends(get_db),
):
    """上传备份 zip 恢复；成员路径、摘要、空间和冲突全部经过预检，失败自动回滚。"""
    roots = _parse_roots(target_roots)
    tmp = await _stage_upload_zip(file)
    try:
        result = svc.restore_backup(
            tmp,
            include_documents=include_documents,
            target_roots=roots,
            conflict_mode=conflict_mode,
        )
    except BackupError as e:
        raise HTTPException(400, str(e)) from e
    except Exception as e:  # noqa: BLE001
        raise HTTPException(500, f"恢复失败: {e}") from e
    finally:
        tmp.unlink(missing_ok=True)
    return result