"""字段提取：公司、日期、编号、金额和数量（纯规则、零 token）。"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from backend.config import settings
from backend.services import quantities

FIELD_COMPANY = "公司名称"
FIELD_CONTRACT_NO = "合同编号"
FIELD_DATE = "日期"
FIELD_AMOUNT = "金额"
FIELD_COUNTERPARTY = "对方单位"
FIELD_UNIT_PRICE = "单价"
FIELD_DOC_NO = "单据编号"
FIELD_QUANTITY = "数量"
FIELD_QUANTITY_UNIT = "数量单位"
FIELD_VESSEL = "船名"
FIELD_GOODS = "货名"
FIELD_LOAD_PORT = "装货港"
FIELD_DISCHARGE_PORT = "卸货港"
FIELD_DELIVERY_LOCATION = "交货地点"


@dataclass
class Candidate:
    """一个字段的一个候选取值，带打分与出处。

    取数不再是「第一个命中就赢」：同一字段收集全部候选，按证据强度排序取最优，
    落选的一起存进证据，用户能看见系统还考虑过什么、为什么选了这个。
    """
    value: str
    score: float
    kind: str            # strong_label / weak_label / small_marker / symbol / bare / pattern
    start: int
    end: int
    where: str = "text"  # text=正文偏移（可映射页码）| filename=文件名偏移
    snippet: str = ""


@dataclass
class Extracted:
    values: dict[str, tuple[str, float]]
    evidence: dict[str, dict] = field(default_factory=dict)


_SNIPPET_PAD = 24


def _snippet(text: str, start: int, end: int) -> str:
    """命中处前后各取若干字，压掉换行——界面上要能一眼看出这个值是从哪句话来的。"""
    a, b = max(0, start - _SNIPPET_PAD), min(len(text), end + _SNIPPET_PAD)
    return re.sub(r"\s+", " ", text[a:b]).strip()


# 日期分隔符容忍 OCR 噪声：扫描件落款常被打成「2026.年12月.09日」。
# 分隔符用 * 而非 ?，才能接住「.年」「月.」这类叠字；前后数字边界防止把合同号/电话里的数字读成日期。
_DATE_RE = re.compile(r"(?<![0-9A-Za-z])(20\d{2})\s*[-/._年]*\s*(\d{1,2})\s*[-/._月]*\s*(\d{1,2})(?![0-9A-Za-z])")
# 截止/交货/有效期里的日期不是单据日期：「提货方应在2027年1月8日前提完货物」曾被当成出具日期
_DATE_AVOID_RE = re.compile(r"截止|前提完|应在|提货期|交货期|有效期|到期|之前提完|限于")
_DATE_LABEL_HEAD_RE = re.compile(
    r"(?:签订日期|签约日期|签署日期|开票日期|出单日期|签发日期|制单日期"
    r"|签订时间|签约时间|签署时间|开票时间|出单时间|签发时间|制单时间|日期|Date)\s*[：:]?", re.I)
# 扫描件文件名最常见的就是 20260512_xxx.pdf。紧凑式必须独立成串：前后再接字母数字就
# 不是日期，否则合同号 XS20260801 里的数字会被读成 2026-08-01。
_DATE_COMPACT_RE = re.compile(r"(?<![0-9A-Za-z])(20\d{2})(\d{2})(\d{2})(?![0-9A-Za-z])")
# 显式标签优先：发票上“发票号码/开票日期”很常见，靠位置取胜会把发票号当成合同号，
# 归集与对账就都接不上。所以先只认带“合同/协议/订单/项目”的显式标签。
# 「结算单号/单据编号」标识的是这份单据自己，不是它所属的业务，收进来会让结算单
# 自立门户建包，永远接不上合同，对账于是一直报「缺结算单」。
_NO_LABEL_RE = re.compile(
    r"(?:合同编号|合同号|协议编号|框架合同号|订单编号|订单号|项目编号)"
    # 真实合同号带全角括号：HSYCXS（DD）-2026-0236。字符集不收括号就会被截成 HSYCXS，
    # 同一个系列的所有合同全被塞进一个业务包，归集与对账接不上，用户只能手工重填编号。
    r"[号码:：\s]*([A-Za-z0-9][A-Za-z0-9\-_/（）()．.#·]{3,40})")
# 兜底也只认业务词前缀：裸「编号/号码」会把发票号码、纳税人识别号当成合同号。
_NO_ANY_RE = re.compile(
    r"(?:合同|协议|订单|项目)[号码:：\s]*"
    r"([A-Za-z0-9][A-Za-z0-9\-_/（）()．.#·]{3,40})")
# 括号段是真实编号的一部分：HSYCXS（DD）-2026-0236。不认括号就只能拿到 HSYCXS，
# 而扫描件常常只在文件名里带编号，正文一个字都没有。
_NO_SHORT_RE = re.compile(
    r"\b([A-Z]{2,6}(?:[（(][\u4e00-\u9fa5A-Za-z0-9]{1,8}[)）])?[-_]?\d{4,12}(?:[-_]\d{1,4})?)\b")
# 文件名里的“合同/发票”字样太常见，只用显式标签，避免把“专用发票8005”里的 8005 当编号。
_NO_RES_FILE = [(_NO_LABEL_RE, 0.9), (_NO_SHORT_RE, 0.55)]
_NO_RES_BODY = [(_NO_LABEL_RE, 0.92), (_NO_ANY_RE, 0.8), (_NO_SHORT_RE, 0.6)]
# 单据自己的单号不是合同号：放货/出库/提货/结算单号、发票号码里的编号串曾被短模式截走当合同号
_NO_AVOID_RE = re.compile(r"放货单号|出库单号|提货单号|入库单号|结算单号|发票号码|纳税人识别号|单号|编号")
# 单据自己的编号单独成字段：它是这份文件的身份，但不是它所属业务的合同号。
# 放货/出库/结算单靠它命名与检索，归集仍只认合同号，避免自立门户建包。
_DOC_NO_LABEL_RE = re.compile(
    r"(?:放货单号|出库单号|提货单号|入库单号|结算单号|单据编号|发票号码|放货编号|出库编号)"
    r"[号码:：\s]*([A-Za-z0-9][A-Za-z0-9\-_/（）()．.#·]{3,40})")
# 单价不是金额。合同写「799.05元/湿吨」，总额在两行之后的「合同总金额(人民币) 7990500.00元」；
# 把单价当金额，对账就会把每份合同都报成「金额不符」，业务包上的差额也是假的。
# 括号段整体可选：「合同总金额：7990500.00元」不带(人民币)才是最常见写法。
# 从前左括号是必需项，十种常见标签里七种取不到数，只能退到裸金额的低置信通道。
_AMOUNT_TAIL = (r"\s*(?:[（(][^（）()]{0,14}[)）]?)?\s*[为:：]?\s*[¥￥]?\s*"
                r"([\d,]+(?:\.\d{1,2})?)\s*(?:元|圆|CNY|RMB)?")
# 标签按「有多能定性」分档，而不是全都同分靠文本先后取胜：
# 从前 generic 的「金额」出现在前面，就会压过后面明确写着「合同总金额」的那个数。
# 不含税总额不是结算依据：对账比的是含税总额，取错口径差的就是那笔税额。
# 「累计结算金额」不进强档：归集要把同类单据的金额相加，取累计值会让多张结算单重复计数。
_AMOUNT_STRONG_RE = re.compile(
    r"(?<!不含税)(?<!累计)(?:合同总金额|合同总价款|合同总价|合同金额|价税合计|最终结算金额|结算总金额|结算金额)"
    + _AMOUNT_TAIL, re.I)
_AMOUNT_MEDIUM_RE = re.compile(r"(?<!不含税)(?:总金额|合计金额|金额合计|总额)" + _AMOUNT_TAIL, re.I)
_AMOUNT_WEAK_RE = re.compile(r"(?<!不含税)(?:金额|总价|价款|货款)" + _AMOUNT_TAIL, re.I)
# 发票总额常只以「价税合计（大写）玖佰…元整 （小写）9029265.00」给出：小写标记就是总额本身
_TOTAL_SMALL_RE = re.compile(
    r"(?:价税合计|合计金额|金额合计|总金额|总额|合同总金额)[^0-9]{0,40}?(?:[（(]\s*小写\s*[)）]|小写)"
    r"\s*[：:]?\s*[¥￥]?\s*([\d,]+(?:\.\d{1,2})?)")
# (正则, 分数, 证据类型, 允许回看多少字判断上下文)
# 标签命中只看紧邻的几个字，裸金额看得更宽。分数同时用于排序与落库置信度，
# 所以「只有一个¥符号」必须低于「明确写着合同总金额」——从前它反而给 0.9。
_MONEY_RES = [
    (_TOTAL_SMALL_RE, 0.9, "small_marker", 12),
    (_AMOUNT_STRONG_RE, 0.88, "strong_label", 12),
    (_AMOUNT_MEDIUM_RE, 0.8, "medium_label", 12),
    (re.compile(r"[¥￥]\s*([\d,]+(?:\.\d{1,2})?)"), 0.7, "symbol", 24),
    (_AMOUNT_WEAK_RE, 0.65, "weak_label", 12),
    (re.compile(r"([\d,]+(?:\.\d{1,2})?)\s*(?:元|人民币)"), 0.6, "bare", 24),
]
# 没有标签的裸金额多看一眼上下文：附近写着税额/保证金/单价，就不是本单据的成交金额
_AMOUNT_AVOID_RE = re.compile(r"不含税|税额|税金|违约金|保证金|押金|费率|折扣|单价|溢价|运费")
_CLAUSE_BREAK_RE = re.compile(r"[。；;！!？?]")
# 金额后面紧跟 /元·每 的就是单价，不能当总额用
_UNIT_TAIL_RE = re.compile(r"^(?:元|圆)?\s*[/·每]")
_UNIT_PRICE_RE = re.compile(
    r"([\d,]+(?:\.\d{1,4})?)\s*(?:元|人民币)\s*[/·每]\s*((?:湿|干)?(?:吨|公斤|千克|立方米|方|箱|件|台|张|度|米))")
# 合同常常只写单价与数量，总额要自己算；数量口径只认这几个单位，且必须唯一，宁缺毋滥
_QTY_NUMBER = r"(?<![\d.,，\-−])(?:\d{1,3}(?:[,，]\d{3})+|\d+)(?:\.\d+)?(?![\d.,，])"
_QTY_UNIT = r"(?:湿吨|干吨|千克|公斤|立方米|吨|克|方|箱|件|台|张|套|个|袋|包|米|升|WMT\b|DMT\b|KG\b|TON\b|T\b|M[³3]\b)"
_QTY_LABEL_RE = re.compile(
    r"(?P<label>(?:本次|本批|本期|最终|实际|合计|总)?(?:结算数量|结算重量|结算量|交货数量|交货量|提货数量|提货量|"
    r"出库数量|入库数量|实收数量|实发数量|实提数量|实提量|实收量|净重|净重量|合同数量|约定数量|采购数量|销售数量|数量合计|总数量|"
    r"数量|重量|吨数))"
    r"\s*(?:[（(]\s*(?P<header_unit>" + _QTY_UNIT + r")\s*[)）])?\s*[为是:：=]*\s*"
    r"(?P<number>" + _QTY_NUMBER + r")"
    r"(?:\s*(?:(?:±|\+/-)\s*\d+(?:\.\d+)?\s*[%％]\s*)?(?P<unit>" + _QTY_UNIT + r"))?", re.I)
_QTY_BARE_RE = re.compile(r"(?P<number>" + _QTY_NUMBER + r")\s*(?P<unit>" + _QTY_UNIT + r")", re.I)
_QTY_AVOID_RE = re.compile(r"累计|累积|毛重|皮重|扣重|每批|每次|每天|每车|每件|每箱|每吨|已开票|已开|尚欠|剩余|还应|不少于|不超过|最多|最少")
_VESSEL_LABELS = ("船名", "船舶名称", "船只", "轮船", "船号", "Vessel", "M/V")
_VESSEL_AVOID_RE = re.compile(r"^(?:本轮|首轮|一轮|二轮|三轮|车轮|齿轮|货轮|海轮|油轮|散货轮|拖轮)$")
_GOODS_LABELS = ("货物或应税劳务名称", "货物名称", "货名", "品名", "品种", "矿种", "标的物", "标的", "商品名称")
_GOODS_AVOID_RE = re.compile(r"(?:金额|单价|数量|合计|总计|日期|编号|税率|税额|货款|信息|账号|开户行|地址|电话)$")
_QTY_EXEC_LABEL_RE = re.compile(
    r"最终结算数量|结算数量|结算重量|结算量|实提数量|实提量|实收数量|实收量|实发数量|实际数量|交货数量|交货量|提货数量|提货量|出库数量|入库数量|净重|净重量"
)
_QTY_CONTRACT_LABEL_RE = re.compile(r"合同数量|约定数量|采购数量|销售数量")
_UNIT_PRICE_STRONG_RE = re.compile(r"最终结算单价|最终单价|结算单价|实际单价")
_UNIT_PRICE_WEAK_RE = re.compile(r"临时单价|暂定单价|参考单价|不含税")
_SKIP_TEXT_VALS = {"无", "空", "待定", "略", "见附表", "见附件", "详见附件", "—", "-", "--", "/"}
# 当事方标签：中文标签后的冒号/空格可有可无；To/From/致 必须带显式分隔符且整词匹配，
# 否则「双方一致同意严格遵守本合同」里的「致」会把半句条款当成公司名（真实翻车样本）。
_COMPANY_TAIL = r"[\u4e00-\u9fa5A-Za-z0-9（）()]{4,40}?(?:公司|集团|银行|厂|中心|事务所|研究院|设计院|合作社)"
_COMPANY_LABEL = (
    r"(?:甲方|乙方|买方|卖方|供方|需方|客户|公司名称|销售方|购买方|收款人|付款人|开票单位"
    r"|单位名称|结算对象|收货单位|往来单位)"
    # 「甲方（需方）：」与「购买方名称：」是合同/发票的标准写法，从前一律认不出，
    # 整份发票的当事方列表为空。括号角色与「名称」后缀都可选，但后面必须仍有冒号或
    # 空格，否则「甲方收到供应商（…）货权转移单后」这类条款会被当成签署方。
    r"(?:[（(][^（）()]{0,10}[)）])?(?:名称|全称)?[：:\s]+")
_COMPANY_RE = re.compile(r"(?:" + _COMPANY_LABEL + r"|\b(?:To|From)\b[：:\s]+|致[：:]\s*)"
                           + r"(" + _COMPANY_TAIL + ")", re.I)


# 编号结尾不该悬着半个括号或分隔符：'ABC（' 说明括号里是中文主体，抓到的其实不是完整编号
_NO_TRIM = "（(-—–_/．.·#、,，:：的 \t"


def _clean_no(raw: str) -> str:
    s = (raw or "").strip().rstrip(_NO_TRIM)
    # 全/半角括号要合计判断：OCR 常把「（00)」这种混搭括号读出来，
    # 分开数会让「（」显得没闭合，把 SJWLXS（00)-2026-YC0721 截成 SJWLXS。
    opens = s.count("（") + s.count("(")
    closes = s.count("）") + s.count(")")
    if opens > closes:
        cut = max(s.rfind("（"), s.rfind("("))
        if cut > 0:
            s = s[:cut].rstrip(_NO_TRIM)
    return s


# 公司名比对忽略空格与全半角括号：「华山云创供应链科技（山西）有限公司」＝「华山云创供应链科技有限公司」
_COMPANY_NOISE_RE = re.compile(r"[\s（）()]")


def _norm_num(s: str) -> float | None:
    try:
        return float(s.replace(",", ""))
    except ValueError:
        return None


def _same_company(a: str, b: str) -> bool:
    return _COMPANY_NOISE_RE.sub("", a or "") == _COMPANY_NOISE_RE.sub("", b or "")


def is_our_company(name: str, ours: list[str] | None = None) -> bool:
    """判断公司名是否命中任一已配置的「本公司名称」（忽略空格与全半角括号）。"""
    cand = (name or "").strip()
    if not cand:
        return False
    targets = settings.our_companies if ours is None else ours
    return any(_same_company(cand, t) for t in targets)


def _party_matches(body: str) -> list[tuple[str, re.Match]]:
    """文中出现过的当事方公司，按出现顺序去重，连同命中位置一起给出（证据要用）。"""
    out: list[tuple[str, re.Match]] = []
    for m in _COMPANY_RE.finditer(body):
        name = m.group(1).strip()
        if name and not any(_same_company(name, x) for x, _ in out):
            out.append((name, m))
    return out


def _parties(body: str) -> list[str]:
    return [name for name, _ in _party_matches(body)]


def _valid_ymd(y: str, mo: str, d: str) -> bool:
    return 1 <= int(mo) <= 12 and 1 <= int(d) <= 31


def _date_candidates(filename: str, body: str) -> list[Candidate]:
    """显式日期标签 > 普通日期 > 文件名紧凑式；截止/交货类日期一律排除；月日越界不要。"""
    out: dict[str, Candidate] = {}

    def add(value: str, score: float, kind: str, m: re.Match, src: str, where: str) -> None:
        prev = out.get(value)
        if prev is not None and (prev.score, prev.where == "filename") >= (score, where == "filename"):
            return
        out[value] = Candidate(value, score, kind, m.start(), m.end(), where,
                               _snippet(src, m.start(), m.end()))

    def ymd(m: re.Match) -> str | None:
        if not _valid_ymd(*m.groups()):
            return None
        y, mo, d = m.groups()
        return f"{y}-{int(mo):02d}-{int(d):02d}"

    scoped = body[:3000]
    # 显式标签（签订/开票/出单日期…）最强：标签后就近取日期
    for lm in _DATE_LABEL_HEAD_RE.finditer(scoped):
        dm = _DATE_RE.search(scoped, lm.end(), lm.end() + 40)
        if dm and (v := ymd(dm)):
            add(v, 0.92, "date_labeled", dm, scoped, "text")
    for src, where in ((filename or "", "filename"), (scoped, "text")):
        for m in _DATE_RE.finditer(src):
            if _DATE_AVOID_RE.search(_context_before(src, m.start(), 12)):
                continue
            if v := ymd(m):
                add(v, 0.9, "date_sep", m, src, where)
    for m in _DATE_COMPACT_RE.finditer(filename or ""):
        if v := ymd(m):
            add(v, 0.85, "date_compact", m, filename or "", "filename")
    return sorted(out.values(), key=lambda c: (-c.score, c.where != "filename", c.start))


def _pick_date(filename: str, body: str) -> tuple[str, float] | None:
    got = _date_candidates(filename, body)
    return (got[0].value, got[0].score) if got else None


def _context_before(body: str, start: int, window: int) -> str:
    """回看上下文，但不跨句末标点。

    上一句写着「履约保证金另计」，不该否掉本句明确写着的「合同总金额：7990500.00元」。
    换行不算句末：合同常把标签与数字分两行写（「合同不含税总金额（人民币）\\n7071238.94元」），
    那种情况仍要看得见上一行的不含税。
    """
    seg = body[max(0, start - window):start]
    breaks = list(_CLAUSE_BREAK_RE.finditer(seg))
    return seg[breaks[-1].end():] if breaks else seg


def _amount_candidates(body: str) -> list[Candidate]:
    """收集全部金额候选再按证据强度排序；紧跟 /元·每 的单价一律排除。

    同一个数字会被强/中/弱三档标签正则各命中一次，按数字自身的偏移去重、保留最高分，
    否则「合同总金额」会被它自己内部的「金额」重复计票。
    """
    out: dict[tuple[int, int], Candidate] = {}
    for rx, score, kind, window in _MONEY_RES:
        for m in rx.finditer(body):
            if _UNIT_TAIL_RE.match(body[m.end():m.end() + 8]):
                continue
            if _AMOUNT_AVOID_RE.search(_context_before(body, m.start(), window)):
                continue
            v = _norm_num(m.group(1))
            if v is None or v <= 0:
                continue
            key = m.span(1)
            prev = out.get(key)
            if prev is not None and prev.score >= score:
                continue
            out[key] = Candidate(f"{v:.2f}", score, kind, m.start(), m.end(), "text",
                                 _snippet(body, m.start(), m.end()))
    return sorted(out.values(), key=lambda c: (-c.score, c.start))


def _pick_amount(body: str) -> tuple[str, float] | None:
    got = _amount_candidates(body)
    return (got[0].value, got[0].score) if got else None


def _no_candidates(filename: str, body: str) -> list[Candidate]:
    """编号候选：文件名与正文一起收集，按分数排序，不再「文件名先命中就 break」。

    从前文件名里一个 0.55 的裸模式猜测，会压过正文明确写着「合同编号：」的 0.75。
    整个文件名就是一个编号时另当别论：那是用户 deliberate 的命名，证据强于正则分数，
    提到 0.85（仍低于正文明示标签），否则扫描件唯一的身份标识会被置信度门槛挡在名字外。
    """
    out: dict[str, Candidate] = {}
    stem = re.sub(r"\.[A-Za-z0-9]{1,5}$", "", filename or "")
    stem = re.sub(r"\.(pdf|jpe?g|png|gif|bmp|tiff?|webp|docx?|xlsx?|pptx?|txt|csv|ofd)(-\d+)?$",
                  "", stem, flags=re.I)
    for src, res, cap, where in ((filename or "", _NO_RES_FILE, 0.85, "filename"),
                                 (body[:5000], _NO_RES_BODY, 1.0, "text")):
        for rx, c in res:
            kind = "pattern" if rx is _NO_SHORT_RE else "label"
            for m in rx.finditer(src):
                no = _clean_no(m.group(1))
                if len(no) < 3:
                    continue
                # 短模式截到的是「放货单号：SDHX-…」里的尾巴时，那不是合同号
                if kind == "pattern" and _NO_AVOID_RE.search(_context_before(src, m.start(), 10)):
                    continue
                score = min(cap, c)
                if where == "filename" and stem and len(no) >= 0.8 * len(stem):
                    score, kind = max(score, 0.85), "filename_identity"
                prev = out.get(no)
                if prev is not None and prev.score >= score:
                    continue
                out[no] = Candidate(no, score, kind, m.start(), m.end(), where,
                                    _snippet(src, m.start(), m.end()))
    return sorted(out.values(), key=lambda c: (-c.score, c.where != "text", c.start))


def _unit_price_candidates(body: str) -> list[tuple[Candidate, str]]:
    out: list[tuple[Candidate, str]] = []
    for m in _UNIT_PRICE_RE.finditer(body):
        v = _norm_num(m.group(1))
        if v is None or v <= 0:
            continue
        value = f"{v:.4f}".rstrip("0").rstrip(".")
        ctx = body[max(0, m.start() - 18):m.start()]
        if _UNIT_PRICE_STRONG_RE.search(ctx):
            score = 0.92
        elif _UNIT_PRICE_WEAK_RE.search(ctx):
            score = 0.75
        else:
            score = 0.85
        cand = Candidate(value, score, "unit_price", m.start(), m.end(), "text",
                         _snippet(body, m.start(), m.end()))
        out.append((cand, (m.group(2) or "").strip()))
    out.sort(key=lambda pair: (-pair[0].score, pair[0].start))
    return out


def _unit_price_candidate(body: str) -> tuple[Candidate, str] | None:
    cands = _unit_price_candidates(body)
    return cands[0] if cands else None


def _pick_unit_price(body: str) -> tuple[str, float] | None:
    got = _unit_price_candidate(body)
    return (got[0].value, got[0].score) if got else None


def _norm_num_str(raw: str) -> str:
    return re.sub(r"[,，\s]+", "", raw or "")


def _clean_text_val(raw: str, *, vessel: bool = False) -> str:
    s = re.sub(r"\s+", " ", (raw or "").strip()).strip("：:，,;；。\"'（）()【】[] ")
    if vessel:
        s = re.split(r"\s*(?:航次|Voy|V\.)[：:\sA-Za-z0-9\-]*$", s, flags=re.I)[0].strip()
    else:
        s = re.split(r"\s+(?:数量|单价|规格|型号|金额|重量|品位|合计)[：:\s\d]", s)[0].strip()
    if not s or s in _SKIP_TEXT_VALS:
        return ""
    return s[:80]


def _label_pattern(labels: list[str]) -> str:
    ordered = sorted({l.strip() for l in labels if l and l.strip()}, key=len, reverse=True)
    return "|".join(re.escape(l) for l in ordered)


def _quantity_candidates(body: str, extra_aliases: list[str] | None = None,
                         document_type: str = "") -> list[tuple[Candidate, str]]:
    """提取数量与单位：结算/实提等履约量与合同量分级计分；无标签时仅当全文数量唯一才采信。"""
    labeled: list[tuple[Candidate, str]] = []
    seen_spans: set[tuple[int, int]] = set()
    regexes: list[tuple[re.Pattern, float, str]] = [(_QTY_LABEL_RE, 0.88, "qty_label")]
    if extra_aliases:
        pat = _label_pattern(extra_aliases)
        if pat:
            rx = re.compile(
                r"(?P<label>" + pat + r")"
                r"\s*(?:[（(]\s*(?P<header_unit>" + _QTY_UNIT + r")\s*[)）])?\s*[为是:：=]*\s*"
                r"(?P<number>" + _QTY_NUMBER + r")"
                r"(?:\s*(?:(?:±|\+/-)\s*\d+(?:\.\d+)?\s*[%％]\s*)?(?P<unit>" + _QTY_UNIT + r"))?",
                re.I,
            )
            regexes.append((rx, 0.86, "qty_alias"))

    is_contract = "合同" in (document_type or "")
    for rx, base_score, kind in regexes:
        for m in rx.finditer(body):
            span = (m.start("number"), m.end("number"))
            if span in seen_spans:
                continue
            label_text = m.group("label") or ""
            prefix = body[max(0, m.start() - 8):m.start()]
            if _QTY_AVOID_RE.search(prefix) or _QTY_AVOID_RE.search(label_text):
                continue
            num_str = _norm_num_str(m.group("number"))
            num_val = _norm_num(num_str)
            if num_val is None or num_val <= 0:
                continue
            if _QTY_EXEC_LABEL_RE.search(label_text):
                score = 0.88 if is_contract else 0.94
            elif _QTY_CONTRACT_LABEL_RE.search(label_text):
                score = 0.91 if is_contract else 0.85
            else:
                score = base_score
            gd = m.groupdict()
            unit = (gd.get("unit") or gd.get("header_unit") or "").strip()
            seen_spans.add(span)
            cand = Candidate(num_str, score, kind, m.start(), m.end(), "text",
                             _snippet(body, m.start(), m.end()))
            labeled.append((cand, unit))

    if labeled:
        labeled.sort(key=lambda pair: (-pair[0].score, pair[0].start))
        return labeled

    # 表格型写法（如发票明细：单位 数量 单价 金额 / 湿吨 10000 799.05）
    tbl_m = re.search(
        r"单位\s+数量\s+单价[^\r\n]*\r?\n\s*[^\r\n]*?\b(" + _QTY_UNIT + r")\s+(" + _QTY_NUMBER + r")\b",
        body, re.I,
    )
    if tbl_m:
        num_str = _norm_num_str(tbl_m.group(2))
        if (_norm_num(num_str) or 0) > 0:
            cand = Candidate(num_str, 0.82, "qty_table", tbl_m.start(), tbl_m.end(), "text",
                             _snippet(body, tbl_m.start(), tbl_m.end()))
            return [(cand, tbl_m.group(1).strip())]

    bare: list[tuple[Candidate, str]] = []
    for m in _QTY_BARE_RE.finditer(body):
        prefix = body[max(0, m.start() - 12):m.start()]
        if _QTY_AVOID_RE.search(prefix) or re.search(r"[/·每]\s*$", prefix):
            continue
        num_str = _norm_num_str(m.group("number"))
        num_val = _norm_num(num_str)
        if num_val is None or num_val <= 0:
            continue
        cand = Candidate(num_str, 0.68, "qty_bare", m.start(), m.end(), "text",
                         _snippet(body, m.start(), m.end()))
        bare.append((cand, (m.group("unit") or "").strip()))

    distinct_vals = {c.value for c, _ in bare}
    return bare if len(distinct_vals) == 1 else []


def _vessel_candidates(body: str, aliases: list[str] | None = None) -> list[Candidate]:
    labels = list(_VESSEL_LABELS) + [a for a in (aliases or []) if a not in _VESSEL_LABELS]
    pat = _label_pattern(labels)
    rx = re.compile(
        r"(?:" + pat + r")(?:[ \t]*/[ \t]*航次)?(?:[ \t]*[：:=]+[ \t]*|[ \t]+)([^\r\n，,;；。]{2,40})",
        re.I,
    )
    out: list[Candidate] = []
    seen: set[str] = set()
    for m in rx.finditer(body):
        val = _clean_text_val(m.group(1), vessel=True)
        if not val or val in seen or _VESSEL_AVOID_RE.match(val):
            continue
        seen.add(val)
        out.append(Candidate(val, 0.85, "vessel_label", m.start(), m.end(), "text",
                             _snippet(body, m.start(), m.end())))
    if not out:
        for m in re.finditer(r"[“\"'「]([\u4e00-\u9fa5A-Za-z0-9]{2,12}轮)[”\"'」]", body):
            val = _clean_text_val(m.group(1), vessel=True)
            if not val or val in seen or _VESSEL_AVOID_RE.match(val):
                continue
            seen.add(val)
            out.append(Candidate(val, 0.78, "vessel_quoted", m.start(), m.end(), "text",
                                 _snippet(body, m.start(), m.end())))
    return out


def _goods_candidates(body: str, aliases: list[str] | None = None) -> list[Candidate]:
    labels = list(_GOODS_LABELS) + [a for a in (aliases or []) if a not in _GOODS_LABELS]
    pat = _label_pattern(labels)
    rx = re.compile(r"(?:" + pat + r")[ \t]*[：:=]+[ \t]*([^\r\n，,;；。]{1,40})", re.I)
    out: list[Candidate] = []
    seen: set[str] = set()
    for m in rx.finditer(body):
        val = _clean_text_val(m.group(1))
        if not val or val in seen or _GOODS_AVOID_RE.search(val):
            continue
        seen.add(val)
        out.append(Candidate(val, 0.85, "goods_label", m.start(), m.end(), "text",
                             _snippet(body, m.start(), m.end())))
    if not out:
        tbl_m = re.search(
            r"(?:货物或应税劳务名称|货物名称|品名)[ \t]+规格型号[ \t]+单位[ \t]+数量[^\r\n]*\r?\n[ \t]*([^\s\d][^\s]{1,30})",
            body,
        )
        if tbl_m:
            val = _clean_text_val(tbl_m.group(1))
            if val and not _GOODS_AVOID_RE.search(val):
                out.append(Candidate(val, 0.82, "goods_table", tbl_m.start(), tbl_m.end(), "text",
                                     _snippet(body, tbl_m.start(), tbl_m.end())))
    if not out:
        inline_m = re.search(
            _QTY_NUMBER + r"[ \t]*(?:湿吨|干吨|千克|公斤|吨)[ \t]*([A-Za-z0-9\u4e00-\u9fa5]{1,16}?(?:粉|矿|煤|焦|钢|板|卷|铝|铜|铁|砂|石|渣|粒|块))(?![\u4e00-\u9fa5A-Za-z0-9])",
            body,
        )
        if inline_m:
            val = _clean_text_val(inline_m.group(1))
            if val and not _GOODS_AVOID_RE.search(val):
                out.append(Candidate(val, 0.75, "goods_inline", inline_m.start(), inline_m.end(), "text",
                                     _snippet(body, inline_m.start(), inline_m.end())))
    return out


def _custom_candidates(body: str, defn: dict) -> list[Candidate]:
    mode = defn.get("extract_mode", "label")
    pattern = (defn.get("extract_pattern") or "").strip()
    ftype = defn.get("field_type", "text")
    out: list[Candidate] = []
    seen: set[str] = set()
    if mode == "regex" and pattern:
        try:
            rx = re.compile(pattern, re.I)
        except re.error:
            return []
        for m in rx.finditer(body):
            raw = m.group(1) if rx.groups >= 1 else m.group(0)
            val = _norm_num_str(raw) if ftype in ("number", "money", "quantity") else _clean_text_val(raw)
            if not val or val in seen:
                continue
            seen.add(val)
            out.append(Candidate(val, 0.85, "custom_regex", m.start(), m.end(), "text",
                                 _snippet(body, m.start(), m.end())))
        return out

    labels = [defn["name"], *(defn.get("aliases") or [])]
    pat = _label_pattern(labels)
    if not pat:
        return []
    if ftype in ("number", "money", "quantity"):
        rx = re.compile(r"(?:" + pat + r")\s*[：:=\s]*(" + _QTY_NUMBER + r")", re.I)
    else:
        rx = re.compile(r"(?:" + pat + r")[ \t]*[：:=]+[ \t]*([^\r\n，,;；。]{1,60})", re.I)
    for m in rx.finditer(body):
        raw = m.group(1)
        if ftype == "date":
            dm = _DATE_RE.search(raw)
            if not dm or not _valid_ymd(dm.group(1), dm.group(2), dm.group(3)):
                continue
            val = f"{dm.group(1)}-{int(dm.group(2)):02d}-{int(dm.group(3)):02d}"
        else:
            val = _norm_num_str(raw) if ftype in ("number", "money", "quantity") else _clean_text_val(raw)
        if not val or val in seen:
            continue
        seen.add(val)
        out.append(Candidate(val, 0.82, "custom_label", m.start(), m.end(), "text",
                             _snippet(body, m.start(), m.end())))
    return out


def _derive_total(unit: float, body: str, price_unit: str = "") -> tuple[str, float] | None:
    """没有明示总额时用单价×数量补：合同只写「799.05元/湿吨 + 10000吨」也要有金额可核。

    数量必须唯一（带标签的数量优先），否则宁可空着——凑出来的总额会让对账报出假的「金额不符」。
    """
    if unit <= 0 or not price_unit:
        return None
    for rx in (_QTY_LABEL_RE, _QTY_BARE_RE):
        matches = []
        for m in rx.finditer(body):
            v = _norm_num(m.group("number"))
            if not v:
                continue
            gd = m.groupdict()
            qunit = (gd.get("unit") or gd.get("header_unit") or "").strip()
            if not qunit:
                continue
            converted = quantities.convert_for_price(str(v), qunit, price_unit)
            if converted is None:
                return None
            matches.append(float(converted))
        vals = set(matches)
        if len(vals) == 1:
            qty = vals.pop()
            if qty > 1:
                return f"{unit * qty:.2f}", 0.7
    return None


def _evidence(cands: list[Candidate], chosen: Candidate) -> dict:
    """落库的证据：选中值的出处 + 参与竞争的候选（含落选者）。

    只存字符偏移与上下文快照，不存整段正文——正文已经在 document_texts 里。
    """
    return {"kind": chosen.kind, "where": chosen.where,
            "start": chosen.start, "end": chosen.end, "snippet": chosen.snippet,
            "candidates": [{"value": c.value, "score": c.score, "kind": c.kind,
                            "where": c.where, "snippet": c.snippet} for c in cands[:6]]}


def extract(filename: str, text: str, db=None, document_type: str = "") -> Extracted:
    from backend.services import field_defs

    states = field_defs.definition_states(db, document_type)
    defs = [d for d in states if d.get("enabled", True)]
    def_map = {d["name"]: d for d in defs}
    values: dict[str, tuple[str, float]] = {}
    evidence: dict[str, dict] = {}
    body = text or ""

    def put(name: str, cands: list[Candidate], chosen: Candidate | None = None,
            extra_ev: dict | None = None) -> None:
        defn = def_map.get(name)
        if defn is None or defn.get("extract_mode") == "manual":
            return
        pick = chosen or (cands[0] if cands else None)
        if pick is None:
            return
        values[name] = (pick.value, pick.score)
        ev = _evidence(cands, pick)
        if extra_ev:
            ev.update(extra_ev)
        evidence[name] = ev

    def builtin_allowed(name: str) -> bool:
        defn = def_map.get(name)
        return defn is not None and defn.get("extract_mode") != "manual"

    put(FIELD_DATE, _date_candidates(filename, body))
    put(FIELD_CONTRACT_NO, _no_candidates(filename, body))
    dm = _DOC_NO_LABEL_RE.search(body[:5000])
    if dm:
        no = _clean_no(dm.group(1))
        if len(no) >= 3:
            put(FIELD_DOC_NO, [Candidate(no, 0.9, "doc_no_label", dm.start(), dm.end(), "text",
                                         _snippet(body, dm.start(), dm.end()))])

    scoped = body[:6000]
    unit_pairs = _unit_price_candidates(scoped) if builtin_allowed(FIELD_UNIT_PRICE) else []
    unit_c, price_unit = unit_pairs[0] if unit_pairs else (None, "")
    if unit_c:
        put(FIELD_UNIT_PRICE, [c for c, _ in unit_pairs], unit_c,
            extra_ev={"unit": price_unit} if price_unit else None)

    can_derive_total = all(builtin_allowed(name) for name in (
        FIELD_AMOUNT, FIELD_UNIT_PRICE, FIELD_QUANTITY, FIELD_QUANTITY_UNIT,
    ))
    derived = (_derive_total(_norm_num(unit_c.value) or 0.0, scoped, price_unit)
               if unit_c and can_derive_total else None)
    amounts = _amount_candidates(scoped)
    if not amounts and derived:
        amounts = [Candidate(derived[0], derived[1], "derived",
                             unit_c.start, unit_c.end, "text", unit_c.snippet)]
    elif derived:
        # 明示总额与「单价×数量」互相印证：两条独立通道算出同一个数，值得多给一点置信度
        for c in amounts:
            if c.value == derived[0]:
                c.score = round(min(0.95, c.score + 0.05), 4)
        amounts.sort(key=lambda c: (-c.score, c.start))
    if amounts:
        put(FIELD_AMOUNT, amounts)

    # 优先业务字段：数量 / 数量单位 / 船名 / 货名
    qty_def = def_map.get(FIELD_QUANTITY)
    if qty_def and qty_def.get("extract_mode") != "manual":
        qty_pairs = _quantity_candidates(scoped, (qty_def or {}).get("aliases"), document_type=document_type)
        if qty_pairs:
            qty_cands = [c for c, _ in qty_pairs]
            top_cand, top_unit = qty_pairs[0]
            extra_ev = {}
            if top_unit:
                extra_ev["unit"] = top_unit
                target_unit = (qty_def or {}).get("unit") or ""
                norm = (quantities.convert(top_cand.value, top_unit, target_unit)
                        if target_unit else quantities.normalized(top_cand.value, top_unit))
                if norm is not None:
                    extra_ev["normalized"] = {"value": quantities.format_number(norm[0]), "unit": norm[1]}
            put(FIELD_QUANTITY, qty_cands, top_cand, extra_ev=extra_ev)
            if top_unit and (def_map.get(FIELD_QUANTITY_UNIT, {}).get("extract_mode") != "manual"):
                put(FIELD_QUANTITY_UNIT, [Candidate(top_unit, top_cand.score, "qty_unit",
                                                    top_cand.start, top_cand.end, "text", top_cand.snippet)])

    vessel_def = def_map.get(FIELD_VESSEL)
    if vessel_def and vessel_def.get("extract_mode") != "manual":
        put(FIELD_VESSEL, _vessel_candidates(scoped, (vessel_def or {}).get("aliases")))

    goods_def = def_map.get(FIELD_GOODS)
    if goods_def and goods_def.get("extract_mode") != "manual":
        put(FIELD_GOODS, _goods_candidates(scoped, (goods_def or {}).get("aliases")))

    # 港口/交货地点保留为可配置的文本字段；默认配置提供常见中文别名，
    # 业务方也可以在字段配置中补充自己的港口字段。
    for location_name in (FIELD_LOAD_PORT, FIELD_DISCHARGE_PORT, FIELD_DELIVERY_LOCATION):
        location_def = def_map.get(location_name)
        if location_def and location_def.get("extract_mode") != "manual":
            put(location_name, _custom_candidates(scoped, location_def))

    party_ms = _party_matches(scoped)
    parties = [n for n, _ in party_ms]
    party_cands = [Candidate(n, 0.7, "party_label", m.start(), m.end(), "text",
                             _snippet(scoped, m.start(), m.end())) for n, m in party_ms]

    def chosen_party(name: str, score: float) -> Candidate | None:
        return next((Candidate(name, score, c.kind, c.start, c.end, c.where, c.snippet)
                     for c in party_cands if _same_company(c.value, name)), None)

    ours = settings.our_companies
    if ours:
        # 本公司名称是全局口径：文档里出现过才算证据，没出现也不硬塞进字段（免得白送字段覆盖率）
        mine = next((x for x in parties if is_our_company(x, ours)), "")
        if mine:
            put(FIELD_COMPANY, party_cands, chosen_party(mine, 0.7))
        other = next((x for x in parties if not is_our_company(x, ours)), "")
        if other:
            put(FIELD_COUNTERPARTY, party_cands, chosen_party(other, 0.7))
    elif parties:
        # 没填本公司时不再把同一个名字同时写进「公司名称」和「对方单位」：
        # 那样业务包的客户和我方主体同值，合并建议也比不出是不是同一家公司
        put(FIELD_COUNTERPARTY, party_cands, chosen_party(parties[0], 0.7))
        second = next((x for x in parties[1:] if not _same_company(x, parties[0])), "")
        if second:
            put(FIELD_COMPANY, party_cands, chosen_party(second, 0.6))

    # 按单据类型配置的自定义字段 / 自定义提取规则（保留已有内置，或正则覆写/补充别名）
    builtin_names = {
        FIELD_COMPANY, FIELD_CONTRACT_NO, FIELD_DATE, FIELD_AMOUNT,
        FIELD_COUNTERPARTY, FIELD_UNIT_PRICE, FIELD_DOC_NO,
        FIELD_QUANTITY, FIELD_QUANTITY_UNIT, FIELD_VESSEL, FIELD_GOODS,
        FIELD_LOAD_PORT, FIELD_DISCHARGE_PORT, FIELD_DELIVERY_LOCATION,
    }
    for defn in defs:
        fname = defn["name"]
        mode = defn.get("extract_mode", "label")
        if mode == "manual":
            values.pop(fname, None)
            evidence.pop(fname, None)
            continue
        if fname in builtin_names:
            if mode == "regex" and defn.get("extract_pattern"):
                cands = _custom_candidates(scoped, defn)
                if cands:
                    put(fname, cands)
            elif mode == "label" and fname not in values:
                cands = _custom_candidates(scoped, defn)
                if cands:
                    put(fname, cands)
            continue
        cands = _custom_candidates(scoped, defn)
        if cands:
            put(fname, cands)

    return Extracted(values=values, evidence=evidence)
