"""文件重定位测试：挪走 / 改名后的文件按文件名+大小（可选哈希）找回。"""
from __future__ import annotations

import hashlib
import shutil
from pathlib import Path

from backend.config import settings
from backend.models import Document, OperationLog, STATUS_ARCHIVED, STATUS_RECYCLED
from backend.services import relocate as svc
from backend.services.selfcheck import repair


def _make_doc(db, name: str, content: bytes = b"contract-content", status: str = STATUS_ARCHIVED,
              subdir: str = "合同/2026/01") -> tuple[Document, Path]:
    p = settings.document_root / subdir / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(content)
    doc = Document(
        original_filename=name, current_filename=name, original_path=str(p), current_path=str(p),
        file_size=len(content), sha256=hashlib.sha256(content).hexdigest(), status=status,
    )
    db.add(doc)
    db.commit()
    db.refresh(doc)
    return doc, p


def test_missing_documents_and_moved_into_subdir_relinked(db):
    doc, p = _make_doc(db, "a.pdf")
    assert svc.missing_documents(db) == []
    target = settings.document_root / "合同" / "2026" / "02" / "a.pdf"
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(p), str(target))
    assert [d.id for d in svc.missing_documents(db)] == [doc.id]

    out = svc.relocate(db)
    assert out["checked"] == 1 and out["relinked"] == 1
    assert out["items"][0]["method"] == "name"
    db.refresh(doc)
    assert doc.current_path == str(target)
    log = db.query(OperationLog).filter(OperationLog.op == "relocate", OperationLog.document_id == doc.id).first()
    assert log is not None and log.new_path == str(target) and "重新关联" in log.detail


def test_renamed_file_found_by_hash(db):
    doc, p = _make_doc(db, "b.pdf", b"unique-payload-b")
    target = settings.document_root / "合同" / "2026" / "01" / "完全改名.pdf"
    p.rename(target)
    out = svc.relocate(db)
    assert out["relinked"] == 0 and out["unresolved"] == 1
    db.refresh(doc)
    assert doc.current_path != str(target)

    out2 = svc.relocate(db, by_hash=True)
    assert out2["relinked"] == 1 and out2["items"][0]["method"] == "sha256"
    db.refresh(doc)
    assert doc.current_path == str(target)
    assert doc.current_filename == "完全改名.pdf"


def test_same_name_different_size_not_claimed_ambiguous(db):
    doc, p = _make_doc(db, "c.pdf", b"12345")
    p.unlink()
    other = settings.document_root / "其他" / "c.pdf"
    other.parent.mkdir(parents=True, exist_ok=True)
    other.write_bytes(b"1234567890-other")
    out = svc.relocate(db)
    assert out["relinked"] == 0 and out["ambiguous"] == 1
    assert out["items"][0]["candidates"] == [str(other)]
    db.refresh(doc)
    assert doc.current_path != str(other)


def test_same_name_same_size_different_content_not_claimed_with_hash(db):
    doc, p = _make_doc(db, "d.pdf", b"AAAA")
    p.unlink()
    decoy = settings.document_root / "其他" / "d.pdf"
    decoy.parent.mkdir(parents=True, exist_ok=True)
    decoy.write_bytes(b"BBBB")
    out = svc.relocate(db, by_hash=True)
    assert out["relinked"] == 0 and out["ambiguous"] == 1
    db.refresh(doc)
    assert doc.current_path != str(decoy)


def test_same_name_multiple_candidates_ambiguous(db):
    doc, p = _make_doc(db, "e.pdf", b"EEEE")
    p.unlink()
    for sub in ("x", "y"):
        d = settings.document_root / sub / "e.pdf"
        d.parent.mkdir(parents=True, exist_ok=True)
        d.write_bytes(b"EEEE")
    out = svc.relocate(db)
    assert out["relinked"] == 0 and out["ambiguous"] == 1
    assert len(out["items"][0]["candidates"]) == 2


def test_dry_run_does_not_persist(db):
    doc, p = _make_doc(db, "f.pdf")
    target = settings.document_root / "移走" / "f.pdf"
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(p), str(target))
    out = svc.relocate(db, dry_run=True)
    assert out["dry_run"] is True and out["relinked"] == 1
    db.refresh(doc)
    assert doc.current_path == str(p)
    assert db.query(OperationLog).filter(OperationLog.op == "relocate").count() == 0


def test_recycled_doc_ignored(db):
    doc, p = _make_doc(db, "g.pdf", status=STATUS_RECYCLED)
    p.unlink()
    assert svc.missing_documents(db) == []
    out = svc.relocate(db)
    assert out["checked"] == 0 and out["relinked"] == 0


def test_api_status_and_custom_root(client, db, tmp_base):
    doc, p = _make_doc(db, "h.pdf")
    p.unlink()
    r = client.get("/api/documents/relocate/status")
    assert r.status_code == 200
    assert r.json()["missing_count"] == 1
    assert r.json()["missing"][0]["original_filename"] == "h.pdf"

    custom = Path(tmp_base) / "custom_search"
    custom.mkdir(parents=True, exist_ok=True)
    moved = custom / "h.pdf"
    moved.write_bytes(b"contract-content")
    r2 = client.post("/api/documents/relocate", json={"dry_run": True, "search_roots": [str(custom)]})
    assert r2.status_code == 200 and r2.json()["relinked"] == 1
    r3 = client.post("/api/documents/relocate", json={"search_roots": [str(custom)]})
    assert r3.json()["relinked"] == 1
    db.expire_all()
    assert db.get(Document, doc.id).current_path == str(moved)
    # 已经找回后状态清零
    assert client.get("/api/documents/relocate/status").json()["missing_count"] == 0


def test_api_rejects_nonexistent_root(client, db):
    r = client.post("/api/documents/relocate", json={"search_roots": ["Z:/definitely/not/here/xyz"]})
    assert r.status_code == 400


def test_selfcheck_repair_relocate_missing(db, tmp_base):
    doc, p = _make_doc(db, "i.pdf")
    target = settings.document_root / "别处" / "i.pdf"
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(p), str(target))
    out = repair("relocate_missing")
    assert out["ok"] is True and "1" in out["detail"]
    db.expire_all()
    assert db.get(Document, doc.id).current_path == str(target)