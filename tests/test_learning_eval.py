"""2.8 第五步回归：历史样本试算、分类型质量统计、配置快照与撤回恢复（不改写旧档案）。"""
from __future__ import annotations

from pathlib import Path

from backend.config import settings
from backend.models import Category, ClassifyRule, Document, DocumentField, DocumentText, OperationLog
from backend.services import learning_eval
from backend.services.classifier import classify
from backend.services.pipeline import pipeline
from tests.test_e2e_pipeline import _wait_job


def test_evaluate_candidate_shows_hit_diffs_and_misjudgments_without_touching_archive(client, db, tmp_path, monkeypatch):
    for key in ("INBOX_ROOT", "DOCUMENT_ROOT", "RECYCLE_ROOT", "BACKUP_ROOT", "SAMPLE_ROOT"):
        monkeypatch.setattr(settings, key, str(tmp_path / key))
    settings.ensure_dirs()
    monkeypatch.setattr(settings, "AUTO_ARCHIVE_THRESHOLD", 0.5)

    # 准备两份历史已归档样本：一份发票，一份带「运输费」的结算单
    f1 = settings.inbox_root / "inv1.txt"
    f1.write_text("增值税专用发票\n发票号码：9001001\n运输费：1000.00元\n价税合计：10000.00元\n日期：2026-09-01\n", encoding="utf-8")
    f2 = settings.inbox_root / "stl1.txt"
    f2.write_text("结算单\n合同编号：XS-9901\n运输费结算：5000.00元\n日期：2026-09-02\n", encoding="utf-8")
    job = _wait_job(client, client.post("/api/processing/jobs", json={}).json()["id"])
    assert job["archived"] == 2

    inv = db.query(Document).filter(Document.original_filename == "inv1.txt").one()
    stl = db.query(Document).filter(Document.original_filename == "stl1.txt").one()
    inv_path_before = inv.current_path
    inv_type_before = inv.document_type
    assert inv_type_before == "发票" and stl.document_type == "结算单"

    # 候选规则：高优先级把含「运输费」的文档误判为「报价单」
    quote_cat = db.query(Category).filter(Category.name == "报价单").first()
    res = client.post("/api/memory/evaluate", json={
        "candidate_rule": {
            "name": "测试运输费",
            "pattern": "运输费",
            "match_type": "keyword",
            "field": "any",
            "category_id": quote_cat.id if quote_cat else None,
            "document_type": "报价单",
            "confidence": 0.99,
            "priority": 1,
            "enabled": True,
        },
        "action": "test",
    }).json()

    assert res["total_tested"] == 2
    assert res["hit_count"] == 2
    assert res["changed_count"] == 2
    assert res["regressed_count"] == 2
    assert res["misjudgment_count"] == 2
    assert len(res["misjudgments"]) == 2

    # 试算绝不改写旧档案与规则库
    db.expire_all()
    assert db.get(Document, inv.id).document_type == inv_type_before
    assert db.get(Document, inv.id).current_path == inv_path_before
    assert not db.query(ClassifyRule).filter(ClassifyRule.name == "测试运输费").first()


def test_quality_metrics_by_document_type(client, db, tmp_path, monkeypatch):
    for key in ("INBOX_ROOT", "DOCUMENT_ROOT", "RECYCLE_ROOT", "BACKUP_ROOT", "SAMPLE_ROOT"):
        monkeypatch.setattr(settings, key, str(tmp_path / key))
    settings.ensure_dirs()
    monkeypatch.setattr(settings, "AUTO_ARCHIVE_THRESHOLD", 0.5)

    # 1. 自动归档两份合同：其中一份人工修正了分类与字段
    (settings.inbox_root / "c1.txt").write_text(
        "销售合同\n合同编号：HT-01\n日期：2026-09-01\n合同总金额：10000.00元\n", encoding="utf-8",
    )
    (settings.inbox_root / "c2.txt").write_text(
        "销售合同\n合同编号：HT-02\n日期：2026-09-02\n合同总金额：20000.00元\n", encoding="utf-8",
    )
    # 2. 人工审核归档一份发票（不计入自动归档分母）
    p3 = settings.inbox_root / "inv_manual.txt"
    p3.write_text("普通单据\n金额：500.00元\n", encoding="utf-8")
    doc3 = pipeline.register(db, p3)
    doc3.status = "need_review"
    doc3.document_type = "发票"
    db.commit()

    _wait_job(client, client.post("/api/processing/jobs", json={}).json()["id"])

    c2 = db.query(Document).filter(Document.original_filename == "c2.txt").one()
    other_cat = db.query(Category).filter(Category.name == "结算单").first()
    client.patch(f"/api/documents/{c2.id}", json={
        "suggested_category_id": other_cat.id,
        "fields": {"合同编号": "HT-02-FIX"},
    })
    inv_cat = db.query(Category).filter(Category.name == "发票").first()
    client.post(f"/api/review/{doc3.id}/approve", json={"category_id": inv_cat.id, "document_type": "发票"})

    metrics = client.get("/api/memory/metrics").json()
    by_type = {r["document_type"]: r for r in metrics["by_type"]}
    ht = by_type["合同"]
    assert ht["auto_archived_total"] == 2
    assert ht["auto_archived_errors"] == 1
    assert ht["auto_archive_error_rate"] == 0.5
    assert ht["manual_correction_count"] >= 2
    assert 0.0 < ht["key_field_accuracy"] < 1.0

    fp = by_type["发票"]
    assert fp["auto_archived_total"] == 0


def test_snapshot_disable_rollback_reproduces_old_results_without_rewriting_archive(client, db, tmp_path, monkeypatch):
    for key in ("INBOX_ROOT", "DOCUMENT_ROOT", "RECYCLE_ROOT", "BACKUP_ROOT", "SAMPLE_ROOT"):
        monkeypatch.setattr(settings, key, str(tmp_path / key))
    settings.ensure_dirs()
    monkeypatch.setattr(settings, "AUTO_ARCHIVE_THRESHOLD", 0.5)

    # 先归档一份旧档案，确保撤回时旧档案完全不被批量改写
    old_file = settings.inbox_root / "archived_keep.txt"
    old_file.write_text("销售合同\n合同编号：KEEP-1\n日期：2026-09-01\n合同总金额：50000.00元\n", encoding="utf-8")
    _wait_job(client, client.post("/api/processing/jobs", json={}).json()["id"])
    old_doc = db.query(Document).filter(Document.original_filename == "archived_keep.txt").one()
    old_path = old_doc.current_path
    old_type = old_doc.document_type

    # 固定测试集文本
    probe_name = "test_probe.txt"
    probe_text = "特殊费用通知单\n合同编号：PROBE-1\n金额：1200.00元\n"
    before_cls = classify(db, probe_name, probe_text, {}, allow_ai=False)

    # 试算并应用新规则（系统自动保存旧配置快照）
    target_cat = db.query(Category).filter(Category.name == "对账单").first()
    applied = client.post("/api/memory/evaluate/apply", json={
        "candidate_rule": {
            "name": "学习:特殊费用",
            "pattern": "特殊费用通知单",
            "match_type": "keyword",
            "field": "any",
            "category_id": target_cat.id,
            "document_type": "对账单",
            "confidence": 0.96,
            "priority": 10,
            "enabled": True,
        },
        "label": "启用特殊费用规则",
        "action": "apply",
    }).json()
    snap_id = applied["snapshot_id"]
    new_rule_id = applied["rule"]["id"]

    after_cls = classify(db, probe_name, probe_text, {}, allow_ai=False)
    assert after_cls.document_type == "对账单"
    assert after_cls.document_type != before_cls.document_type

    # 停用规则也能即时回到旧结果
    cur_rule = applied["rule"]
    client.put(f"/api/rules/{new_rule_id}", json={**cur_rule, "enabled": False})
    disabled_cls = classify(db, probe_name, probe_text, {}, allow_ai=False)
    assert disabled_cls.document_type == before_cls.document_type

    # 重新启用，再通过配置快照彻底撤回旧配置
    client.put(f"/api/rules/{new_rule_id}", json={**cur_rule, "enabled": True})
    assert classify(db, probe_name, probe_text, {}, allow_ai=False).document_type == "对账单"

    restored = client.post(f"/api/memory/snapshots/{snap_id}/restore").json()
    assert restored["ok"] is True

    # 撤回后同一测试集完全重现旧版结果
    reverted_cls = classify(db, probe_name, probe_text, {}, allow_ai=False)
    assert reverted_cls.document_type == before_cls.document_type
    assert reverted_cls.category_id == before_cls.category_id
    assert reverted_cls.confidence == before_cls.confidence
    assert db.get(ClassifyRule, new_rule_id) is None

    # 验收：旧档案完全不被批量改写
    db.expire_all()
    fresh_old = db.get(Document, old_doc.id)
    assert fresh_old.document_type == old_type
    assert fresh_old.current_path == old_path
    assert Path(old_path).is_file()
