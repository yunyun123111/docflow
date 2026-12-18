"""字段证据与候选竞争：取数不再是「第一个命中就赢」，且每个值都能反查出处。

覆盖三件事：
1. 候选竞争 —— 强标签压过先出现的弱标签，正文明示压过文件名猜测；
2. 证据落库 —— snippet/偏移/页码/落选候选都能拿到；
3. 人工修正后出处失效 —— 值改了，旧出处不能继续挂着冒充依据。
"""
from __future__ import annotations

import time
from pathlib import Path

from backend.services import fields as F


def _ev(ex, name):
    return ex.evidence.get(name) or {}


def _cand_values(ex, name):
    return [c["value"] for c in _ev(ex, name).get("candidates", [])]


# ---------------- 候选竞争 ----------------

def test_strong_label_beats_earlier_weak_label():
    """先出现的裸「金额」不该压过后面明确写着「合同总金额」的那个数。"""
    body = "备注：金额：100.00元\n正文若干。\n合同总金额：7990500.00元\n"
    ex = F.extract("合同.txt", body)
    assert ex.values[F.FIELD_AMOUNT][0] == "7990500.00", ex.values
    assert "100.00" in _cand_values(ex, F.FIELD_AMOUNT), _ev(ex, F.FIELD_AMOUNT)


def test_body_label_beats_filename_pattern_guess():
    """文件名里 0.55 的裸模式猜测，不该压过正文明确的「合同编号：」。"""
    ex = F.extract("XS202608001.pdf", "销售合同\n合同编号：HSYCXS（DD）-2026-0236\n")
    assert ex.values[F.FIELD_CONTRACT_NO][0] == "HSYCXS（DD）-2026-0236", ex.values
    assert _ev(ex, F.FIELD_CONTRACT_NO)["where"] == "text"


def test_filename_still_wins_when_body_has_nothing():
    ex = F.extract("HSYCXS（DD）-2026-0236.pdf", "扫描件正文没有编号\n")
    assert ex.values[F.FIELD_CONTRACT_NO][0] == "HSYCXS（DD）-2026-0236"
    assert _ev(ex, F.FIELD_CONTRACT_NO)["where"] == "filename"


def test_batch_amount_preferred_over_cumulative():
    """归集要把同类单据金额相加，取「累计」会让多张结算单重复计数；
    但累计值必须作为候选可见，用户能看出这里存在两种口径。"""
    body = "结算单\n本次结算金额：350000.00元\n累计结算金额：1200000.00元\n"
    ex = F.extract("结算单.txt", body)
    assert ex.values[F.FIELD_AMOUNT][0] == "350000.00", ex.values
    assert "1200000.00" in _cand_values(ex, F.FIELD_AMOUNT), _ev(ex, F.FIELD_AMOUNT)


def test_unit_price_is_not_a_candidate_for_total():
    body = "单价 799.05元/湿吨\n数量 10000吨\n"
    ex = F.extract("合同.txt", body)
    assert "799.05" not in _cand_values(ex, F.FIELD_AMOUNT), _ev(ex, F.FIELD_AMOUNT)


# ---------------- 证据内容 ----------------

def test_snippet_shows_the_label_that_produced_the_value():
    ex = F.extract("合同.txt", "合同总金额：7990500.00元\n")
    ev = _ev(ex, F.FIELD_AMOUNT)
    assert "合同总金额" in ev["snippet"], ev
    assert ev["kind"] == "strong_label"


def test_span_points_at_the_value_in_text():
    body = "前言若干。\n合同编号：HSYCXS（DD）-2026-0236\n后续条款。"
    ex = F.extract("合同.txt", body)
    ev = _ev(ex, F.FIELD_CONTRACT_NO)
    assert ev["where"] == "text"
    assert "HSYCXS" in body[ev["start"]:ev["end"]], (ev, body[ev["start"]:ev["end"]])


def test_derived_total_is_labelled_as_derived():
    """单价×数量凑出来的总额必须标明是推导值，不能冒充明示总额。"""
    ex = F.extract("合同.txt", "销售合同\n单价 799.05元/湿吨\n数量 10000吨\n")
    assert ex.values[F.FIELD_AMOUNT][0] == "7990500.00"
    assert _ev(ex, F.FIELD_AMOUNT)["kind"] == "derived"


def test_corroborated_total_gets_higher_confidence():
    """明示总额与单价×数量算出同一个数：两条独立通道互证，置信度应高于单通道。"""
    body = ("销售合同\n数量 10000吨\n单价 799.05元/湿吨\n合同总金额：7990500.00元\n")
    ex = F.extract("合同.txt", body)
    assert ex.values[F.FIELD_AMOUNT][1] > 0.88, ex.values


def test_every_extracted_field_has_evidence():
    body = ("销售合同\n合同编号：XS-2026-0088\n甲方：青岛中资钢联供应链有限公司\n"
            "乙方：山西某某煤业有限公司\n签订日期：2026-03-05\n合同总金额：350000.00元\n")
    ex = F.extract("20260305_合同.pdf", body)
    assert set(ex.evidence) == set(ex.values), (set(ex.evidence), set(ex.values))
    for name in ex.values:
        assert _ev(ex, name)["snippet"], name


def test_candidates_are_capped():
    body = "\n".join(f"金额：{i}.00元" for i in range(1, 40))
    ex = F.extract("单据.txt", body)
    assert len(_ev(ex, F.FIELD_AMOUNT)["candidates"]) <= 6


def test_previous_sentence_deposit_does_not_veto_total():
    """上一句的「履约保证金另计」不该否掉本句明确写着的合同总金额（回看窗口不跨句号）。"""
    body = ("二、备注：金额：100.00元（履约保证金另计）。\n"
            "三、合同总金额：7990500.00元。\n")
    ex = F.extract("合同.txt", body)
    assert ex.values[F.FIELD_AMOUNT][0] == "7990500.00", ex.values
    assert _ev(ex, F.FIELD_AMOUNT)["kind"] == "strong_label", _ev(ex, F.FIELD_AMOUNT)


def test_excluded_total_on_next_line_still_excluded():
    """标签与数字分两行写时，回看仍要看得见上一行的「不含税」。"""
    ex = F.extract("合同.txt", "合同不含税总金额（人民币）\n7071238.94元\n")
    assert F.FIELD_AMOUNT not in ex.values, ex.values


def test_confidence_has_no_float_artifact():
    body = "销售合同\n数量 10000吨\n单价 799.05元/湿吨\n合同总金额：7990500.00元\n"
    ex = F.extract("合同.txt", body)
    conf = ex.values[F.FIELD_AMOUNT][1]
    assert conf == round(conf, 4), conf
    for c in _ev(ex, F.FIELD_AMOUNT)["candidates"]:
        assert c["score"] == round(c["score"], 4), c


# ---------------- 页码映射 ----------------

def test_page_at_maps_offsets():
    from backend.services.parser import page_at

    assert page_at([], 10) is None          # 没有页概念就不猜
    assert page_at([0], 0) == 1
    assert page_at([0, 40, 90], 39) == 1
    assert page_at([0, 40, 90], 40) == 2
    assert page_at([0, 40, 90], 95) == 3
    assert page_at([0, 40], -1) is None


def test_pdf_page_starts_line_up_with_text(tmp_base):
    import pymupdf

    from backend.services.parser import page_at, parse_file

    p = Path(tmp_base) / "两页.pdf"
    one = "PAGE ONE ALPHA CONTRACT HEADER LINE"
    two = "PAGE TWO BETA TOTAL AMOUNT 350000.00"
    with pymupdf.open() as d:
        for txt in (one, two):
            d.new_page().insert_text((72, 72), txt)
        d.save(p)

    res = parse_file(p)
    assert res.pages == 2
    assert res.page_starts == [0, len(one) + 1], res.page_starts
    assert res.text == f"{one}\n{two}"
    assert page_at(res.page_starts, res.text.index("350000.00")) == 2
    assert page_at(res.page_starts, res.text.index("ALPHA")) == 1


# ---------------- 落库与接口 ----------------

def _wait_job(client, job_id, timeout=20):
    for _ in range(timeout * 10):
        j = client.get(f"/api/processing/jobs/{job_id}").json()
        if j["status"] != "running":
            return j
        time.sleep(0.1)
    raise AssertionError("任务超时")


def _run_contract(client, db, name="证据合同.txt"):
    from backend.config import settings
    from backend.models import Document

    (settings.inbox_root / name).write_text(
        "销售合同\n合同编号：XS-2026-0088\n甲方：青岛中资钢联供应链有限公司\n"
        "乙方：山西某某煤业有限公司\n签订日期：2026-03-05\n合同总金额：350000.00元\n",
        encoding="utf-8")
    r = client.post("/api/processing/jobs",
                    json={"source_dir": str(settings.inbox_root), "recursive": True})
    assert r.status_code == 200, r.text
    _wait_job(client, r.json()["id"])
    return db.query(Document).filter(Document.original_filename == name).first()


def test_evidence_is_persisted(client, db):
    doc = _run_contract(client, db)
    assert doc is not None
    row = next(f for f in doc.fields if f.name == "合同编号")
    assert row.evidence and row.evidence["snippet"], row.evidence
    assert "XS-2026-0088" in row.evidence["snippet"]
    assert row.evidence["candidates"]


def test_detail_api_returns_evidence_and_confidence(client, db):
    doc = _run_contract(client, db, "接口证据.txt")
    body = client.get(f"/api/documents/{doc.id}").json()
    row = next(f for f in body["fields"] if f["name"] == "合同编号")
    assert row["confidence"] > 0
    assert row["evidence"]["snippet"]
    assert isinstance(row["evidence"]["candidates"], list)


def test_manual_correction_clears_stale_evidence(client, db):
    """值被人工改写后，旧出处不再对应这个值，不能继续挂着冒充依据。"""
    doc = _run_contract(client, db, "人工修正.txt")
    r = client.patch(f"/api/documents/{doc.id}", json={"fields": {"合同编号": "XS-2026-9999"}})
    assert r.status_code == 200, r.text
    row = next(f for f in r.json()["fields"] if f["name"] == "合同编号")
    assert row["value"] == "XS-2026-9999"
    assert row["source"] == "manual"
    assert not row["evidence"], row["evidence"]


def test_evidence_column_exists_on_fresh_db(db):
    from sqlalchemy import inspect as sa_inspect

    from backend.database import engine

    cols = {c["name"] for c in sa_inspect(engine).get_columns("document_fields")}
    assert "evidence" in cols, cols


def test_custom_field_can_be_added_and_survives_reprocess(client, db, tmp_base):
    """自由补录的业务字段（船名/吨数…）以 manual 落库，重新识别不得冲掉。"""
    from backend.models import Document
    from backend.services.pipeline import pipeline

    doc = _run_contract(client, db, "自定义字段.txt")
    r = client.patch(f"/api/documents/{doc.id}", json={"fields": {"船名": "山东和平"}})
    assert r.status_code == 200, r.text
    row = next(f for f in r.json()["fields"] if f["name"] == "船名")
    assert row["value"] == "山东和平"
    assert row["source"] == "manual" and row["confidence"] == 1.0

    pipeline.recognize(db, db.get(Document, doc.id))
    db.expire_all()
    names = {f.name for f in db.get(Document, doc.id).fields}
    assert "船名" in names, names
