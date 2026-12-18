"""2.8 第四步回归：按单据类型配置字段、单位换算、校验转人工、人工覆盖与全链路贯通。"""
from __future__ import annotations

from pathlib import Path

from backend.config import settings
from backend.models import Bundle, BundleItem, Document, DocumentField, DocumentText, FieldDefinition
from backend.services import bundles, dry_run, field_defs, fields as F, naming, quantities
from backend.services.pipeline import pipeline
from tests.test_e2e_pipeline import _wait_job


def test_default_field_definitions_seeded_and_overridden_by_type(client, db):
    rows = client.get("/api/rules/fields").json()
    names = {r["name"] for r in rows if r["document_type"] == ""}
    assert {"船名", "货名", "数量", "单价", "金额", "日期"}.issubset(names)

    # 仅针对「提货单」把「船名」设为必填，并新增「航次」正则字段
    r1 = client.post("/api/rules/fields", json={
        "document_type": "提货单",
        "name": "船名",
        "aliases": ["船舶名称", "M/V"],
        "field_type": "text",
        "required_when": "always",
        "extract_mode": "builtin",
        "sort_order": 5,
    })
    assert r1.status_code == 200, r1.text
    r2 = client.post("/api/rules/fields", json={
        "document_type": "提货单",
        "name": "航次",
        "aliases": ["船次"],
        "field_type": "text",
        "required_when": "on_archive",
        "extract_mode": "regex",
        "extract_pattern": r"航次[：:\s]*([A-Za-z0-9-]+)",
        "sort_order": 15,
    })
    assert r2.status_code == 200, r2.text

    eff_delivery = {d["name"]: d for d in client.get("/api/rules/fields/effective", params={"document_type": "提货单"}).json()}
    eff_invoice = {d["name"]: d for d in client.get("/api/rules/fields/effective", params={"document_type": "发票"}).json()}
    assert eff_delivery["船名"]["required_when"] == "always"
    assert "航次" in eff_delivery
    assert eff_invoice["船名"]["required_when"] == "none"
    assert "航次" not in eff_invoice


def test_aliases_and_priority_fields_extracted_with_evidence(db):
    body = (
        "矿石提货单\n"
        "M/V：PACIFIC STAR 航次 V2608\n"
        "品名：澳洲PB粉 数量：10000 湿吨\n"
        "结算重量（湿吨）：10000\n"
        "签订日期：2026年5月12日\n"
    )
    ex = F.extract("提货单.txt", body, db=db, document_type="提货单")
    assert ex.values["船名"][0] == "PACIFIC STAR"
    assert ex.values["货名"][0] == "澳洲PB粉"
    assert ex.values["数量"][0] == "10000"
    assert ex.values["数量单位"][0] == "湿吨"
    assert ex.evidence["船名"]["snippet"]
    assert ex.evidence["货名"]["where"] == "text"
    assert ex.evidence["数量"]["unit"] == "湿吨"

    # 不同写法：自定义别名补充提取
    client_def = field_defs.create_definition(db, {
        "document_type": "结算单",
        "name": "货名",
        "aliases": ["矿石品种"],
        "field_type": "text",
        "extract_mode": "builtin",
    })
    assert client_def["name"] == "货名"
    ex2 = F.extract("结算单.txt", "销售结算单\n矿石品种：卡粉\n实提数量：2500.5吨\n", db=db, document_type="结算单")
    assert ex2.values["货名"][0] == "卡粉"
    assert ex2.values["数量"][0] == "2500.5"
    assert ex2.values["数量单位"][0] == "吨"


def test_quantity_unit_conversion_and_dry_wet_separation():
    conv = quantities.convert("5000", "公斤", "吨")
    assert conv is not None and quantities.format_number(conv[0]) == "5"
    assert quantities.convert("100", "湿吨", "干吨") is None

    summary = quantities.summarize([
        {"status": "archived", "quantity": "5000", "quantity_unit": "kg"},
        {"status": "archived", "quantity": "3", "quantity_unit": "吨"},
        {"status": "archived", "quantity": "100", "quantity_unit": "湿吨"},
        {"status": "archived", "quantity": "80", "quantity_unit": "干吨"},
        {"status": "need_review", "quantity": "999", "quantity_unit": "吨"},
    ])
    by_unit = {row["unit"]: row["value"] for row in summary}
    assert by_unit == {"吨": "8", "湿吨": "100", "干吨": "80"}


def test_disabled_builtin_field_stays_disabled_with_type_inheritance(db):
    quantity_def = db.query(FieldDefinition).filter_by(document_type="", name="数量").one()
    quantity_def.enabled = False
    db.commit()

    generic = F.extract("提货单.txt", "提货单\n数量：200吨", db=db)
    assert "数量" not in generic.values
    assert "数量单位" not in generic.values

    field_defs.create_definition(db, {
        "document_type": "提货单", "name": "数量", "field_type": "quantity",
        "extract_mode": "builtin", "enabled": True,
    })
    scoped = F.extract("提货单.txt", "提货单\n数量：200吨", db=db, document_type="提货单")
    assert scoped.values["数量"][0] == "200"
    assert scoped.values["数量单位"][0] == "吨"


def test_disabled_quantity_does_not_feed_derived_amount(db):
    quantity_def = db.query(FieldDefinition).filter_by(document_type="", name="数量").one()
    quantity_def.enabled = False
    db.commit()

    extracted = F.extract(
        "销售合同.txt",
        "销售合同\n数量：200吨\n单价：500元/吨\n",
        db=db,
        document_type="销售合同",
    )
    assert "数量" not in extracted.values
    assert "数量单位" not in extracted.values
    assert "金额" not in extracted.values


def test_incompatible_quantity_and_price_units_are_reported(db):
    issues = field_defs.validate_fields(
        db, "合同",
        {"数量": ("200", 0.9), "数量单位": ("立方米", 0.9),
         "单价": ("500", 0.9), "金额": ("100000.00", 0.9)},
        evidences={"单价": {"snippet": "500元/吨"}},
    )
    assert any(issue["code"] == "incompatible_price_unit" for issue in issues)


def test_missing_required_and_qty_price_conflict_force_review(client, db, tmp_path, monkeypatch):
    for key in ("INBOX_ROOT", "DOCUMENT_ROOT", "RECYCLE_ROOT", "BACKUP_ROOT", "SAMPLE_ROOT"):
        monkeypatch.setattr(settings, key, str(tmp_path / key))
    settings.ensure_dirs()
    monkeypatch.setattr(settings, "AUTO_ARCHIVE_THRESHOLD", 0.5)

    client.post("/api/rules/fields", json={
        "document_type": "提货单",
        "name": "船名",
        "field_type": "text",
        "required_when": "always",
        "extract_mode": "builtin",
    })

    # 1. 缺必填「船名」：即使置信度过线也必须转人工审核，且预演同时标出
    missing_src = settings.inbox_root / "提货单_缺船名.txt"
    missing_src.write_text("提货单\n合同编号：XS-2026-8801\n货名：PB粉\n数量：1000吨\n日期：2026-06-01\n", encoding="utf-8")

    preview = dry_run.preview_dir(db, str(settings.inbox_root))
    item = preview["items"][0]
    assert item["action"] == "need_review"
    assert any("船名" in r for r in item["review_reasons"])

    job = _wait_job(client, client.post("/api/processing/jobs", json={}).json()["id"])
    assert job["need_review"] == 1 and job["archived"] == 0
    doc = db.query(Document).filter(Document.original_filename == "提货单_缺船名.txt").one()
    assert doc.status == "need_review"
    detail = client.get(f"/api/documents/{doc.id}").json()
    assert any(i["code"] == "missing_required" and i["field"] == "船名" for i in detail["field_issues"])

    # 2. 数量 × 单价 与 总额冲突：转人工审核
    conflict_src = tmp_path / "conflict_dir"
    conflict_src.mkdir()
    (conflict_src / "销售合同_冲突.txt").write_text(
        "销售合同\n合同编号：XS-2026-8802\n日期：2026-06-02\n"
        "数量：100吨\n单价：800元/吨\n合同总金额：95000.00元\n",
        encoding="utf-8",
    )
    job2 = _wait_job(client, client.post("/api/processing/jobs", json={"source_dir": str(conflict_src)}).json()["id"])
    assert job2["need_review"] == 1
    doc2 = db.query(Document).filter(Document.original_filename == "销售合同_冲突.txt").one()
    detail2 = client.get(f"/api/documents/{doc2.id}").json()
    assert any(i["code"] == "qty_price_total_mismatch" for i in detail2["field_issues"])

    # 3. 跨单位（5000kg × 800元/吨 = 4000元）校验一致，不误报冲突
    issues_ok = field_defs.validate_fields(
        db, "合同",
        {"数量": ("5000", 0.9), "数量单位": ("公斤", 0.9), "单价": ("800", 0.9), "金额": ("4000.00", 0.9)},
        evidences={"单价": {"snippet": "800元/吨"}},
    )
    assert issues_ok == []


def test_reprocess_preserves_manual_and_empty_while_keeping_pdf_page_evidence(client, db, tmp_path, monkeypatch):
    import pymupdf

    for key in ("INBOX_ROOT", "DOCUMENT_ROOT", "RECYCLE_ROOT", "BACKUP_ROOT", "SAMPLE_ROOT"):
        monkeypatch.setattr(settings, key, str(tmp_path / key))
    settings.ensure_dirs()

    pdf = settings.inbox_root / "多页提货单.pdf"
    doc_pdf = pymupdf.open()
    p1 = doc_pdf.new_page()
    p1.insert_text((72, 72), "Delivery Note")
    p2 = doc_pdf.new_page()
    p2.insert_text((72, 72), "Vessel: OCEAN GLORY\nGoods: Iron Ore\nQuantity: 5000 kg\nDate: 2026-07-10")
    doc_pdf.save(str(pdf))
    doc_pdf.close()

    # 用英文/混合文本触发自定义提取 + 页码证据
    client.post("/api/rules/fields", json={
        "document_type": "提货单",
        "name": "货名",
        "aliases": ["Goods"],
        "field_type": "text",
        "extract_mode": "builtin",
    })
    client.post("/api/rules/fields", json={
        "document_type": "提货单",
        "name": "数量",
        "aliases": ["Quantity"],
        "field_type": "quantity",
        "extract_mode": "builtin",
    })

    job = _wait_job(client, client.post("/api/processing/jobs", json={}).json()["id"])
    assert job["processed"] == 1
    doc = db.query(Document).one()
    detail = client.get(f"/api/documents/{doc.id}").json()
    fmap = {f["name"]: f for f in detail["fields"]}
    assert fmap["船名"]["value"] == "OCEAN GLORY"
    assert fmap["船名"]["evidence"].get("page") == 2
    assert "OCEAN GLORY" in (fmap["船名"]["evidence"].get("snippet") or "")
    assert detail["normalized_quantity"] == {"value": "5", "unit": "吨"}

    # 人工覆盖船名为新值，并把货名人工清空（空值覆盖）
    client.patch(f"/api/documents/{doc.id}", json={"fields": {"船名": "手工指定轮", "货名": ""}})

    # 重新识别：人工值与人工空值都必须保留，自动提取字段仍保留页码和文字证据
    job2 = _wait_job(client, client.post(f"/api/documents/{doc.id}/reprocess").json()["job_id"])
    assert job2["processed"] == 1
    detail2 = client.get(f"/api/documents/{doc.id}").json()
    fmap2 = {f["name"]: f for f in detail2["fields"]}
    assert fmap2["船名"]["value"] == "手工指定轮" and fmap2["船名"]["source"] == "manual"
    assert fmap2["货名"]["value"] == "" and fmap2["货名"]["source"] == "manual"
    assert fmap2["数量"]["source"] == "rule"
    assert fmap2["数量"]["evidence"].get("page") == 2


def test_naming_filter_export_and_bundle_quantities(client, db, tmp_path, monkeypatch):
    for key in ("INBOX_ROOT", "DOCUMENT_ROOT", "RECYCLE_ROOT", "BACKUP_ROOT", "SAMPLE_ROOT"):
        monkeypatch.setattr(settings, key, str(tmp_path / key))
    settings.ensure_dirs()
    monkeypatch.setattr(settings, "AUTO_ARCHIVE_THRESHOLD", 0.5)

    # 命名模板支持 {vessel}/{goods}/{quantity} 及 {field:别名}
    tpl_name = naming.render_name(
        "{type}_{field:船舶名称}_{goods}_{quantity}{quantity_unit}",
        {"船名": ("远洋号", 0.9), "货名": ("铁精粉", 0.9), "数量": ("5000", 0.9), "数量单位": ("吨", 0.9)},
        ".pdf", doc_type="提货单",
    )
    assert tpl_name == "提货单_远洋号_铁精粉_5000吨.pdf"

    # 归集数量换算（5000kg + 3吨 = 8吨）+ 文档筛选与导出
    f1 = settings.inbox_root / "th1.txt"
    f1.write_text("销售合同\n合同编号：XS-9001\n船名：海星轮\n货名：PB粉\n数量：100湿吨\n日期：2026-08-01\n合同总金额：80000.00元\n", encoding="utf-8")
    f2 = settings.inbox_root / "th2.txt"
    f2.write_text("结算单\n合同编号：XS-9001\n船名：海星轮\n货名：PB粉\n数量：5000公斤\n日期：2026-08-05\n合计金额：4000.00元\n", encoding="utf-8")
    f3 = settings.inbox_root / "th3.txt"
    f3.write_text("结算单\n合同编号：XS-9001\n船名：海星轮\n货名：PB粉\n数量：3吨\n日期：2026-08-06\n合计金额：2400.00元\n", encoding="utf-8")

    job = _wait_job(client, client.post("/api/processing/jobs", json={}).json()["id"])
    assert job["archived"] == 3

    # 按别名「船舶名称」筛选文档库
    filtered = client.get("/api/documents", params={"field_name": "船舶名称", "field_value": "海星"}).json()
    assert filtered["total"] == 3

    # 导出 CSV 与 Excel 明细表
    csv_resp = client.get("/api/documents/export-table", params={"field_name": "货名", "field_value": "PB粉", "fmt": "csv"})
    assert csv_resp.status_code == 200
    assert "海星轮" in csv_resp.text and "PB粉" in csv_resp.text
    xlsx_resp = client.get("/api/documents/export-table", params={"fmt": "xlsx"})
    assert xlsx_resp.status_code == 200 and len(xlsx_resp.content) > 500

    # 业务包汇总换算数量 & 导出
    b = db.query(Bundle).filter(Bundle.contract_key == "XS9001").one()
    detail = client.get(f"/api/bundles/{b.id}").json()
    g = detail["groups"][0]
    assert g["contract_quantities"] == [{"value": "100", "unit": "湿吨"}]
    assert g["settled_quantities"] == [{"value": "8", "unit": "吨"}]
    b_csv = client.get(f"/api/bundles/{b.id}/export", params={"fmt": "csv"})
    assert b_csv.status_code == 200 and "海星轮" in b_csv.text
    b_xlsx = client.get(f"/api/bundles/{b.id}/export", params={"fmt": "xlsx"})
    assert b_xlsx.status_code == 200 and len(b_xlsx.content) > 500


def test_real_settlement_sheet_prefers_settled_qty_price_and_cleans_empty_goods_label(db):
    """真实结算单同时含合同数量/单价与结算数量/单价，且「货物名称：」为空行紧跟「合同开票金额」。"""
    body = (
        "华山云创供应链科技（山西）有限公司销售结算单\n"
        "To:\n山西宏达钢铁有限公司\nDate :\n2026/12/9\n"
        "From:\n华山云创供应链科技（山西）有限公司\n"
        "贵我双方合同HSYCXS（DD）-2026-0338下，翼物日照港“东山轮”5000吨PB粉，贵司已提货完毕，结算如下：\n"
        "合同单价\n645.27\n元/吨\n合同数量\n5,000.00\n±10%吨\n"
        "临时单价\n645.27\n元/吨\n结算数量\n4,999.55\n湿吨\n"
        "最终结算单价\n646.04\n元/吨\n最终结算金额\n3,229,902.00\n元\n"
        "发票信息：\n货物名称：\n合同开票金额\n3,229,902.00\n元\n"
    )
    ex = F.extract("338结算单.pdf", body, db=db, document_type="结算单")
    assert ex.values["数量"][0] == "4999.55"
    assert ex.values["数量单位"][0] == "湿吨"
    assert ex.values["单价"][0] == "646.04"
    assert ex.values["金额"][0] == "3229902.00"
    assert ex.values["船名"][0] == "东山轮"
    assert ex.values["货名"][0] == "PB粉"
    assert field_defs.validate_fields(db, "结算单", ex.values, evidences=ex.evidence) == []
