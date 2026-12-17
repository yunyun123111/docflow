"""完整备份与换机恢复验收测试：盘点、SHA256清单、异地目录迁移、预览/搜索/归集/回收恢复、异常回滚。"""
from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path
from unittest.mock import Mock

import pytest

from backend.config import settings
from backend.models import Bundle, BundleItem, Document, DocumentText, Ledger, RecycleItem, space_cjk
from backend.services import backup, recycle
from backend.services.pipeline import pipeline


@pytest.fixture(autouse=True)
def isolated_roots(tmp_path, monkeypatch):
    for key in (
        "DOCUMENT_ROOT", "INBOX_ROOT", "RECYCLE_ROOT",
        "BACKUP_ROOT", "LEDGER_ROOT", "SAMPLE_ROOT", "TEMP_DIR",
    ):
        monkeypatch.setattr(settings, key, str(tmp_path / key))
    settings.ensure_dirs()


def _sha256(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def test_inventory_reports_five_areas_missing_and_external(client, db, tmp_path):
    # 1. 归档区、待整理区、回收站、台账、样例各放文件
    arch_file = settings.document_root / "合同" / "HT01.txt"
    arch_file.parent.mkdir(parents=True, exist_ok=True)
    arch_file.write_text("归档合同内容", encoding="utf8")
    d_arch = Document(
        original_filename="HT01.txt", current_filename="HT01.txt",
        original_path=str(arch_file), current_path=str(arch_file),
        file_type="txt", status="archived",
    )
    db.add(d_arch)

    inb_file = settings.inbox_root / "inbox_doc.txt"
    inb_file.write_text("待整理内容", encoding="utf8")
    d_inb = pipeline.register(db, inb_file)
    assert d_inb is not None

    rec_src = settings.inbox_root / "to_recycle.txt"
    rec_src.write_text("回收站内容", encoding="utf8")
    d_rec = pipeline.register(db, rec_src)
    recycle.to_recycle(db, d_rec, reason="测试回收")

    ledger_file = settings.ledger_root / "ledger_2026.xlsx"
    ledger_file.write_bytes(b"fake-xlsx")
    sample_file = settings.sample_root / "sample.txt"
    sample_file.write_text("样例模板", encoding="utf8")

    # 2. 外部目录原件（不在受管目录内）
    ext_dir = tmp_path / "external_src"
    ext_dir.mkdir()
    ext_file = ext_dir / "ext_contract.txt"
    ext_file.write_text("外部目录原件", encoding="utf8")
    d_ext = Document(
        original_filename="ext_contract.txt", current_filename="ext_contract.txt",
        original_path=str(ext_file), current_path=str(ext_file),
        file_type="txt", status="need_review",
    )
    db.add(d_ext)

    # 3. 磁盘缺失记录
    d_miss = Document(
        original_filename="gone.txt", current_filename="gone.txt",
        original_path=str(settings.inbox_root / "gone.txt"),
        current_path=str(settings.inbox_root / "gone.txt"),
        file_type="txt", status="need_review",
    )
    db.add(d_miss)
    db.commit()

    resp = client.get("/api/backup/inventory")
    assert resp.status_code == 200
    inv = resp.json()
    by_key = {a["key"]: a for a in inv["areas"]}
    assert by_key["documents"]["file_count"] == 1
    assert by_key["inbox"]["file_count"] == 1
    assert by_key["recycle"]["file_count"] == 1
    assert by_key["ledgers"]["file_count"] == 1
    assert by_key["samples"]["file_count"] == 1
    assert inv["total_files"] == 5
    assert [x["id"] for x in inv["external_docs"]] == [d_ext.id]
    assert [x["id"] for x in inv["missing_docs"]] == [d_miss.id]


def test_full_backup_manifest_and_cross_directory_migration(client, db, tmp_path):
    # 构建完整业务数据：归档合同(入业务包+全文索引)、待整理、回收站、台账、样例、外部原件
    arch_file = settings.document_root / "销售合同" / "HT_2026_88.txt"
    arch_file.parent.mkdir(parents=True, exist_ok=True)
    arch_file.write_text("销售合同编号 HT-2026-88 违约金条款", encoding="utf8")
    d_arch = Document(
        original_filename="HT_2026_88.txt", current_filename="HT_2026_88.txt",
        original_path=str(arch_file), current_path=str(arch_file),
        file_type="txt", document_type="销售合同", status="archived",
    )
    db.add(d_arch)
    db.flush()
    db.add(DocumentText(document_id=d_arch.id, text="销售合同编号 HT-2026-88 违约金条款",
                        text_spaced=space_cjk("销售合同编号 HT-2026-88 违约金条款")))
    bundle = Bundle(name="HT-2026-88 迁移业务", contract_key="HT202688", customer="远航物流", direction="sale")
    db.add(bundle)
    db.flush()
    db.add(BundleItem(bundle_id=bundle.id, document_id=d_arch.id, role="销售合同", contract_no="HT-2026-88"))

    inb_file = settings.inbox_root / "pending.txt"
    inb_file.write_text("待整理文件", encoding="utf8")
    pipeline.register(db, inb_file)

    rec_src = settings.inbox_root / "deleted.txt"
    rec_src.write_text("可恢复回收件", encoding="utf8")
    d_rec = pipeline.register(db, rec_src)
    rec_item = recycle.to_recycle(db, d_rec, reason="误删")

    ledger_file = settings.ledger_root / "main.xlsx"
    ledger_file.write_bytes(b"ledger-bytes")
    db.add(Ledger(name="主台账", path=str(ledger_file)))

    sample_file = settings.sample_root / "tpl.txt"
    sample_file.write_text("样例内容", encoding="utf8")

    ext_file = tmp_path / "ext_outside" / "outside.txt"
    ext_file.parent.mkdir()
    ext_file.write_text("外部文件", encoding="utf8")
    db.add(Document(
        original_filename="outside.txt", current_filename="outside.txt",
        original_path=str(ext_file), current_path=str(ext_file),
        file_type="txt", status="need_review",
    ))
    db.commit()

    expected_hashes = {
        "documents": _sha256(arch_file),
        "inbox": _sha256(inb_file),
        "recycle": _sha256(Path(rec_item.recycled_path)),
        "ledgers": _sha256(ledger_file),
        "samples": _sha256(sample_file),
    }

    # 创建完整备份
    created = client.post("/api/backup/create", json={"include_documents": True}).json()
    assert created["documents"] == 1
    assert created["inbox"] == 1
    assert created["recycle"] == 1
    assert created["ledgers"] == 1
    assert created["samples"] == 1
    assert created["external_count"] == 1

    bk_path = settings.backup_root / created["filename"]
    with zipfile.ZipFile(bk_path) as zf:
        manifest = json.loads(zf.read("manifest.json"))
        assert len(manifest["files"]) == 5
        assert all(not f["member"].startswith("ext") for f in manifest["files"])
        assert len(manifest["external_docs"]) == 1

    # 模拟换机 / 另一数据目录恢复：清空原数据并指定全新目标目录
    new_base = tmp_path / "migrated_machine"
    new_roots = {
        "documents": str(new_base / "archive"),
        "inbox": str(new_base / "inbox"),
        "recycle": str(new_base / "recycle"),
        "ledgers": str(new_base / "ledgers"),
        "samples": str(new_base / "samples"),
    }

    insp = client.post(f"/api/backup/inspect/{created['filename']}", json={
        "include_documents": True,
        "target_roots": new_roots,
    }).json()
    assert insp["ok"] is True
    assert insp["manifest_verified"] is True
    assert insp["db_integrity"] == "ok"
    assert insp["space_ok"] is True
    assert insp["relocated"] is True
    assert insp["conflict_count"] == 0
    assert len(insp["external_docs"]) == 1

    # 删空当前库记录再恢复，确认恢复后全部数据和功能正常
    db.query(BundleItem).delete()
    db.query(Bundle).delete()
    db.query(Document).delete()
    db.query(RecycleItem).delete()
    db.commit()

    res = client.post(f"/api/backup/restore/{created['filename']}", json={
        "include_documents": True,
        "target_roots": new_roots,
        "conflict_mode": "overwrite",
    }).json()
    assert res["ok"] is True
    assert res["restored_counts"] == {"documents": 1, "inbox": 1, "recycle": 1, "ledgers": 1, "samples": 1}

    # 比对新目录里的文件数量与摘要
    new_arch = Path(new_roots["documents"]) / "销售合同" / "HT_2026_88.txt"
    new_inb = Path(new_roots["inbox"]) / "pending.txt"
    new_rec_files = list(Path(new_roots["recycle"]).rglob("*"))
    new_rec_file = next(p for p in new_rec_files if p.is_file())
    new_ledger = Path(new_roots["ledgers"]) / "main.xlsx"
    new_sample = Path(new_roots["samples"]) / "tpl.txt"

    assert _sha256(new_arch) == expected_hashes["documents"]
    assert _sha256(new_inb) == expected_hashes["inbox"]
    assert _sha256(new_rec_file) == expected_hashes["recycle"]
    assert _sha256(new_ledger) == expected_hashes["ledgers"]
    assert _sha256(new_sample) == expected_hashes["samples"]

    # 抽查恢复后的预览、全文搜索、合同归集、回收站恢复
    pv = client.get(f"/api/documents/{d_arch.id}/file")
    assert pv.status_code == 200 and "违约金条款" in pv.text

    searched = client.get("/api/documents", params={"q": "违约金"}).json()
    assert searched["total"] == 1 and searched["items"][0]["id"] == d_arch.id

    b_rep = client.get(f"/api/bundles/{bundle.id}").json()
    assert b_rep["item_count"] == 1 and b_rep["groups"][0]["anchors"][0]["file_exists"] is True

    restored_rec = client.post(f"/api/recycle/{rec_item.id}/restore")
    assert restored_rec.status_code == 200
    rec_doc_id = restored_rec.json()["document_id"]
    rec_doc_info = client.get(f"/api/documents/{rec_doc_id}").json()
    assert str(Path(new_roots["inbox"])) in rec_doc_info["path"]
    assert Path(rec_doc_info["path"]).read_text(encoding="utf8") == "可恢复回收件"


def test_restore_rejects_low_space_and_corrupted_manifest(db, monkeypatch):
    p = settings.document_root / "doc.txt"
    p.write_text("original-body", encoding="utf8")
    d = Document(
        original_filename="doc.txt", current_filename="doc.txt",
        original_path=str(p), current_path=str(p),
        file_type="txt", status="archived",
    )
    db.add(d)
    db.commit()

    bk_name = backup.create_backup(include_documents=True)["filename"]
    bk_path = settings.backup_root / bk_name

    # 1. 磁盘空间不足模拟：原库和原件必须丝毫未动
    p.write_text("live-modified", encoding="utf8")
    monkeypatch.setattr(backup, "_free_space", lambda _: 16)
    insp = backup.inspect_backup(bk_path)
    assert insp["space_ok"] is False
    with pytest.raises(backup.BackupError, match="空间不足"):
        backup.restore_backup(bk_path)
    assert p.read_text(encoding="utf8") == "live-modified"

    # 2. 篡改包内文件导致 manifest SHA256 失败
    monkeypatch.undo()
    tampered = settings.temp_dir / "tampered.zip"
    with zipfile.ZipFile(bk_path) as src, zipfile.ZipFile(tampered, "w") as dst:
        for item in src.infolist():
            data = src.read(item.filename)
            if item.filename == "documents/doc.txt":
                data = b"corrupted-payload"
            dst.writestr(item.filename, data)
    with pytest.raises(backup.BackupError, match="摘要校验失败"):
        backup.inspect_backup(tampered)
    with pytest.raises(backup.BackupError, match="摘要校验失败"):
        backup.restore_backup(tampered)
    assert p.read_text(encoding="utf8") == "live-modified"


def test_restore_rolls_back_all_files_and_db_when_file_locked(db, monkeypatch):
    f1 = settings.document_root / "a.txt"
    f2 = settings.document_root / "b.txt"
    f1.write_text("v1-a", encoding="utf8")
    f2.write_text("v1-b", encoding="utf8")
    db.add_all([
        Document(original_filename="a.txt", current_filename="a.txt",
                 original_path=str(f1), current_path=str(f1), file_type="txt", status="archived"),
        Document(original_filename="b.txt", current_filename="b.txt",
                 original_path=str(f2), current_path=str(f2), file_type="txt", status="archived"),
    ])
    db.commit()

    bk_name = backup.create_backup(include_documents=True)["filename"]
    bk_path = settings.backup_root / bk_name

    # 备份后现网数据发生变化（新增文档 + 修改文件内容）
    f1.write_text("v2-a", encoding="utf8")
    f2.write_text("v2-b", encoding="utf8")
    f3 = settings.document_root / "c.txt"
    f3.write_text("v2-c", encoding="utf8")
    extra_doc = Document(
        original_filename="c.txt", current_filename="c.txt",
        original_path=str(f3), current_path=str(f3), file_type="txt", status="archived",
    )
    db.add(extra_doc)
    db.commit()
    extra_id = extra_doc.id

    # 模拟第二个文件写入时被占用 (PermissionError)
    real_place = backup._place_staged_file
    calls = {"n": 0}

    def flaky_place(src: Path, dst: Path) -> None:
        calls["n"] += 1
        if calls["n"] == 2:
            raise PermissionError("file in use")
        real_place(src, dst)

    monkeypatch.setattr(backup, "_place_staged_file", flaky_place)
    with pytest.raises(backup.BackupError, match="已回滚"):
        backup.restore_backup(bk_path, include_documents=True)

    # 全部原件和数据库必须回到恢复前状态
    assert f1.read_text(encoding="utf8") == "v2-a"
    assert f2.read_text(encoding="utf8") == "v2-b"
    assert f3.read_text(encoding="utf8") == "v2-c"
    db.expire_all()
    assert db.get(Document, extra_id) is not None


def test_restore_conflict_detection_and_skip_mode(db):
    f1 = settings.document_root / "same.txt"
    f2 = settings.document_root / "diff.txt"
    f1.write_text("same", encoding="utf8")
    f2.write_text("from-backup", encoding="utf8")
    db.commit()

    bk_name = backup.create_backup(include_documents=True)["filename"]
    bk_path = settings.backup_root / bk_name

    f2.write_text("local-newer", encoding="utf8")
    insp = backup.inspect_backup(bk_path)
    assert insp["conflict_count"] == 2
    assert insp["diff_conflict_count"] == 1
    by_rel = {c["rel"]: c for c in insp["conflicts"]}
    assert by_rel["same.txt"]["same_content"] is True
    assert by_rel["diff.txt"]["same_content"] is False

    later = Document(
        original_filename="later.txt", current_filename="later.txt",
        original_path="later.txt", status="need_review",
    )
    db.add(later)
    db.commit()
    later_id = later.id

    with pytest.raises(backup.BackupError, match="内容不同，无法跳过"):
        backup.restore_backup(bk_path, include_documents=True, conflict_mode="skip")
    db.expire_all()
    assert db.get(Document, later_id) is not None
    assert f2.read_text(encoding="utf8") == "local-newer"

    f2.write_text("from-backup", encoding="utf8")
    res = backup.restore_backup(bk_path, include_documents=True, conflict_mode="skip")
    assert res["skipped_conflicts"] == 2
    assert f2.read_text(encoding="utf8") == "from-backup"
    db.expire_all()
    assert db.get(Document, later_id) is None


def test_restore_without_env_persists_new_roots_and_low_retention_keeps_source_usable(db, tmp_path, monkeypatch):
    config_base = tmp_path / "config"
    config_base.mkdir()
    monkeypatch.setattr(backup, "BASE_DIR", config_base)
    monkeypatch.setattr(settings, "AUTO_BACKUP_KEEP", 1)
    file = settings.document_root / "restored.txt"
    file.write_text("backup-body", encoding="utf8")
    name = backup.create_backup(True)["filename"]
    roots = {area: str(tmp_path / "new" / area) for area in backup.AREA_KEYS}
    result = backup.restore_backup(settings.backup_root / name, target_roots=roots)
    assert result["ok"] is True
    assert (Path(roots["documents"]) / file.name).read_text(encoding="utf8") == "backup-body"
    env = (config_base / ".env").read_text(encoding="utf8")
    assert f"DOCUMENT_ROOT={roots['documents']}" in env
    assert f"DATABASE_URL={settings.DATABASE_URL}" in env
    from backend.config import Settings
    reloaded = Settings(_env_file=config_base / ".env")
    # 环境变量的优先级高于 .env，检查持久化文件中的目标值。
    assert reloaded.DATABASE_URL == settings.DATABASE_URL


def test_restore_db_and_env_rollback_after_database_switch(db, tmp_path, monkeypatch):
    config_base = tmp_path / "config"
    config_base.mkdir()
    (config_base / ".env").write_text("OUR_COMPANY=原配置\n", encoding="utf8")
    monkeypatch.setattr(backup, "BASE_DIR", config_base)
    name = backup.create_backup(True)["filename"]
    extra = Document(original_filename="later.txt", original_path="later.txt", status="need_review")
    db.add(extra)
    db.commit()
    extra_id = extra.id
    (config_base / ".env").write_text("OUR_COMPANY=恢复前配置\n", encoding="utf8")
    from backend import database
    monkeypatch.setattr(database, "init_db", Mock(side_effect=RuntimeError("模拟升级失败")))
    with pytest.raises(backup.BackupError, match="已回滚"):
        backup.restore_backup(settings.backup_root / name)
    db.expire_all()
    assert db.get(Document, extra_id) is not None
    assert (config_base / ".env").read_text(encoding="utf8") == "OUR_COMPANY=恢复前配置\n"
