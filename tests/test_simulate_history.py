"""T12 规则模拟器历史试算：只读批跑，返回分布、规则命中与类型不一致清单。"""
from __future__ import annotations


def _doc(db, name: str, status: str, doc_type: str = "", text: str = ""):
    from backend.models import Document, DocumentText

    d = Document(original_filename=name, current_filename=name,
                 original_path="/tmp/" + name, current_path="/tmp/" + name,
                 file_type="txt", document_type=doc_type, status=status, confidence=0.5)
    db.add(d)
    db.flush()
    if text:
        db.add(DocumentText(document_id=d.id, text=text, text_spaced=text))
    db.commit()
    return d


def test_simulate_history_distribution_with_mocked_core(client, db, monkeypatch):
    from backend.api import rules as rules_api

    docs = [
        _doc(db, "a.txt", "need_review", "合同"),
        _doc(db, "b.txt", "need_review", "合同"),
        _doc(db, "c.txt", "pending", "发票"),
        _doc(db, "d.txt", "failed", "收据"),
        _doc(db, "e.txt", "need_review", "提单"),
        _doc(db, "ignored.txt", "archived", "合同"),
    ]
    script = {
        "a.txt": ("auto_archive", "合同", [{"rule_id": 1, "name": "销售合同规则"}]),
        "b.txt": ("auto_archive", "合同", [{"rule_id": 1, "name": "销售合同规则"}]),
        "c.txt": ("review", "发票", [{"rule_id": 2, "name": "发票规则"}]),
        "d.txt": ("manual", "", []),
        "e.txt": ("manual", "合同", []),
    }

    def fake_core(db_, filename, text):
        decision, doc_type, hits = script[filename]
        return {"decision": decision, "rule_hits": hits,
                "result": {"document_type": doc_type}}

    monkeypatch.setattr(rules_api, "_simulate_core", fake_core)
    r = client.post("/api/rules/simulate-history", json={"limit": 50})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["total"] == 5
    assert body["by_decision"] == {"auto": 2, "review": 1, "manual": 2}
    assert body["by_rule"] == [{"name": "销售合同规则", "count": 2}, {"name": "发票规则", "count": 1}]
    assert len(body["mismatches"]) == 2
    by_file = {m["filename"]: m for m in body["mismatches"]}
    assert by_file["d.txt"]["current_type"] == "收据" and by_file["d.txt"]["sim_type"] == ""
    assert by_file["d.txt"]["decision"] == "manual"
    assert by_file["e.txt"]["current_type"] == "提单" and by_file["e.txt"]["sim_type"] == "合同"
    assert by_file["e.txt"]["decision"] == "manual"
    # 归档文档默认不参与试算
    assert "ignored.txt" not in by_file


def test_simulate_history_statuses_and_limit(client, db, monkeypatch):
    from backend.api import rules as rules_api

    _doc(db, "x.txt", "need_review")
    _doc(db, "y.txt", "archived")
    monkeypatch.setattr(rules_api, "_simulate_core", lambda db_, f, t: {
        "decision": "manual", "rule_hits": [], "result": {"document_type": ""}})
    body = client.post("/api/rules/simulate-history",
                       json={"statuses": ["archived"], "limit": 10}).json()
    assert body["total"] == 1
    assert body["by_decision"]["manual"] == 1


def test_simulate_history_real_rules_no_ai(client, db, tmp_base):
    _doc(db, "销售合同88.txt", "need_review", "合同",
         text="销售合同\n合同编号：XS-2026-0088\n甲方：某某科技有限公司\n"
              "乙方：北方钢铁贸易有限公司\n签订日期：2026-03-05\n合同金额：¥350,000.00")
    _doc(db, "谜之文件.txt", "failed", "", text="一些无特征的内容 ABC-123")
    r = client.post("/api/rules/simulate-history", json={})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["total"] == 2
    assert sum(body["by_decision"].values()) == 2
    assert set(body["by_decision"]) == {"auto", "review", "manual"}
    assert isinstance(body["by_rule"], list)
    assert len(body["mismatches"]) <= 20
    # 第一份带「销售合同」标题，应被判为合同类（若规则库正常命中）
    by_file = {m["filename"]: m for m in body["mismatches"]}
    if "销售合同88.txt" in by_file:
        assert by_file["销售合同88.txt"]["sim_type"] != ""