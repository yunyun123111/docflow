"""真实单据文本的取数回归：金额标签、当事方标签、编号身份、日期写法。

语料取自实际增值税发票/销售合同/结算单的常见排版，全部走纯文本通道，
不依赖 OCR 与 AI（conftest 已把两者关掉），因此这些用例在任何机器上都能复现。
"""
from __future__ import annotations

from backend.config import settings
from backend.services import fields as F

# 增值税专用发票：购买方/销售方带「名称」后缀，总额只以大写+（小写）给出
INVOICE = """增值税专用发票
发票代码：014001900111
发票号码：80051234
开票日期：2026年05月12日
购买方名称：青岛中资钢联供应链有限公司
纳税人识别号：91370200MA3XXXXXX
销售方名称：华山云创供应链科技（山西）有限公司
货物或应税劳务名称 规格型号 单位 数量 单价 金额 税率 税额
铁精粉 62%Fe 湿吨 10000 799.05 7990500.00 13% 1038765.00
价税合计（大写）玖佰零贰万玖仟贰佰陆拾伍元整 （小写）9029265.00
备注：对应合同编号 HSYCXS（DD）-2026-0236
"""

# 同一张发票，但备注里没有合同号：这时不该把发票号码当成合同编号
INVOICE_NO_CONTRACT = INVOICE.replace("备注：对应合同编号 HSYCXS（DD）-2026-0236\n", "")

# 销售合同：当事方写成「甲方（需方）：」，总额标签后没有括号
CONTRACT_PAREN_ROLE = """矿石销售合同
合同编号：HSYCXS（DD）-2026-0236
甲方（需方）：青岛中资钢联供应链有限公司
乙方（供方）：华山云创供应链科技（山西）有限公司
签订日期：2026年3月5日
一、标的：铁精粉，数量10000湿吨，单价799.05元/湿吨。
二、合同总金额：7990500.00元。
三、付款方式：货到验收合格后30日内付清全部货款。
"""

# 结算单：自己的单号在前，引用的合同号在后
SETTLEMENT = """结算单
结算单号：JS2026050012
对应合同号：HSYCXS（DD）-2026-0236
结算日期：2026年5月10日
本次结算金额：350000.00元
累计结算金额：1200000.00元
需方：青岛中资钢联供应链有限公司
"""

# 总额标签无括号，且前面另有一行保证金：从前整份合同取不到金额
CONTRACT_DEPOSIT_FIRST = """煤炭购销合同
合同编号：QDZG-2026-0236
买方：青岛中资钢联供应链有限公司
卖方：山西某某煤业有限公司
签订日期：2026年4月1日
保证金金额：50000.00元
合同总金额：1250000.00元
"""


def _v(ex, name):
    got = ex.values.get(name)
    return got[0] if got else ""


# ---------------- ① 金额标签：括号不是必需项 ----------------

def test_amount_label_without_parenthesis():
    """「合同总金额：7990500.00元」是最常见写法，不能因为没写(人民币)就取不到。"""
    ex = F.extract("合同.txt", CONTRACT_PAREN_ROLE)
    assert _v(ex, F.FIELD_AMOUNT) == "7990500.00", ex.values


def test_amount_label_variants_all_parse():
    for body, want in [
        ("价税合计：1130000.00", "1130000.00"),
        ("合同总金额：7990500.00元", "7990500.00"),
        ("结算总金额：350000.00元", "350000.00"),
        ("合计金额：￥1250000.00", "1250000.00"),
        ("总金额 1250000.00 元", "1250000.00"),
        ("金额合计 1250000.00", "1250000.00"),
        ("价税合计(人民币)1130000.00元", "1130000.00"),
    ]:
        ex = F.extract("单据.txt", body)
        assert _v(ex, F.FIELD_AMOUNT) == want, (body, ex.values)


def test_deposit_before_total_does_not_kill_total():
    """保证金在前、总额在后：回看窗口不该把正确的总额一起否掉。"""
    ex = F.extract("合同.txt", CONTRACT_DEPOSIT_FIRST)
    assert _v(ex, F.FIELD_AMOUNT) == "1250000.00", ex.values


def test_invoice_total_from_lowercase_marker():
    """发票总额常只以「（大写）…（小写）9029265.00」给出，必须取到。"""
    ex = F.extract("发票.txt", INVOICE)
    assert _v(ex, F.FIELD_AMOUNT) == "9029265.00", ex.values


def test_invoice_total_lowercase_without_paren():
    ex = F.extract("发票.txt", "价税合计（大写）壹佰壹拾叁万元整 小写 1130000.00")
    assert _v(ex, F.FIELD_AMOUNT) == "1130000.00", ex.values


def test_lowercase_marker_does_not_revive_excluded_total():
    """放宽小写标记后，不含税总额仍不能被当成结算依据。"""
    ex = F.extract("合同.txt", "合同不含税总金额（大写）柒佰万元整（小写）7071238.94")
    assert F.FIELD_AMOUNT not in ex.values, ex.values


def test_excluded_total_still_excluded():
    """不含税总额不是结算依据：放宽括号后这条口径不能松。"""
    ex = F.extract("合同.txt", "合同不含税总金额（人民币）\n7071238.94元\n")
    assert F.FIELD_AMOUNT not in ex.values, ex.values


# ---------------- ② 当事方标签：括号角色与「名称」后缀 ----------------

def test_contract_party_with_paren_role():
    """「甲方（需方）：」是合同标准写法，从前整个当事方列表为空。"""
    ex = F.extract("合同.txt", CONTRACT_PAREN_ROLE)
    assert _v(ex, F.FIELD_COUNTERPARTY) == "青岛中资钢联供应链有限公司", ex.values
    assert _v(ex, F.FIELD_COMPANY) == "华山云创供应链科技（山西）有限公司", ex.values


def test_invoice_party_with_name_suffix(monkeypatch):
    """「购买方名称：」「销售方名称：」是发票标准写法，从前当事方列表为空。"""
    monkeypatch.setattr(settings, "OUR_COMPANY", "华山云创供应链科技（山西）有限公司")
    ex = F.extract("发票.txt", INVOICE)
    assert _v(ex, F.FIELD_COMPANY) == "华山云创供应链科技（山西）有限公司", ex.values
    assert _v(ex, F.FIELD_COUNTERPARTY) == "青岛中资钢联供应链有限公司", ex.values


def test_clause_without_separator_is_still_not_a_party():
    """放宽括号角色后，「甲方收到供应商（…）」这类条款仍不能被当成签署方。"""
    body = ("矿石销售合同\n甲方收到供应商（天柱深(北京)国际贸易有限公司）货权转移单后三个工作日内付款。\n"
            "乙方：山西宏达钢铁有限公司\n")
    ex = F.extract("合同.txt", body)
    assert _v(ex, F.FIELD_COUNTERPARTY) == "山西宏达钢铁有限公司", ex.values
    assert F.FIELD_COMPANY not in ex.values, ex.values


# ---------------- ③ 编号身份：本单据号 ≠ 合同编号 ----------------

def test_settlement_uses_referenced_contract_no():
    """结算单自己的单号不是合同号，否则它自立门户建包，永远接不上合同。"""
    ex = F.extract("结算单.txt", SETTLEMENT)
    assert _v(ex, F.FIELD_CONTRACT_NO) == "HSYCXS（DD）-2026-0236", ex.values


def test_invoice_number_is_not_contract_no():
    """没有合同引用时宁可留空，也不能把发票号码写成合同编号。"""
    ex = F.extract("发票.txt", INVOICE_NO_CONTRACT)
    assert F.FIELD_CONTRACT_NO not in ex.values, ex.values


def test_taxpayer_id_is_not_contract_no():
    ex = F.extract("发票.txt", "增值税专用发票\n纳税人识别号：91370200MA3XXXXXX\n发票号码：80051234\n")
    assert F.FIELD_CONTRACT_NO not in ex.values, ex.values


def test_invoice_with_contract_reference_still_joins():
    """发票备注里引用了合同号时要能取到——这是发票入包的唯一依据。"""
    ex = F.extract("发票.txt", INVOICE)
    assert _v(ex, F.FIELD_CONTRACT_NO) == "HSYCXS（DD）-2026-0236", ex.values


# ---------------- ④ 日期写法：紧凑式与下划线 ----------------

def test_compact_date_in_filename():
    """扫描件最常见的命名就是 20260512_xxx.pdf，取不到日期会让文件名回落成整理当天。"""
    ex = F.extract("20260512_销售合同.pdf", "矿石销售合同\n正文没有写日期\n")
    assert _v(ex, F.FIELD_DATE) == "2026-05-12", ex.values


def test_underscore_date_in_filename():
    ex = F.extract("2026_05_12_合同.pdf", "矿石销售合同\n正文没有写日期\n")
    assert _v(ex, F.FIELD_DATE) == "2026-05-12", ex.values


def test_bare_compact_date_filename():
    ex = F.extract("20260512.pdf", "矿石销售合同\n")
    assert _v(ex, F.FIELD_DATE) == "2026-05-12", ex.values


def test_contract_no_digits_are_not_a_date():
    """合同号里的数字串不是日期：XS20260801 不能被读成 2026-08-01。"""
    ex = F.extract("XS202608001.pdf", "矿石销售合同\n")
    assert F.FIELD_DATE not in ex.values, ex.values
    ex2 = F.extract("XS20260801.pdf", "矿石销售合同\n")
    assert F.FIELD_DATE not in ex2.values, ex2.values


def test_invalid_month_day_rejected():
    ex = F.extract("合同.txt", "签订日期：2026-13-45\n")
    assert F.FIELD_DATE not in ex.values, ex.values


def test_separated_date_still_wins_over_compact():
    ex = F.extract("20260512_合同.pdf", "签订日期：2026年3月5日\n")
    assert _v(ex, F.FIELD_DATE) == "2026-03-05", ex.values


# ---------------- 真实放货通知：截止日不是单据日、放货单号不是合同号 ----------------

RELEASE_NOTICE = """货物放行通
放货单号：SDHX-SDQYJ-2026120901
知
TO: 山港昌瑞达矿业(山东)有限公司
联系人：李杰15854634631
船名：MV ORANGE TIGER/瑞虎
货物名称：PB粉
数量：5000湿吨
港口：日照港
提货单位：陕西建工材料设备物流集团有限公司
上述货物届时由该公司自行安排提货，提货方应在2027年1月8 日前提完货物，
否则超期所产生的实际堆存费由提货方承担。
山东乐象供应链管理有限公司
2026.年12月.09日
"""


def test_deadline_date_not_used_as_document_date():
    """「应在2027年1月8日前提完货物」是提货截止日；落款 2026.年12月.09日 才是单据日期。"""
    ex = F.extract("瑞虎 5000吨 货权 12.09 陕建.pdf", RELEASE_NOTICE)
    assert _v(ex, F.FIELD_DATE) == "2026-12-09", ex.values


def test_ocr_mangled_signature_date_parses():
    ex = F.extract("扫描件.pdf", "山东乐象供应链管理有限公司\n2026.年12月.09日\n")
    assert _v(ex, F.FIELD_DATE) == "2026-12-09", ex.values


def test_release_notice_number_is_not_contract_no():
    """放货单号 SDHX-SDQYJ-… 里的编号串不能被短模式截走当合同号。"""
    ex = F.extract("瑞虎.pdf", RELEASE_NOTICE)
    assert F.FIELD_CONTRACT_NO not in ex.values, ex.values
    # 但它是这份文件的身份，应落在独立的「单据编号」字段（完整号，不截断）
    assert _v(ex, F.FIELD_DOC_NO) == "SDHX-SDQYJ-2026120901", ex.values


def test_labeled_date_beats_earlier_plain_date():
    ex = F.extract("单据.pdf", "备注：2026-01-01\n签订日期：2026-03-05\n")
    assert _v(ex, F.FIELD_DATE) == "2026-03-05", ex.values


def test_mixed_width_brackets_do_not_truncate_contract_no():
    """OCR 把「（00)」读成全角左、半角右时，括号合计判断，不能把编号截成 SJWLXS。"""
    ex = F.extract("扫描全能王 2026-12-10 16.36.pdf",
                   "矿石销售合同\n合同编号：SJWLXS（00)-2026-YC0721\n签约时间：2026-12-08\n")
    assert _v(ex, F.FIELD_CONTRACT_NO) == "SJWLXS（00)-2026-YC0721", ex.values


def test_sign_time_label_beats_filename_date():
    """扫描件文件名里的拍摄日期与正文「签约时间」同分时，签约时间优先。"""
    ex = F.extract("扫描全能王 2026-12-10 16.36.pdf",
                   "矿石销售合同\n合同编号：SJWLXS（00)-2026-YC0721\n签约时间：2026-12-08\n")
    assert _v(ex, F.FIELD_DATE) == "2026-12-08", ex.values