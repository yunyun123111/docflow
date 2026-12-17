"""整理前预演（试运行）验收测试：混合批次、零副作用取消、修改勾选、二次复查与按批次撤销。"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest

from backend.config import settings
from backend.models import (
    Category, Document, DocumentSample, NamingPattern, OperationLog, ProcessingJob,
    STATUS_ARCHIVED, STATUS_NEED_REVIEW,
)


@pytest.fixture(autouse=True)
def isolated_dirs(tmp_path, monkeypatch):
    for key in ("INBOX_ROOT", "DOCUMENT_ROOT", "RECYCLE_ROOT", "BACKUP_ROOT", "SAMPLE_ROOT", "TEMP_DIR"):
        monkeypatch.setattr(settings, key, str(tmp_path / key))
    monkeypatch.setattr(settings, "MIN_FILE_AGE_SECONDS", 0)
    monkeypatch.setattr(settings, "RENAME_TEMPLATE", "{contract_no}")
    monkeypatch.setattr(settings, "ARCHIVE_TEMPLATE", "{category}")
    settings.ensure_dirs()


def test_dry_run_mixed_batch_has_zero_side_effects(client, db, tmp_path):
    # 准备学习记录，确认预演不改写学习计数
    cat = db.query(Category).filter(Category.name == "销售合同").first()
    assert cat is not None
    pat = NamingPattern(document_type="合同", pattern="{contract_no}", support=2, usage_count=5)
    smp = DocumentSample(name="样本", document_type="销售合同", category_id=cat.id, text_norm="x", usage_count=3)
    db.add_all([pat, smp])
    db.commit()

    # 磁盘预先放一个同名冲突文件
    existing_target = settings.document_root / "销售合同" / "XS-2026-001.txt"
    existing_target.parent.mkdir(parents=True, exist_ok=True)
    existing_target.write_text("磁盘已有文件", encoding="utf8")

    # 外部目录混合批次：重名冲突、批内重名、重复件、缺字段低置信度
    ext_dir = tmp_path / "external_batch"
    ext_dir.mkdir()
    (ext_dir / "a_销售合同_冲突.txt").write_text(
        "销售合同\n合同编号：XS-2026-001\n甲乙双方签订本销售合同。", encoding="utf8")
    (ext_dir / "销售合同_批内A.txt").write_text(
        "销售合同\n合同编号：XS-2026-002\n甲乙双方签订本销售合同。", encoding="utf8")
    (ext_dir / "z_duplicate_of_conflict.txt").write_text(
        "销售合同\n合同编号：XS-2026-001\n甲乙双方签订本销售合同。", encoding="utf8")
    (ext_dir / "缺字段杂项.txt").write_text("这是一份没有关键字段和明确规则的随手笔记", encoding="utf8")

    # 两份不同内容但同合同号，渲染后同为 XS-2026-002.txt，触发批内重名冲突
    (ext_dir / "销售合同_批内B.txt").write_text(
        "销售合同\n合同编号：XS-2026-002\n第二份不同内容合同。", encoding="utf8")

    r = client.post("/api/processing/dry-run", json={"source_dir": str(ext_dir), "recursive": True})
    assert r.status_code == 200, r.text
    data = r.json()
    items = {x["original_filename"]: x for x in data["items"]}

    assert data["summary"]["total"] == 5
    assert data["summary"]["duplicate"] == 1
    assert data["summary"]["external"] == 5

    # 1. 复制模式标记
    assert items["a_销售合同_冲突.txt"]["transfer_mode"] == "copy"
    # 2. 磁盘重名冲突自动顺延
    assert items["a_销售合同_冲突.txt"]["conflict"] == "disk_exists"
    assert items["a_销售合同_冲突.txt"]["suggested_name"] == "XS-2026-001_001.txt"
    # 3. 批内重名冲突自动顺延
    collided = {items["销售合同_批内A.txt"]["suggested_name"], items["销售合同_批内B.txt"]["suggested_name"]}
    assert collided == {"XS-2026-002.txt", "XS-2026-002_001.txt"}
    assert "batch_collision" in (items["销售合同_批内A.txt"]["conflict"], items["销售合同_批内B.txt"]["conflict"])
    # 4. 重复件识别
    dup_item = items["z_duplicate_of_conflict.txt"]
    assert dup_item["action"] == "duplicate" and dup_item["selected"] is False
    assert dup_item["duplicate_of"] is not None
    # 5. 缺字段/低置信度标明待审核原因
    weak = items["缺字段杂项.txt"]
    assert weak["action"] == "need_review"
    assert weak["review_reasons"]

    # 取消预演：数据库、原件、学习记录零改动
    db.expire_all()
    assert db.query(Document).count() == 0
    assert db.query(OperationLog).count() == 0
    assert db.query(ProcessingJob).count() == 0
    assert db.get(NamingPattern, pat.id).usage_count == 5
    assert db.get(DocumentSample, smp.id).usage_count == 3
    assert existing_target.read_text(encoding="utf8") == "磁盘已有文件"


def test_dry_run_edited_confirm_matches_checklist_and_batch_undo(client, db, tmp_path):
    cat = db.query(Category).filter(Category.name == "发票").first()
    assert cat is not None

    # 待整理区文件（移动）+ 外部目录文件（复制保留原件）
    inb = settings.inbox_root / "inb_contract.txt"
    inb.write_text("销售合同\n合同编号：XS-2026-101\n船名：明珠\n正文。", encoding="utf8")

    ext_dir = tmp_path / "ext_keep"
    ext_dir.mkdir()
    ext = ext_dir / "ext_doc.txt"
    ext.write_text("销售合同\n合同编号：XS-2026-102\n船名：银河\n正文。", encoding="utf8")

    # 先预演收件箱与外部目录各一次
    r_inb = client.post("/api/processing/dry-run", json={"source_dir": str(settings.inbox_root)}).json()
    r_ext = client.post("/api/processing/dry-run", json={"source_dir": str(ext_dir)}).json()

    inb_item = r_inb["items"][0]
    ext_item = r_ext["items"][0]

    # 用户修改建议名与分类，打包确认
    res = client.post("/api/processing/dry-run/confirm", json={
        "source_dir": "混合确认",
        "items": [
            {
                "source_path": inb_item["source_path"],
                "source_sha256": inb_item["source_sha256"],
                "source_size": inb_item["source_size"],
                "action": "archive",
                "document_type": "发票",
                "category_id": cat.id,
                "filename": "手工指定发票名",
            },
            {
                "source_path": ext_item["source_path"],
                "source_sha256": ext_item["source_sha256"],
                "source_size": ext_item["source_size"],
                "action": "archive",
                "document_type": ext_item["document_type"],
                "category_id": ext_item["category_id"],
                "filename": "保留外部原件名",
            },
        ],
    }).json()

    assert len(res["executed"]) == 2
    assert res["skipped_changed"] == []

    # 验证执行结果与确认清单逐项一致
    d1_path = Path(res["executed"][0]["target_path"])
    d2_path = Path(res["executed"][1]["target_path"])
    assert d1_path.name == "手工指定发票名.txt"
    assert "发票" in str(d1_path)
    assert not inb.exists()               # 托管目录：移动
    assert d2_path.name == "保留外部原件名.txt"
    assert ext.read_text(encoding="utf8") == "销售合同\n合同编号：XS-2026-102\n船名：银河\n正文。"  # 外部：原件保留

    # 按批次撤销
    u = client.post(f"/api/processing/jobs/{res['job_id']}/undo").json()
    assert len(u["undone"]) == 2
    assert inb.is_file()                   # 托管文件回到原位
    assert not d1_path.exists()
    assert not d2_path.exists()
    assert ext.is_file()                   # 外部原件仍在，归档副本以原名移回 inbox
    assert (settings.inbox_root / ext.name).is_file()
    db.expire_all()
    for row in db.query(Document).filter(Document.job_id == res["job_id"]).all():
        assert row.status == STATUS_NEED_REVIEW


def test_dry_run_confirm_exits_changed_source_and_occupied_target(client, db):
    f_changed = settings.inbox_root / "changed.txt"
    f_occupied = settings.inbox_root / "occupied.txt"
    f_ok = settings.inbox_root / "ok.txt"
    f_changed.write_text("销售合同\n合同编号：XS-1\n船名：一号", encoding="utf8")
    f_occupied.write_text("销售合同\n合同编号：XS-2\n船名：二号", encoding="utf8")
    f_ok.write_text("销售合同\n合同编号：XS-3\n船名：三号", encoding="utf8")

    dry = client.post("/api/processing/dry-run", json={"source_dir": str(settings.inbox_root)}).json()
    by_name = {x["original_filename"]: x for x in dry["items"]}

    # 1. 确认前源文件被改写
    f_changed.write_text("内容已被外部修改", encoding="utf8")
    # 2. 确认前目标路径被其他文件占住
    occ_target = Path(by_name["occupied.txt"]["target_path"])
    occ_target.parent.mkdir(parents=True, exist_ok=True)
    occ_target.write_text("抢占者文件", encoding="utf8")

    res = client.post("/api/processing/dry-run/confirm", json={
        "source_dir": str(settings.inbox_root),
        "items": [
            {
                "source_path": by_name[n]["source_path"],
                "source_sha256": by_name[n]["source_sha256"],
                "source_size": by_name[n]["source_size"],
                "action": "archive",
                "document_type": by_name[n]["document_type"],
                "category_id": by_name[n]["category_id"],
                "filename": by_name[n]["suggested_name"],
            }
            for n in ("changed.txt", "occupied.txt", "ok.txt")
        ],
    }).json()

    assert len(res["executed"]) == 1
    assert res["executed"][0]["source_path"] == str(f_ok)
    assert len(res["skipped_changed"]) == 2
    reasons = " ".join(s["reason"] for s in res["skipped_changed"])
    assert "内容已变化" in reasons
    assert "已被占用" in reasons
    assert occ_target.read_text(encoding="utf8") == "抢占者文件"
    assert f_changed.is_file() and f_occupied.is_file()


def test_dry_run_confirm_rejects_changed_plan_and_repeated_confirmation(client, db, monkeypatch):
    src = settings.inbox_root / "合同.txt"
    src.write_text("销售合同\n合同编号：XS-888\n合同正文", encoding="utf8")
    row = client.post("/api/processing/dry-run", json={}).json()["items"][0]
    item = {"source_path": row["source_path"], "source_sha256": row["source_sha256"],
            "action": "archive", "document_type": row["document_type"], "category_id": row["category_id"],
            "filename": row["suggested_name"], "target_path": row["target_path"], "transfer_mode": row["transfer_mode"]}
    monkeypatch.setattr(settings, "ARCHIVE_TEMPLATE", "新目录/{category}")
    skipped = client.post("/api/processing/dry-run/confirm", json={"items": [item]}).json()
    assert skipped["executed"] == [] and skipped["skipped_changed"]
    assert src.is_file()
    target = client.post("/api/processing/dry-run/target", json=item)
    assert target.status_code == 200
    item.update(target.json())
    executed = client.post("/api/processing/dry-run/confirm", json={"items": [item, item]}).json()
    assert len(executed["executed"]) == 1
    assert len(executed["skipped_changed"]) == 1
    assert db.query(Document).count() == 1


def test_zero_file_age_accepts_new_file_when_filesystem_clock_is_ahead(monkeypatch, tmp_path):
    from backend.services.pipeline import _is_stable
    path = tmp_path / "new.txt"
    path.write_text("ready", encoding="utf8")
    monkeypatch.setattr("backend.services.pipeline.time.time", lambda: path.stat().st_ctime - 0.001)
    assert _is_stable(path)
    monkeypatch.setattr(settings, "MIN_FILE_AGE_SECONDS", 2)
    assert not _is_stable(path)


def test_dry_run_database_commit_failure_restores_source_file(db, monkeypatch):
    from backend.schemas import DryRunConfirmItem
    from backend.services import dry_run

    src = settings.inbox_root / "contract.txt"
    body = "销售合同\n合同编号：XS-999\n合同正文"
    src.write_text(body, encoding="utf8")
    row = dry_run.preview_dir(db)["items"][0]
    item = DryRunConfirmItem(source_path=str(src), source_sha256=row["source_sha256"],
                             filename=row["suggested_name"], document_type=row["document_type"],
                             category_id=row["category_id"], action="archive")
    original_commit = db.commit
    failed = False

    def fail_archive_commit():
        nonlocal failed
        if not failed and any(isinstance(doc, Document) and doc.status == STATUS_ARCHIVED for doc in db.dirty):
            failed = True
            raise RuntimeError("模拟提交失败")
        original_commit()

    monkeypatch.setattr(db, "commit", fail_archive_commit)
    result = dry_run.confirm_batch(db, str(settings.inbox_root), [item])
    assert failed and result["errors"] and result["executed"] == []
    assert src.read_text(encoding="utf8") == body
    assert db.query(Document).count() == 0
    assert db.query(OperationLog).count() == 0
