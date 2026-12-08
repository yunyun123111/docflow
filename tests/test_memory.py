"""自动学习记忆：格式样本（版式记忆）+ 识别模板（字段记忆）。

覆盖三层：指纹算法本身的区分度、样本命中后能否零 AI 自动归档、确认归档学到的模板
能否让下一份同类文件直接归档，以及管理接口的停用/删除。
"""
from __future__ import annotations

import time
from pathlib import Path

import pytest

# 同一张「仓储服务费用明细表」的两个月份：版式一致、内容全不同。
# 刻意避开所有内置规则关键词（发票/结算/入库/合同…），保证只能靠版式记忆命中。
STATEMENT_JULY = """华盛物流有限公司仓储服务费用明细表
货主：北方钢铁贸易有限公司    服务期间：2026年07月01日至2026年07月31日
仓库：唐山曹妃甸港区3号库    联系人：王建国    联系电话：13800001111
序号  到货日期  出库单号  货物名称  规格  数量(吨)  单价(元/吨)  金额(元)
1     2026-07-02  CK0702  铁矿粉  品位62  1200.500  35.00  42017.50
2     2026-07-05  CK0705  铁矿粉  品位62  980.250   35.00  34308.75
3     2026-07-09  CK0709  铜精矿  品位25  310.000   52.00  16120.00
4     2026-07-14  CK0714  铁矿粉  品位62  1500.000  35.00  52500.00
托盘费：1200.00 元    装卸费：8600.00 元    短驳费：4500.00 元
仓储费小计：144946.25 元    增值服务费小计：14300.00 元
合计金额（大写）：壹拾伍万玖仟贰佰肆拾陆元贰角伍分
说明：货到验收合格后30天内支付，逾期按日万分之五计违约金。
出单日期：2026年08月03日    银行账户：中国工商银行唐山分行 0406001234567890
制表：李慧    审核：张志强    客户签收：____________
本表一式两份，双方各执一份，签字后生效。
"""

STATEMENT_AUGUST = """华盛物流有限公司仓储服务费用明细表
货主：东方能源集团股份有限公司    服务期间：2026年08月01日至2026年08月31日
仓库：唐山曹妃甸港区5号库    联系人：陈敏    联系电话：13900002222
序号  到货日期  出库单号  货物名称  规格  数量(吨)  单价(元/吨)  金额(元)
1     2026-08-03  CK0803  铁矿粉  品位61  2100.300  35.00  73510.50
2     2026-08-07  CK0807  铝土矿  品位48  760.000   41.00  31160.00
3     2026-08-15  CK0815  铜精矿  品位25  420.600   52.00  21871.20
托盘费：1500.00 元    装卸费：10200.00 元    短驳费：5300.00 元
仓储费小计：126541.70 元    增值服务费小计：17000.00 元
合计金额（大写）：壹拾肆万叁仟伍佰肆拾壹元柒角整
说明：货到验收合格后30天内支付，逾期按日万分之五计违约金。
出单日期：2026年09月02日    银行账户：中国建设银行唐山分行 1300009876543210
制表：周涛    审核：张志强    客户签收：____________
本表一式两份，双方各执一份，签字后生效。
"""

INVOICE = """增值税专用发票
发票号码：04562100    开票日期：2026年05月20日
购买方：某某科技有限公司    销售方：北方钢铁贸易有限公司
纳税人识别号：91370200MA3XXXXXX    货物或应税劳务名称：铁矿粉
规格型号：品位62    数量：120吨    单价：780.00    金额：93600.00
合计金额：玖万叁仟陆佰元整    税率：13%    税额：12168.00
价税合计（大写）：壹拾万伍仟柒佰陆拾捌元整
开户行及账号：中国工商银行 1234567890
复核：刘芳    开票人：孙伟    销售方（章）
"""


DOC_TYPE = "仓储服务费用明细"


def _wait_job(client, job_id, timeout=20):
    for _ in range(timeout * 10):
        job = client.get(f"/api/processing/jobs/{job_id}").json()
        if job["status"] != "running":
            return job
        time.sleep(0.1)
    raise AssertionError("任务超时")


def _upload_sample(client, text: str, doc_type: str, category_id: int | None = None,
                   name: str = "仓储费用明细_7月.txt"):
    r = client.post("/api/memory/samples",
                    files={"file": (name, text.encode("utf-8"), "text/plain")},
                    data={"document_type": doc_type,
                          **({} if category_id is None else {"category_id": str(category_id)})})
    assert r.status_code == 200, r.text
    return r.json()["sample"]


# ---------- 版式指纹 ----------
def test_fingerprint_layers(db):
    from backend.services import memory

    fp = memory.build_fingerprint(STATEMENT_JULY, {"日期", "金额"})
    assert fp["labels"] and fp["grams"], fp["stats"]
    assert fp["anchors"] == ["日期", "金额"]
    assert fp["stats"]["lines"] > 10
    assert "序号" in fp["labels"] or "金额" in fp["labels"]


def test_layout_score_separates_same_form_from_other_forms(db):
    """同版式不同内容必须过阈值；别的单据版式必须留在阈值下面。"""
    from backend.config import settings
    from backend.services import memory

    base = memory.build_fingerprint(STATEMENT_JULY, {"日期", "金额"})
    same = memory.match_score(base, memory.build_fingerprint(STATEMENT_AUGUST, {"日期", "金额"}))
    other = memory.match_score(base, memory.build_fingerprint(INVOICE, {"日期", "金额", "单价"}))
    threshold = settings.SAMPLE_MATCH_THRESHOLD
    assert same >= threshold, (same, threshold)
    assert other < threshold - 0.1, (other, threshold)


def test_short_text_without_features_never_matches(db):
    from backend.services import memory

    fp = memory.build_fingerprint("仓储费", set())
    assert memory.match_score(fp, memory.build_fingerprint("仓储费", set())) == 0.0


# ---------- 样本：上传即学，模糊文件名也能自动归档 ----------
def test_uploaded_sample_archives_same_layout_document(client, db, tmp_base):
    from backend.config import settings
    from backend.models import Category, Document

    leaf = db.query(Category).filter(Category.name == "对账单").first()
    sample = _upload_sample(client, STATEMENT_JULY, "仓储服务费用明细", leaf.id)
    assert sample["learned"] is True
    assert sample["summary"]["labels"] > 5 and sample["summary"]["grams"] > 5

    # 名字完全没信息量：规则、关键词、类型都推不出来，只能靠版式记忆
    src = Path(tmp_base) / "layout"
    src.mkdir(parents=True, exist_ok=True)
    (src / "扫描件_0002.txt").write_text(STATEMENT_AUGUST, encoding="utf-8")
    job = _wait_job(client, client.post("/api/processing/jobs",
                                        json={"source_dir": str(src),
                                              "recursive": True}).json()["id"])
    assert job["archived"] == 1, job

    db.expire_all()
    doc = db.query(Document).filter(Document.original_filename == "扫描件_0002.txt").first()
    assert doc.document_type == "仓储服务费用明细"
    assert doc.suggested_category_id == leaf.id
    memory_detail = doc.confidence_detail["memory"]
    assert memory_detail["sample_kind"] == "layout"
    assert memory_detail["sample_id"] == sample["id"]
    assert doc.confidence >= settings.SAMPLE_AUTO_CONFIDENCE
    assert Path(doc.current_path).is_file()

    # 命中记票：学习页要能看到这条样本真的在起作用
    from backend.models import DocumentSample

    assert db.get(DocumentSample, sample["id"]).usage_count == 1


def test_disabled_sample_does_not_match(client, db):
    from backend.config import settings
    from backend.models import Document
    from backend.services import memory

    sample = _upload_sample(client, STATEMENT_JULY, "仓储服务费用明细")
    assert client.patch(f"/api/memory/samples/{sample['id']}", json={"enabled": False}).status_code == 200
    src = Path(settings.temp_dir) / "disabled"
    src.mkdir(parents=True, exist_ok=True)
    (src / "扫描件_停用.txt").write_text(STATEMENT_AUGUST, encoding="utf-8")
    _wait_job(client, client.post("/api/processing/jobs",
                                  json={"source_dir": str(src),
                                        "recursive": True}).json()["id"])
    db.expire_all()
    doc = db.query(Document).filter(Document.original_filename == "扫描件_停用.txt").first()
    assert doc.status == "need_review", doc.confidence_detail
    assert "memory" not in (doc.confidence_detail or {})
    assert memory.match_sample(db, STATEMENT_AUGUST, set())[0] is None


def test_sample_upload_rejects_unreadable_file(client, db):
    r = client.post("/api/memory/samples",
                    files={"file": ("空表.txt", "太短".encode("utf-8"), "text/plain")},
                    data={"document_type": "仓储服务费用明细"})
    assert r.status_code == 400
    assert "太短" in r.json()["detail"]


def test_backfill_fills_legacy_exact_only_sample(client, db, tmp_base):
    """升级前的样本只有精确指纹：回填要能从自带副本把三层特征补上。"""
    from backend.config import settings
    from backend.models import DocumentSample
    from backend.services import memory

    sample = _upload_sample(client, STATEMENT_JULY, "仓储服务费用明细")
    row = db.get(DocumentSample, sample["id"])
    row.labels, row.grams, row.anchors = "{}", "{}", "[]"
    db.commit()
    assert memory.sample_fingerprint(row) == {}

    r = client.post("/api/memory/samples/backfill")
    assert r.status_code == 200 and r.json()["updated"] == 1, r.text
    db.expire_all()
    assert memory.sample_fingerprint(db.get(DocumentSample, sample["id"]))


# ---------- 识别模板：确认归档学一次，下一份直接归 ----------
DATE_ONLY = """仓储服务费用明细表
货主：北方钢铁贸易有限公司
服务期间：2026年09月01日至2026年09月30日
出单日期：2026年10月05日
本表一式两份，双方各执一份，签字后生效。
"""


def _add_weak_rule(db, confidence: float = 0.62):
    """一条只能定类型、定不了归档的弱规则：让文件必然停在待审核。"""
    from backend.models import ClassifyRule

    db.query(ClassifyRule).filter(ClassifyRule.name == "仓储明细").delete(synchronize_session=False)
    db.add(ClassifyRule(name="仓储明细", pattern="仓储服务费用明细表", match_type="keyword",
                        field="any", document_type=DOC_TYPE, confidence=confidence))
    db.commit()


@pytest.fixture()
def weak_rule(db):
    _add_weak_rule(db)
    yield
    from backend.models import ClassifyRule

    db.query(ClassifyRule).filter(ClassifyRule.name == "仓储明细").delete(synchronize_session=False)
    db.commit()


def _make_pending_doc(db, base, text: str, name: str):
    """造一份已解析、已提字段、但停在待审核的文档（不走流水线，避免被自动归掉）。"""
    from backend.models import Document, DocumentText
    from backend.services import fields as fields_service
    from backend.services.pipeline import pipeline

    path = Path(base) / "pending" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    doc = Document(original_filename=name, current_filename=name,
                   original_path=str(path), current_path=str(path), file_type="txt",
                   status="need_review", document_type=DOC_TYPE)
    db.add(doc)
    db.commit()
    db.merge(DocumentText(document_id=doc.id, text=text, text_spaced=text))
    for field_name, (value, conf) in fields_service.extract(name, text).values.items():
        pipeline._set_field(db, doc.id, field_name, str(value), "rule", conf)
    db.commit()
    db.refresh(doc)
    return doc


def test_approve_learns_recognition_template(client, db, tmp_base):
    from backend.models import RecognitionTemplate
    from backend.services import memory

    doc = _make_pending_doc(db, tmp_base, STATEMENT_JULY, "仓储_7月.txt")
    r = client.post(f"/api/review/{doc.id}/approve",
                    json={"document_type": "仓储服务费用明细", "filename": "仓储费用_7月"})
    assert r.status_code == 200, r.text
    learning = r.json()["learning"]
    assert learning["document_type"] == "仓储服务费用明细"
    assert set(learning["require_fields"]) <= {"合同编号", "日期", "金额", "公司名称", "对方单位", "单价"}
    assert learning["require_fields"], learning

    rows = db.query(RecognitionTemplate).all()
    assert len(rows) == 1
    assert rows[0].usage_count == 0
    assert memory.loads(rows[0].require_fields, []) == learning["require_fields"]


def test_confirmed_type_autoarchives_next_document(client, db, tmp_base, weak_rule):
    """截图里那张卡的承诺：确认一次归档，下一份同类文件不再进人工审核。

    只靠识别模板，不靠格式样本——所以断言样本库必须还是空的。
    """
    from backend.config import settings
    from backend.models import Category, Document, DocumentSample

    leaf = db.query(Category).filter(Category.name == "对账单").first()
    src = Path(tmp_base) / "flow"
    src.mkdir(parents=True, exist_ok=True)
    (src / "仓储_7月.txt").write_text(STATEMENT_JULY, encoding="utf-8")
    job = _wait_job(client, client.post("/api/processing/jobs",
                                        json={"source_dir": str(src), "recursive": True}).json()["id"])
    assert job["need_review"] == 1, job

    db.expire_all()
    first = db.query(Document).filter(Document.original_filename == "仓储_7月.txt").first()
    assert first.confidence < settings.AUTO_ARCHIVE_THRESHOLD, first.confidence_detail
    r = client.post(f"/api/review/{first.id}/approve",
                    json={"category_id": leaf.id, "document_type": DOC_TYPE})
    assert r.status_code == 200, r.text
    template_id = r.json()["learning"]["template_id"]

    (src / "仓储_8月.txt").write_text(STATEMENT_AUGUST, encoding="utf-8")
    job2 = _wait_job(client, client.post("/api/processing/jobs",
                                         json={"source_dir": str(src), "recursive": True}).json()["id"])
    assert job2["archived"] == 1, job2

    db.expire_all()
    second = db.query(Document).filter(Document.original_filename == "仓储_8月.txt").first()
    assert second.status == "archived"
    assert second.archived_category_id == leaf.id
    assert second.confidence_detail["memory"]["template_id"] == template_id
    assert db.query(DocumentSample).count() == 0   # 版式记忆完全没参与

    row = client.get("/api/memory/templates").json()[0]
    assert row["id"] == template_id and row["usage_count"] == 1


def test_template_needs_every_required_field(db, tmp_base):
    from backend.services import memory

    doc = _make_pending_doc(db, tmp_base, STATEMENT_JULY, "仓储_7月.txt")
    tpl = memory.learn_template(db, doc)
    assert tpl is not None
    require = memory.loads(tpl.require_fields, [])
    assert require and memory.match_template(db, tpl.document_type, set(require)) is tpl
    assert memory.match_template(db, tpl.document_type, set(require) - {require[0]}) is None
    assert memory.match_template(db, "其他", set(require)) is None
    assert memory.match_template(db, tpl.document_type, set()) is None


def test_template_relearning_keeps_common_fields(db, tmp_base):
    """两次确认的字段要求取交集：只增不减会让模板最后一条也命中不了。"""
    from backend.services.fields import FIELD_CONTRACT_NO, FIELD_DATE
    from backend.services import memory

    wide = _make_pending_doc(db, tmp_base, STATEMENT_JULY, "仓储_7月.txt")
    first = memory.learn_template(db, wide)
    before = memory.loads(first.require_fields, [])
    assert len(before) == 3, before

    narrow = _make_pending_doc(db, tmp_base, DATE_ONLY, "仓储_9月.txt")
    again = memory.learn_template(db, narrow)
    assert again.id == first.id
    assert memory.loads(again.require_fields, []) == [FIELD_DATE]

    # 一个共同字段都没有时换成新的一组：留着永远凑不齐的要求，模板就成了死条目
    other = _make_pending_doc(db, tmp_base, STATEMENT_AUGUST, "仓储_10月.txt")
    third = memory.learn_template(db, other, anchors={FIELD_CONTRACT_NO})
    assert memory.loads(third.require_fields, []) == [FIELD_CONTRACT_NO]


def test_template_disable_and_delete(client, db, tmp_base):
    from backend.models import RecognitionTemplate

    doc = _make_pending_doc(db, tmp_base, STATEMENT_JULY, "仓储_7月.txt")
    client.post(f"/api/review/{doc.id}/approve", json={"document_type": "仓储服务费用明细"})
    rows = client.get("/api/memory/templates").json()
    assert len(rows) == 1 and rows[0]["usage_count"] == 0

    patched = client.patch(f"/api/memory/templates/{rows[0]['id']}",
                           json={"enabled": False, "require_fields": ["日期"]}).json()
    assert patched["enabled"] is False and patched["require_fields"] == ["日期"]
    assert client.delete(f"/api/memory/templates/{rows[0]['id']}").json() == {"ok": True}
    assert db.query(RecognitionTemplate).count() == 0


def test_memory_endpoints_shape(client, db, tmp_base):
    from backend.config import settings
    from backend.models import Category

    leaf = db.query(Category).filter(Category.name == "对账单").first()
    sample = _upload_sample(client, STATEMENT_JULY, DOC_TYPE, leaf.id)
    listed = client.get("/api/memory/samples").json()
    assert listed[0]["id"] == sample["id"]
    assert listed[0]["category_path"] == "财务/对账单"
    assert listed[0]["note"] == "手动上传学习"

    features = client.get(f"/api/memory/samples/{sample['id']}/features").json()
    assert features["labels"] and features["grams"]
    assert {"日期", "金额"} <= set(features["anchors"])

    fields_cfg = client.get("/api/memory/fields").json()
    assert [f["name"] for f in fields_cfg][0] == "合同编号"
    thresholds = client.get("/api/memory/thresholds").json()
    assert thresholds["sample_match_threshold"] == settings.SAMPLE_MATCH_THRESHOLD

    assert client.delete(f"/api/memory/samples/{sample['id']}").json() == {"ok": True}
    assert client.get("/api/memory/samples").json() == []
    assert not Path(sample["path"]).exists(), sample["path"]


def test_review_samples_endpoint_reports_learned_flag(client, db):
    sample = _upload_sample(client, STATEMENT_JULY, "仓储服务费用明细")
    rows = client.get("/api/review/samples").json()
    assert rows[0]["id"] == sample["id"] and rows[0]["learned"] is True


def test_legacy_exact_sample_still_matches_by_fingerprint(client, db):
    """老样本（只有精确指纹）不改行为：同内容仍然直接命中。"""
    from backend.models import DocumentSample
    from backend.services import memory

    sample = _upload_sample(client, STATEMENT_JULY, "仓储服务费用明细")
    row = db.get(DocumentSample, sample["id"])
    row.labels, row.grams, row.anchors = "{}", "{}", "[]"
    db.commit()
    hit = memory.match_sample(db, STATEMENT_JULY, set())
    assert hit[0].id == sample["id"] and hit[2] == "exact"
    assert memory.match_sample(db, STATEMENT_AUGUST, set())[0] is None
