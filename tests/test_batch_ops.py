"""T10 批量操作：回收站批量恢复 / 批量彻底删除 + 文档批量重新识别。"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace


def _real_doc(db, name: str, status: str = "archived"):
    from backend.config import settings
    from backend.models import Document

    p = settings.document_root / "batchops" / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("批量操作测试内容 " + name, encoding="utf-8")
    d = Document(original_filename=name, current_filename=name, original_path=str(p),
                 current_path=str(p), file_type="txt", file_size=p.stat().st_size,
                 document_type="合同", status=status, confidence=0.9)
    db.add(d)
    db.commit()
    return d


def _ghost_doc(db, name: str = "幽灵.pdf"):
    from backend.models import Document

    gone = Path(str(Path.home() / "docflow_batch_ops_not_exist" / name))
    d = Document(original_filename=name, current_filename=name, original_path=str(gone),
                 current_path=str(gone), file_type="pdf", file_size=12,
                 document_type="合同", status="pending", confidence=0.5)
    db.add(d)
    db.commit()
    return d


def test_batch_restore_restores_all_selected(client, db):
    from backend.models import Document

    d1 = _real_doc(db, "批量恢复1.txt")
    d2 = _real_doc(db, "批量恢复2.txt")
    r1 = client.delete(f"/api/documents/{d1.id}").json()["recycle_id"]
    r2 = client.delete(f"/api/documents/{d2.id}").json()["recycle_id"]

    r = client.post("/api/recycle/batch-restore", json={"item_ids": [r1, r2]})
    assert r.status_code == 200, r.text
    body = r.json()
    assert sorted(body["done"]) == sorted([r1, r2])
    assert body["errors"] == []
    db.expire_all()
    for doc_id in (d1.id, d2.id):
        doc = db.get(Document, doc_id)
        assert doc.status == "archived"
        assert Path(doc.current_path).is_file()
    assert client.get("/api/recycle").json() == []


def test_batch_restore_reports_partial_errors(client, db):
    d_ok = _real_doc(db, "可恢复.txt")
    r_ok = client.delete(f"/api/documents/{d_ok.id}").json()["recycle_id"]
    ghost = _ghost_doc(db)
    r_ghost = client.delete(f"/api/documents/{ghost.id}").json()["recycle_id"]

    r = client.post("/api/recycle/batch-restore", json={"item_ids": [r_ok, r_ghost, 999999]})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["done"] == [r_ok]
    err_ids = {e["id"] for e in body["errors"]}
    assert err_ids == {r_ghost, 999999}
    assert any("没有可恢复" in e["error"] for e in body["errors"])


def test_batch_purge_requires_confirm(client, db):
    d = _ghost_doc(db, "需确认.pdf")
    rid = client.delete(f"/api/documents/{d.id}").json()["recycle_id"]
    r = client.post("/api/recycle/batch-purge", json={"item_ids": [rid]})
    assert r.status_code == 400
    assert "confirm" in r.json()["detail"]
    r = client.post("/api/recycle/batch-purge", json={"item_ids": [rid], "confirm": False})
    assert r.status_code == 400
    assert len(client.get("/api/recycle").json()) == 1


def test_batch_purge_deletes_items_and_reports_missing(client, db):
    from backend.models import Document, RecycleItem

    d1 = _ghost_doc(db, "批量删除1.pdf")
    d2 = _ghost_doc(db, "批量删除2.pdf")
    r1 = client.delete(f"/api/documents/{d1.id}").json()["recycle_id"]
    r2 = client.delete(f"/api/documents/{d2.id}").json()["recycle_id"]
    d1_id, d2_id = d1.id, d2.id

    r = client.post("/api/recycle/batch-purge", json={"item_ids": [r1, r2, 888888], "confirm": True})
    assert r.status_code == 200, r.text
    body = r.json()
    assert sorted(body["done"]) == sorted([r1, r2])
    assert [e["id"] for e in body["errors"]] == [888888]
    db.expire_all()
    assert db.get(Document, d1_id) is None and db.get(Document, d2_id) is None
    assert db.query(RecycleItem).filter(RecycleItem.id.in_([r1, r2])).count() == 0


def test_batch_reprocess_creates_one_job_and_skips_invalid(client, db, monkeypatch):
    from backend.services.pipeline import pipeline

    d_ok = _real_doc(db, "可重识别.txt", status="archived")
    ghost = _ghost_doc(db, "缺文件.pdf")
    recycled_doc = _real_doc(db, "回收站中.txt", status="archived")
    client.delete(f"/api/documents/{recycled_doc.id}")
    processing_doc = _real_doc(db, "识别中.txt", status="processing")

    calls = []

    def fake_start(db_, files, kind="upload", source="", hints=None, document_ids=None):
        calls.append({"files": files, "kind": kind, "source": source, "document_ids": document_ids})
        return SimpleNamespace(id=4242)

    monkeypatch.setattr(pipeline, "start_files_job", fake_start)

    ids = [d_ok.id, ghost.id, recycled_doc.id, processing_doc.id, 777777, d_ok.id]
    r = client.post("/api/documents/batch-reprocess", json={"ids": ids})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True and body["job_id"] == 4242 and body["count"] == 1
    assert len(body["skipped"]) == 4
    assert {s["id"] for s in body["skipped"]} == {ghost.id, recycled_doc.id, processing_doc.id, 777777}
    assert len(calls) == 1
    assert calls[0]["kind"] == "reprocess"
    assert calls[0]["document_ids"] == [d_ok.id]
    assert len(calls[0]["files"]) == 1


def test_batch_reprocess_rejects_empty_and_over_limit(client, db):
    r = client.post("/api/documents/batch-reprocess", json={"ids": []})
    assert r.status_code == 400
    r = client.post("/api/documents/batch-reprocess", json={"ids": list(range(1, 202))})
    assert r.status_code == 400
    assert "200" in r.json()["detail"]


def test_batch_reprocess_all_invalid_returns_400(client, db, monkeypatch):
    from backend.services.pipeline import pipeline

    called = []
    monkeypatch.setattr(pipeline, "start_files_job", lambda *a, **k: called.append(1))
    ghost = _ghost_doc(db, "全失效.pdf")
    r = client.post("/api/documents/batch-reprocess", json={"ids": [ghost.id, 666666]})
    assert r.status_code == 400
    assert "都不可重新识别" in r.json()["detail"]
    assert called == []