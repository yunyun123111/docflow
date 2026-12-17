"""重复件及版本验收，覆盖历史摘要、计账、文件变化与撤回处理。"""
from pathlib import Path

import pytest
from sqlalchemy import text

from backend.config import settings
from backend.models import Document, DocumentField, DocumentText, OperationLog, space_cjk
from backend.services import bundles, duplicates, reconciliation
from backend.services.archive import sha256_file


@pytest.fixture(autouse=True)
def roots(tmp_path, monkeypatch):
    for key in ("INBOX_ROOT", "DOCUMENT_ROOT", "RECYCLE_ROOT"):
        monkeypatch.setattr(settings, key, str(tmp_path / key))
    settings.ensure_dirs()


def add_doc(db, name, body, *, digest=True, status="archived", sealed=False):
    path = settings.document_root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    doc = Document(original_filename=path.name, current_filename=path.name, original_path=str(path),
                   current_path=str(path), status=status, file_type="txt", document_type="发票",
                   sha256=sha256_file(path) if digest else "", has_seal=sealed)
    db.add(doc)
    db.flush()
    db.add_all([DocumentField(document_id=doc.id, name="合同编号", value="XS-2026-777"),
                DocumentField(document_id=doc.id, name="金额", value="1000"),
                DocumentText(document_id=doc.id, text=body, text_spaced=space_cjk(body))])
    db.commit()
    return doc


def test_scan_reads_live_content_and_legacy_records_without_writing(client, db):
    first = add_doc(db, "合同A.txt", "完全相同的合同内容", digest=False)
    second = add_doc(db, "其他名字.txt", "完全相同的合同内容", digest=False)
    different = add_doc(db, "子目录/合同A.txt", "同名但是另一份内容", digest=False)
    data = client.get("/api/duplicates").json()
    assert len(data["exact"]) == 1
    assert {d["id"] for d in data["exact"][0]["items"]} == {first.id, second.id}
    assert different.id not in {d["id"] for d in data["exact"][0]["items"]}
    db.expire_all()
    assert db.get(Document, first.id).sha256 == ""
    assert db.query(OperationLog).count() == 0
    assert Path(first.current_path).read_text(encoding="utf-8") == "完全相同的合同内容"


def test_primary_keeps_all_files_counts_once_and_undo_restores_links(client, db):
    a = add_doc(db, "发票A.txt", "同一张发票")
    b = add_doc(db, "发票B.txt", "同一张发票")
    bundle = bundles.attach_document(db, a)
    bundles.attach_document(db, b)
    assert len(reconciliation.build_doc_index(db)) == 1
    assert db.execute(text("SELECT SUM(amount) FROM v_doc_facts WHERE status='archived'")).scalar() == 1000
    before_paths = [Path(a.current_path), Path(b.current_path)]
    hashes = {a.id: a.sha256, b.id: b.sha256}
    r = client.post("/api/duplicates/primary", json={"primary_id": b.id, "hashes": hashes})
    assert r.status_code == 200, r.text
    op_id = r.json()["operation_id"]
    db.expire_all()
    assert db.get(Document, a.id).status == "duplicate"
    assert db.get(Document, a.id).duplicate_primary_id == b.id
    assert db.get(Document, b.id).status == "archived"
    assert all(p.is_file() for p in before_paths)
    assert sum(d.amount for d in reconciliation.build_doc_index(db)) == 1000
    report = bundles.get_bundle_detail(db, bundle.id)
    assert report["groups"][0]["invoiced_amount"] == 1000
    assert db.execute(text("SELECT SUM(amount) FROM v_doc_facts WHERE status='archived'")).scalar() == 1000
    info = client.get(f"/api/documents/{a.id}").json()
    assert {d["id"] for d in info["related_documents"]} == {a.id, b.id}
    assert client.post(f"/api/duplicates/undo/{op_id}").status_code == 200
    db.expire_all()
    assert db.get(Document, a.id).status == "archived"
    assert db.get(Document, a.id).duplicate_primary_id is None
    assert len(reconciliation.build_doc_index(db)) == 1
    assert client.post(f"/api/duplicates/undo/{op_id}").json()["already_undone"] is True


def test_suggestions_preserve_draft_and_sealed_versions_until_confirmed(client, db):
    body = "销售合同甲乙双方就交付事宜约定如下" * 12
    draft = add_doc(db, "合同_草稿.txt", body + "草稿未生效")
    signed = add_doc(db, "合同_盖章版.txt", body + "盖章后生效", sealed=True)
    data = client.get("/api/duplicates").json()
    assert data["exact"] == []
    assert data["suggestions"][0]["kind"] == "similar"
    assert db.get(Document, draft.id).status == "archived"
    assert db.query(OperationLog).count() == 0
    hashes = {draft.id: draft.sha256, signed.id: signed.sha256}
    invalid = client.post("/api/duplicates/primary", json={"primary_id": signed.id, "hashes": hashes})
    assert invalid.status_code == 409
    linked = client.post("/api/duplicates/primary", json={"primary_id": signed.id, "hashes": hashes, "kind": "version"})
    assert linked.status_code == 200
    db.expire_all()
    assert db.get(Document, draft.id).duplicate_kind == "version"
    assert len(reconciliation.build_doc_index(db)) == 1
    assert Path(draft.current_path).is_file() and Path(signed.current_path).is_file()
    assert client.post(f"/api/duplicates/undo/{linked.json()['operation_id']}").status_code == 200
    db.expire_all()
    assert db.get(Document, draft.id).status == "archived"


def test_changed_file_rejects_confirmation_and_stale_undo(client, db):
    a = add_doc(db, "a.txt", "相同内容")
    b = add_doc(db, "b.txt", "相同内容")
    hashes = {a.id: a.sha256, b.id: b.sha256}
    Path(b.current_path).write_text("外部修改", encoding="utf-8")
    assert client.post("/api/duplicates/primary", json={"primary_id": a.id, "hashes": hashes}).status_code == 409
    assert db.query(OperationLog).count() == 0
    Path(b.current_path).write_text("相同内容", encoding="utf-8")
    done = client.post("/api/duplicates/primary", json={"primary_id": a.id, "hashes": hashes}).json()
    Path(b.current_path).write_text("后续修改", encoding="utf-8")
    assert client.post(f"/api/duplicates/undo/{done['operation_id']}").status_code == 409
    db.expire_all()
    assert db.get(Document, b.id).duplicate_primary_id == a.id
    assert Path(b.current_path).read_text(encoding="utf-8") == "后续修改"


def test_selecting_another_primary_requires_complete_group_and_reverse_order_undo(client, db):
    docs = [add_doc(db, f"{n}.txt", "相同内容") for n in range(3)]
    hashes = {d.id: d.sha256 for d in docs}
    one = client.post("/api/duplicates/primary", json={"primary_id": docs[0].id, "hashes": hashes}).json()
    incomplete = {d.id: d.sha256 for d in docs[:2]}
    assert client.post("/api/duplicates/primary", json={"primary_id": docs[1].id, "hashes": incomplete}).status_code == 409
    two = client.post("/api/duplicates/primary", json={"primary_id": docs[1].id, "hashes": hashes}).json()
    assert two["primary_status"] == "archived"
    assert client.post(f"/api/duplicates/undo/{one['operation_id']}").status_code == 409
    assert client.post(f"/api/duplicates/undo/{two['operation_id']}").status_code == 200
    assert client.post(f"/api/duplicates/undo/{one['operation_id']}").status_code == 200


def test_duplicate_copy_can_be_promoted_and_primary_cannot_be_purged(client, db):
    a = add_doc(db, "a.txt", "相同内容")
    b = add_doc(db, "b.txt", "相同内容", status="duplicate")
    hashes = {a.id: a.sha256, b.id: b.sha256}
    r = client.post("/api/duplicates/primary", json={"primary_id": b.id, "hashes": hashes})
    assert r.json()["primary_status"] == "need_review"
    assert client.delete(f"/api/documents/{b.id}").status_code == 200
    from backend.models import RecycleItem
    item = db.query(RecycleItem).filter_by(document_id=b.id).one()
    from backend.services.recycle import RecycleError, purge
    with pytest.raises(RecycleError, match="主件"):
        purge(db, item)


def test_operation_log_undo_uses_the_group_recovery(client, db):
    a = add_doc(db, "a.txt", "相同内容")
    b = add_doc(db, "b.txt", "相同内容")
    result = client.post("/api/duplicates/primary", json={"primary_id": a.id, "hashes": {a.id: a.sha256, b.id: b.sha256}}).json()
    row = client.get("/api/logs", params={"op": "duplicate_primary"}).json()["items"][0]
    assert row["op_label"] == "选择主件" and "全部原件保留" in row["detail"]
    assert "before" not in row["detail"]
    recent = client.get("/api/dashboard/recent-operations").json()
    operation = next(op for op in recent if op["id"] == result["operation_id"])
    assert operation["detail"] == row["detail"]
    assert client.post(f"/api/logs/{result['operation_id']}/undo").status_code == 200
    db.expire_all()
    assert db.get(Document, b.id).status == "archived"


def test_new_version_can_join_an_existing_exact_duplicate_group(client, db):
    a = add_doc(db, "合同_定稿.txt", "相同内容")
    b = add_doc(db, "合同_副本.txt", "相同内容")
    draft = add_doc(db, "合同_草稿.txt", "另一版本")
    result = client.post("/api/duplicates/primary", json={"primary_id": a.id, "hashes": {a.id: a.sha256, b.id: b.sha256}})
    assert result.status_code == 200
    suggestion = client.get("/api/duplicates").json()["suggestions"][0]
    assert {d["id"] for d in suggestion["items"]} == {a.id, b.id, draft.id}
    linked = client.post("/api/duplicates/primary", json={"primary_id": a.id, "kind": "version",
                         "hashes": {d["id"]: d["sha256"] for d in suggestion["items"]}})
    assert linked.status_code == 200, linked.text


def test_old_database_adds_duplicate_columns_and_keeps_documents(db, tmp_path, monkeypatch):
    import sqlite3
    from sqlalchemy import create_engine, inspect
    from sqlalchemy.orm import sessionmaker
    from backend import database

    doc = add_doc(db, "旧档案.txt", "历史原件")
    copy_path = tmp_path / "old.db"
    with sqlite3.connect(str(database.engine.url.database)) as source, sqlite3.connect(str(copy_path)) as target:
        source.backup(target)
    with sqlite3.connect(str(copy_path)) as old:
        for view in ("v_company_summary", "v_contract_summary", "v_doc_facts"):
            old.execute(f"DROP VIEW {view}")
        old.execute("DROP INDEX ix_documents_duplicate_primary_id")
        for column in ("duplicate_primary_id", "duplicate_kind", "duplicate_previous_status"):
            old.execute(f"ALTER TABLE documents DROP COLUMN {column}")
    copy_engine = create_engine(f"sqlite:///{copy_path}")
    try:
        with monkeypatch.context() as patch:
            patch.setattr(database, "engine", copy_engine)
            patch.setattr(database, "SessionLocal", sessionmaker(bind=copy_engine))
            database.init_db()
            columns = {c["name"] for c in inspect(copy_engine).get_columns("documents")}
            assert {"duplicate_primary_id", "duplicate_kind", "duplicate_previous_status"} <= columns
            with database.SessionLocal() as copy_db:
                restored = copy_db.get(Document, doc.id)
                assert restored.current_filename == "旧档案.txt"
                assert restored.duplicate_primary_id is None and restored.duplicate_previous_status == ""
    finally:
        copy_engine.dispose()
