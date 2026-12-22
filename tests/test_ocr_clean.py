"""OCR 二次清洗：数字纠错 / 日期统一 / 公司名模糊归一 / 发票号码纠错。"""
from __future__ import annotations

from backend.services.ocr_clean import OCRCleaner, clean_ocr_text, ocr_cleaner


def test_fix_digits_between_digits():
    r = ocr_cleaner.clean("合同金额 1O0B5 元")
    assert r.text == "合同金额 10085 元"
    kinds = [c.kind for c in r.corrections]
    assert kinds.count("number") >= 1


def test_fix_currency_digits():
    r = ocr_cleaner.clean("小写：¥I0O0.50")
    assert r.text == "小写：¥1000.50"
    assert all(c.kind == "number" for c in r.corrections)


def test_unify_dates_cn_and_sep():
    res = ocr_cleaner.clean("签订日期：2026年8月14日；到期 2026/08/05；付款 2026.9.1")
    assert "2026-08-14" in res.text and "2026-08-05" in res.text and "2026-09-01" in res.text
    assert any(c.kind == "date" for c in res.corrections)


def test_unify_dates_short_and_compact():
    res = ocr_cleaner.clean("日期 26-08-14 / 026-8-15 / 20260816")
    assert "2026-08-14" in res.text and "2026-08-15" in res.text and "2026-08-16" in res.text


def test_invalid_date_untouched():
    res = ocr_cleaner.clean("编号 20261340 不是日期，2026-13-45 也不是")
    assert "20261340" in res.text and "2026-13-45" in res.text
    assert res.corrections == []


def test_company_fuzzy_match_keeps_prefix():
    known = ["北京北方钢铁贸易有限公司", "上海东方电子科技有限公司"]
    res = ocr_cleaner.clean("甲方：北京北方钢轶贸易有限公司\n乙方：上海东方电子科技有限公司", known_companies=known)
    assert "甲方：北京北方钢铁贸易有限公司" in res.text
    assert "乙方：上海东方电子科技有限公司" in res.text
    comp = [c for c in res.corrections if c.kind == "company"]
    assert len(comp) == 1 and comp[0].original == "北京北方钢轶贸易有限公司"


def test_company_below_threshold_untouched():
    res = ocr_cleaner.clean("甲方：上海东方电子科技有限公司", known_companies=["北京北方钢铁贸易有限公司"])
    assert "上海东方电子科技有限公司" in res.text
    assert not [c for c in res.corrections if c.kind == "company"]


def test_invoice_number_and_code_fix():
    res = ocr_cleaner.clean("发票号码：O1234567  发票代码：O2345678")
    assert "发票号码：01234567" in res.text
    assert "发票代码：02345678" in res.text
    assert len([c for c in res.corrections if c.kind == "invoice"]) == 2


def test_clean_idempotent_and_handles_none():
    src = "金额 1O00 元，日期 2026年8月14日，发票号码：O1234567"
    first = ocr_cleaner.clean(src)
    second = ocr_cleaner.clean(first.text)
    assert second.text == first.text
    assert second.corrections == []
    assert OCRCleaner().clean(None).text == ""


def test_clean_ocr_text_helper():
    assert clean_ocr_text("¥I0O0") == "¥1000"
    assert clean_ocr_text("无异常文本") == "无异常文本"