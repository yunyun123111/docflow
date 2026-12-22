"""命名契约：缺失不冒充、低置信不入名、标题不重复、改字段后重算、契约对用户可见。

钉死的旧行为不在这里重复（见 test_naming_templates / test_naming_memory）：
一次改名即生效、{year}/{month} 是处理时间、公司简称保留城市字号前缀。
"""
from __future__ import annotations

import time
from datetime import datetime
from pathlib import Path

from backend.services import naming
from backend.services.fields import FIELD_CONTRACT_NO, FIELD_DATE

NOW = datetime(2026, 11, 26, 9, 0, 0)
HAS_DATE = {FIELD_DATE: ("2026-03-05", 0.9), FIELD_CONTRACT_NO: ("XS-2026-0088", 0.9)}
NO_DATE = {FIELD_CONTRACT_NO: ("XS-2026-0088", 0.9)}


# ---------------- 缺失不冒充处理当天 ----------------

def test_missing_date_is_skipped_not_faked_as_today():
    out = naming.render_name("{date}_{contract_no}", NO_DATE, ".pdf", now=NOW)
    assert out == "XS-2026-0088.pdf", out
    assert "20261126" not in out


def test_archived_date_is_explicit_opt_in():
    out = naming.render_name("{date:archived}_{contract_no}", NO_DATE, ".pdf", now=NOW)
    assert out == "20261126_XS-2026-0088.pdf", out


def test_doc_year_month_placeholders():
    out = naming.render_path("{category}/{year:doc}/{month:doc}", HAS_DATE, "合同", "合同/销售合同", NOW)
    assert out == ["销售合同", "2026", "03"], out
    # 缺文档日期时逐段跳过，不回落处理月
    assert naming.render_path("{category}/{year:doc}/{month:doc}", NO_DATE, "合同", "合同/销售合同", NOW) \
        == ["销售合同"]


def test_plain_year_month_stay_processing_time():
    assert naming.render_path("{year}/{month}", NO_DATE, "", "", NOW) == ["2026", "11"]


# ---------------- 低置信不入名 ----------------

def test_low_confidence_value_not_in_name():
    fields = {FIELD_CONTRACT_NO: ("80051234", 0.55), FIELD_DATE: ("2026-03-05", 0.9)}
    out = naming.render_name("{date}_{contract_no}", fields, ".pdf", now=NOW)
    assert out == "20260305.pdf", out
    assert "80051234" not in out


def test_manual_confidence_passes_gate():
    fields = {FIELD_CONTRACT_NO: ("XS-1", 1.0)}
    assert naming.render_name("{contract_no}", fields, ".pdf", now=NOW) == "XS-1.pdf"


def test_filename_identity_contract_no_enters_name():
    """整个文件名就是编号：那是用户 deliberate 的命名，不该被置信度门槛挡在名字外。"""
    from backend.services import fields as F

    cno = "HSYCXS（DD）-2026-0248"
    ex = F.extract(f"{cno}.txt", "矿石销售合同\n正文没有编号\n")
    assert ex.values[F.FIELD_CONTRACT_NO][0] == cno
    assert ex.values[F.FIELD_CONTRACT_NO][1] >= 0.6, ex.values
    out = naming.render_name("{date}_{contract_no}_{title}", ex.values, ".txt",
                             original=cno, now=NOW)
    assert out.count("HSYCXS") == 1, out


def test_gate_is_configurable(monkeypatch):
    from backend.config import settings

    fields = {FIELD_CONTRACT_NO: ("80051234", 0.55)}
    monkeypatch.setattr(settings, "NAMING_MIN_FIELD_CONFIDENCE", 0.5)
    assert naming.render_name("{contract_no}", fields, ".pdf", now=NOW) == "80051234.pdf"


def test_custom_field_usable_in_name():
    """补录的业务字段通过 {field:名称} 进入文件名——添加字段才有实际用途。"""
    fields = {"船名": ("瑞虎", 1.0), FIELD_CONTRACT_NO: ("XS-1", 0.9)}
    assert naming.render_name("{field:船名}_{contract_no}", fields, ".pdf", now=NOW) == "瑞虎_XS-1.pdf"


def test_custom_field_missing_skips_segment():
    fields = {FIELD_CONTRACT_NO: ("XS-1", 0.9)}
    assert naming.render_name("{field:船名}_{contract_no}", fields, ".pdf", now=NOW) == "XS-1.pdf"


# ---------------- 标题不重复 / 去残留 ----------------

def test_title_does_not_repeat_date_or_contract_no():
    fields = {FIELD_DATE: ("2026-03-05", 0.9), FIELD_CONTRACT_NO: ("HSYCXS（DD）-2026-0236", 0.9)}
    out = naming.render_name("{date}_{contract_no}_{title}", fields, ".txt",
                             original="20260305_销售合同.pdf", now=NOW)
    assert out == "20260305_HSYCXS（DD）-2026-0236_销售合同.txt", out
    assert out.count("20260305") == 1


def test_title_strips_extension_residue():
    out = naming.render_name("{title}", {}, ".pdf", original="合同.pdf-1", now=NOW)
    assert out == "合同.pdf", out


def test_title_keeps_meaningful_digits():
    out = naming.render_name("{date}_{title}", HAS_DATE, ".txt", original="改名练习88", now=NOW)
    assert out == "20260305_改名练习88.txt", out


# ---------------- 公司简称 ----------------

def test_company_short_drops_region_and_branch():
    assert naming.company_short("华山云创供应链科技（山西）有限公司") == "华山云创供应链科技"
    assert naming.company_short("中国建设银行股份有限公司太原分行") == "中国建设银行太原"


def test_company_short_keeps_city_brand_prefix():
    assert naming.company_short("青岛中资国际贸易有限公司") == "青岛中资国际贸易"


# ---------------- 契约可见 ----------------

def test_explain_reports_why_segments_are_empty():
    infos = naming.explain("{date}_{contract_no}_{amount}", NO_DATE, now=NOW)
    by = {i["token"]: i for i in infos}
    assert by["date"]["reason"] == "no_doc_date" and by["date"]["value"] == ""
    assert by["contract_no"]["reason"] == "ok"
    assert by["amount"]["reason"] == "missing"


def test_explain_flags_low_confidence():
    infos = naming.explain("{contract_no}", {FIELD_CONTRACT_NO: ("80051234", 0.55)}, now=NOW)
    assert infos[0]["reason"] == "low_confidence"


# ---------------- 改字段后重算归档名 ----------------

def _wait(client, job_id, timeout=20):
    for _ in range(timeout * 10):
        j = client.get(f"/api/processing/jobs/{job_id}").json()
        if j["status"] != "running":
            return j
        time.sleep(0.1)
    raise AssertionError("任务超时")


def _archive(client, db, tmp_base, name, text):
    from backend.models import Document

    src = Path(tmp_base) / "naming_contract"
    src.mkdir(parents=True, exist_ok=True)
    (src / name).write_text(text, encoding="utf-8")
    _wait(client, client.post("/api/processing/jobs",
                              json={"source_dir": str(src), "recursive": True}).json()["id"])
    db.expire_all()
    return db.query(Document).filter(Document.original_filename == name).first()


CONTRACT = ("销售合同\n合同编号：XS-2026-0088\n甲方：某某科技有限公司\n乙方：北方钢铁贸易有限公司\n"
            "签订日期：2026-03-05\n合同金额：¥350,000.00\n双方约定按季度结算。")


def test_patch_field_rerenders_archived_name(client, db, tmp_base):
    doc = _archive(client, db, tmp_base, "重算88.txt", CONTRACT)
    assert doc.status == "archived"
    assert "XS-2026-0088" in doc.current_filename
    r = client.patch(f"/api/documents/{doc.id}", json={"fields": {"合同编号": "XS-2026-9999"}})
    assert r.status_code == 200, r.text
    db.expire_all()
    from backend.models import Document

    doc = db.get(Document, doc.id)
    assert "XS-2026-9999" in doc.current_filename, doc.current_filename
    assert "XS-2026-0088" not in doc.current_filename
    assert Path(doc.current_path).is_file()


def test_rerender_does_not_pollute_naming_learning(client, db, tmp_base):
    from backend.models import NamingPattern

    doc = _archive(client, db, tmp_base, "不学习88.txt", CONTRACT)
    client.patch(f"/api/documents/{doc.id}", json={"fields": {"合同编号": "XS-2026-7777"}})
    assert db.query(NamingPattern).count() == 0


def test_detail_exposes_naming_preview_and_explain(client, db, tmp_base):
    doc = _archive(client, db, tmp_base, "预览88.txt", CONTRACT)
    body = client.get(f"/api/documents/{doc.id}").json()
    assert body["naming"]["preview"] == doc.current_filename
    assert body["naming"]["pattern"]
    assert isinstance(body["naming"]["explain"], list)
    assert all({"token", "value", "reason"} <= set(i) for i in body["naming"]["explain"])


# ---------------- 扫描件原名噪声 ----------------

def test_scanner_filename_title_is_dropped():
    fields = {FIELD_DATE: ("2026-12-08", 0.92),
              FIELD_CONTRACT_NO: ("SJWLXS（00)-2026-YC0721", 0.92)}
    out = naming.render_name("{date}_{contract_no}_{title}", fields, ".pdf",
                             original="扫描全能王 2026-12-10 16.36.pdf", now=NOW)
    assert out == "20261208_SJWLXS（00)-2026-YC0721.pdf", out


def test_scanner_prefix_variants_cleaned():
    for raw in ("扫描全能王 2026-12-10 16.36.pdf", "CamScanner 2026-12-10 16.36.pdf",
                "夸克扫描王_20261210_1636.pdf", "2026年12月10日 16.36.pdf"):
        assert naming._title_value(raw, "", ()) == "", raw


def test_business_title_numbers_are_kept():
    """普通业务名里的数字（比如「12.09」）不是扫描时间，不能被误删。"""
    assert naming._title_value("瑞虎 5000吨 货权 12.09 陕建.pdf", "", ()) == "瑞虎 5000吨 货权 12.09 陕建"