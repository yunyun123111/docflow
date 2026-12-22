"""文件名规则（清洗 clean / 直达 direct）验收测试。"""
from __future__ import annotations

import pytest

from backend.config import settings
from backend.models import Category, Document, FilenameRule, OperationLog, RecognitionRun, STATUS_ARCHIVED, STATUS_NEED_REVIEW
from backend.services import dry_run, pipeline as pipeline_module, rules as rules_service
from backend.services.pipeline import pipeline

pipeline = pipeline_module.pipeline


@pytest.fixture(autouse=True)
def isolated_dirs(tmp_path, monkeypatch):
    for key in ("INBOX_ROOT", "DOCUMENT_ROOT", "RECYCLE_ROOT", "BACKUP_ROOT", "SAMPLE_ROOT", "TEMP_DIR",
                "LEDGER_ROOT", "LOG_DIR"):
        monkeypatch.setattr(settings, key, str(tmp_path / key))
    monkeypatch.setattr(settings, "MIN_FILE_AGE_SECONDS", 0)
    monkeypatch.setattr(settings, "ARCHIVE_TEMPLATE", "{category}")
    monkeypatch.setattr(settings, "RENAME_TEMPLATE", "{contract_no}")
    settings.ensure_dirs()


@pytest.fixture()
def fname_cleanup(db):
    # 用例可能临时停用默认直达规则：结束时要恢复，避免污染同一会话里的其他用例
    saved = [(r.id, bool(r.enabled)) for r in db.query(FilenameRule).all()]
    yield
    db.query(FilenameRule).filter(FilenameRule.name.like("测试_%")).delete(synchronize_session=False)
    db.flush()
    for rid, en in saved:
        row = db.get(FilenameRule, rid)
        if row is not None:
            row.enabled = en
    db.commit()


def _add(db, **kw):
    data = dict(name="测试_规则", kind="clean", regex="", replacement="", priority=100, enabled=True)
    data.update(kw)
    r = FilenameRule(**data)
    db.add(r)
    db.commit()
    return r


# ---------- 清洗规则 ----------

def test_clean_rule_applies_on_import_and_rename(db, fname_cleanup):
    _add(db, name="测试_去副本", regex=r"副本|\(\d+\)", replacement="", priority=10)
    p = settings.inbox_root / "销售合同副本(1).txt"
    p.write_text("销售合同\n合同编号：XS-2026-901\n正文", encoding="utf8")
    doc = pipeline.register(db, p)
    assert doc is not None
    # 登记入库时：原始名保留可追溯，展示名按清洗规则处理（不触发识别/归档）
    assert doc.original_filename == "销售合同副本(1).txt"
    assert doc.current_filename == "销售合同.txt"
    logs = db.query(OperationLog).filter(OperationLog.document_id == doc.id, OperationLog.op == "import").all()
    assert any("文件名清洗" in (x.detail or "") for x in logs)

    new_name = pipeline.rename(db, doc, "新名字副本")
    assert new_name == "新名字.txt"


def test_clean_rules_run_in_priority_order(db, fname_cleanup):
    _add(db, name="测试_先加前缀", regex="^", replacement="A_", priority=1)
    _add(db, name="测试_后替换", regex="^A_", replacement="B_", priority=2)
    assert rules_service.apply_filename_rules(db, "合同.pdf") == "B_合同.pdf"


# ---------- 直达规则 ----------

def test_direct_rule_archives_without_ocr(db, fname_cleanup, monkeypatch):
    cat = db.query(Category).filter(Category.path == "合同/销售合同").first()
    assert cat is not None
    # 隔离默认 4 条业务编码直达规则：只保留本用例自己的规则，行为可控
    db.query(FilenameRule).filter(FilenameRule.kind == "direct").update({"enabled": False})
    _add(db, name="测试_直达销售", kind="direct", regex=r"^ZZTEST_XS", category_id=cat.id,
         document_type="销售合同", confidence=0.99, priority=10)
    db.commit()

    def _boom(_path):
        raise AssertionError("直达规则命中后不应调用 parse_file/OCR")

    monkeypatch.setattr(pipeline_module, "parse_file", _boom)
    p = settings.inbox_root / "ZZTEST_XS_20260101_001.txt"
    p.write_text("这里的内容不应被读取", encoding="utf8")

    doc = pipeline.process_file(db, p)
    assert doc is not None
    assert doc.status == STATUS_ARCHIVED
    assert doc.document_type == "销售合同"
    assert doc.archived_category_id == cat.id
    detail = doc.confidence_detail or {}
    assert detail.get("where") == "filename_rule"
    assert detail.get("skipped_ocr") is True
    assert "销售合同" in doc.current_path.replace("\\", "/")
    # 没有生成文本正文（未解析）
    assert doc.text is None or (doc.text.text or "") == ""
    run = db.query(RecognitionRun).filter(RecognitionRun.document_id == doc.id).order_by(RecognitionRun.id.desc()).first()
    assert run is not None and run.ocr_attempted is False and run.predicted_type == "销售合同"


def test_direct_rule_priority_and_disabled(db, fname_cleanup):
    inv = db.query(Category).filter(Category.path == "财务/发票").first()
    st = db.query(Category).filter(Category.path == "合同/结算单").first()
    db.query(FilenameRule).filter(FilenameRule.kind == "direct").update({"enabled": False})
    _add(db, name="测试_停用更高优先", kind="direct", regex=r"^ZZTEST_ZZ", category_id=st.id,
         document_type="结算单", priority=1, enabled=False)
    _add(db, name="测试_低优先", kind="direct", regex=r"^ZZTEST_ZZ", category_id=st.id,
         document_type="结算单", priority=50)
    _add(db, name="测试_高优先", kind="direct", regex=r"^ZZTEST_ZZ", category_id=inv.id,
         document_type="发票", priority=10)
    db.commit()

    hit = rules_service.match_direct_rule(db, "ZZTEST_ZZ_001.pdf")
    assert hit is not None and hit.document_type == "发票" and hit.category_id == inv.id
    assert rules_service.match_direct_rule(db, "不匹配.pdf") is None


def test_default_direct_rules_seeded_for_legacy_codes(db):
    rows = db.query(FilenameRule).filter(FilenameRule.kind == "direct", FilenameRule.regex == "SJWLXS").all()
    assert rows, "默认应种子旧版业务编码直达规则（SJWLXS 等）"
    hit = rules_service.match_direct_rule(db, "SJWLXS_20260101_销售合同.pdf")
    assert hit is not None and hit.document_type == "合同"
    cat = db.query(Category).filter(Category.path == "合同/销售合同").first()
    assert hit.category_id == cat.id
    hit2 = rules_service.match_direct_rule(db, "sjwlxs_lowercase.pdf")
    assert hit2 is not None, "直达匹配应忽略大小写"


def test_direct_rule_low_confidence_falls_back_to_review(db, fname_cleanup):
    cat = db.query(Category).filter(Category.path == "合同/销售合同").first()
    db.query(FilenameRule).filter(FilenameRule.kind == "direct").update({"enabled": False})
    _add(db, name="测试_低置信直达", kind="direct", regex=r"^ZZTEST_LOW", category_id=cat.id,
         document_type="销售合同", confidence=0.5, priority=10)
    db.commit()
    p = settings.inbox_root / "ZZTEST_LOW_001.txt"
    p.write_text("随手记录，没有合同要素", encoding="utf8")
    doc = pipeline.process_file(db, p)
    assert doc.status == STATUS_NEED_REVIEW
    assert doc.document_type == "销售合同"


# ---------- API 校验与模拟器 ----------

def test_filename_rule_api_validation(client, db, fname_cleanup):
    r = client.post("/api/rules/filename", json={"name": "测试_坏正则", "kind": "clean", "regex": "("})
    assert r.status_code == 400
    r = client.post("/api/rules/filename", json={"name": "测试_缺目标", "kind": "direct", "regex": "^X"})
    assert r.status_code == 400
    r = client.post("/api/rules/filename", json={"name": "测试_坏分类", "kind": "direct", "regex": "^X",
                                                 "category_id": 999999})
    assert r.status_code == 400
    r = client.post("/api/rules/filename", json={"name": "测试_坏类型", "kind": "other", "regex": "^X"})
    assert r.status_code == 400

    r = client.post("/api/rules/filename", json={"name": "测试_合法直达", "kind": "direct", "regex": "^ZZOK",
                                                 "document_type": "销售合同", "confidence": 0.99})
    assert r.status_code == 200, r.text
    listed = client.get("/api/rules/filename").json()
    row = next(x for x in listed if x["name"] == "测试_合法直达")
    assert row["kind"] == "direct" and row["document_type"] == "销售合同"
    # 启用开关往返
    r = client.put(f"/api/rules/filename/{row['id']}", json={**row, "enabled": False})
    assert r.status_code == 200 and r.json()["ok"] is True


def test_simulate_reports_direct_rule_and_cleaned_name(client, db, fname_cleanup):
    _add(db, name="测试_去副本模拟", regex=r"副本", replacement="", priority=5)
    r = client.post("/api/rules/simulate", json={"filename": "SJWLXS_合同副本.pdf", "text": ""})
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["cleaned_filename"] == "SJWLXS_合同.pdf"
    assert data["direct_rule"] is not None
    assert data["result"]["document_type"] == "合同"
    assert data["result"]["category_path"] == "合同/销售合同"
    assert data["result"]["detail"]["where"] == "filename_rule"
    assert data["decision"] == "auto_archive"
    assert data["field_issues"] == []


def test_simulate_decision_follows_settings_threshold(client, monkeypatch):
    monkeypatch.setattr(settings, "AUTO_ARCHIVE_THRESHOLD", 0.99)
    r = client.post("/api/rules/simulate", json={"filename": "普通文件.txt", "text": "发票 价税合计 100 元 开票日期 2026-01-01"})
    data = r.json()
    conf = data["result"]["confidence"]
    expected = ("auto_archive" if conf >= 0.99 else "review" if conf >= settings.REVIEW_THRESHOLD else "manual")
    if data["field_issues"]:
        expected = "review"
    assert data["decision"] == expected


# ---------- 预演与真实一致 ----------

def test_dry_run_direct_rule_skips_parse_and_confirms_archive(db, fname_cleanup, monkeypatch):
    cat = db.query(Category).filter(Category.path == "合同/销售合同").first()
    p = settings.inbox_root / "SJWLXS_dryrun_001.txt"
    p.write_text("无需被读取的内容", encoding="utf8")

    def _boom(_path):
        raise AssertionError("预演命中直达规则后不应解析/OCR")

    monkeypatch.setattr(dry_run, "parse_file", _boom)
    monkeypatch.setattr(pipeline_module, "parse_file", _boom)
    preview = dry_run.preview_dir(db, str(settings.inbox_root))
    item = preview["items"][0]
    assert item["action"] == "archive"
    assert item["document_type"] == "合同"
    assert item["category_id"] == cat.id

    from backend.schemas import DryRunConfirmItem

    res = dry_run.confirm_batch(db, str(settings.inbox_root), [DryRunConfirmItem(**{
        "source_path": item["source_path"], "source_sha256": item["source_sha256"],
        "source_size": item["source_size"], "action": item["action"],
        "document_type": item["document_type"], "category_id": item["category_id"],
        "filename": item["suggested_name"], "target_path": item["target_path"],
        "transfer_mode": item["transfer_mode"],
    })])
    assert len(res["executed"]) == 1 and not res["errors"]
    doc = db.get(Document, res["executed"][0]["document_id"])
    assert doc.status == STATUS_ARCHIVED
    assert "销售合同" in doc.current_path.replace("\\", "/")