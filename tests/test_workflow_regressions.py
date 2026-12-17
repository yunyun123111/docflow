"""跨页面与异常流程回归。文件、数据库、邮箱均使用隔离的测试环境。"""
from datetime import date, datetime, timedelta
from email.message import EmailMessage
import os
from pathlib import Path
from unittest.mock import Mock

import pytest
from sqlalchemy import text

from backend.config import settings
from backend.models import (
    Bundle, BundleItem, Document, DocumentField, DocumentText, OperationLog, RecycleItem,
    RenameTemplate, space_cjk,
)
from backend.services import backup, bundles, email_ingest, entity_matcher, parser, recycle, smart_search
from backend.services.pipeline import pipeline
from backend.services.undo import undo_document, UndoError
from backend.utils.fs import fs_path, safe_filename
from tests.test_e2e_pipeline import _wait_job
from tests.test_smart_search import _add_doc


@pytest.fixture(autouse=True)
def local_dirs(tmp_path, monkeypatch):
    for key in ("INBOX_ROOT", "DOCUMENT_ROOT", "RECYCLE_ROOT", "BACKUP_ROOT", "SAMPLE_ROOT"):
        monkeypatch.setattr(settings, key, str(tmp_path / key))
    settings.ensure_dirs()


def _file(db, name="original.txt", body="test"):
    p = settings.inbox_root / name
    p.write_text(body, encoding="utf8")
    return pipeline.register(db, p)


def test_undo_uses_only_current_file(db):
    d = _file(db)
    middle = pipeline.apply_archive(db, d, [], "middle.txt")
    pipeline.rename(db, d, "current")
    middle.write_text("another file")
    original = Path(d.original_path)
    original.write_text("new occupant")
    assert undo_document(db, d) == 2
    assert middle.read_text() == "another file"
    assert original.read_text() == "new occupant"
    assert Path(d.current_path).read_text() == "test"
    assert d.current_filename == "original_001.txt"
    assert d.status == "need_review"


def test_undo_refuses_substituted_content(db):
    d = _file(db)
    dest = pipeline.apply_archive(db, d, [], "current.txt")
    dest.write_text("changed")
    with pytest.raises(UndoError, match="内容已变化"):
        undo_document(db, d)
    assert dest.read_text() == "changed"
    assert not Path(d.original_path).exists()
    assert db.query(OperationLog).filter_by(op="archive").one().undone_at is None


def test_undo_commit_error_restores_path(db, monkeypatch):
    d = _file(db)
    dest = pipeline.apply_archive(db, d, [], "current.txt")
    monkeypatch.setattr(db, "commit", Mock(side_effect=RuntimeError("busy")))
    with pytest.raises(RuntimeError):
        undo_document(db, d)
    assert dest.read_text() == "test"
    assert not Path(d.original_path).exists()


def test_recycled_document_cannot_be_changed(client, db):
    d = _file(db)
    item = recycle.to_recycle(db, d)
    for url in (f"documents/{d.id}/rename", f"documents/{d.id}/reprocess", f"review/{d.id}/skip"):
        assert client.post("/api/" + url, json={"filename": "bad"}).status_code in (400, 409)
    assert pipeline.register(db, Path(item.recycled_path), document_id=d.id) is None
    db.refresh(d)
    assert d.status == "recycled" and Path(item.recycled_path).is_file()


@pytest.mark.parametrize("conflict", ["status", "path"])
def test_old_recycle_entry_is_quarantined(client, db, conflict):
    d = _file(db)
    item = recycle.to_recycle(db, d)
    if conflict == "status":
        d.status = "need_review"
    else:
        d.current_path = str(settings.inbox_root / "different.txt")
    item.expires_at = datetime.now() - timedelta(days=1)
    db.commit()
    assert client.post(f"/api/recycle/{item.id}/purge?confirm=true").status_code == 409
    assert client.post(f"/api/recycle/{item.id}/restore").status_code == 400
    assert client.post("/api/recycle/empty?confirm=true").json()["purged"] == 0
    assert recycle.purge_expired(db) == 0
    assert Path(item.recycled_path).read_text() == "test"
    db.expire_all()
    assert db.get(Document, d.id) and db.get(RecycleItem, item.id)


def test_settlements_exclude_shipments_and_invoices(db):
    b = Bundle(name="回归测试", contract_key="XS123456", customer="海运公司", direction="sale")
    db.add(b)
    db.flush()
    for i, (role, amount) in enumerate([("销售合同", 10000), ("出货单", 4000), ("出货单", 6000),
                                        ("结算单", 7000), ("结算单", 3000), ("发票", 8000),
                                        ("入库单", 10000), ("提货单", 10000)]):
        d = _add_doc(db, name=f"{i}.pdf", doc_type=role, amount=str(amount),
                     contract_no=b.contract_key, counterparty=b.customer)
        db.add(BundleItem(bundle_id=b.id, document_id=d.id, role=role, contract_no=b.contract_key))
    db.commit()
    entity_matcher.sync_companies_from_data(db)
    g = bundles.bundle_report(db, b)["groups"][0]
    assert g["settled_amount"] == g["due_sum"] == 10000
    assert g["amount_gap"] == -2000  # 发票差异仍应提示
    assert db.execute(text("SELECT settled_amount, invoiced_amount FROM v_contract_summary")).one() == (10000, 8000)
    assert db.execute(text("SELECT total_settled_amount FROM v_company_summary")).scalar_one() == 10000


def test_receipts_do_not_treat_unknown_direction_as_income(db):
    _add_doc(db, name="unknown.pdf", doc_type="银行回单", amount="900", biz_date=date.today().isoformat())
    sql = smart_search._quick_template("本月已收款")
    assert db.execute(text(sql["sql"])).one() == (0, 0)
    assert not db.execute(text(sql["evidence_sql"])).all()


def test_retry_keeps_id_even_with_same_path_history(client, db):
    d = _file(db)
    d.status, d.error = "failed", "parse: old"
    db.commit()
    other = pipeline.register(db, Path(d.current_path))
    assert other.status == "duplicate"
    job = _wait_job(client, client.post("/api/processing/retry-failed").json()["id"])
    db.expire_all()
    assert job["duplicate"] == job["failed"] == 0
    assert job["processed"] == 1 and d.job_id == job["id"]
    assert d.status in ("archived", "need_review") and not d.error
    assert other.status == "duplicate" and db.query(Document).count() == 2


def test_retry_parse_error_remains_retryable(client, db):
    d = _file(db, "old.doc")
    d.status = "failed"
    db.commit()
    job = _wait_job(client, client.post("/api/processing/retry-failed").json()["id"])
    db.refresh(d)
    assert d.status == "failed" and d.error.startswith("parse:")
    assert job["failed"] == 1 and not job["duplicate"]


def test_patch_unchanged_fields_does_not_erase_evidence(client, db, monkeypatch):
    monkeypatch.setattr(settings, "RENAME_TEMPLATE", "{field:船名}")
    d = _file(db)
    db.add(DocumentField(document_id=d.id, name="金额", value="50", source="rule",
                         confidence=.55, evidence={"page": 2}))
    pipeline.apply_archive(db, d, [], "input.txt")
    url = f"/api/documents/{d.id}"
    out = client.patch(url, json={"title": "新标题", "fields": {"金额": "50"}}).json()
    assert out["current_filename"] == "input.txt"
    assert out["fields"][0] == {"name": "金额", "value": "50", "source": "rule",
                                 "confidence": .55, "evidence": {"page": 2}}
    out = client.patch(url, json={"fields": {"船名": "星海"}}).json()
    assert out["naming"]["preview"] == out["current_filename"] == "星海.txt"
    assert safe_filename("星海.PDF", ".pdf") == "星海.pdf"


def test_cluster_keeps_one_suffix_and_numbers_conflicts(client, db):
    for i in range(2):
        d = _file(db, f"batch{i}.txt", str(i))
        d.status, d.fingerprint, d.document_type = "need_review", "same", "测试单"
        db.commit()
    group = client.get("/api/review/clusters").json()[0]
    result = client.post("/api/review/confirm-cluster", json=group).json()
    assert [Path(i["path"]).name for i in result["done"]] == ["batch0.txt", "batch0_001.txt"]


def test_preview_uses_selected_template_without_side_effects(client, db):
    d = _file(db)
    d.status = "need_review"
    tpl = RenameTemplate(name="测试", pattern="编号_{field:船名}", document_type="模拟")
    db.add(tpl)
    db.commit()
    try:
        client.patch(f"/api/documents/{d.id}", json={"fields": {"船名": "星海"}})
        payload = {"rename_template_id": tpl.id, "document_type": "模拟"}
        url = f"/api/review/{d.id}"
        assert client.post(url + "/naming", json=payload).json()["preview"] == "编号_星海.txt"
        assert Path(d.current_path).is_file()
        assert Path(client.post(url + "/approve", json=payload).json()["path"]).name == "编号_星海.txt"
    finally:
        db.delete(tpl)
        db.commit()


@pytest.mark.skipif(os.name != "nt", reason="Windows 长路径")
def test_windows_paths_preserve_drive_and_unc(tmp_path):
    for size in (239, 240, 252, 282):
        p = tmp_path / ("x" * 94)
        p.mkdir(exist_ok=True)
        p = p / ("a" * (size - len(str(p)) - 5) + ".txt")
        assert len(str(p)) == size
        fp = fs_path(p)
        if size >= 240:
            assert fp == "\\\\?\\" + str(p)
        Path(fp).write_bytes(b"ok")
        assert Path(fs_path(fp)).read_bytes() == b"ok"
    unc = "\\\\server\\share\\" + "x" * 240
    assert fs_path(unc) == "\\\\?\\UNC\\" + unc[2:]


def test_search_all_body_matches_before_pagination(client, db):
    for i in range(230):
        d = Document(original_filename=f"{i}.txt", original_path="", status="archived",
                     document_type="较早" if i < 20 else "较晚")
        db.add(d)
        db.flush()
        db.add(DocumentText(document_id=d.id, text="正文词", text_spaced=space_cjk("正文词")))
    db.commit()
    page = client.get("/api/documents", params={"q": "正文词", "limit": 50, "offset": 200}).json()
    assert page["total"] == 230 and len(page["items"]) == 30
    assert set(page["snippets"]) == {str(d["id"]) for d in page["items"]}
    assert client.get("/api/documents", params={"q": "正文词", "document_type": "较早"}).json()["total"] == 20


def test_mail_reports_real_failure_and_empty_success(client, monkeypatch):
    monkeypatch.setattr(settings, "EMAIL_IMAP_HOST", "mock")
    monkeypatch.setattr(settings, "EMAIL_USER", "test")
    monkeypatch.setattr(email_ingest, "_status", {})
    url = "/api/settings/test/email"
    assert not client.post(url).json()["ok"]
    monkeypatch.setattr(settings, "EMAIL_ENABLED", True)
    monkeypatch.setattr(email_ingest, "_connect", Mock(side_effect=OSError("offline")))
    assert client.post(url).json() == {"ok": False, "detail": "offline"}
    mailbox = Mock()
    monkeypatch.setattr(email_ingest, "_connect", lambda: mailbox)
    mailbox.uid.return_value = ("NO", [])
    assert not client.post(url).json()["ok"]
    mailbox.uid.return_value = ("OK", [b""])
    assert client.post(url).json() == {"ok": True, "new_attachments": 0}


def test_email_only_acknowledged_after_queueing(client, monkeypatch):
    monkeypatch.setattr(settings, "EMAIL_IMAP_HOST", "mock")
    monkeypatch.setattr(settings, "EMAIL_USER", "test")
    monkeypatch.setattr(settings, "EMAIL_ENABLED", True)
    monkeypatch.setattr(email_ingest, "_status", {})
    monkeypatch.setattr(email_ingest, "_seen_cache", set())
    mail = EmailMessage()
    mail.add_attachment(b"sample", maintype="text", subtype="plain", filename="mail.txt")
    mailbox = Mock()
    mailbox.uid.side_effect = [("OK", [b"1"]), ("OK", [(None, mail.as_bytes())])]
    monkeypatch.setattr(email_ingest, "_connect", lambda: mailbox)
    monkeypatch.setattr(pipeline, "start_files_job", Mock(side_effect=RuntimeError("busy")))
    assert not client.post("/api/settings/test/email").json()["ok"]
    assert not email_ingest._seen_cache and mailbox.uid.call_count == 2


def test_low_quality_ocr_forces_review_even_with_auto_threshold(db, monkeypatch):
    d = _file(db)
    monkeypatch.setattr(settings, "AUTO_ARCHIVE_THRESHOLD", 0.0)
    monkeypatch.setattr("backend.services.pipeline.parse_file", lambda _: parser.ParseResult(
        text="销售合同", warnings=["扫描件识别不完整"], needs_review=True))
    assert pipeline.recognize(db, d).status == "need_review"


def test_failed_pre_backup_aborts_restore(db, monkeypatch):
    name = backup.create_backup()["filename"]
    d = _file(db)
    monkeypatch.setattr(backup, "create_backup", Mock(side_effect=OSError("disk full")))
    with pytest.raises(backup.BackupError, match="disk full"):
        backup.restore_backup(settings.backup_root / name)
    db.refresh(d)
    assert Path(d.current_path).is_file()


def test_watcher_retries_after_queue_error(monkeypatch):
    import json
    from backend.services import watcher

    p = settings.inbox_root / "watch.txt"
    p.write_text("watch")
    monkeypatch.setattr(settings, "WATCH_DIRS", json.dumps([str(settings.inbox_root)]))
    monkeypatch.setattr(watcher, "_status", {})
    launch = Mock(side_effect=[RuntimeError("busy"), None])
    monkeypatch.setattr(pipeline, "start_files_job", launch)
    stop = Mock()
    stop.is_set.side_effect = [False, False, True]
    watcher._loop(1, stop)
    assert launch.call_count == 2
    assert launch.call_args.args[1] == [p]


def test_processing_documents_not_recycled_mid_job(client, db):
    d = _file(db)
    d.status = "processing"
    db.commit()
    assert client.delete(f"/api/documents/{d.id}").status_code == 400
    assert client.post(f"/api/documents/{d.id}/rename", json={"filename": "new"}).status_code == 409
    assert Path(d.current_path).is_file()
    assert db.query(RecycleItem).count() == 0


def test_image_cached_quality_still_requires_review(monkeypatch):
    from backend.services import ocr

    def low_quality(_):
        ocr._local.quality = {"avg_score": 0.35}
        return "检测文本"

    monkeypatch.setattr(settings, "OCR_ENABLED", True)
    monkeypatch.setattr(ocr, "_run", low_quality)
    p = settings.inbox_root / "low.jpg"
    p.write_bytes(b"fake")
    assert parser.parse_file(p).needs_review
    assert parser.parse_file(p).needs_review


def test_preview_and_archive_choose_same_available_name(client, db, monkeypatch):
    monkeypatch.setattr(settings, "ARCHIVE_TEMPLATE", "test")
    d = _file(db)
    d.status = "need_review"
    db.commit()
    p = settings.document_root / "test" / "existing.txt"
    p.parent.mkdir()
    p.write_text("unrelated")
    url = f"/api/review/{d.id}"
    payload = {"filename": "existing.txt"}
    assert client.post(url + "/naming", json=payload).json()["preview"] == "existing_001.txt"
    assert Path(client.post(url + "/approve", json=payload).json()["path"]).name == "existing_001.txt"
    assert p.read_text() == "unrelated"


def test_selfcheck_reports_recycle_conflicts_without_purging(db):
    from backend.services import selfcheck

    d = _file(db, "conflict.txt", "keep")
    item = recycle.to_recycle(db, d)
    d.status = "need_review"
    db.commit()

    res = selfcheck.run_checks(quick=True)
    hit = next(x for x in res["items"] if x["key"] == "recycle_conflicts")
    assert hit["level"] == "warn"
    assert hit["fix"] is None
    assert f"#{item.id}" in hit["detail"]
    assert Path(item.recycled_path).read_text() == "keep"
    assert db.get(RecycleItem, item.id) and db.get(Document, d.id)


def test_five_stage_amounts_and_unknown_direction_consistent(db):
    from backend.services import reconciliation

    b = Bundle(name="五段口径", contract_key="XS990001", customer="测试客户", direction="sale")
    db.add(b)
    db.flush()
    for i, (role, amount) in enumerate([
        ("销售合同", 10000), ("出货单", 4000), ("出货单", 6000),
        ("结算单", 10000), ("发票", 10000),
    ]):
        d = _add_doc(db, name=f"s_{i}.pdf", doc_type=role, amount=str(amount),
                     contract_no=b.contract_key, counterparty=b.customer)
        db.add(BundleItem(bundle_id=b.id, document_id=d.id, role=role, contract_no=b.contract_key))
    # 方向未知的回单单独统计，不计入销售回款
    _add_doc(db, name="unknown_pay.pdf", doc_type="银行回单", amount="500", counterparty=b.customer)
    db.commit()
    entity_matcher.sync_companies_from_data(db)

    g = bundles.bundle_report(db, b)["groups"][0]
    assert g["amount"] == 10000
    assert g["delivery_amount"] == 10000
    assert g["settled_amount"] == 10000
    assert g["invoiced_amount"] == 10000
    assert g["due_sum"] == 10000 and g["due_basis"] == "settled"
    assert g["amount_gap"] is None

    row = db.execute(text(
        "SELECT contract_amount, delivery_amount, settled_amount, invoiced_amount "
        "FROM v_contract_summary WHERE contract_no = 'XS990001'"
    )).one()
    assert row == (10000, 10000, 10000, 10000)

    comp = db.execute(text(
        "SELECT total_delivery_amount, total_settled_amount, total_invoiced_amount, "
        "total_received, total_unknown_payment FROM v_company_summary"
    )).one()
    assert comp == (10000, 10000, 10000, 0, 500)

    run = reconciliation.run_reconciliation(db, source="archive")
    assert "amount_mismatch" not in (run.counts or {})
    assert b"XS990001" in reconciliation.export_diffs_csv(db, run.id)
    assert len(reconciliation.export_diffs_xlsx(db, run.id)) > 100


def test_email_connection_test_does_not_ingest(client, monkeypatch):
    monkeypatch.setattr(settings, "EMAIL_IMAP_HOST", "mock")
    monkeypatch.setattr(settings, "EMAIL_USER", "test")
    monkeypatch.setattr(settings, "EMAIL_ENABLED", False)
    url = "/api/settings/test/email-connection"
    assert not client.post(url).json()["ok"]

    monkeypatch.setattr(settings, "EMAIL_ENABLED", True)
    monkeypatch.setattr(email_ingest, "_connect", Mock(side_effect=OSError("refused")))
    assert client.post(url).json() == {"ok": False, "detail": "refused"}

    mailbox = Mock()
    mailbox.uid.return_value = ("OK", [b"1 2"])
    monkeypatch.setattr(email_ingest, "_connect", lambda: mailbox)
    start_job = Mock()
    monkeypatch.setattr(pipeline, "start_files_job", start_job)
    resp = client.post(url).json()
    assert resp["ok"] is True and resp["unseen"] == 2
    assert start_job.call_count == 0
    assert mailbox.uid.call_count == 1
