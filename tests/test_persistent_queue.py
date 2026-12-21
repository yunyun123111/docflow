from __future__ import annotations

import time
from datetime import datetime, timedelta
from email.message import EmailMessage
from pathlib import Path


def _wait(client, job_id: int, timeout: float = 30) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = client.get(f"/api/processing/jobs/{job_id}").json()
        if job["status"] in ("completed", "cancelled", "failed", "interrupted"):
            return job
        time.sleep(0.1)
    raise AssertionError(f"queue worker timeout: {client.get(f'/api/processing/jobs/{job_id}').text}")


def test_sqlite_queue_pause_resume_priority_and_recognition_metrics(client, db, tmp_path):
    from backend.config import settings
    from backend.models import ProcessingItem, QueueControl, RecognitionRun
    from backend.services.pipeline import pipeline

    settings.ensure_dirs()
    control = db.get(QueueControl, 1)
    control.maintenance_hold = True
    db.commit()
    low_path = tmp_path / "watch-queue.txt"
    high_path = tmp_path / "manual-queue.txt"
    low_path.write_text("目录监控任务合同编号 HT-2026-8101", encoding="utf-8")
    high_path.write_text("手动上传任务合同编号 HT-2026-8102", encoding="utf-8")
    try:
        low = pipeline.start_files_job(db, [low_path], kind="watch", source="watch")
        high = pipeline.start_files_job(db, [high_path], kind="upload", source="upload")
        assert low.priority < high.priority
        assert client.post(f"/api/processing/jobs/{low.id}/pause").status_code == 200
        db.expire_all()
        assert db.query(ProcessingItem).filter_by(job_id=low.id).one().status == "queued"
        assert client.post(f"/api/processing/jobs/{low.id}/resume").status_code == 200
        control = db.get(QueueControl, 1)
        control.maintenance_hold = False
        db.commit()

        assert _wait(client, high.id)["status"] == "completed"
        assert _wait(client, low.id)["status"] == "completed"
        db.expire_all()
        high_item = db.query(ProcessingItem).filter_by(job_id=high.id).one()
        low_item = db.query(ProcessingItem).filter_by(job_id=low.id).one()
        assert high_item.status == low_item.status == "completed"
        assert high_item.claimed_at <= low_item.claimed_at
        assert high_item.attempts == low_item.attempts == 1

        docs = client.get(f"/api/processing/jobs/{high.id}/documents").json()
        assert len(docs) == 1
        doc_id = docs[0]["id"]
        run = db.query(RecognitionRun).filter_by(document_id=doc_id).one()
        assert run.duration_ms >= 0 and run.candidate_values is not None
        assert client.patch(f"/api/documents/{doc_id}", json={"document_type": "人工确认类型"}).status_code == 200
        db.refresh(run)
        assert run.human_confirmed is True
        assert run.corrected is True
        assert "document_type" in run.corrections
        metrics = client.get("/api/memory/metrics").json()
        assert metrics["summary"]["recognition_runs"] >= 2
    finally:
        control = db.get(QueueControl, 1)
        control.maintenance_hold = False
        db.commit()


def test_operation_log_retention_keeps_undo_and_quality_rows(db):
    from backend.models import OperationLog
    from backend.services.database_maintenance import prune_operation_logs

    old = datetime.now() - timedelta(days=200)
    rows = [
        OperationLog(op="import", result="ok", created_at=old),
        OperationLog(op="archive", result="ok", created_at=old),
        OperationLog(op="approve", result="ok", created_at=old),
        OperationLog(op="undo", result="ok", created_at=old),
        OperationLog(op="archive", result="error", created_at=old),
        OperationLog(op="import", result="ok", created_at=datetime.now()),
    ]
    db.add_all(rows)
    db.commit()
    assert prune_operation_logs(db) == 2
    assert db.query(OperationLog).filter(OperationLog.op == "archive", OperationLog.result == "ok").count() == 1
    assert db.query(OperationLog).filter(OperationLog.op == "approve").count() == 1
    assert db.query(OperationLog).filter(OperationLog.op == "undo").count() == 1


def test_email_attachment_is_decoded_in_bounded_chunks(tmp_path, monkeypatch):
    from backend.config import settings
    from backend.services.email_ingest import _write_part_stream

    payload = b"large-attachment-" * 90_000
    message = EmailMessage()
    message.add_attachment(payload, maintype="application", subtype="octet-stream", filename="large.bin")
    part = next(message.iter_attachments())
    target = tmp_path / "large.bin"
    monkeypatch.setattr(settings, "MAX_UPLOAD_MB", 2)
    written, size = _write_part_stream(part, target)
    assert written and size == len(payload)
    assert target.read_bytes() == payload

    monkeypatch.setattr(settings, "MAX_UPLOAD_MB", 1)
    too_large = tmp_path / "too-large.bin"
    written, _ = _write_part_stream(part, too_large)
    assert not written and not too_large.exists() and not too_large.with_name("too-large.bin.part").exists()
