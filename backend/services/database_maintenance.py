"""SQLite 容量检查、受控 VACUUM 和非审计日志保留。"""
from __future__ import annotations

import time
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import text

from backend.config import settings
from backend.database import SessionLocal, engine
from backend.models import OperationLog, ProcessingItem, QueueControl

# 这些流水用于撤销、人工确认质量统计或后续审计，永久保留。
PROTECTED_OPERATIONS = (
    "rename", "archive", "move", "approve", "undo", "duplicate_primary",
)


def database_path() -> Path | None:
    if engine.dialect.name != "sqlite" or not engine.url.database:
        return None
    return Path(engine.url.database).expanduser().resolve()


def capacity() -> dict:
    path = database_path()
    page_count = free_pages = page_size = 0
    try:
        with engine.connect() as conn:
            page_count = int(conn.execute(text("PRAGMA page_count")).scalar() or 0)
            free_pages = int(conn.execute(text("PRAGMA freelist_count")).scalar() or 0)
            page_size = int(conn.execute(text("PRAGMA page_size")).scalar() or 0)
    except Exception:  # noqa: BLE001
        pass
    main_size = path.stat().st_size if path and path.is_file() else 0
    wal_path = Path(str(path) + "-wal") if path else None
    wal_size = wal_path.stat().st_size if wal_path and wal_path.is_file() else 0
    total_pages = page_count * page_size
    return {
        "path": str(path) if path else "",
        "database_bytes": main_size,
        "wal_bytes": wal_size,
        "page_count": page_count,
        "page_size": page_size,
        "freelist_pages": free_pages,
        "fragmentation_ratio": round(free_pages / page_count, 4) if page_count else 0.0,
        "logical_bytes": total_pages,
    }


def vacuum(timeout: float = 60.0) -> dict:
    """拦住新领取，等待当前文件完成后独占运行 VACUUM 和索引优化。"""
    if engine.dialect.name != "sqlite":
        return {"ok": False, "detail": "仅 SQLite 支持本地 VACUUM"}
    with SessionLocal() as db:
        control = db.get(QueueControl, 1)
        if not control:
            control = QueueControl(id=1, maintenance_hold=True)
            db.add(control)
        else:
            control.maintenance_hold = True
        db.commit()
    deadline = time.monotonic() + max(1.0, timeout)
    try:
        while time.monotonic() < deadline:
            with SessionLocal() as db:
                busy = db.query(ProcessingItem.id).filter_by(status="processing").first()
            if not busy:
                break
            time.sleep(0.2)
        else:
            return {"ok": False, "busy": True, "detail": "当前文件仍在处理中；已恢复队列领取，可稍后重试"}

        raw = engine.raw_connection()
        try:
            raw.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            raw.isolation_level = None
            raw.execute("VACUUM")
            raw.execute("PRAGMA optimize")
            try:
                raw.execute("INSERT INTO documents_fts(documents_fts) VALUES('optimize')")
            except Exception:  # noqa: BLE001
                pass
        finally:
            raw.close()
        return {"ok": True, "detail": "数据库已完成 VACUUM、SQLite 索引优化和 FTS 优化",
                "capacity": capacity()}
    finally:
        with SessionLocal() as db:
            control = db.get(QueueControl, 1)
            if control:
                control.maintenance_hold = False
                db.commit()


def prune_operation_logs(db, days: int | None = None) -> int:
    """清理过期失败流水和未知内部流水；可撤销及质量统计使用的流水永久保留。"""
    retention = int(settings.OPERATION_LOG_RETENTION_DAYS if days is None else days)
    if retention <= 0:
        return 0
    cutoff = datetime.now() - timedelta(days=retention)
    removed = (db.query(OperationLog).filter(
        OperationLog.created_at < cutoff, OperationLog.undone_at.is_(None),
        ((OperationLog.result == "error") | OperationLog.op.notin_(PROTECTED_OPERATIONS)),
    ).delete(synchronize_session=False))
    db.commit()
    return int(removed or 0)
