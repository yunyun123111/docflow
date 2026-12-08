"""智能查账测试：SQLite 视图防翻倍、只读沙箱、实体消歧、FTS 降级、SQL 纠错与 API 鉴权。"""
from __future__ import annotations

from pathlib import Path

import pytest

from backend.config import settings
from backend.models import (
    Bundle, BundleItem, Company, Document, DocumentField, DocumentText,
    Ledger, LedgerRow, STATUS_ARCHIVED, STATUS_DUPLICATE, STATUS_NEED_REVIEW, STATUS_RECYCLED,
    space_cjk,
)
from backend.services import entity_matcher, smart_search, smart_search_llm
from backend.services.fields import (
    FIELD_AMOUNT, FIELD_COMPANY, FIELD_CONTRACT_NO, FIELD_COUNTERPARTY, FIELD_DATE,
)
from backend.services.sql_sandbox import SqlSandboxError, execute_readonly_sql


def _add_doc(
    db,
    *,
    name: str,
    doc_type: str,
    status: str = STATUS_ARCHIVED,
    counterparty: str = "",
    contract_no: str = "",
    biz_date: str = "2026-06-15",
    amount: str = "",
    text: str = "",
    has_seal: bool = True,
) -> Document:
    d = Document(
        original_filename=name,
        current_filename=name,
        original_path=str(Path(settings.DOCUMENT_ROOT) / name),
        current_path=str(Path(settings.DOCUMENT_ROOT) / name),
        file_type="pdf",
        document_type=doc_type,
        status=status,
        has_seal=has_seal,
    )
    db.add(d)
    db.flush()
    for fname, val in (
        (FIELD_COUNTERPARTY, counterparty),
        (FIELD_COMPANY, "测试本公司"),
        (FIELD_CONTRACT_NO, contract_no),
        (FIELD_DATE, biz_date),
        (FIELD_AMOUNT, amount),
    ):
        if val:
            db.add(DocumentField(document_id=d.id, name=fname, value=val, source="rule", confidence=0.95))
    if text:
        db.add(DocumentText(document_id=d.id, text=text, text_spaced=space_cjk(text)))
    db.flush()
    return d


def _db_file() -> Path:
    return smart_search._db_path()


def test_views_aggregate_without_cartesian_doubling(db):
    # 同公司 2 份合同 + 2 张发票 + 2 笔回款 + 1 份回收站 + 1 份重复件 + 1 份待审核
    c1 = _add_doc(db, name="合同1.pdf", doc_type="销售合同", counterparty="华润电力（山西）有限公司",
                  contract_no="HT-2026-01", amount="100000.00", biz_date="2026-05-01")
    c2 = _add_doc(db, name="合同2.pdf", doc_type="销售合同", counterparty="华润电力(山西)有限公司",
                  contract_no="HT-2026-02", amount="200000.00", biz_date="2026-05-10")
    i1 = _add_doc(db, name="发票1.pdf", doc_type="发票", counterparty="华润电力（山西）有限公司",
                  contract_no="HT-2026-01", amount="100000.00", biz_date="2026-05-15")
    i2 = _add_doc(db, name="发票2.pdf", doc_type="发票", counterparty="华润电力（山西）有限公司",
                  contract_no="HT-2026-02", amount="50000.00", biz_date="2026-05-20")
    s1 = _add_doc(db, name="结算1.pdf", doc_type="结算单", counterparty="华润电力（山西）有限公司",
                  contract_no="HT-2026-01", amount="98000.00", biz_date="2026-05-18")
    p1 = _add_doc(db, name="回单1.pdf", doc_type="银行回单", counterparty="华润电力（山西）有限公司",
                  contract_no="HT-2026-01", amount="80000.00", biz_date="2026-06-01")
    p2 = _add_doc(db, name="回单2.pdf", doc_type="银行回单", counterparty="华润电力（山西）有限公司",
                  contract_no="HT-2026-02", amount="40000.00", biz_date="2026-06-05")
    # 干扰项：回收站、重复件、待审核
    _add_doc(db, name="作废回收.pdf", doc_type="销售合同", status=STATUS_RECYCLED,
             counterparty="华润电力（山西）有限公司", contract_no="HT-2026-99", amount="999999.00")
    _add_doc(db, name="重复合同.pdf", doc_type="销售合同", status=STATUS_DUPLICATE,
             counterparty="华润电力（山西）有限公司", contract_no="HT-2026-01", amount="100000.00")
    _add_doc(db, name="待审回单.pdf", doc_type="银行回单", status=STATUS_NEED_REVIEW,
             counterparty="华润电力（山西）有限公司", contract_no="HT-2026-01", amount="50000.00")

    b1 = Bundle(name="包1", contract_key="HT202601", customer="华润电力（山西）有限公司",
                direction="sale", status="open")
    b2 = Bundle(name="包2", contract_key="HT202602", customer="华润电力（山西）有限公司",
                direction="sale", status="settled")
    db.add_all([b1, b2])
    db.flush()
    for d in (c1, i1, s1, p1):
        db.add(BundleItem(bundle_id=b1.id, document_id=d.id, role=d.document_type, contract_no="HT-2026-01"))
    for d in (c2, i2, p2):
        db.add(BundleItem(bundle_id=b2.id, document_id=d.id, role=d.document_type, contract_no="HT-2026-02"))
    db.commit()

    added = entity_matcher.sync_companies_from_data(db)
    assert added == 1  # 全角与半角括号归一化后只建 1 家公司

    _, rows, _ = execute_readonly_sql(_db_file(), "SELECT * FROM v_company_summary")
    assert len(rows) == 1
    r = rows[0]
    assert r["contract_count"] == 2
    assert r["total_contract_amount"] == 300000.0
    assert r["total_settled_amount"] == 98000.0
    assert r["total_invoiced_amount"] == 150000.0
    assert r["total_received"] == 120000.0
    assert r["total_payment_amount"] == 120000.0
    assert r["archived_doc_count"] == 7
    assert r["need_review_count"] == 1


def test_sql_sandbox_blocks_writes_and_allows_cte(db):
    _add_doc(db, name="合同A.pdf", doc_type="采购合同", counterparty="测试甲公司", amount="1200.50")
    db.commit()
    entity_matcher.sync_companies_from_data(db)

    _, rows, _ = execute_readonly_sql(
        _db_file(),
        "WITH cte AS (SELECT standard_name, total_contract_amount FROM v_company_summary) SELECT * FROM cte",
    )
    assert len(rows) == 1
    assert rows[0]["total_contract_amount"] == 1200.5

    bad_queries = [
        "DELETE FROM documents",
        "DROP TABLE companies",
        "UPDATE companies SET aliases='x'",
        "INSERT INTO companies(standard_name) VALUES ('hack')",
        "SELECT 1; DROP TABLE documents",
        "PRAGMA writable_schema=ON",
        "ATTACH DATABASE ':memory:' AS x",
        "SELECT * FROM sqlite_master",
    ]
    for bad in bad_queries:
        with pytest.raises(SqlSandboxError):
            execute_readonly_sql(_db_file(), bad)


def test_entity_matcher_disambiguation_and_alias(db):
    db.add_all([
        Company(standard_name="华润电力有限公司", normalized_name="华润电力有限公司", aliases="润电"),
        Company(standard_name="华润置地有限公司", normalized_name="华润置地有限公司", aliases="润地"),
        Company(standard_name="阿里云计算有限公司", normalized_name="阿里云计算有限公司", aliases="阿里云"),
    ])
    db.commit()

    # 多重匹配
    m1 = entity_matcher.match_companies_in_query(db, "和华润签了几个合同？")
    assert m1.status == "ambiguous"
    assert len(m1.candidates or []) == 2

    # 别名精确匹配
    m2 = entity_matcher.match_companies_in_query(db, "润电本月回款多少")
    assert m2.status == "matched"
    assert m2.company and m2.company.standard_name == "华润电力有限公司"

    # 全称精确匹配
    m3 = entity_matcher.match_companies_in_query(db, "查一下华润置地有限公司的发票")
    assert m3.status == "matched"
    assert m3.company and m3.company.standard_name == "华润置地有限公司"

    # 无公司名不阻塞
    m4 = entity_matcher.match_companies_in_query(db, "本月已收款总额是多少")
    assert m4.status == "none"


def test_smart_search_sql_retry_and_evidence(client, db, monkeypatch):
    _add_doc(db, name="华润电力合同.pdf", doc_type="销售合同", counterparty="华润电力有限公司",
             contract_no="HR-001", amount="500000.00", biz_date="2026-07-01")
    _add_doc(db, name="华润置地合同.pdf", doc_type="销售合同", counterparty="华润置地有限公司",
             contract_no="HR-002", amount="300000.00", biz_date="2026-07-02")
    db.commit()

    monkeypatch.setattr(smart_search, "ai_enabled", lambda: True)
    calls = {"route": 0, "repair": 0}

    def fake_route(q, ctx):
        calls["route"] += 1
        return {
            "intent": "sql_query",
            "sql": "SELECT bad_column FROM v_company_summary",
            "evidence_sql": "SELECT doc_id FROM v_doc_facts WHERE counterparty = '华润电力有限公司'",
            "keyword": "",
            "company_name": "华润电力有限公司",
        }

    def fake_repair(q, ctx, bad_sql, err):
        calls["repair"] += 1
        return {
            "intent": "sql_query",
            "sql": "SELECT standard_name, contract_count, total_contract_amount FROM v_company_summary WHERE standard_name = '华润电力有限公司'",
            "evidence_sql": "SELECT doc_id FROM v_doc_facts WHERE counterparty = '华润电力有限公司'",
            "keyword": "",
            "company_name": "华润电力有限公司",
        }

    monkeypatch.setattr(smart_search_llm, "route_and_generate", fake_route)
    monkeypatch.setattr(smart_search_llm, "repair_sql", fake_repair)
    monkeypatch.setattr(smart_search_llm, "polish_answer",
                        lambda q, ctx, intent, rows, cnt, truncated=False: f"华润电力共有 {rows[0]['contract_count']} 份合同，总额 {rows[0]['total_contract_amount']} 元。")

    # 第 1 次：先触发本地消歧，不调用大模型
    r1 = client.post("/api/smart-search/query", json={"query": "和华润签了几个合同？"})
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["status"] == "disambiguation"
    assert len(d1["candidates"]) == 2
    assert calls["route"] == 0

    # 第 2 次：选定子公司，触发 SQL 报错后自动纠错 1 次，并关联原件
    r2 = client.post("/api/smart-search/query", json={
        "query": "和华润签了几个合同？",
        "selected_company": "华润电力有限公司",
    })
    assert r2.status_code == 200
    d2 = r2.json()
    assert d2["status"] == "ok"
    assert calls["route"] == 1 and calls["repair"] == 1
    assert "500000.0" in d2["answer"]
    assert len(d2["evidence_docs"]) == 1
    assert d2["evidence_docs"][0]["file_name"] == "华润电力合同.pdf"


def test_smart_search_fts_short_chinese_and_offline_fallback(client, db, monkeypatch):
    _add_doc(
        db,
        name="大宗采购合同.pdf",
        doc_type="采购合同",
        counterparty="北方能源有限公司",
        contract_no="BF-2026-09",
        amount="80000.00",
        text="第七条 违约责任：任何一方逾期交货，每日按合同总金额千分之二支付违约金。",
    )
    db.commit()

    # 1) 断网 / AI 未启用：自动降级本地 FTS5，且 2 字词「违约」可命中
    monkeypatch.setattr(smart_search, "ai_enabled", lambda: False)
    r_off = client.post("/api/smart-search/query", json={"query": "违约"})
    assert r_off.status_code == 200
    d_off = r_off.json()
    assert d_off["degraded"] is True
    assert len(d_off["evidence_docs"]) == 1
    assert "违约" in d_off["evidence_docs"][0]["snippet"]

    # 2) AI 路由到 fts_search 时同样走本地 FTS5
    monkeypatch.setattr(smart_search, "ai_enabled", lambda: True)
    monkeypatch.setattr(smart_search_llm, "route_and_generate", lambda q, ctx: {
        "intent": "fts_search", "sql": "", "evidence_sql": "", "keyword": "违约", "company_name": "北方能源有限公司",
    })
    monkeypatch.setattr(smart_search_llm, "polish_answer", lambda *a, **kw: "合同约定逾期交货每日按千分之二支付违约金。")

    r_fts = client.post("/api/smart-search/query", json={"query": "北方能源合同里的违约条款是什么"})
    assert r_fts.status_code == 200
    d_fts = r_fts.json()
    assert d_fts["degraded"] is False
    assert d_fts["intent"] == "fts_search"
    assert len(d_fts["evidence_docs"]) == 1


def test_company_crud_and_ledger_view(client, db):
    ledger = Ledger(name="2026台账.xlsx", path=str(Path(settings.LEDGER_ROOT) / "2026台账.xlsx"))
    db.add(ledger)
    db.flush()
    db.add(LedgerRow(
        ledger_id=ledger.id, contract_no="L-001", customer="中原建工集团",
        direction="sale", amount=120000.0, settlement_total=100000.0, received_total=60000.0,
    ))
    db.commit()

    sync_res = client.post("/api/smart-search/companies/sync")
    assert sync_res.status_code == 200
    assert sync_res.json()["added"] == 1
    cid = sync_res.json()["items"][0]["id"]

    upd = client.put(f"/api/smart-search/companies/{cid}", json={"aliases": "中原建工,建工集团", "role": "下游客户"})
    assert upd.status_code == 200
    assert upd.json()["aliases"] == ["中原建工", "建工集团"]

    _, rows, _ = execute_readonly_sql(_db_file(), "SELECT * FROM v_company_summary WHERE standard_name = '中原建工集团'")
    assert len(rows) == 1
    assert rows[0]["ledger_contract_count"] == 1
    assert rows[0]["ledger_received_total"] == 60000.0

    qt = client.get("/api/smart-search/quick-tags")
    assert qt.status_code == 200
    assert any(x["label"] == "本月已收款" for x in qt.json()["items"])
