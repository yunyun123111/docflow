"""持久 SQLite 队列 worker；由 API 进程以 spawn 子进程方式监管。"""
from __future__ import annotations

import logging
import time
from datetime import datetime
from pathlib import Path

from sqlalchemy import update

from backend.config import settings
from backend.database import SessionLocal
from backend.models import (
    Document, ProcessingItem, ProcessingJob, QueueControl,
    RecognitionRun, STATUS_ARCHIVED, STATUS_DUPLICATE, STATUS_FAILED, STATUS_NEED_REVIEW, STATUS_PENDING, STATUS_PROCESSING,
)

logger = logging.getLogger("queue_worker")
_COUNTER_FOR_STATUS = {
    STATUS_ARCHIVED: "archived",
    STATUS_NEED_REVIEW: "need_review",
    STATUS_DUPLICATE: "duplicate",
    STATUS_FAILED: "failed",
}


def _claim(worker_id: str) -> int | None:
    """用带状态条件的 UPDATE 竞争领取；SQLite 写锁保证多 worker 不会领取同一行。"""
    with SessionLocal() as db:
        control = db.get(QueueControl, 1)
        if control and control.maintenance_hold:
            return None
        candidate = (db.query(ProcessingItem.id)
                     .join(ProcessingJob, ProcessingJob.id == ProcessingItem.job_id)
                     .filter(ProcessingItem.status == "queued", ProcessingJob.status == "running")
                     .order_by(ProcessingJob.priority.desc(), ProcessingItem.created_at, ProcessingItem.id)
                     .first())
        if not candidate:
            return None
        item_id = int(candidate[0])
        changed = db.execute(update(ProcessingItem).where(
            ProcessingItem.id == item_id, ProcessingItem.status == "queued"
        ).values(status="processing", attempts=ProcessingItem.attempts + 1,
                 claimed_at=datetime.now(), worker_id=worker_id, error=""))
        db.commit()
        return item_id if changed.rowcount else None


def _existing_result(db, item: ProcessingItem) -> Document | None:
    if item.document_id:
        return db.get(Document, item.document_id, populate_existing=True)
    return (db.query(Document).filter(
        Document.job_id == item.job_id,
        (Document.original_path == item.file_path) | (Document.current_path == item.file_path),
    ).order_by(Document.id.desc()).first())


def _finish(db, item: ProcessingItem, job: ProcessingJob, status: str, error: str = "") -> None:
    item.status = "failed" if status == STATUS_FAILED else "completed"
    item.error = (error or "")[:500]
    item.ended_at = datetime.now()
    counter = _COUNTER_FOR_STATUS.get(status, "failed")
    db.flush()
    db.execute(update(ProcessingJob).where(ProcessingJob.id == job.id).values(
        processed=ProcessingJob.processed + 1,
        **{counter: getattr(ProcessingJob, counter) + 1},
    ))
    db.refresh(job)
    remaining = db.query(ProcessingItem.id).filter(
        ProcessingItem.job_id == job.id, ProcessingItem.status.in_(("queued", "processing"))
    ).first()
    if not remaining and job.status != "paused":
        job.status = "cancelled" if job.message == "cancel_requested" else "completed"
        job.ended_at = datetime.now()
        if job.message == "cancel_requested":
            job.message = "已取消；当前文件已完成"
    db.commit()


def _process(item_id: int) -> None:
    from backend.services.pipeline import pipeline

    with SessionLocal() as db:
        item = db.get(ProcessingItem, item_id)
        if not item or item.status != "processing":
            return
        job = db.get(ProcessingJob, item.job_id)
        if not job or job.status not in ("running", "paused"):
            item.status = "cancelled"
            item.ended_at = datetime.now()
            db.commit()
            return
        for name, value in (job.settings_snapshot or {}).items():
            if hasattr(settings, name):
                setattr(settings, name, value)
        path = Path(item.file_path)
        existing = _existing_result(db, item)
        if item.attempts > 1 and existing and existing.status in (STATUS_ARCHIVED, STATUS_NEED_REVIEW, STATUS_DUPLICATE):
            _finish(db, item, job, existing.status)
            return
        if existing and existing.status == STATUS_PROCESSING:
            existing.status = STATUS_PENDING
            db.commit()
        if existing and existing.status == STATUS_FAILED and item.attempts <= settings.QUEUE_MAX_RETRIES:
            existing.status = STATUS_PENDING
            existing.error = ""
            db.commit()
        try:
            result = pipeline.process_file(
                db, path, job.id, category_hint=item.category_hint,
                document_id=item.document_id or (existing.id if existing else None), count_job=False,
            )
            if result:
                item.document_id = result.id
                status = result.status
                error = result.error or ""
            else:
                status, error = STATUS_FAILED, "文件不存在、类型不支持或无法登记"
        except Exception as exc:  # noqa: BLE001
            logger.exception("队列项目异常 id=%s: %s", item.id, exc)
            db.rollback()
            item = db.get(ProcessingItem, item_id)
            job = db.get(ProcessingJob, item.job_id) if item else None
            if not item or not job:
                return
            existing = _existing_result(db, item)
            if existing and existing.status == STATUS_PROCESSING:
                existing.status = STATUS_FAILED
                existing.error = str(exc)[:500]
                item.document_id = existing.id
                run = (db.query(RecognitionRun).filter_by(document_id=existing.id, status="running")
                       .order_by(RecognitionRun.id.desc()).first())
                if run:
                    run.status = STATUS_FAILED
                    run.duration_ms = max(0, int((datetime.now() - run.created_at).total_seconds() * 1000))
                    run.ended_at = datetime.now()
            status, error = STATUS_FAILED, str(exc)

        if (status == STATUS_FAILED and item.attempts <= settings.QUEUE_MAX_RETRIES
                and path.is_file() and item.document_id):
            item.status = "queued"
            item.error = (error or "识别失败，将自动重试")[:500]
            item.claimed_at = None
            if existing := db.get(Document, item.document_id):
                if existing.status == STATUS_FAILED:
                    existing.status = STATUS_PENDING
            db.commit()
            return
        _finish(db, item, job, status, error)


def run_worker(stop_event, worker_id: str) -> None:
    """子进程入口。每个进程一次只认领一个文件，退出后父进程会重启它。"""
    logger.info("worker 启动：%s", worker_id)
    # 子进程异常退出后，监管器以同一 worker id 重启；只回收它自己的租约。
    with SessionLocal() as db:
        stale = db.query(ProcessingItem).filter_by(status="processing", worker_id=worker_id).all()
        for item in stale:
            item.status = "queued"
            item.claimed_at = None
        if stale:
            db.commit()
    min_interval = max(0.0, float(settings.QUEUE_MIN_INTERVAL_SECONDS))
    try:
        while not stop_event.is_set():
            item_id = _claim(worker_id)
            if item_id is None:
                stop_event.wait(0.35)
                continue
            _process(item_id)
            if min_interval:
                stop_event.wait(min_interval)
    except BaseException:  # noqa: BLE001
        logger.exception("worker 退出：%s", worker_id)
        raise
    finally:
        logger.info("worker 停止：%s", worker_id)
