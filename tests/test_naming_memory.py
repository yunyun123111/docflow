"""命名格式学习（命名记忆）：从已改好的文件名反推格式，并用它给后续文件命名。

覆盖反推算法、投票生效优先级、改名/审核两条学习入口、历史回填，以及几条
「宁可学不到也不学错」的守卫（脏名、数字字面量、和现有模板等价）。
"""
from __future__ import annotations

import time
from pathlib import Path

import pytest

FIELDS = {
    "日期": ("2026-03-05", 0.9),
    "公司名称": ("青岛中资国际贸易有限公司", 0.9),
    "对方单位": ("北方钢铁贸易有限公司", 0.9),
    "合同编号": ("XS-2026-0088", 0.9),
    "金额": ("350000.00", 0.9),
}


def _derive(name: str, doc_type: str = "销售合同", category_path: str = "合同/销售合同",
            original: str = "IMG_8823") -> str | None:
    """从「改好的名字 + 这份文档的字段」反推命名格式；original 是它改名前的原名。"""
    from backend.services import naming_memory

    return naming_memory.derive_template(name, FIELDS, doc_type, category_path, original)


# ---------- 反推 ----------
@pytest.mark.parametrize("filename,original,expected", [
    ("XS-2026-0088_青岛中资国际贸易.pdf", "IMG_8823", "{contract_no}_{company:short}"),
    ("2026年03月05日_XS-2026-0088_销售合同.pdf", "IMG_8823", "{date:cn}_{contract_no}_{type}"),
    ("北方钢铁贸易有限公司_350000_20260305.pdf", "IMG_8823", "{counterparty}_{amount:int}_{date}"),
    ("XS-2026-0088_销售合同_2026-03-05_001.pdf", "IMG_8823", "{contract_no}_{type}_{date:dashed}"),
    ("20260305_XS-2026-0088_扫描件_1.pdf", "扫描件_1", "{date}_{contract_no}_{title}"),
    ("XS-2026-0088.pdf", "IMG_8823", "{contract_no}"),
    ("XS-2026-0088 销售合同.pdf", "IMG_8823", "{contract_no} {type}"),
])
def test_derive_recovers_placeholder_format(filename, original, expected):
    assert _derive(filename, original=original) == expected


@pytest.mark.parametrize("filename,original", [
    ("报销单-最终版.pdf", "IMG_8823"),        # 没有任何字段值能解释：临时起意的名字，不该固化
    ("合同.pdf-1.pdf", "合同.pdf"),          # 脏名：会把 .pdf-1 当固定字面量学进去
    ("销售合同_XS-2026-0088_35万.pdf", "IMG_8823"),   # 数字字面量来自这一份的内容
    ("对账单-2026-07-北方钢铁.pdf", "IMG_8823"),      # 2026-07 不是这份日期的任何已知写法
])
def test_derive_refuses_names_that_would_poison_the_format(filename, original):
    assert _derive(filename, original=original) is None


def test_descriptive_rename_learns_title():
    """把名字改回描述性原名（含内容数字）应学成 {title}，而不是因数字字面量被拒。"""
    from backend.services import naming_memory

    original = "瑞虎 5000吨 货权 12.09 陕建"
    fields = {"合同编号": ("SDQYJ-1", 0.9)}
    t = naming_memory.derive_template(original + ".pdf", fields, "提货单", "业务/提货单", original)
    assert t == "{title}", t


def test_custom_field_rename_learns_field_placeholder():
    from backend.services import naming_memory

    fields = {"船名": ("瑞虎", 1.0), "合同编号": ("SDQYJ-1", 0.9)}
    t = naming_memory.derive_template("瑞虎_SDQYJ-1.pdf", fields, "提货单", "业务/提货单", "IMG_1")
    assert t == "{field:船名}_{contract_no}", t


def test_derive_renders_back_exactly(db):
    """反推出的格式必须能原样渲染回这个名字，否则说明有片段被丢了。"""
    from backend.services import naming, naming_memory

    template = _derive("XS-2026-0088_青岛中资国际贸易.pdf")
    rebuilt = naming.render_name(template, FIELDS, ".pdf", "销售合同", "合同/销售合同",
                                 original="IMG_8823")
    assert rebuilt == "XS-2026-0088_青岛中资国际贸易.pdf"
    assert naming_memory.derive_template("XS-2026-0088_青岛中资国际贸易.txt", FIELDS,
                                         "销售合同", "合同/销售合同", "IMG_8823") \
        == "{contract_no}_{company:short}"


# ---------- 生效优先级 ----------
def test_resolve_choice_prefers_learned_over_configured_template(db):
    from backend.models import NamingPattern, RenameTemplate
    from backend.services import naming

    db.add(RenameTemplate(name="发票", document_type="发票", pattern="发票_{date}"))
    db.commit()
    assert naming.resolve_choice(db, "发票").source == naming.SOURCE_TEMPLATE

    db.add(NamingPattern(document_type="发票", pattern="{contract_no}_{amount:int}",
                         support=2, evidence="[]", doc_ids="[]"))
    db.commit()
    choice = naming.resolve_choice(db, "发票")
    assert choice.source == naming.SOURCE_LEARNED and choice.pattern == "{contract_no}_{amount:int}"

    other = naming.resolve_choice(db, "银行回单")
    assert other.source == naming.SOURCE_DEFAULT and other.pattern == "{date}_{contract_no}_{title}"


def test_highest_support_wins_and_disabled_falls_back(db):
    from backend.models import NamingPattern
    from backend.services import naming

    low = NamingPattern(document_type="结算单", pattern="{contract_no}", support=1,
                        evidence="[]", doc_ids="[]")
    high = NamingPattern(document_type="结算单", pattern="{date}_{contract_no}", support=3,
                         evidence="[]", doc_ids="[]")
    db.add_all([low, high])
    db.commit()
    assert naming.resolve_choice(db, "结算单").pattern_id == high.id

    high.enabled = False
    db.commit()
    assert naming.resolve_choice(db, "结算单").pattern_id == low.id
    high.enabled = low.enabled = False
    db.commit()
    assert naming.resolve_choice(db, "结算单").source == naming.SOURCE_DEFAULT


def test_universal_pattern_is_the_fallback(db):
    from backend.models import NamingPattern
    from backend.services import naming

    db.add(NamingPattern(document_type="", pattern="{contract_no}_{type}", support=5,
                         evidence="[]", doc_ids="[]"))
    db.commit()
    choice = naming.resolve_choice(db, "提货单")
    assert choice.source == naming.SOURCE_LEARNED and choice.document_type == "" \
        if hasattr(choice, "document_type") else choice.pattern == "{contract_no}_{type}"


def test_record_usage_counts_only_learned(db):
    from backend.models import NamingPattern
    from backend.services import naming

    p = NamingPattern(document_type="报价单", pattern="{contract_no}", support=1,
                      evidence="[]", doc_ids="[]", usage_count=0)
    db.add(p)
    db.commit()
    naming.record_usage(db, naming.TemplateChoice(p.pattern, naming.SOURCE_LEARNED, p.id))
    naming.record_usage(db, naming.TemplateChoice("{date}", naming.SOURCE_DEFAULT))
    db.refresh(p)
    assert p.usage_count == 1


# ---------- 学习入口 ----------
def _archive_one(client, tmp_base, sub: str, name: str, text: str):
    from backend.models import Document

    src = Path(tmp_base) / sub
    src.mkdir(parents=True, exist_ok=True)
    (src / name).write_text(text, encoding="utf-8")
    for _ in range(200):
        job = client.get(f"/api/processing/jobs/{client.post('/api/processing/jobs', json={'source_dir': str(src), 'recursive': True}).json()['id']}").json()
        if job["status"] != "running":
            break
        time.sleep(0.05)
    return src


def test_manual_rename_learns_and_names_the_next_file(client, db, tmp_base):
    """用户改一次名字，下一份同类文件就照这个格式叫——这条是整件事的验收标准。"""
    from backend.config import settings
    from backend.models import Document, NamingPattern

    src = Path(tmp_base) / "naming"
    src.mkdir(parents=True, exist_ok=True)
    (src / "改名练习88.txt").write_text(
        "销售合同\n合同编号：XS-2026-8801\n甲方：某某科技有限公司\n乙方：北方钢铁贸易有限公司\n"
        "签订日期：2026-03-05\n合同金额：¥350,000.00\n双方约定按季度结算。", encoding="utf-8")
    _wait(client, client.post("/api/processing/jobs",
                              json={"source_dir": str(src), "recursive": True}).json()["id"])

    db.expire_all()
    first = db.query(Document).filter(Document.original_filename == "改名练习88.txt").first()
    assert first.status == "archived", first.confidence_detail
    # 默认模板 {date}_{contract_no}_{title}：把原始文件名整段拖进了标题位，又长又难认
    default_name = Path(first.current_path).name
    assert default_name == "20260305_XS-2026-8801_改名练习88.txt", default_name

    # 用户不满意默认格式，手工改成「合同号在前」
    r = client.post(f"/api/documents/{first.id}/rename", json={"filename": "XS-2026-8801_20260305"})
    assert r.status_code == 200, r.text
    db.expire_all()
    rows = client.get("/api/memory/naming").json()
    assert len(rows) == 1, rows
    assert rows[0]["pattern"] == "{contract_no}_{date}"
    assert rows[0]["document_type"] == "合同"
    assert rows[0]["is_active"] is True
    assert rows[0]["support"] == 1
    assert Path(first.current_path).name == "XS-2026-8801_20260305.txt"

    # 第二份：合同号、日期、原名全都不同，但格式应当自动跟上
    (src / "改名练习99.txt").write_text(
        "销售合同\n合同编号：XS-2026-8802\n甲方：某某科技有限公司\n乙方：东方能源集团\n"
        "签订日期：2026-04-11\n合同金额：¥120,000.00\n双方约定按月结算。", encoding="utf-8")
    _wait(client, client.post("/api/processing/jobs",
                              json={"source_dir": str(src), "recursive": True}).json()["id"])

    db.expire_all()
    second = db.query(Document).filter(Document.original_filename == "改名练习99.txt").first()
    assert second.status == "archived"
    assert Path(second.current_path).name == "XS-2026-8802_20260411.txt", second.current_filename
    pattern = db.get(NamingPattern, rows[0]["id"])
    assert pattern.usage_count == 1   # 第二份是靠它命名的


def _wait(client, job_id, timeout=20):
    for _ in range(timeout * 10):
        job = client.get(f"/api/processing/jobs/{job_id}").json()
        if job["status"] != "running":
            return job
        time.sleep(0.1)
    raise AssertionError("任务超时")


def test_review_typed_filename_also_learns(client, db, tmp_base):
    """审核时手填的文件名同样是一次标注。"""
    from backend.models import Document, NamingPattern

    src = Path(tmp_base) / "typed"
    src.mkdir(parents=True, exist_ok=True)
    (src / "无题扫描件.txt").write_text(
        "仓储服务费用明细表\n出库单号：CK0702\n出单日期：2026年08月03日\n合计金额：1200.00 元\n"
        "货主：北方钢铁贸易有限公司\n托盘费 1200.00 元 装卸费 800.00 元 合计金额 2000.00 元\n"
        "本表一式两份，双方各执一份，签字后生效。仓储服务费用明细表。\n", encoding="utf-8")
    _wait(client, client.post("/api/processing/jobs",
                              json={"source_dir": str(src), "recursive": True}).json()["id"])
    db.expire_all()
    doc = db.query(Document).filter(Document.original_filename == "无题扫描件.txt").first()
    assert doc.status == "need_review", doc.confidence_detail

    doc_no = next((f.value for f in doc.fields if f.name == "单据编号"), None)
    assert doc_no, {f.name: f.value for f in doc.fields}
    typed = f"{doc_no}_明细"
    r = client.post(f"/api/review/{doc.id}/approve",
                    json={"document_type": "仓储服务费用明细", "filename": typed})
    assert r.status_code == 200, r.text
    rows = db.query(NamingPattern).all()
    assert len(rows) == 1
    assert rows[0].document_type == "仓储服务费用明细"
    assert rows[0].pattern == "{doc_no}_明细"


def test_learning_skips_name_the_baseline_already_produces(db, tmp_base):
    """默认模板本来就会取这个名字：没有新信息，不该攒出一条同义格式。"""
    from backend.config import settings
    from backend.models import Document, DocumentField
    from backend.services import naming, naming_memory

    doc = Document(id=1, original_filename="扫描件.txt", current_filename="扫描件.txt",
                   original_path=str(Path(tmp_base) / "扫描件.txt"),
                   current_path=str(Path(tmp_base) / "扫描件.txt"),
                   document_type="合同", status="archived")
    db.add(doc)
    db.commit()
    for name, (value, conf) in {"合同编号": ("XS-1", 0.9), "日期": ("2026-03-05", 0.9)}.items():
        db.add(DocumentField(document_id=doc.id, name=name, value=value, source="rule", confidence=conf))
    db.commit()

    same = naming.render_name(settings.RENAME_TEMPLATE,
                              {"合同编号": ("XS-1", 0.9), "日期": ("2026-03-05", 0.9)},
                              ".txt", "合同", "合同/销售合同", original="扫描件")
    assert naming_memory.learn(db, doc, same) is None
    assert naming_memory.learn(db, doc, "XS-1_20260305.txt") is not None
    assert naming_memory.learn(db, doc, "随手起的名字.txt") is None


def test_same_format_from_two_docs_votes_once(db, tmp_base):
    from backend.models import Document, DocumentField, NamingPattern
    from backend.services import naming_memory

    ids = []
    for i, no in enumerate(("XS-1", "XS-2"), start=1):
        doc = Document(id=i, original_filename=f"IMG_{i}.txt", current_filename=f"IMG_{i}.txt",
                       original_path=str(Path(tmp_base) / f"IMG_{i}.txt"),
                       current_path=str(Path(tmp_base) / f"IMG_{i}.txt"),
                       document_type="合同", status="archived")
        db.add(doc)
        db.commit()
        db.add(DocumentField(document_id=doc.id, name="合同编号", value=no, source="rule",
                             confidence=0.9))
        db.commit()
        ids.append(doc.id)
        naming_memory.learn(db, doc, f"{no}_合同.txt")

    rows = db.query(NamingPattern).all()
    assert len(rows) == 1
    assert rows[0].pattern == "{contract_no}_{type}"
    assert rows[0].support == 2
    assert sorted(naming_memory._loads(rows[0].doc_ids, [])) == sorted(ids)
    # 同一份文档重复投（比如反复回填）不再加票
    again = db.query(Document).filter(Document.id == 1).one()
    naming_memory.learn(db, again, "XS-1_合同.txt")
    db.refresh(rows[0])
    assert rows[0].support == 2


# ---------- 接口 ----------
def test_naming_endpoints(client, db, tmp_base):
    from backend.models import Document, DocumentField

    doc = Document(id=9, original_filename="IMG_9.pdf", document_type="发票",
                   current_filename="FP-2026-1_1890.pdf",
                   current_path=str(Path(tmp_base) / "FP-2026-1_1890.pdf"),
                   original_path=str(Path(tmp_base) / "IMG_9.pdf"), status="archived")
    db.add(doc)
    db.commit()
    db.add(DocumentField(document_id=doc.id, name="合同编号", value="FP-2026-1", source="rule",
                         confidence=0.9))
    db.add(DocumentField(document_id=doc.id, name="金额", value="1890.00", source="rule",
                         confidence=0.9))
    db.commit()

    r = client.post("/api/memory/naming/backfill")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["scanned"] == 1 and body["patterns"] >= 1

    rows = client.get("/api/memory/naming").json()
    assert len(rows) == 1 and rows[0]["source"] == "backfill"
    assert rows[0]["preview"] == "FP-2026-1_1890.pdf"
    assert rows[0]["evidence"] == ["FP-2026-1_1890.pdf"]

    patched = client.patch(f"/api/memory/naming/{rows[0]['id']}",
                           json={"pattern": "{contract_no}", "note": "财务要求"}).json()
    assert patched["pattern"] == "{contract_no}" and patched["source"] == "manual"
    assert patched["note"] == "财务要求" and patched["is_active"] is True

    assert client.patch(f"/api/memory/naming/{rows[0]['id']}", json={"pattern": "  "}).status_code == 400
    assert client.delete(f"/api/memory/naming/{rows[0]['id']}").json() == {"ok": True}
    assert client.get("/api/memory/naming").json() == []


def test_backfill_reports_what_it_could_not_learn(client, db, tmp_base):
    from backend.models import Document

    for i, doc_type in enumerate(("合同", ""), start=1):
        path = Path(tmp_base) / f"bf_{i}.txt"
        path.write_text("随便写点什么", encoding="utf-8")
        db.add(Document(id=100 + i, original_filename=path.name, current_path=str(path),
                        original_path=str(path), document_type=doc_type, status="archived"))
    db.commit()
    body = client.post("/api/memory/naming/backfill").json()
    assert body["scanned"] == 2
    assert body["skipped"].get("无文档类型") == 1
