"""对账 API：台账管理 / 对账运行 / 差异处理 / 导出 / 巡检状态。"""
from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import Response
from sqlalchemy.orm import Session

from backend.config import settings
from backend.database import get_db
from backend.models import Category, Ledger, ReconDiff, ReconRun
from backend.schemas import (
    LedgerConfigRequest, LedgerMatchTestRequest, MatchConfirmRequest, ReconRunRequest, ResolveRequest,
    UrgeRequest,
)
from backend.services import reconciliation as svc
from backend.services.pipeline import pipeline
from backend.services.reconciliation import sync_scheduler
from backend.services.uploads import stage_uploads
from backend.utils.fs import safe_filename, unique_filename
from backend.utils.logger import get_logger

router = APIRouter(prefix="/api/reconciliation", tags=["reconciliation"])
logger = get_logger("api.recon")


def _ledger_upload_result(ledger: Ledger, parsed: dict | None, *, duplicate: bool = False,
                          updated: bool = False) -> dict:
    contracts = (parsed or {}).get("contract") or []
    return {
        "id": ledger.id, "name": ledger.name, "rows": len(ledger.rows), "row_count": len(ledger.rows),
        "sheets": (parsed or {}).get("sheets") or ledger.sheet_map or {},
        "detected_contract_rows": len(contracts) if parsed else len(ledger.rows),
        "settlement_rows": len((parsed or {}).get("settlement") or []),
        "payment_rows": len((parsed or {}).get("payment") or []),
        "business_line_rows": sum(1 for r in contracts if r.get("business_line")),
        "feature_rows": sum(1 for r in contracts if r.get("features")),
        "duplicate": duplicate, "updated": updated,
    }


def _get_ledger(db: Session, ledger_id: int) -> Ledger:
    ledger = db.get(Ledger, ledger_id)
    if not ledger:
        raise HTTPException(404, "台账不存在")
    return ledger


@router.post("/ledgers")
async def upload_ledger(name: str = Form(...), file: UploadFile = File(...),
                        db: Session = Depends(get_db)):
    from backend.services.archive import sha256_file

    name = (name or "").strip()
    if not name:
        raise HTTPException(400, "台账名称不能为空")
    if not (file.filename or "").lower().endswith((".xlsx", ".xlsm")):
        raise HTTPException(400, "仅支持 .xlsx 台账")
    target = unique_filename(settings.ledger_root, safe_filename(name, ".xlsx"))
    limit = settings.MAX_UPLOAD_MB * 1024 * 1024
    total = 0
    with open(target, "wb") as out:
        while chunk := await file.read(1 << 20):
            total += len(chunk)
            if total > limit:
                out.close()
                target.unlink(missing_ok=True)
                raise HTTPException(413, f"台账文件过大（上限 {settings.MAX_UPLOAD_MB} MB）")
            out.write(chunk)
    fhash = sha256_file(target)
    existing_by_name = db.query(Ledger).filter(Ledger.name == name).order_by(Ledger.id.desc()).first()
    duplicate = db.query(Ledger).filter(Ledger.file_hash == fhash, Ledger.file_hash != "").first()
    if duplicate is not None and (existing_by_name is None or duplicate.id == existing_by_name.id):
        target.unlink(missing_ok=True)
        return _ledger_upload_result(duplicate, None, duplicate=True)

    # 同名更新：保留 id、沿用已配置的列映射（映射失效则退回自动探测）
    old_path = existing_by_name.path if existing_by_name else ""
    cmap = existing_by_name.column_map if existing_by_name else None
    try:
        parsed = svc.read_ledger_file(target, column_map=cmap)
        used_cmap = cmap
        if cmap and not parsed["contract"]:
            parsed = svc.read_ledger_file(target)
            used_cmap = None
    except Exception as e:  # noqa: BLE001
        target.unlink(missing_ok=True)
        raise HTTPException(400, f"台账解析失败: {e}") from e
    if not parsed["contract"]:
        target.unlink(missing_ok=True)
        raise HTTPException(400, "未识别到合同台账工作表（需含合同编号/金额等表头）")
    ledger = svc.save_ledger(db, name, str(target), parsed, column_map=used_cmap,
                             update_existing_id=existing_by_name.id if existing_by_name else None,
                             file_hash=fhash, original_filename=file.filename or target.name)
    if existing_by_name is not None and old_path and Path(old_path) != target and Path(old_path).is_file():
        try:
            Path(old_path).unlink()
        except OSError:
            pass
    return _ledger_upload_result(ledger, parsed, updated=existing_by_name is not None)


@router.get("/ledgers")
def ledgers(db: Session = Depends(get_db)):
    return [svc.ledger_summary(l) for l in db.query(Ledger).order_by(Ledger.id.desc()).all()]


@router.get("/ledgers/{ledger_id}")
def ledger_detail(ledger_id: int, db: Session = Depends(get_db)):
    return svc.ledger_detail(db, _get_ledger(db, ledger_id))


@router.put("/ledgers/{ledger_id}/config")
def update_ledger_config(ledger_id: int, req: LedgerConfigRequest, db: Session = Depends(get_db)):
    ledger = _get_ledger(db, ledger_id)
    try:
        parsed = svc.update_ledger_config(db, ledger, enabled=req.enabled, name=req.name,
                                          sheet_map=req.sheet_map, column_map=req.column_map)
    except FileNotFoundError as e:
        raise HTTPException(400, str(e)) from e
    except ValueError as e:
        db.rollback()
        raise HTTPException(400, str(e)) from e
    out = _ledger_upload_result(ledger, parsed, updated=True)
    out.update(svc.ledger_summary(ledger))
    out["rows"] = len(ledger.rows)
    out["name"] = ledger.name
    out["column_map"] = ledger.column_map or {}
    out["sheet_map"] = ledger.sheet_map or {}
    return out


@router.post("/ledgers/{ledger_id}/reload")
def reload_ledger(ledger_id: int, db: Session = Depends(get_db)):
    ledger = _get_ledger(db, ledger_id)
    try:
        parsed = svc.reparse_ledger(db, ledger)
    except FileNotFoundError as e:
        raise HTTPException(400, str(e)) from e
    except Exception as e:  # noqa: BLE001
        raise HTTPException(400, f"台账解析失败: {e}") from e
    return _ledger_upload_result(ledger, parsed, updated=True)


@router.post("/ledgers/{ledger_id}/test-match")
def test_match_ledger(ledger_id: int, req: LedgerMatchTestRequest, db: Session = Depends(get_db)):
    ledger = _get_ledger(db, ledger_id)
    return svc.test_match_ledger(db, ledger, contract_no=req.contract_no, customer=req.customer,
                                 amount=req.amount, features=req.features)


@router.delete("/ledgers/{ledger_id}")
def delete_ledger(ledger_id: int, db: Session = Depends(get_db)):
    l = _get_ledger(db, ledger_id)
    try:
        from pathlib import Path

        from backend.services.archive import os_remove

        fp = Path(l.path)
        if fp.is_file():
            os_remove(fp)
    except OSError:
        pass
    db.delete(l)
    db.flush()
    if l.is_current:
        latest = db.query(Ledger).filter(Ledger.enabled.is_(True)).order_by(Ledger.id.desc()).first()
        if latest is not None:
            latest.is_current = True
    db.commit()
    return {"ok": True}


@router.post("/runs")
def run(req: ReconRunRequest, db: Session = Depends(get_db)):
    """source=auto 有台账用台账、没台账自动转档案库自对账。"""
    try:
        r = svc.run_reconciliation(db, req.ledger_id, req.source, req.as_of)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    return {"run_id": r.id, "counts": r.counts, "total_rows": r.total_rows,
            "total_docs": r.total_docs, "source": r.source, "as_of": r.as_of}


@router.get("/runs")
def runs(limit: int = 20, db: Session = Depends(get_db)):
    return [{"id": r.id, "status": r.status, "counts": r.counts, "source": r.source,
             "as_of": r.as_of,
             "total_rows": r.total_rows, "total_docs": r.total_docs,
             "started_at": r.started_at.isoformat(timespec="seconds"),
             "finished_at": r.finished_at.isoformat(timespec="seconds") if r.finished_at else None}
            for r in db.query(ReconRun).order_by(ReconRun.id.desc()).limit(limit).all()]


@router.delete("/runs/{run_id}")
def delete_run(run_id: int, db: Session = Depends(get_db)):
    """删期：测试/无效的对账结果能清掉，diffs 随 cascade 一起消失。"""
    run = db.get(ReconRun, run_id)
    if not run:
        raise HTTPException(404, "运行不存在")
    db.delete(run)
    db.commit()
    return {"ok": True, "id": run_id}


def _diff_out(d: ReconDiff) -> dict:
    return {"id": d.id, "key": d.key, "type": d.diff_type, "label": svc.DIFF_TYPE_LABEL.get(d.diff_type, d.diff_type),
            "severity": d.severity, "contract_no": d.contract_no, "customer": d.customer,
            "document_id": d.document_id, "expected": d.expected, "actual": d.actual,
            "detail": d.detail, "resolved": d.resolved, "resolution_note": d.resolution_note}


@router.get("/runs/{run_id}/diffs")
def diffs(run_id: int, only_open: bool = False, type: str | None = None,
          db: Session = Depends(get_db)):
    if not db.get(ReconRun, run_id):
        raise HTTPException(404, "运行不存在")
    return [_diff_out(d) for d in svc.diffs_query(db, run_id, only_open, type)]


@router.post("/diffs/{diff_id}/resolve")
def resolve(diff_id: int, req: ResolveRequest, db: Session = Depends(get_db)):
    d = db.get(ReconDiff, diff_id)
    if not d:
        raise HTTPException(404, "差异不存在")
    svc.resolve_diff(db, d, req.note)
    run = svc.run_of(db, d)
    return {"ok": True, "counts": run.counts if run else None}


@router.get("/diffs/{diff_id}/evidence")
def evidence(diff_id: int, db: Session = Depends(get_db)):
    """差异的依据：所属业务包 + 已匹配文档 + 仍缺项（缺什么就给什么上传入口）。"""
    d = db.get(ReconDiff, diff_id)
    if not d:
        raise HTTPException(404, "差异不存在")
    return svc.diff_evidence(db, d)


@router.post("/diffs/{diff_id}/upload-doc")
async def upload_doc_for_diff(diff_id: int, files: list[UploadFile] = File(...),
                              db: Session = Depends(get_db)):
    """从差异直接补单据：落盘→整理流水线→（缺件角色作为分类提示）→前端轮询 job→recheck。"""
    d = db.get(ReconDiff, diff_id)
    if not d:
        raise HTTPException(404, "差异不存在")
    if d.resolved:
        raise HTTPException(400, "该差异已关闭")
    saved, rejected = await stage_uploads(files)
    if not saved:
        return {"diff_id": diff_id, "job_id": None, "saved": [], "rejected": rejected,
                "hint_role": ""}
    role = (d.detail or {}).get("required_role") or ""
    if not role and d.diff_type in svc.PAYMENT_DIFF_TYPES:
        role = "银行回单"          # 回款差异的占位类型：让流水线把上传件直接归到财务/银行回单
    hints: dict[str, str] = {}
    if role:
        cat = db.query(Category).filter(Category.name == role).first()
        if cat:
            hints = {str(p): cat.name for p in saved}
    job = pipeline.start_files_job(db, saved, kind="upload", source="recon_gap", hints=hints)
    return {"diff_id": diff_id, "job_id": job.id, "saved": [p.name for p in saved],
            "rejected": rejected, "hint_role": role if hints else "",
            "job": {"id": job.id, "total": job.total}}


@router.post("/diffs/{diff_id}/recheck")
def recheck(diff_id: int, db: Session = Depends(get_db)):
    """补齐后复核：满足就自动关闭并留痕文档 id，不满足返回仍缺什么。"""
    d = db.get(ReconDiff, diff_id)
    if not d:
        raise HTTPException(404, "差异不存在")
    out = svc.recheck_diff(db, d)
    out["evidence"] = svc.diff_evidence(db, d)
    return out


@router.post("/diffs/{diff_id}/confirm-match")
def confirm_match(diff_id: int, req: MatchConfirmRequest, db: Session = Depends(get_db)):
    d = db.get(ReconDiff, diff_id)
    if not d:
        raise HTTPException(404, "差异不存在")
    try:
        return svc.confirm_content_match(db, d, bundle_id=req.bundle_id,
                                        document_ids=req.document_ids,
                                        archive_contract_no=req.archive_contract_no,
                                        note=req.note)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@router.get("/runs/{run_id}/export")
def export(run_id: int, fmt: str = "csv", db: Session = Depends(get_db)):
    if not db.get(ReconRun, run_id):
        raise HTTPException(404, "运行不存在")
    if fmt == "xlsx":
        data = svc.export_diffs_xlsx(db, run_id)
        media = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        fname = f"对账差异_{run_id}.xlsx"
    else:
        data = svc.export_diffs_csv(db, run_id)
        media = "text/csv"
        fname = f"对账差异_{run_id}.csv"
    from urllib.parse import quote

    return Response(content=data, media_type=media,
                    headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(fname)}"})


@router.post("/scheduler")
def scheduler(enabled: bool, db: Session = Depends(get_db)):
    settings.update(recon_enabled=enabled)
    running = sync_scheduler()
    return {"ok": True, "running": running}


@router.get("/scheduler/status")
def scheduler_status(db: Session = Depends(get_db)):
    return {**svc._status, "changes": svc.latest_changes(db)}


@router.post("/scheduler/changes/ack")
def ack_scheduler_changes(db: Session = Depends(get_db)):
    """把最近一期巡检变化标记为已读（前端横幅点「知道了」）。"""
    return svc.ack_changes(db)


@router.get("/archive-ledger")
def get_archive_ledger(db: Session = Depends(get_db)):
    from backend.services import archive_ledger

    return archive_ledger.generate(db)


@router.get("/archive-ledger/export")
def export_archive_ledger(fmt: str = "xlsx", db: Session = Depends(get_db)):
    from backend.services import archive_ledger

    data = archive_ledger.generate(db)
    if fmt == "csv":
        content = archive_ledger.export_csv(data)
        media = "text/csv; charset=utf-8"
        fname = "档案业务台账.csv"
    else:
        content = archive_ledger.export_xlsx(data)
        media = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        fname = "档案业务台账.xlsx"
    return Response(
        content=content,
        media_type=media,
        headers={"Content-Disposition": archive_ledger.content_disposition(fname)},
    )


@router.post("/archive-ledger/save")
def save_archive_ledger(name: str = "档案自动台账", db: Session = Depends(get_db)):
    from backend.services import archive_ledger

    data = archive_ledger.generate(db)
    if not data["summaries"]:
        raise HTTPException(400, "档案库中暂无已归档合同，无法生成台账")
    content = archive_ledger.export_xlsx(data)
    settings.ledger_root.mkdir(parents=True, exist_ok=True)
    target = unique_filename(settings.ledger_root, safe_filename(name, ".xlsx"))
    target.write_bytes(content)
    sheet_map = {
        "业务台账汇总": "contract",
        "合同明细": "ignore",
        "履约明细": "ignore",
        "结算明细": "ignore",
        "开票明细": "ignore",
        "收付明细": "ignore",
        "未知方向收付": "ignore",
    }
    parsed = svc.read_ledger_file(target, sheet_map=sheet_map)
    ledger = svc.save_ledger(db, name, str(target), parsed, sheet_map=sheet_map)
    return {
        "id": ledger.id,
        "name": ledger.name,
        "rows": len(ledger.rows),
        "totals": data["totals"],
    }


# ---------------- 对账附属：视角聚合 / 发票唯一性 / 催办 / 外部明细 ----------------

@router.get("/runs/{run_id}/summary")
def run_summary(run_id: int, group: str = "customer", db: Session = Depends(get_db)):
    if not db.get(ReconRun, run_id):
        raise HTTPException(404, "运行不存在")
    try:
        return svc.recon_summary(db, run_id, group)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@router.get("/invoice-uniqueness")
def invoice_uniqueness(db: Session = Depends(get_db)):
    """已归档发票的发票号跨合同 / 业务包重复检查。"""
    return svc.invoice_uniqueness(db)


@router.post("/urges")
def create_urge(req: UrgeRequest, db: Session = Depends(get_db)):
    if not (req.contract_no or "").strip():
        raise HTTPException(400, "缺少合同编号")
    return svc.add_urge(db, req.contract_no, req.role, req.note)


@router.get("/urge-list")
def urge_list(db: Session = Depends(get_db)):
    return svc.urge_list(db)


@router.post("/external-details/import")
async def import_external_details(file: UploadFile = File(...), column_map: str = Form(""),
                                  db: Session = Depends(get_db)):
    """导入外部明细（xlsx/csv，只读参考，不参与差异判定）。"""
    import json
    import os
    import tempfile

    fname = file.filename or "external.xlsx"
    if not fname.lower().endswith((".xlsx", ".xlsm", ".csv")):
        raise HTTPException(400, "仅支持 .xlsx / .csv 外部明细")
    cmap = None
    if column_map and column_map.strip():
        try:
            cmap = json.loads(column_map)
            if not isinstance(cmap, dict):
                raise ValueError
        except ValueError as e:
            raise HTTPException(400, "column_map 需为 JSON 对象，如 {\"amount\": \"发生额\"}") from e
    limit = settings.MAX_UPLOAD_MB * 1024 * 1024
    suffix = Path(fname).suffix.lower() or ".xlsx"
    settings.temp_dir.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix="ext_", suffix=suffix, dir=str(settings.temp_dir))
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        total = 0
        with open(tmp_path, "wb") as out:
            while chunk := await file.read(1 << 20):
                total += len(chunk)
                if total > limit:
                    raise HTTPException(413, f"外部明细文件过大（上限 {settings.MAX_UPLOAD_MB} MB）")
                out.write(chunk)
        try:
            return svc.import_external_details(db, tmp_path, fname, cmap)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        except Exception as e:  # noqa: BLE001
            raise HTTPException(400, f"外部明细解析失败: {e}") from e
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass


@router.get("/external-details/batches")
def external_detail_batches(db: Session = Depends(get_db)):
    return svc.external_batches(db)


@router.get("/external-details/items")
def external_detail_items(batch_no: str = Query(...), db: Session = Depends(get_db)):
    return svc.external_items(db, batch_no)


@router.delete("/external-details/batches/{batch_no}")
def delete_external_detail_batch(batch_no: str, db: Session = Depends(get_db)):
    return {"ok": True, "deleted": svc.delete_external_batch(db, batch_no)}
