"""台账对账（重构版核心）。

概念对齐旧版但收敛为可维护的三段：
1. LedgerReader：Excel 台账 → 合同行（含结算/回款汇总）。表头别名自动探测，可用 sheet_map 覆盖。
2. DocIndex：归档文档 → 合同编号变体 / (对方单位, 金额) 双通道索引。
3. Matcher：逐合同核对下游证据（结算/发票、回款/银行回单），产出差异（缺件/金额不符/多单/日期可疑/缺章）。

两种数据源：source=ledger 以台账为准，source=archive 无台账时以已归档合同为锚自对账，
检查项完全一致。每条差异都能反查依据（diff_evidence：所属业务包 + 已匹配文档 + 仍缺项），
补齐单据后 recheck_diff 就地重算并自动关闭。

差异 key 稳定（跨期对比、人工标记可结转）。报告可导出 CSV/XLSX。
"""
from __future__ import annotations

import csv
import io
import re
import threading
from backend.services import maintenance
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

from sqlalchemy import case
from sqlalchemy.orm import Session

from backend.config import settings
from backend.models import (
    Bundle, BundleItem, Company, ContractLink, Document, Ledger, LedgerRow, ReconDiff, ReconRun,
    STATUS_ARCHIVED, normalize_company_name,
)
from backend.services import bundles as bundle_service
from backend.services.fields import (
    FIELD_AMOUNT, FIELD_CONTRACT_NO, FIELD_COUNTERPARTY, FIELD_DATE, FIELD_GOODS, FIELD_QUANTITY,
    FIELD_QUANTITY_UNIT, FIELD_VESSEL, FIELD_LOAD_PORT, FIELD_DISCHARGE_PORT, FIELD_DELIVERY_LOCATION,
    _DATE_COMPACT_RE, _DATE_RE, _valid_ymd,
)
from backend.utils.logger import get_logger

logger = get_logger("reconciliation")

AMOUNT_TOL_ABS = 1.0
AMOUNT_TOL_REL = 0.005

HEADER_ALIASES = {
    "contract_no": ["合同编号", "合同号", "框架合同号", "协议编号", "编号", "合同名称编号"],
    "customer": ["客户名称", "客户", "对方单位", "买方", "需方", "购买方", "委托方"],
    "our_entity": ["我方", "我方主体", "供方", "卖方", "销售方", "主体"],
    "amount": ["合同金额", "签约金额", "合同总价", "总价", "价款", "金额",
               # 回款/结算表常用的列名：从前只有两字的「金额」能命中，付款金额/到账日期一律读空
               "付款金额", "收款金额", "回款金额", "到账金额", "实收金额", "已收金额", "已付金额",
               "结算金额", "发票金额"],
    "sign_date": ["签订日期", "签约日期", "签署日期", "合同日期", "日期",
                  "付款日期", "到账日期", "回款日期", "收款日期", "结算日期"],
    # 合同额列是「这是一张合同台账」的决定性证据。两字「金额」不算——回款表里它就叫做金额。
    "contract_amount": ["合同金额", "签约金额", "合同总价", "合同价款", "总价", "价款"],
    # 判表类型用的签订日期列：必须严格，裸「日期」会让结算明细表被误判成合同台账。
    "sign_date_only": ["签订日期", "签约日期", "签署日期", "合同日期"],
    # 读合同行签订日期用的列：可以是裸「日期」，但绝不能是到账/付款日期——
    # 拿回款日期当签订日期，日期可疑检查就变成「发票日期早于到账日期」，毫无意义。
    "contract_sign_date": ["签订日期", "签约日期", "签署日期", "合同日期", "日期"],
    "direction": ["业务类别", "方向", "购销类型", "类型"],
    "settlement_total": ["结算金额", "已结算金额", "结算合计"],
    "received_total": ["已收付金额", "回款金额", "已回款金额", "累计回款", "收款金额",
                       "付款金额", "已付款金额", "累计付款", "到账金额", "实收金额", "已收金额"],
    "contract_name": ["合同名称", "项目名称", "标的"],
    "term_days": ["账期", "账期天数", "付款账期", "付款期限", "信用期", "结算账期"],
    "business_line": ["业务线", "业务线名称", "业务板块", "项目线", "业务归属"],
    "goods": ["货名", "货物名称", "品名", "物料", "物料品种", "商品名称", "标的物"],
    "vessel": ["船名", "船舶名称", "船只", "船号"],
    "quantity": ["数量", "合同数量", "约定数量", "重量", "吨数", "数量/重量"],
    "quantity_unit": ["数量单位", "计量单位", "单位"],
    "load_port": ["装货港", "装港", "起运港", "发货港"],
    "discharge_port": ["卸货港", "卸港", "目的港", "到货港"],
    "delivery_location": ["交货地点", "交货地", "目的地"],
    # 跨端利息勾稽用：无这两列时静默跳过
    "interest_receivable": ["应收利息", "应计利息", "应收利息金额"],
    "interest_received": ["实收利息", "已收利息", "实收利息金额"],
}

SHEET_KIND_HINTS = {
    "contract": ["合同", "业务", "台账"],
    "settlement": ["结算", "发票"],
    "payment": ["回款", "收款", "付款", "到账"],
}

SETTLE_DOC_TYPES = {"发票", "结算单", "出货单"}
PAY_DOC_TYPES = {"银行回单", "收付款凭证"}


def norm_text(v) -> str:
    s = str(v if v is not None else "")
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", s)).lower()


def norm_no(v) -> str:
    s = re.sub(r"[^0-9a-zA-Z\u4e00-\u9fff]", "", str(v or ""))
    return s.upper()


def contract_variants(v) -> set[str]:
    """合同号的强身份：完整归一化号。

    从前还额外产出裸数字尾号（"20260236"），于是 XS202608001（销售）与 CG202608001
    （采购）共享身份被认成同一笔业务；台账回款按变体累加时，两笔不同合同的到账金额
    还会被加到一起。短号兼容改由 same_contract 显式承担，并要求系列前缀不冲突。
    """
    base = norm_no(v)
    return {base} if base else set()


def _tail(key: str) -> str:
    m = re.search(r"(\d{6,})", key or "")
    return m.group(1) if m else ""


def _prefix(key: str) -> str:
    return re.sub(r"\d", "", key or "")


def same_contract(a, b) -> bool:
    """两个号是否指同一笔业务：完整号相等，或尾号相等且系列前缀不冲突。

    台账写短号、档案写全号是真实存在的写法，这条召回要保留；但 XS 与 CG 前缀冲突时
    绝不能因为尾号相同就合并。一侧是纯数字短号（无前缀）视为兼容。
    """
    ka, kb = norm_no(a), norm_no(b)
    if not ka or not kb:
        return False
    if ka == kb:
        return True
    ta, tb = _tail(ka), _tail(kb)
    if not ta or ta != tb:
        return False
    pa, pb = _prefix(ka), _prefix(kb)
    return not pa or not pb or pa == pb


def to_decimal(v) -> float | None:
    if v is None or v == "":
        return None
    try:
        return round(float(str(v).replace(",", "").replace("￥", "").replace("¥", "")), 2)
    except ValueError:
        return None


def _to_int(v) -> int:
    try:
        return int(float(str(v).strip()))
    except (ValueError, TypeError):
        return 0


def to_date(v) -> str:
    if v is None:
        return ""
    if isinstance(v, (datetime, date)):
        return v.strftime("%Y-%m-%d") if isinstance(v, datetime) else v.isoformat()
    s = str(v).strip()
    for m in _DATE_RE.finditer(s):
        if _valid_ymd(*m.groups()):
            return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    for m in _DATE_COMPACT_RE.finditer(s):
        if _valid_ymd(*m.groups()):
            return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    return ""


def _due_date(sign_date: str, term_days: int) -> str:
    """付款到期日 = 签订日 + 账期天数；无签订日或无账期概念时返回空。"""
    if not sign_date or term_days <= 0:
        return ""
    try:
        y, m, d = (int(x) for x in sign_date.split("-"))
        return (date(y, m, d) + timedelta(days=term_days)).isoformat()
    except ValueError:
        return ""


def amount_close(a: float | None, b: float | None) -> bool:
    if a is None or b is None:
        return False
    return abs(a - b) <= max(AMOUNT_TOL_ABS, AMOUNT_TOL_REL * max(abs(a), abs(b)))


def pay_close(a: float | None, b: float | None) -> bool:
    """回款/付款专用容差（默认 1%）：银行手续费、尾差、分批到账是常态，
    拿结算那套 0.5% 去比回款会天天刷屏；绝对下限仍沿用 1 元。"""
    from backend.config import settings

    if a is None or b is None:
        return False
    rel = settings.RECON_PAYMENT_TOLERANCE_PCT or 0.0
    return abs(a - b) <= max(AMOUNT_TOL_ABS, rel * max(abs(a), abs(b)))


# 凭证名 / 该收付 / 已收付 / 未收付 / 钱名：方向只改文案，不改类型名与判定口径
PAY_WORDS: dict[str, tuple[str, str, str, str, str]] = {
    "sale": ("回款凭证", "应收", "已收", "未收", "回款"),
    "purchase": ("付款凭证", "应付", "已付", "未付", "付款"),
    "mixed": ("收付凭证", "该收付", "已收付", "未收付", "收付"),
}


def _pay_words(direction: str) -> tuple[str, str, str, str, str]:
    return PAY_WORDS.get((direction or "").strip().lower(), PAY_WORDS["mixed"])


def _norm_direction(v) -> str:
    """台账里的业务类别是中文（销售/采购），包上的方向是英文，统一成一个口径。"""
    s = norm_text(v)
    if not s:
        return ""
    if s in ("sale", "sell", "销售"):
        return "sale"
    if s in ("purchase", "buy", "采购", "购买"):
        return "purchase"
    if ("销" in s and ("采" in s or "购" in s)) or s in ("mixed", "购销", "既销既购"):
        return "mixed"
    if "销" in s:
        return "sale"
    if "采" in s or "购" in s:
        return "purchase"
    return ""


# ---------------- LedgerReader ----------------

def _find_col(headers: list[str], key: str) -> int | None:
    normed = [norm_text(h) for h in headers]
    for alias in HEADER_ALIASES[key]:
        na = norm_text(alias)
        for i, h in enumerate(normed):
            if h == na or (len(na) >= 3 and na in h):
                return i
    return None


def _detect_sheet_kind(headers: list[str]) -> str | None:
    text = "|".join(norm_text(h) for h in headers)
    has_no = _find_col(headers, "contract_no") is not None
    has_amount = _find_col(headers, "amount") is not None
    # 合同额列或签订日期列存在 → 这就是合同台账，带「已回款金额」汇总列也不改变性质。
    # 从前要求「没有回款列」才认合同表，于是最常见的带汇总列台账被判成回款表，合同行
    # 一条都读不到，上传还报「未识别到合同台账工作表（需含合同编号/金额等表头）」——
    # 用户明明有这两列，错误信息把人指向完全错误的方向。
    decisive = (_find_col(headers, "contract_amount") is not None
                or _find_col(headers, "sign_date_only") is not None)
    if has_no and has_amount and decisive:
        return "contract"
    if any(k in text for k in ("回款", "收款", "到账", "付款")):
        return "payment"
    if any(k in text for k in ("结算", "发票")):
        return "settlement"
    if has_no and has_amount:
        return "contract"
    return None


@dataclass
class ParsedSheet:
    kind: str
    headers: list[str]
    rows: list[list]


FIELD_LABELS = {
    "contract_no": "合同编号", "customer": "客户/对方单位", "our_entity": "我方主体",
    "amount": "合同金额", "sign_date": "签订日期", "direction": "业务类别",
    "settlement_total": "结算合计", "received_total": "回款合计", "contract_name": "合同名称",
    "term_days": "账期(天)", "business_line": "业务线", "goods": "货名", "vessel": "船名",
    "quantity": "数量", "quantity_unit": "数量单位", "load_port": "装货港",
    "discharge_port": "卸货港", "delivery_location": "交货地点",
}
CONTENT_FEATURE_KEYS = ("goods", "vessel", "quantity", "quantity_unit",
                        "load_port", "discharge_port", "delivery_location")


def _apply_column_map(headers: list[str], cols: dict[str, int | None],
                      sheet_columns: dict | None) -> dict[str, int | None]:
    """column_map[sheet] = {field_key: 表头文本}：显式映射优先于自动探测。"""
    if not sheet_columns:
        return cols
    normed = [norm_text(h) for h in headers]
    for key, header_text in sheet_columns.items():
        if key not in HEADER_ALIASES:
            continue
        target = norm_text(header_text)
        if not target:
            continue
        hit = next((i for i, h in enumerate(normed) if h == target), None)
        if hit is None:
            hit = next((i for i, h in enumerate(normed) if target in h), None)
        cols[key] = hit
    return cols


def peek_ledger(path: str | Path) -> dict:
    """只读表头与前 3 行样本，供前端配置工作表类型与列映射。"""
    import openpyxl

    from backend.utils.fs import fs_path

    def _jsonable(v):
        if v is None or isinstance(v, (str, int, float, bool)):
            return v
        if isinstance(v, datetime):
            return v.strftime("%Y-%m-%d %H:%M:%S")
        if isinstance(v, date):
            return v.isoformat()
        return str(v)

    wb = openpyxl.load_workbook(fs_path(path), read_only=True, data_only=True)
    out: list[dict] = []
    try:
        for ws in wb.worksheets:
            rows_iter = ws.iter_rows(values_only=True)
            try:
                headers = list(next(rows_iter))
            except StopIteration:
                continue
            header_strs = [str(h or "") for h in headers]
            samples: list[list] = []
            for raw_row in rows_iter:
                if raw_row is None or all(v is None or str(v).strip() == "" for v in raw_row):
                    continue
                samples.append([_jsonable(v) for v in raw_row])
                if len(samples) >= 3:
                    break
            out.append({"name": ws.title, "headers": header_strs,
                        "auto_kind": _detect_sheet_kind(header_strs) or "unknown",
                        "sample_rows": samples})
    finally:
        wb.close()
    return {"sheets": out}


def read_ledger_file(path: str | Path, sheet_map: dict | None = None,
                     column_map: dict | None = None) -> dict:
    """返回 {sheets: {name:kind}, contract:settlement:payment: rows}。

    sheet_map: {sheet名: contract|settlement|payment|ignore}；
    column_map: {sheet名: {字段key: 表头文本}}，显式列映射优先于自动探测。
    """
    import openpyxl

    from backend.utils.fs import fs_path

    wb = openpyxl.load_workbook(fs_path(path), read_only=True, data_only=True)
    is_archive_ledger = "业务台账汇总" in wb.sheetnames
    sheets: dict[str, str] = {}
    collected: dict[str, list[dict]] = {"contract": [], "settlement": [], "payment": []}
    for ws in wb.worksheets:
        rows_iter = ws.iter_rows(values_only=True)
        try:
            headers = list(next(rows_iter))
        except StopIteration:
            continue
        header_strs = [str(h or "") for h in headers]
        if sheet_map and ws.title in sheet_map:
            kind = sheet_map[ws.title]
        elif is_archive_ledger and ws.title != "业务台账汇总":
            sheets[ws.title] = "detail"
            continue
        else:
            kind = _detect_sheet_kind(header_strs)
        sheets[ws.title] = kind or "unknown"
        if not kind or kind in ("ignore", "detail"):
            continue
        cols = {k: _find_col(header_strs, k) for k in HEADER_ALIASES}
        if column_map and ws.title in column_map:
            cols = _apply_column_map(header_strs, cols, column_map.get(ws.title))
        for raw_row in rows_iter:
            if raw_row is None:
                continue

            def cell(key):
                i = cols.get(key)
                if i is None or i >= len(raw_row):
                    return None
                return raw_row[i]

            if kind == "contract":
                cno = cell("contract_no")
                if not cno or not norm_no(cno):
                    continue
                features = {}
                for fk in CONTENT_FEATURE_KEYS:
                    val = cell(fk)
                    if val is not None and str(val).strip():
                        features[fk] = str(val).strip()
                raw = {str(h or "").strip(): (raw_row[i] if i < len(raw_row) else None)
                       for i, h in enumerate(headers) if str(h or "").strip()}
                collected["contract"].append({
                    "contract_no": str(cno).strip(),
                    "customer": str(cell("customer") or "").strip(),
                    "our_entity": str(cell("our_entity") or "").strip(),
                    "amount": to_decimal(cell("amount")),
                    "sign_date": to_date(cell("contract_sign_date")),
                    "direction": str(cell("direction") or "").strip(),
                    "settlement_total": to_decimal(cell("settlement_total")),
                    "received_total": to_decimal(cell("received_total")),
                    "name": str(cell("contract_name") or "").strip(),
                    "term_days": _to_int(cell("term_days")),
                    "business_line": str(cell("business_line") or "").strip(),
                    "interest_receivable": to_decimal(cell("interest_receivable")),
                    "interest_received": to_decimal(cell("interest_received")),
                    "features": features,
                    "raw": raw,
                })
            else:
                entry = {
                    "contract_no": str(cell("contract_no") or "").strip(),
                    "customer": str(cell("customer") or "").strip(),
                    "amount": to_decimal(cell("amount")),
                    "date": to_date(cell("sign_date")),
                    "sheet": ws.title,
                }
                if entry["contract_no"] or entry["amount"]:
                    collected[kind].append(entry)
    wb.close()
    return {"sheets": sheets, **collected}


def _build_ledger_rows(db: Session, ledger: Ledger, parsed: dict) -> int:
    """按解析结果重建某本台账的 LedgerRow（先清旧行）。"""
    from backend.models import LedgerRow

    db.query(LedgerRow).filter(LedgerRow.ledger_id == ledger.id).delete(synchronize_session=False)
    db.flush()
    settle_by_no: dict[str, float] = {}
    pay_by_no: dict[str, float] = {}
    # 按完整号归集：从前按变体（含裸数字尾号）累加，XS 与 CG 同号尾的两笔业务
    # 到账金额会被加进同一个桶，合同行再按集合迭代顺序取用，金额时对时错。
    for r in parsed["settlement"]:
        k = norm_no(r["contract_no"])
        if k:
            settle_by_no[k] = settle_by_no.get(k, 0) + (r["amount"] or 0)
    for r in parsed["payment"]:
        k = norm_no(r["contract_no"])
        if k:
            pay_by_no[k] = pay_by_no.get(k, 0) + (r["amount"] or 0)

    def _sum_for(table: dict[str, float], cno: str) -> float | None:
        """先按完整号取；取不到再按短号兼容，且必须唯一命中，否则宁可不用。"""
        key = norm_no(cno)
        if key in table:
            return table[key]
        hits = [v for k, v in table.items() if same_contract(key, k)]
        return hits[0] if len(hits) == 1 else None

    for r in parsed["contract"]:
        st = _sum_for(settle_by_no, r["contract_no"])
        pr = _sum_for(pay_by_no, r["contract_no"])
        db.add(LedgerRow(
            ledger_id=ledger.id, contract_no=r["contract_no"], customer=r["customer"],
            our_entity=r["our_entity"], direction=r["direction"], amount=r["amount"],
            sign_date=r["sign_date"],
            settlement_total=st if st is not None else r["settlement_total"],
            received_total=pr if pr is not None else r["received_total"],
            business_line=r.get("business_line") or "", features=r.get("features") or {},
            extra={"name": r["name"], "sheet": "contract", "term_days": r.get("term_days") or 0,
                   "interest_receivable": r.get("interest_receivable"),
                   "interest_received": r.get("interest_received"),
                   "raw": r.get("raw") or {}},
        ))
    db.flush()
    return len(parsed["contract"])


def _mark_current(db: Session, ledger: Ledger) -> None:
    """只保持「最新启用台账」为 current。"""
    if not ledger.enabled:
        return
    db.query(Ledger).filter(Ledger.id != ledger.id).update({Ledger.is_current: False},
                                                           synchronize_session=False)
    ledger.is_current = True


def save_ledger(db: Session, name: str, path: str, parsed: dict, sheet_map: dict | None = None,
                column_map: dict | None = None, update_existing_id: int | None = None,
                file_hash: str = "", original_filename: str = "") -> Ledger:
    """保存台账。同名上传 = 更新（保留 id、清旧行、替换文件）；新上传才新建。"""
    from backend.services.archive import sha256_file

    ledger: Ledger | None = None
    if update_existing_id is not None:
        ledger = db.get(Ledger, update_existing_id)
    if ledger is None:
        ledger = db.query(Ledger).filter(Ledger.name == name).order_by(Ledger.id.desc()).first()
    fhash = file_hash or (sha256_file(Path(path)) if Path(path).is_file() else "")
    now = datetime.now()
    if ledger is None:
        ledger = Ledger(name=name, path=str(path), enabled=True, created_at=now)
        db.add(ledger)
    ledger.name = name
    ledger.path = str(path)
    ledger.sheet_map = sheet_map or parsed.get("sheets") or {}
    ledger.column_map = column_map or None
    ledger.enabled = True
    ledger.file_hash = fhash
    ledger.original_filename = original_filename or Path(path).name
    ledger.updated_at = now
    db.flush()
    _mark_current(db, ledger)
    _build_ledger_rows(db, ledger, parsed)
    db.commit()
    sync_linked_business_lines(db, ledger)
    return ledger


def ledger_summary(ledger: Ledger) -> dict:
    return {
        "id": ledger.id, "name": ledger.name, "rows": len(ledger.rows), "row_count": len(ledger.rows),
        "is_current": bool(ledger.is_current), "enabled": bool(ledger.enabled),
        "file_hash": ledger.file_hash or "", "original_filename": ledger.original_filename or "",
        "created_at": ledger.created_at.isoformat(timespec="seconds") if ledger.created_at else None,
        "updated_at": ledger.updated_at.isoformat(timespec="seconds") if ledger.updated_at else None,
    }


def ledger_detail(db: Session, ledger: Ledger) -> dict:
    out = ledger_summary(ledger)
    out.update({
        "path": ledger.path, "sheet_map": ledger.sheet_map or {}, "column_map": ledger.column_map or {},
        "field_options": [{"key": k, "label": v} for k, v in FIELD_LABELS.items()],
    })
    try:
        out["sheets"] = peek_ledger(ledger.path)["sheets"] if ledger.path and Path(ledger.path).is_file() else []
    except Exception as exc:  # noqa: BLE001
        out["sheets"] = []
        out["peek_error"] = str(exc)[:200]
    return out


def reparse_ledger(db: Session, ledger: Ledger) -> dict:
    """按台账已存配置（sheet_map/column_map）重读磁盘文件重建行。"""
    from backend.services.archive import sha256_file

    path = Path(ledger.path or "")
    if not path.is_file():
        raise FileNotFoundError(f"台账文件不存在：{path}")
    parsed = read_ledger_file(path, sheet_map=ledger.sheet_map, column_map=ledger.column_map)
    _build_ledger_rows(db, ledger, parsed)
    ledger.file_hash = sha256_file(path)
    ledger.updated_at = datetime.now()
    db.commit()
    return parsed


_ALLOWED_SHEET_KINDS = {"contract", "settlement", "payment", "ignore", "detail"}


def _validate_sheet_map(sheet_map) -> dict:
    if not isinstance(sheet_map, dict):
        raise ValueError("sheet_map 必须是 {工作表名: 类型} 对象")
    out: dict[str, str] = {}
    for sheet, kind in sheet_map.items():
        k = str(kind or "").strip().lower()
        if k not in _ALLOWED_SHEET_KINDS:
            raise ValueError(f"工作表「{sheet}」的类型无效：{kind}（可选 contract/settlement/payment/ignore）")
        out[str(sheet)] = k
    return out


def _validate_column_map(column_map) -> dict:
    if not isinstance(column_map, dict):
        raise ValueError("column_map 必须是 {工作表名: {字段: 表头}} 对象")
    out: dict[str, dict[str, str]] = {}
    for sheet, mapping in column_map.items():
        if not isinstance(mapping, dict):
            raise ValueError(f"工作表「{sheet}」的列映射必须是对象")
        clean: dict[str, str] = {}
        for key, header in mapping.items():
            if key not in HEADER_ALIASES:
                raise ValueError(f"不支持的列映射字段：{key}")
            if header is None or str(header).strip() == "":
                continue
            clean[key] = str(header).strip()
        if clean:
            out[str(sheet)] = clean
    return out


def update_ledger_config(db: Session, ledger: Ledger, *, enabled: bool | None = None,
                         name: str | None = None, sheet_map: dict | None = None,
                         column_map: dict | None = None) -> dict | None:
    """改启用/名称/映射；映射变化时重解析。返回新解析结果（未重解析返回 None）。"""
    if name is not None:
        new_name = name.strip()
        if not new_name:
            raise ValueError("台账名称不能为空")
        clash = (db.query(Ledger).filter(Ledger.name == new_name, Ledger.id != ledger.id).first())
        if clash:
            raise ValueError(f"已存在同名台账「{new_name}」")
        ledger.name = new_name
    if sheet_map is not None:
        ledger.sheet_map = _validate_sheet_map(sheet_map)
    if column_map is not None:
        ledger.column_map = _validate_column_map(column_map) or None
    if enabled is not None:
        ledger.enabled = bool(enabled)
        if ledger.enabled:
            _mark_current(db, ledger)
        elif ledger.is_current:
            ledger.is_current = False
    db.flush()
    if enabled is False and not ledger.is_current:
        latest = (db.query(Ledger).filter(Ledger.enabled.is_(True), Ledger.id != ledger.id)
                  .order_by(Ledger.id.desc()).first())
        if latest is not None:
            latest.is_current = True
    parsed = None
    if sheet_map is not None or column_map is not None:
        parsed = reparse_ledger(db, ledger)
    else:
        ledger.updated_at = datetime.now()
        db.commit()
    return parsed


MATCH_TEST_WEIGHTS = {"customer": 20, "amount": 25, "goods": 15, "quantity": 15,
                      "vessel": 10, "load_port": 4, "discharge_port": 4, "delivery_location": 2}


def test_match_ledger(db: Session, ledger: Ledger, *, contract_no: str = "", customer: str = "",
                      amount: float | None = None, features: dict | None = None) -> dict:
    """试匹配：按合同号 / 内容特征在指定台账里查可能命中的行（只读）。"""
    query = {str(k): v for k, v in (features or {}).items() if v is not None and str(v).strip() != ""}
    qno = norm_no(contract_no)
    qcustomer = (customer or "").strip()
    matches: list[dict] = []
    for row in ledger.rows:
        method = ""
        score = 0.0
        matched: list[str] = []
        conflicts: list[str] = []
        if qno and row.contract_no:
            if qno == norm_no(row.contract_no):
                method, score = "contract_no", 1.0
            elif same_contract(qno, row.contract_no):
                method, score = "contract_no_short", 0.8
        if not method:
            row_features = dict(row.features or {})
            compared_weight = matched_weight = 0
            checks: list[tuple[str, object, object]] = []
            if qcustomer:
                checks.append(("customer", row.customer, qcustomer))
            if amount is not None:
                checks.append(("amount", row.amount, amount))
            for fk in ("goods", "vessel", "quantity", "load_port", "discharge_port", "delivery_location"):
                qv = query.get(fk)
                rv = row_features.get(fk)
                if qv is None or rv is None or str(rv).strip() == "":
                    continue
                if fk == "quantity":
                    unit = row_features.get("quantity_unit", "")
                    checks.append(("quantity", (rv, unit), (qv, query.get("quantity_unit") or unit)))
                else:
                    checks.append((fk, rv, qv))
            for fk, rv, qv in checks:
                weight = MATCH_TEST_WEIGHTS.get(fk, 5)
                compared_weight += weight
                if _feature_match(fk, rv, qv):
                    matched.append(fk)
                    matched_weight += weight
                else:
                    conflicts.append(fk)
            if compared_weight:
                score = round(matched_weight / compared_weight, 3)
                method = "content"
        if method and score >= 0.5:
            matches.append({
                "row_id": row.id, "contract_no": row.contract_no, "customer": row.customer,
                "amount": row.amount, "sign_date": row.sign_date, "score": score, "method": method,
                "matched": matched, "conflicts": conflicts,
            })
    matches.sort(key=lambda m: m["score"], reverse=True)
    return {"ledger_id": ledger.id, "count": len(matches), "matches": matches[:10]}


# ---------------- 识别期台账补字段 ----------------

_LEDGER_BACKFILL_FIELDS = (("合同编号", "contract_no"), ("对方单位", "customer"),
                           ("金额", "amount"), ("日期", "sign_date"))


def _company_canonical(db: Session) -> dict[str, str]:
    """公司别名 → 标准名归一化映射（往来单位表里手工/自动积累的简称）。"""
    try:
        rows = db.query(Company).all()
    except Exception:  # noqa: BLE001
        return {}
    out: dict[str, str] = {}
    for c in rows:
        canon = normalize_company_name(c.standard_name or "")
        if not canon:
            continue
        out[canon] = canon
        for alias in re.split(r"[,，、;；\n]+", c.aliases or ""):
            na = normalize_company_name(alias)
            if na:
                out.setdefault(na, canon)
    return out


def _same_customer(canon_map: dict[str, str], a: str, b: str) -> bool:
    na, nb = normalize_company_name(a), normalize_company_name(b)
    if not na or not nb:
        return False
    na, nb = canon_map.get(na, na), canon_map.get(nb, nb)
    if na == nb:
        return True
    sa = re.sub(r"(有限责任公司|股份有限公司|集团有限公司|有限公司|集团公司|分公司|公司)$", "", na)
    sb = re.sub(r"(有限责任公司|股份有限公司|集团有限公司|有限公司|集团公司|分公司|公司)$", "", nb)
    return bool(sa and sb and (sa == sb or (len(sa) >= 3 and (sa in sb or sb in sa))))


def _plain_value(v) -> str:
    if isinstance(v, (tuple, list)) and v:
        return str(v[0] or "").strip()
    return str(v if v is not None else "").strip()


def match_ledger_for_doc(db: Session, values: dict, doc_type: str) -> dict | None:
    """合同/协议识别时用最新启用的台账补关键字段（结算单等不触发，避免金额被合同额覆盖）。

    匹配优先级：① 规范化合同号相等；② 客户（含别名归一）+（货名或船名）+ 数量 ±1%；
    ③ 客户 + 金额一致。最高分并列时视为歧义不返回。
    """
    dtype = doc_type or ""
    if "合同" not in dtype and "协议" not in dtype:
        return None
    ledger = db.query(Ledger).filter(Ledger.enabled.is_(True)).order_by(Ledger.id.desc()).first()
    if ledger is None:
        return None
    rows = db.query(LedgerRow).filter(LedgerRow.ledger_id == ledger.id).all()
    if not rows:
        return None
    vals = {str(k): _plain_value(v) for k, v in (values or {}).items()}
    qno = norm_no(vals.get("合同编号", ""))
    qcust = vals.get("对方单位") or vals.get("公司名称") or ""
    qamt = to_decimal(vals.get("金额", ""))
    qgoods = vals.get("货名", "")
    qvessel = vals.get("船名", "")
    qqty = vals.get("数量", "")
    qunit = vals.get("数量单位", "")
    canon_map = _company_canonical(db)
    hits: list[tuple[float, str, LedgerRow]] = []
    for row in rows:
        method, score = "", 0.0
        if qno and norm_no(row.contract_no) == qno:
            method, score = "contract_no", 1.0
        else:
            feat = dict(row.features or {})
            cust_ok = bool(qcust and row.customer and _same_customer(canon_map, row.customer, qcust))
            goods_ok = bool(qgoods and feat.get("goods") and _feature_match("goods", feat.get("goods"), qgoods))
            vessel_ok = bool(qvessel and feat.get("vessel") and _feature_match("vessel", feat.get("vessel"), qvessel))
            qty_ok = False
            if qqty and feat.get("quantity"):
                qty_ok = _feature_match("quantity",
                                        (feat.get("quantity"), feat.get("quantity_unit", "")),
                                        (qqty, qunit or feat.get("quantity_unit", "")))
            if cust_ok and (goods_ok or vessel_ok) and qty_ok:
                method, score = "customer_goods_qty", 0.9
            elif cust_ok and qamt is not None and row.amount is not None and amount_close(row.amount, qamt):
                method, score = "customer_amount", 0.85
        if method:
            hits.append((score, method, row))
    if not hits:
        return None
    hits.sort(key=lambda x: x[0], reverse=True)
    if len(hits) > 1 and hits[0][0] == hits[1][0]:
        return None
    score, method, row = hits[0]
    fields: dict[str, str] = {}
    for fname, attr in _LEDGER_BACKFILL_FIELDS:
        raw = getattr(row, attr, None)
        if raw is None or str(raw).strip() == "":
            continue
        fields[fname] = f"{raw:.2f}" if fname == "金额" else str(raw).strip()
    if not fields:
        return None
    return {"row_id": row.id, "ledger_id": ledger.id, "contract_no": row.contract_no,
            "customer": row.customer, "amount": row.amount, "sign_date": row.sign_date,
            "method": method, "score": score, "fields": fields}


def ledger_overrides(hit: dict | None, current_values: dict) -> list[dict]:
    """台账有值且（OCR 无值 或 不一致）的字段才覆盖；返回待写入字段与证据。"""
    if not hit:
        return []
    out: list[dict] = []
    for fname, fval in (hit.get("fields") or {}).items():
        cur = _plain_value(current_values.get(fname, ""))
        if cur:
            if fname == "金额":
                if amount_close(to_decimal(cur), to_decimal(fval)):
                    continue
            elif norm_no(cur) == norm_no(fval) or norm_text(cur) == norm_text(fval):
                continue
        out.append({
            "name": fname, "value": fval,
            "evidence": {"source": "ledger", "ledger_id": hit["ledger_id"], "row_id": hit["row_id"],
                         "method": hit["method"], "ocr_value": cur},
        })
    return out


# ---------------- 客户 / 期间视角聚合 ----------------

def _group_key_for_row(row: LedgerRow, group: str) -> tuple[str, str]:
    if group == "month":
        m = re.match(r"(\d{4})-(\d{2})", row.sign_date or "")
        if m:
            return m.group(0), m.group(0)
        return "未知", "未知"
    name = (row.customer or "").strip() or "未知客户"
    return normalize_company_name(name) or name, name


def recon_summary(db: Session, run_id: int, group: str = "customer") -> dict:
    """按客户或期间聚合一期对账：合同数、合同额、各差异类型计数、未解决数、处理率。

    外部明细只作为参考金额并列展示（external_amount / external_count），不参与判定。
    """
    from backend.models import ExternalDetail, ReconUrge  # noqa: F401  (确保表已建模)

    run = db.get(ReconRun, run_id)
    if run is None:
        raise ValueError("对账运行不存在")
    group = (group or "customer").strip().lower()
    if group not in ("customer", "month"):
        raise ValueError("group 仅支持 customer 或 month")
    ledger_rows: list[LedgerRow] = []
    if run.ledger_id:
        ledger = db.get(Ledger, run.ledger_id)
        if ledger:
            ledger_rows = ledger.rows
    row_by_contract: dict[str, LedgerRow] = {}
    for r in ledger_rows:
        k = norm_no(r.contract_no)
        if k and k not in row_by_contract:
            row_by_contract[k] = r

    items: dict[str, dict] = {}
    contract_seen: dict[str, set[str]] = {}

    def _slot(key: str, label: str) -> dict:
        it = items.get(key)
        if it is None:
            it = {"key": key, "label": label, "contracts": set(), "amount": 0.0,
                  "total_diffs": 0, "open_diffs": 0, "resolved_diffs": 0, "by_type": {},
                  "external_amount": 0.0, "external_count": 0}
            items[key] = it
            contract_seen[key] = set()
        return it

    def _add_contract(it: dict, key: str, contract_no: str, amount: float | None) -> None:
        ck = norm_no(contract_no) or (contract_no or "").strip()
        if not ck or ck in contract_seen[key]:
            return
        contract_seen[key].add(ck)
        it["contracts"].add(ck)
        it["amount"] += float(amount or 0)

    for row in ledger_rows:
        key, label = _group_key_for_row(row, group)
        it = _slot(key, label)
        _add_contract(it, key, row.contract_no, row.amount)

    for d in db.query(ReconDiff).filter(ReconDiff.run_id == run_id).all():
        row = row_by_contract.get(norm_no(d.contract_no))
        if row is not None:
            key, label = _group_key_for_row(row, group)
        elif group == "customer":
            name = (d.customer or "").strip() or "未知客户"
            key, label = (normalize_company_name(name) or name), name
        else:
            key, label = "未知", "未知"
        it = _slot(key, label)
        if row is None and d.contract_no:
            _add_contract(it, key, d.contract_no, None)
        it["total_diffs"] += 1
        if d.resolved:
            it["resolved_diffs"] += 1
        else:
            it["open_diffs"] += 1
        it["by_type"][d.diff_type] = it["by_type"].get(d.diff_type, 0) + 1

    # 外部明细参考金额（只读并列，不参与差异判定）
    ext_rows = db.query(ExternalDetail).all()
    if ext_rows:
        contract_to_key: dict[str, tuple[str, str]] = {}
        for row in ledger_rows:
            ck = norm_no(row.contract_no)
            if ck:
                contract_to_key[ck] = _group_key_for_row(row, group)
        for e in ext_rows:
            target: tuple[str, str] | None = None
            if e.contract_no and norm_no(e.contract_no) in contract_to_key:
                target = contract_to_key[norm_no(e.contract_no)]
            elif group == "customer" and e.customer:
                name = e.customer.strip()
                target = (normalize_company_name(name) or name, name)
                if target[0] not in items:
                    target = None
            elif group == "month" and e.biz_date:
                m = re.match(r"(\d{4})-(\d{2})", e.biz_date)
                if m and m.group(0) in items:
                    target = (m.group(0), m.group(0))
            if target is None:
                continue
            it = items.get(target[0])
            if it is None:
                continue
            it["external_amount"] += float(e.amount or 0)
            it["external_count"] += 1

    out: list[dict] = []
    for it in items.values():
        total = it["total_diffs"]
        out.append({
            "key": it["key"], "label": it["label"],
            "contracts": len(it["contracts"]), "contract_nos": sorted(it["contracts"]),
            "amount": round(it["amount"], 2),
            "total_diffs": total, "open_diffs": it["open_diffs"], "resolved_diffs": it["resolved_diffs"],
            "resolution_rate": round(it["resolved_diffs"] / total, 3) if total else 1.0,
            "by_type": it["by_type"],
            "external_amount": round(it["external_amount"], 2), "external_count": it["external_count"],
        })
    out.sort(key=lambda x: (-x["open_diffs"], -x["total_diffs"], -x["amount"], x["label"]))
    return {"run_id": run_id, "group": group, "items": out}


# ---------------- 发票号跨合同唯一校验 ----------------

_INVOICE_NO_RE = re.compile(r"发票号码?\s*[:：]?\s*([0-9A-Za-z]{6,24})")


def invoice_uniqueness(db: Session) -> dict:
    """已归档发票按「单据编号」聚合（缺失时回退正文正则），跨合同/业务包重复的列出。"""
    docs = (db.query(Document).filter(Document.status == STATUS_ARCHIVED,
                                      Document.document_type.like("%发票%"))
            .order_by(Document.id).all())
    bundle_of = {bi.document_id: bi.bundle_id for bi in db.query(BundleItem).all()}
    groups: dict[str, list[dict]] = {}
    checked = 0
    for doc in docs:
        fmap = {f.name: (f.value or "").strip() for f in doc.fields}
        inv = norm_no(fmap.get("单据编号", ""))
        if not inv:
            m = _INVOICE_NO_RE.search((doc.text.text if doc.text else "") or "")
            if m:
                inv = norm_no(m.group(1))
        if not inv:
            continue
        checked += 1
        groups.setdefault(inv, []).append({
            "id": doc.id, "filename": doc.current_filename or doc.original_filename,
            "contract_no": fmap.get("合同编号", ""), "bundle_id": bundle_of.get(doc.id),
            "document_type": doc.document_type,
        })
    out: list[dict] = []
    for inv, entries in groups.items():
        if len({e["id"] for e in entries}) < 2:
            continue
        contract_set = {norm_no(e["contract_no"]) for e in entries if e["contract_no"]}
        bundle_set = {e["bundle_id"] for e in entries if e["bundle_id"] is not None}
        if len(contract_set) >= 2 or len(bundle_set) >= 2:
            out.append({"invoice_no": inv, "count": len(entries),
                        "contract_nos": sorted(contract_set),
                        "bundle_ids": sorted(bundle_set), "documents": entries})
    out.sort(key=lambda g: (-g["count"], g["invoice_no"]))
    return {"checked": checked, "duplicate_groups": len(out), "groups": out}


# ---------------- 缺件催办 ----------------

def add_urge(db: Session, contract_no: str, role: str = "", note: str = "") -> dict:
    from backend.models import ReconUrge

    row = ReconUrge(contract_no=(contract_no or "").strip(), role=(role or "").strip()[:120],
                    note=(note or "").strip()[:500])
    db.add(row)
    db.commit()
    db.refresh(row)
    return {"id": row.id, "contract_no": row.contract_no, "role": row.role, "note": row.note,
            "created_at": row.created_at.isoformat(timespec="seconds") if row.created_at else None}


def _missing_roles_of(diffs: list[ReconDiff]) -> list[str]:
    roles: list[str] = []
    for d in diffs:
        if d.diff_type == "missing_required":
            role = str((d.detail or {}).get("required_role") or "必备单据")
        elif d.diff_type == "missing_doc":
            role = "结算单/发票"
        elif d.diff_type == "missing_payment":
            role = "银行回单/回款"
        else:
            continue
        if role not in roles:
            roles.append(role)
    return roles


def urge_list(db: Session) -> list[dict]:
    """按合同聚合催办记录，并带上最新一期对账里仍未关闭的缺件角色。"""
    from backend.models import ReconUrge

    latest = (db.query(ReconRun).filter(ReconRun.status == "completed")
              .order_by(ReconRun.id.desc()).first())
    open_by_contract: dict[str, list[ReconDiff]] = {}
    if latest is not None:
        for d in db.query(ReconDiff).filter(ReconDiff.run_id == latest.id,
                                            ReconDiff.resolved.is_(False)).all():
            k = norm_no(d.contract_no)
            if k:
                open_by_contract.setdefault(k, []).append(d)
    grouped: dict[str, dict] = {}
    for u in db.query(ReconUrge).order_by(ReconUrge.id.desc()).all():
        k = norm_no(u.contract_no) or u.contract_no
        g = grouped.setdefault(k, {"contract_no": u.contract_no, "customer": "", "urge_count": 0,
                                   "roles": [], "notes": [], "last_at": None, "last_note": "",
                                   "last_role": "", "missing_roles": []})
        g["urge_count"] += 1
        if g["last_at"] is None:
            g["contract_no"] = u.contract_no or g["contract_no"]
            g["last_at"] = u.created_at.isoformat(timespec="seconds") if u.created_at else None
            g["last_note"] = u.note
            g["last_role"] = u.role
        if u.role and u.role not in g["roles"]:
            g["roles"].append(u.role)
        if u.note and len(g["notes"]) < 5:
            g["notes"].append(u.note)
    for k, g in grouped.items():
        diffs = open_by_contract.get(k) or []
        g["missing_roles"] = _missing_roles_of(diffs)
        g["customer"] = next((d.customer for d in diffs if d.customer), "")
        g["open_diffs"] = len(diffs)
    return sorted(grouped.values(), key=lambda g: g["last_at"] or "", reverse=True)


# ---------------- 巡检变化提醒 ----------------

def latest_changes(db: Session) -> dict | None:
    run = (db.query(ReconRun).filter(ReconRun.status == "completed", ReconRun.changes.isnot(None))
           .order_by(ReconRun.id.desc()).first())
    if run is None or not run.changes:
        return None
    data = dict(run.changes)
    return {"run_id": run.id,
            "finished_at": run.finished_at.isoformat(timespec="seconds") if run.finished_at else None,
            "new_count": data.get("new_count", 0), "gone_count": data.get("gone_count", 0),
            "new": data.get("new", []), "gone": data.get("gone", []),
            "by_contract": data.get("by_contract", {}), "ack": bool(data.get("ack"))}


def ack_changes(db: Session) -> dict:
    run = (db.query(ReconRun).filter(ReconRun.status == "completed", ReconRun.changes.isnot(None))
           .order_by(ReconRun.id.desc()).first())
    if run is None or not run.changes:
        return {"ok": True, "acked": False, "run_id": None}
    data = dict(run.changes)
    if data.get("ack"):
        return {"ok": True, "acked": False, "run_id": run.id}
    data["ack"] = True
    run.changes = data
    db.commit()
    return {"ok": True, "acked": True, "run_id": run.id}


# ---------------- 外部明细（只读参考，不参与差异判定） ----------------

EXT_ALIASES = {
    "contract_no": ["合同编号", "合同号", "协议编号", "合同"],
    "customer": ["客户名称", "客户", "对方单位", "对方户名", "户名", "交易对手", "单位名称"],
    "amount": ["金额", "发生额", "交易金额", "收入金额", "支出金额", "金额(元)", "发生金额"],
    "biz_date": ["日期", "业务日期", "发生日期", "交易日期", "记账日期"],
    "summary": ["摘要", "备注", "用途", "说明", "交易摘要", "附言"],
}


def _ext_col(headers: list[str], field: str, column_map: dict | None) -> int | None:
    normed = [norm_text(h) for h in headers]
    if column_map and column_map.get(field):
        target = norm_text(column_map[field])
        for i, h in enumerate(normed):
            if h == target or (target and target in h):
                return i
    for alias in EXT_ALIASES[field]:
        na = norm_text(alias)
        for i, h in enumerate(normed):
            if h == na or (len(na) >= 2 and na in h):
                return i
    return None


def _parse_ext_rows(sheet: str, headers: list[str], raw_rows: list, column_map: dict | None) -> list[dict]:
    cols = {f: _ext_col(headers, f, column_map) for f in EXT_ALIASES}
    out: list[dict] = []
    for raw in raw_rows:
        if raw is None:
            continue

        def cell(field):
            i = cols.get(field)
            if i is None or i >= len(raw):
                return None
            return raw[i]

        contract_no = str(cell("contract_no") or "").strip()
        customer = str(cell("customer") or "").strip()
        amount = to_decimal(cell("amount"))
        biz_date = to_date(cell("biz_date"))
        summary = str(cell("summary") or "").strip()
        if not (contract_no or customer or amount is not None):
            continue
        raw_obj: dict = {}
        for i, h in enumerate(headers):
            key = str(h or "").strip()
            if not key:
                continue
            v = raw[i] if i < len(raw) else None
            if isinstance(v, (datetime, date)):
                v = to_date(v)
            raw_obj[key] = v if isinstance(v, (str, int, float, bool)) or v is None else str(v)
        out.append({"sheet": sheet, "contract_no": contract_no, "customer": customer,
                    "amount": amount, "biz_date": biz_date, "summary": summary[:500], "raw": raw_obj})
    return out


def parse_external_file(path: str | Path, filename: str = "", column_map: dict | None = None) -> list[dict]:
    """解析外部明细文件（xlsx 全部工作表 / csv 单表），别名自动识别，column_map 可覆盖。"""
    p = Path(path)
    lower = (filename or p.name).lower()
    out: list[dict] = []
    if lower.endswith(".csv"):
        raw_bytes = p.read_bytes()
        text = ""
        for enc in ("utf-8-sig", "utf-8", "gb18030"):
            try:
                text = raw_bytes.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        reader = csv.reader(io.StringIO(text))
        rows = [r for r in reader if any(str(c or "").strip() for c in r)]
        if rows:
            headers = [str(h or "") for h in rows[0]]
            out = _parse_ext_rows(p.stem, headers, [list(r) for r in rows[1:]], column_map)
        return out
    import openpyxl

    from backend.utils.fs import fs_path

    wb = openpyxl.load_workbook(fs_path(p), read_only=True, data_only=True)
    try:
        for ws in wb.worksheets:
            rows_iter = ws.iter_rows(values_only=True)
            try:
                headers = [str(h or "") for h in next(rows_iter)]
            except StopIteration:
                continue
            data_rows = [list(r) for r in rows_iter if r is not None]
            out.extend(_parse_ext_rows(ws.title, headers, data_rows, column_map))
    finally:
        wb.close()
    return out


def import_external_details(db: Session, path: str | Path, filename: str = "",
                            column_map: dict | None = None) -> dict:
    from backend.models import ExternalDetail

    rows = parse_external_file(path, filename, column_map)
    if not rows:
        raise ValueError("没有解析到可用的明细行（需含合同号 / 客户 / 金额等列）")
    batch_no = datetime.now().strftime("%Y%m%d%H%M%S%f")[:18]
    total = 0.0
    for r in rows:
        db.add(ExternalDetail(batch_no=batch_no, **r))
        total += float(r.get("amount") or 0)
    db.commit()
    return {"batch_no": batch_no, "rows": len(rows), "total_amount": round(total, 2),
            "sheets": sorted({r["sheet"] for r in rows})}


def external_batches(db: Session) -> list[dict]:
    from backend.models import ExternalDetail

    grouped: dict[str, dict] = {}
    for e in db.query(ExternalDetail).order_by(ExternalDetail.id).all():
        g = grouped.setdefault(e.batch_no, {"batch_no": e.batch_no, "rows": 0, "total_amount": 0.0,
                                            "created_at": e.created_at.isoformat(timespec="seconds") if e.created_at else None,
                                            "sheets": set()})
        g["rows"] += 1
        g["total_amount"] += float(e.amount or 0)
        g["sheets"].add(e.sheet)
    out = []
    for g in grouped.values():
        g["total_amount"] = round(g["total_amount"], 2)
        g["sheets"] = sorted(g["sheets"])
        out.append(g)
    return sorted(out, key=lambda x: x["batch_no"], reverse=True)


def external_items(db: Session, batch_no: str) -> list[dict]:
    from backend.models import ExternalDetail

    return [{"id": e.id, "sheet": e.sheet, "contract_no": e.contract_no, "customer": e.customer,
             "amount": e.amount, "biz_date": e.biz_date, "summary": e.summary, "raw": e.raw or {}}
            for e in db.query(ExternalDetail).filter(ExternalDetail.batch_no == batch_no).order_by(ExternalDetail.id).all()]


def delete_external_batch(db: Session, batch_no: str) -> int:
    from backend.models import ExternalDetail

    n = db.query(ExternalDetail).filter(ExternalDetail.batch_no == batch_no).delete(synchronize_session=False)
    db.commit()
    return n


# ---------------- DocIndex ----------------

@dataclass
class DocRecord:
    id: int
    filename: str
    doc_type: str
    contract_no: str
    customer: str
    amount: float | None
    doc_date: str
    has_seal: bool | None
    variants: set[str] = field(default_factory=set)
    role: str = ""
    features: dict = field(default_factory=dict)
    bundle_id: int | None = None


@dataclass
class Matches:
    """一份台账行（或一份合同）在档案库里找到的证据，按角色分好。

    method/confidence 记录「这批证据是怎么匹配上的」：编号确证和按客户名+金额猜的
    不是一回事，差异行必须带上它，界面才能说清哪条该信、哪条只是怀疑。
    """
    all: list[DocRecord] = field(default_factory=list)
    settle: list[DocRecord] = field(default_factory=list)
    pay: list[DocRecord] = field(default_factory=list)
    anchors: list[DocRecord] = field(default_factory=list)
    method: str = "none"        # contract_no | contract_no_short | name_amount | none
    confidence: float = 0.0
    candidates: list[dict] = field(default_factory=list)

    def of_role(self, role: str) -> list[DocRecord]:
        return [d for d in self.all if d.role == role]

    @property
    def doc_ids(self) -> set[int]:
        return {d.id for d in self.all}


def _doc_field(doc: Document, name: str) -> str:
    for f in doc.fields:
        if f.name == name:
            return f.value or ""
    return ""


def build_doc_index(db: Session) -> list[DocRecord]:
    from backend.services import archive_ledger
    from backend.services.duplicates import business_documents

    docs = business_documents(db.query(Document).filter(Document.status == STATUS_ARCHIVED).all())
    bundle_ids = {i.document_id: i.bundle_id for i in db.query(BundleItem).all()}
    out: list[DocRecord] = []
    for d in docs:
        cno = _doc_field(d, FIELD_CONTRACT_NO)
        raw_amt = to_decimal(_doc_field(d, FIELD_AMOUNT))
        amt = (
            archive_ledger.signed_payment_amount(d, raw_amt)[0]
            if (d.document_type or "") in PAY_DOC_TYPES
            else raw_amt
        )
        rec = DocRecord(
            id=d.id, filename=d.current_filename or d.original_filename,
            doc_type=d.document_type or "", contract_no=cno,
            customer=_doc_field(d, FIELD_COUNTERPARTY),
            amount=amt,
            doc_date=_doc_field(d, FIELD_DATE), has_seal=d.has_seal,
            variants=contract_variants(cno), role=bundle_service.derive_role(db, d),
            features={
                "amount": raw_amt, "goods": _doc_field(d, FIELD_GOODS),
                "vessel": _doc_field(d, FIELD_VESSEL),
                "quantity": _doc_field(d, FIELD_QUANTITY),
                "quantity_unit": _doc_field(d, FIELD_QUANTITY_UNIT),
                "load_port": _doc_field(d, FIELD_LOAD_PORT),
                "discharge_port": _doc_field(d, FIELD_DISCHARGE_PORT),
                "delivery_location": _doc_field(d, FIELD_DELIVERY_LOCATION),
                "date": _doc_field(d, FIELD_DATE),
            },
            bundle_id=bundle_ids.get(d.id),
        )
        out.append(rec)
    return out


def _match_by_name(docs: list[DocRecord], customer: str, amount: float | None) -> list[DocRecord]:
    """编号通道落空时的兜底：对方单位互含 + 金额不冲突。"""
    cust = norm_text(customer)
    out = []
    for d in docs:
        dcust = norm_text(d.customer)
        if not (cust and dcust and (cust in dcust or dcust in cust)):
            continue
        if amount is None or d.amount is None or amount_close(d.amount, amount):
            out.append(d)
    return out


def _split(docs: list[DocRecord]) -> Matches:
    return Matches(
        all=list(docs),
        settle=[d for d in docs if d.doc_type in SETTLE_DOC_TYPES],
        pay=[d for d in docs if d.doc_type in PAY_DOC_TYPES],
        anchors=[d for d in docs if bundle_service.is_contract_role(d.role)],
    )


def contract_link_for_row(db: Session, row: LedgerRow) -> ContractLink | None:
    key = norm_no(row.contract_no)
    customer_key = norm_text(row.customer)
    if not key:
        return None
    return (db.query(ContractLink).filter(ContractLink.ledger_contract_key == key,
                                          ContractLink.customer_key == customer_key)
            .order_by(ContractLink.id.desc()).first())


def sync_linked_business_lines(db: Session, ledger: Ledger) -> None:
    """新台账成为当前版本后，把已有明确编号/人工映射的业务线同步到业务包。"""
    for row in ledger.rows:
        if not row.business_line:
            continue
        link = contract_link_for_row(db, row)
        bundle = db.get(Bundle, link.bundle_id) if link and link.bundle_id else bundle_for_contract(db, row.contract_no)
        if bundle and not bundle.business_line:
            bundle.business_line = row.business_line
            bundle.business_line_ledger_id = ledger.id
    db.commit()


def _quantity_value(value, unit):
    from backend.services.quantities import normalized

    text = str(value or "").strip()
    unit = str(unit or "").strip()
    if not text:
        return None
    m = re.search(r"[-+]?\d[\d,，]*(?:\.\d+)?", text)
    if not m:
        return None
    embedded_unit = text[m.end():].strip()
    return normalized(m.group(0), unit or embedded_unit)


def _feature_match(key: str, left, right) -> bool:
    if key == "amount":
        return amount_close(to_decimal(left), to_decimal(right))
    if key == "quantity":
        a = _quantity_value(left, "")
        b = _quantity_value(right, "")
        # When the unit is stored separately, callers pass a (value, unit) pair.
        if isinstance(left, (tuple, list)):
            a = _quantity_value(left[0], left[1] if len(left) > 1 else "")
        if isinstance(right, (tuple, list)):
            b = _quantity_value(right[0], right[1] if len(right) > 1 else "")
        if not (a and b) or a[1] != b[1]:
            return False
        fa, fb = float(a[0]), float(b[0])
        return abs(fa - fb) <= max(0.001, fa * 0.005)
    if key == "date":
        a, b = to_date(left), to_date(right)
        if not a or not b:
            return False
        try:
            return abs((date.fromisoformat(a) - date.fromisoformat(b)).days) <= 30
        except ValueError:
            return False
    a, b = norm_text(left), norm_text(right)
    return bool(a and b and (a == b or (len(a) >= 3 and a in b) or (len(b) >= 3 and b in a)))


CONTENT_WEIGHTS = {"customer": 20, "amount": 25, "goods": 15, "quantity": 15,
                   "vessel": 10, "load_port": 4, "discharge_port": 4,
                   "delivery_location": 2, "date": 5}


def content_candidates(docs: list[DocRecord], row: LedgerRow, limit: int = 5) -> list[dict]:
    """按单据内容找业务包候选；只给人工确认，不静默建立合同号关联。"""
    grouped: dict[str, list[DocRecord]] = {}
    for d in docs:
        key = f"bundle:{d.bundle_id}" if d.bundle_id else f"doc:{d.id}"
        grouped.setdefault(key, []).append(d)
    ledger_features = dict(row.features or {})
    ledger_features.update({"customer": row.customer, "amount": row.amount, "date": row.sign_date})
    candidates = []
    for key, group in grouped.items():
        if any(same_contract(row.contract_no, d.contract_no) for d in group if d.contract_no):
            continue
        matched, conflicts, values = [], [], {}
        compared_weight = matched_weight = 0
        for feature, weight in CONTENT_WEIGHTS.items():
            lv = ledger_features.get(feature)
            if lv is None or not str(lv).strip():
                continue
            if feature == "quantity":
                ledger_value = (lv, ledger_features.get("quantity_unit", ""))
                present = [(d.features.get("quantity"), d.features.get("quantity_unit", ""))
                           for d in group if d.features.get("quantity")]
            elif feature == "customer":
                ledger_value = lv
                present = [d.customer for d in group if d.customer]
            elif feature == "amount":
                ledger_value = lv
                present = [d.features.get("amount") for d in group if d.features.get("amount") is not None]
            elif feature == "date":
                ledger_value = lv
                present = [d.features.get("date") for d in group if d.features.get("date")]
            else:
                ledger_value = lv
                present = [d.features.get(feature) for d in group if d.features.get(feature)]
            if not present:
                continue
            compared_weight += weight
            matched_values = [v for v in present if _feature_match(feature, ledger_value, v)]
            values[feature] = {"ledger": ledger_value, "documents": present}
            if matched_values:
                matched.append(feature)
                matched_weight += weight
            else:
                conflicts.append(feature)
        score = round(100 * matched_weight / compared_weight) if compared_weight else 0
        detail_features = {"goods", "quantity", "vessel", "load_port", "discharge_port", "delivery_location"}
        # 客户+金额+日期只是旧的名称金额兜底，不足以形成内容特征候选；至少要有一项货物/物流特征。
        if len(matched) < 3 or not (detail_features & set(matched)) or score < 75:
            continue
        bundle_id = group[0].bundle_id
        candidates.append({
            "bundle_id": bundle_id, "name": next((d.filename for d in group if d.role in bundle_service.CONTRACT_ROLES), group[0].filename),
            "contract_no": next((d.contract_no for d in group if d.contract_no), ""),
            "document_ids": [d.id for d in group], "documents": [d.filename for d in group[:5]],
            "score": score, "matched_features": matched, "conflicts": conflicts, "features": values,
        })
    candidates = sorted(candidates, key=lambda x: (x["score"], len(x["matched_features"])), reverse=True)[:limit]
    if len(candidates) > 1:
        candidates[0]["ambiguous"] = candidates[1]["score"] >= candidates[0]["score"] - 8
    return candidates


def match_row(docs: list[DocRecord], row: LedgerRow, db: Session | None = None) -> Matches:
    """台账行 → 档案库证据。编号确证优先，其次短号兼容，最后才是 名称互含+金额 的猜测。"""
    key = norm_no(row.contract_no)
    exact = [d for d in docs if key and key in d.variants]
    if exact:
        m = _split(exact)
        m.method, m.confidence = "contract_no", 1.0
        return m
    short = [d for d in docs if key and same_contract(key, d.contract_no)]
    if short:
        m = _split(short)
        m.method, m.confidence = "contract_no_short", 0.8
        return m
    linked = contract_link_for_row(db, row) if db is not None else None
    if linked:
        linked_docs = [d for d in docs if
                       (linked.bundle_id and d.bundle_id == linked.bundle_id) or
                       (linked.archive_contract_key and same_contract(linked.archive_contract_key, d.contract_no))]
        if linked_docs:
            m = _split(linked_docs)
            m.method, m.confidence = "contract_link", 1.0
            return m
    if db is not None:
        suggestions = content_candidates(docs, row)
        if suggestions:
            return Matches(method="content_pending", confidence=suggestions[0]["score"] / 100,
                           candidates=suggestions)
    named = _match_by_name(docs, row.customer, row.amount)
    m = _split(named)
    m.method, m.confidence = ("name_amount", 0.5) if named else ("none", 0.0)
    return m


def _match_by_variants(docs: list[DocRecord], contract_no: str) -> list[DocRecord]:
    """完整号精确命中优先；落空才退到短号兼容（前缀冲突的一律不算）。"""
    key = norm_no(contract_no)
    if not key:
        return []
    exact = [d for d in docs if key in d.variants]
    return exact or [d for d in docs if same_contract(key, d.contract_no)]


def match_contract(docs: list[DocRecord], contract_no: str) -> Matches:
    """按合同编号取证据（自对账/差异复核用，不做名称兜底）。"""
    m = _split(_match_by_variants(docs, contract_no))
    m.method = "contract_no" if m.all else "none"
    m.confidence = 1.0 if m.all else 0.0
    return m


# ---------------- Matcher ----------------

def diff_key(contract_no: str, dtype: str, doc_id: int | None) -> str:
    return f"{norm_no(contract_no) or '-'}|{dtype}|{doc_id or '-'}"


@dataclass
class CheckRow:
    """一条待核对的业务。台账模式来自 LedgerRow，自对账模式来自合同锚点。"""
    contract_no: str = ""
    customer: str = ""
    amount: float | None = None
    sign_date: str = ""
    settlement_total: float | None = None
    received_total: float | None = None
    our_entity: str = ""
    due_total: float | None = None      # 该收/该付：已结算额优先，退回合同金额
    direction: str = ""                 # sale | purchase | mixed | ""
    term_days: int = 0                  # 账期（天）：台账列优先，退回配置默认
    due_date: str = ""                  # 付款到期日 = 签订日 + 账期；空=无账期概念
    business_line: str = ""
    features: dict = field(default_factory=dict)
    ledger_row_id: int | None = None


SEVERE_REQUIRED = ("发票", "结算单")
PAYMENT_DIFF_TYPES = ("missing_payment", "payment_mismatch", "payment_shortfall")
RECHECKABLE = ("missing_doc", "missing_required", "amount_mismatch", "missing_payment",
               "date_suspect", "seal_missing", "payment_mismatch", "payment_shortfall")


_SEV_DOWNGRADE = {"error": "warn", "warn": "info", "info": "info"}


def _emit(db: Session, run: ReconRun, counts: dict, carried: dict, diff: ReconDiff,
          prov: dict | None = None) -> None:
    """入库一条差异：命中上一期已处理的 key 就结转标记。

    prov 是匹配依据（method/confidence）。靠客户名+金额猜出来的证据一律降一级严重度并
    标记 match_weak——把猜测当确证报 error，是「对账模棱两可」的主要来源。
    """
    if prov:
        detail = dict(diff.detail or {})
        detail.update(prov)
        if prov.get("match_method") == "name_amount":
            detail["match_weak"] = True
            diff.severity = _SEV_DOWNGRADE.get(diff.severity, diff.severity)
        diff.detail = detail
    old = carried.get(diff.key)
    if old:
        diff.resolved = old.resolved
        diff.resolution_note = old.resolution_note
    db.add(diff)
    counts[diff.diff_type] = counts.get(diff.diff_type, 0) + 1


def bundle_for_contract(db: Session, contract_no: str) -> Bundle | None:
    """按合同编号找业务包（证据抽屉用它取整包上下文）。

    先精确匹配包的主合同号，再退到条目模糊匹配：纯数字变体（"20266102"）会撞上
    别的编号写法，抽屉里挂错包比挂不上包更糟。
    """
    key = norm_no(contract_no)
    if key:
        b = db.query(Bundle).filter(Bundle.contract_key == key).first()
        if b:
            return b
        linked = (db.query(ContractLink).filter(ContractLink.ledger_contract_key == key,
                                                ContractLink.bundle_id.isnot(None))
                  .order_by(ContractLink.id.desc()).first())
        if linked and linked.bundle_id:
            b = db.get(Bundle, linked.bundle_id)
            if b:
                return b
        for item in (db.query(BundleItem).order_by(BundleItem.bundle_id, BundleItem.id).all()):
            if same_contract(key, item.contract_no):
                return db.get(Bundle, item.bundle_id)
    return None


def bundle_covers(db: Session, bundle: Bundle, contract_no: str) -> bool:
    """这个包是否真的覆盖该合同号：完整号或前缀不冲突的短号都算，撞号的不算。"""
    key = norm_no(contract_no)
    if not key:
        return True
    if same_contract(key, bundle.contract_key):
        return True
    return any(same_contract(key, item.contract_no)
               for item in db.query(BundleItem).filter(BundleItem.bundle_id == bundle.id).all())


def diff_bundle(db: Session, diff: ReconDiff) -> Bundle | None:
    """差异归属的业务包。

    detail.bundle_id 只是跑对账那一刻的快照，而「重建归集」和合并都会删掉重建自动包，
    SQLite 又会复用空出来的主键：光按 id 取包会把差异挂到别的业务上。
    所以先拿合同号验一遍 id 还对不对，对不上就按合同号重新定位。
    """
    bid = (diff.detail or {}).get("bundle_id")
    if bid:
        bundle = db.get(Bundle, int(bid))
        if bundle is not None and bundle_covers(db, bundle, diff.contract_no):
            return bundle
    return bundle_for_contract(db, diff.contract_no)


def worst_amount_bucket(m: Matches, expected: float | None) -> tuple[str, float, list[DocRecord]] | None:
    """金额比对按单据类型分桶，取偏差最大的一桶。

    发票合计与结算单合计都各自等于合同金额，把它们加在一起比必然翻倍，
    所以只能逐类推：哪一类的合计对不上合同金额，就拿哪一类的单据当依据。
    """
    if expected is None:
        return None
    buckets: dict[str, list[DocRecord]] = {}
    for d in m.settle:
        buckets.setdefault(d.doc_type or "其他", []).append(d)
    worst: tuple[str, float, list[DocRecord]] | None = None
    worst_gap = 0.0
    for dtype, ds in buckets.items():
        total = sum(d.amount or 0 for d in ds)
        if not total or amount_close(total, expected):
            continue
        gap = abs(total - expected)
        if gap > worst_gap:
            worst, worst_gap = (dtype, total, ds), gap
    return worst


def _payment_state(*, due: float | None, paid_ledger: float | None,
                   pay_docs: list["DocRecord"], direction: str, ledger_mode: bool) -> dict:
    """回款核对的唯一算式：该收付 → 已收付 → 差额，state ∈ ok|no_payment|ledger_paid|mismatch|shortfall。

    缺凭证族与金额族互斥：一张凭证都没有时只谈「缺凭证」，有凭证才谈「账证不符 / 收付不足」，
    同一件事绝不报两条；账证都不一致时先修账证，差额留到一致了再说。
    """
    voucher, due_word, paid_word, short_word, money_word = _pay_words(direction)
    paid_docs = sum(d.amount or 0 for d in pay_docs)
    out = {"state": "ok", "voucher": voucher, "expected": "", "actual": "",
           "gap": None, "docs": [d.id for d in pay_docs], "severity": "warn"}
    if not due or due <= 0:
        return out                      # 没有「该收付」的依据（只有合同、没有结算），不报回款差异
    effective = max(paid_docs, paid_ledger or 0.0)

    if not pay_docs:
        if paid_ledger:
            out["state"] = "ledger_paid"
            out["expected"] = f"台账已记{money_word} {paid_ledger:.2f}"
            out["actual"] = "档案库无凭证"
        else:
            out["state"] = "no_payment"
            out["expected"] = f"{due:.2f}"
            out["actual"] = f"未{money_word}且无凭证"
        return out

    if ledger_mode and paid_ledger and not pay_close(paid_docs, paid_ledger):
        out["state"] = "mismatch"
        out["expected"] = f"台账{paid_word} {paid_ledger:.2f}"
        out["actual"] = f"凭证合计 {paid_docs:.2f}"
        out["gap"] = round(paid_docs - paid_ledger, 2)
        return out

    if not pay_close(effective, due):
        gap = round(effective - due, 2)
        tail = f"{short_word} {-gap:.2f}" if gap < 0 else f"超出{due_word} {gap:.2f}"
        out["state"] = "shortfall"
        out["expected"] = f"{due_word} {due:.2f}"
        out["actual"] = f"{paid_word} {effective:.2f}（{tail}）"
        out["gap"] = gap
    return out


def _payment_checks(db: Session, run: ReconRun, counts: dict, carried: dict, *, row: CheckRow,
                    m: Matches, bundle_id: int | None, direction: str,
                    prov: dict | None = None, as_of: str = "") -> None:
    """与 _required_diffs 平级：台账模式比账面已收付，自对账模式比包内凭证合计。"""
    due = row.due_total if row.due_total and row.due_total > 0 else None
    if due is None:
        return
    if not (m.anchors or m.settle or m.pay):
        # 档案库里连一份单据都没有：只报 missing_doc，不能凭空追一笔「该收没收到」
        return
    # 账期未到：昨天签的合同今天不该报「未回款」。报「未到期」而不是报差异。
    if row.due_date and as_of and as_of < row.due_date:
        _emit(db, run, counts, carried, ReconDiff(
            run_id=run.id, key=diff_key(row.contract_no, "not_yet_due", None),
            diff_type="not_yet_due", severity="info", contract_no=row.contract_no,
            customer=row.customer, expected=f"付款到期日 {row.due_date}",
            actual=f"截止 {as_of} 尚未到期",
            detail={"bundle_id": bundle_id, "due_date": row.due_date, "as_of": as_of,
                    "due": due}), prov)
        return
    paid_ledger = row.received_total if row.received_total and row.received_total > 0 else None
    ledger_mode = run.source == "ledger"
    st = _payment_state(due=due, paid_ledger=paid_ledger, pay_docs=m.pay,
                        direction=direction, ledger_mode=ledger_mode)
    if st["state"] == "ok":
        return
    dtype = ("missing_payment" if st["state"] in ("no_payment", "ledger_paid")
             else "payment_mismatch" if st["state"] == "mismatch" else "payment_shortfall")
    _emit(db, run, counts, carried, ReconDiff(
        run_id=run.id, key=diff_key(row.contract_no, dtype, None), diff_type=dtype,
        severity=st["severity"], contract_no=row.contract_no, customer=row.customer,
        expected=st["expected"][:200], actual=st["actual"][:200],
        detail={"bundle_id": bundle_id, "docs": st["docs"], "due": due,
                "paid_ledger": paid_ledger, "paid_docs": sum(d.amount or 0 for d in m.pay),
                "direction": direction, "gap": st["gap"],
                "mode": "ledger" if ledger_mode else "archive", "reason": st["state"]}), prov)


def _required_diffs(db: Session, run: ReconRun, counts: dict, carried: dict, *, row: CheckRow,
                    m: Matches, reqs: dict, bundle_id: int | None,
                    prov: dict | None = None) -> None:
    """必备单据清单 → 逐角色缺件差异（role 写进 detail，前端据此出上传入口）。"""
    seen: set[str] = set()
    for role in sorted({d.role for d in m.anchors}):
        for r in reqs.get(role, []):
            if r.required_role in seen:
                continue
            seen.add(r.required_role)
            got = m.of_role(r.required_role)
            if len(got) >= (r.min_count or 1):
                continue
            _emit(db, run, counts, carried, ReconDiff(
                run_id=run.id,
                key=diff_key(row.contract_no, f"missing_required:{r.required_role}", None),
                diff_type="missing_required",
                severity="error" if r.required_role in SEVERE_REQUIRED else "warn",
                contract_no=row.contract_no, customer=row.customer,
                expected=f"至少 {r.min_count or 1} 份{r.required_role}",
                actual=f"已归档 {len(got)} 份",
                detail={"required_role": r.required_role, "min_count": r.min_count or 1,
                        "amount_check": bool(r.amount_check), "bundle_id": bundle_id,
                        "docs": [d.id for d in got]}), prov)


def _check_row(db: Session, run: ReconRun, counts: dict, carried: dict, row: CheckRow,
               m: Matches, reqs: dict, as_of: str = "") -> None:
    """一份业务的全部检查项；台账模式与自对账模式共用，保证口径一致。"""
    if m.method == "content_pending":
        top = m.candidates[0] if m.candidates else {}
        detail = {"ledger_row_id": row.ledger_row_id, "candidates": m.candidates,
                  "business_line": row.business_line, "features": row.features,
                  "match_method": m.method, "match_confidence": m.confidence}
        _emit(db, run, counts, carried, ReconDiff(
            run_id=run.id, key=diff_key(row.contract_no, "content_match_pending", None),
            diff_type="content_match_pending", severity="warn", contract_no=row.contract_no,
            customer=row.customer, expected="人工确认业务包/对方合同编号",
            actual=f"候选 {top.get('contract_no') or top.get('name') or '—'}，匹配度 {top.get('score', 0)}%",
            detail=detail))
        return
    b = bundle_for_contract(db, row.contract_no)
    bundle_id = b.id if b else None
    if b and row.business_line:
        if b.business_line and b.business_line != row.business_line:
            # 当前台账是业务线来源；冲突保留在差异证据中，避免静默覆盖人工已确认结果。
            _emit(db, run, counts, carried, ReconDiff(
                run_id=run.id, key=diff_key(row.contract_no, "business_line_conflict", None),
                diff_type="business_line_conflict", severity="warn", contract_no=row.contract_no,
                customer=row.customer, expected=b.business_line, actual=row.business_line,
                detail={"bundle_id": b.id, "ledger_row_id": row.ledger_row_id,
                        "business_line_ledger_id": b.business_line_ledger_id}))
        else:
            b.business_line = row.business_line
            b.business_line_ledger_id = run.ledger_id
    direction = _norm_direction(row.direction) or (b.direction if b else "")
    prov = {"match_method": m.method, "match_confidence": m.confidence}
    before = sum(counts.values())

    if m.anchors:
        # 有合同锚点：按清单报缺件，不再重复报粗粒度 missing_doc
        _required_diffs(db, run, counts, carried, row=row, m=m, reqs=reqs, bundle_id=bundle_id,
                        prov=prov)
    elif not m.settle:
        # 连合同本身都没归档：只能粗粒度提醒，且不能要求附件
        _emit(db, run, counts, carried, ReconDiff(
            run_id=run.id, key=diff_key(row.contract_no, "missing_doc", None),
            diff_type="missing_doc", severity="error", contract_no=row.contract_no,
            customer=row.customer, expected="结算/发票单据", actual="未找到匹配归档文档",
            detail={"bundle_id": bundle_id, "docs": [], "hint": "档案库中没有该合同的任何单据"}),
            prov)

    if m.settle:
        gap = worst_amount_bucket(m, row.amount)
        if gap:
            dtype, total, ds = gap
            _emit(db, run, counts, carried, ReconDiff(
                run_id=run.id, key=diff_key(row.contract_no, "amount_mismatch", None),
                diff_type="amount_mismatch", severity="warn", contract_no=row.contract_no,
                customer=row.customer, expected=f"{row.amount:.2f}", actual=f"{total:.2f}",
                detail={"docs": [d.id for d in ds], "files": [d.filename for d in ds],
                        "doc_type": dtype, "bundle_id": bundle_id}), prov)

    for d in m.settle:
        if d.doc_date and row.sign_date and d.doc_date < row.sign_date:
            _emit(db, run, counts, carried, ReconDiff(
                run_id=run.id, key=diff_key(row.contract_no, "date_suspect", d.id),
                diff_type="date_suspect", severity="warn", contract_no=row.contract_no,
                customer=row.customer, document_id=d.id, expected=f"晚于签订日 {row.sign_date}",
                actual=f"单据日期 {d.doc_date}",
                detail={"file": d.filename, "sign_date": row.sign_date, "bundle_id": bundle_id}),
                prov)

    # 盖章只讲合同本身：旧代码在结算类文档里找 doc_type=="合同"，永远命中不了
    for d in m.anchors:
        if d.has_seal is False:
            _emit(db, run, counts, carried, ReconDiff(
                run_id=run.id, key=diff_key(row.contract_no, "seal_missing", d.id),
                diff_type="seal_missing", severity="info", contract_no=row.contract_no,
                customer=row.customer, document_id=d.id, expected="盖章件",
                actual="未检测到红章", detail={"file": d.filename, "bundle_id": bundle_id}), prov)

    _payment_checks(db, run, counts, carried, row=row, m=m, bundle_id=bundle_id,
                    direction=direction, prov=prov, as_of=as_of)

    # 三态的第三态：一条差异都没报、但又缺判定依据 → 明说「数据不足」，
    # 不让界面把「没法判断」显示成「无差异 ✓」。
    due = row.due_total if row.due_total and row.due_total > 0 else None
    if sum(counts.values()) == before and (row.amount is None or due is None):
        lacking = [n for n, v in (("合同金额", row.amount), ("结算/回款依据", due)) if v is None]
        _emit(db, run, counts, carried, ReconDiff(
            run_id=run.id, key=diff_key(row.contract_no, "insufficient_data", None),
            diff_type="insufficient_data", severity="info", contract_no=row.contract_no,
            customer=row.customer, expected="可判定的金额/回款依据",
            actual="缺少：" + "、".join(lacking),
            detail={"bundle_id": bundle_id, "lacking": lacking}), prov)


def _checkrow_from_ledger(r: LedgerRow) -> CheckRow:
    """台账行 → 待核对业务；`due_total` = 已结算额优先，退回合同金额。"""
    term = int((r.extra or {}).get("term_days") or settings.RECON_DEFAULT_TERM_DAYS or 0)
    return CheckRow(contract_no=r.contract_no, customer=r.customer, amount=r.amount,
                    sign_date=r.sign_date, settlement_total=r.settlement_total,
                    received_total=r.received_total, our_entity=r.our_entity,
                    due_total=r.settlement_total if r.settlement_total and r.settlement_total > 0
                    else r.amount,
                    direction=_norm_direction(r.direction),
                    term_days=term, due_date=_due_date(r.sign_date, term),
                    business_line=r.business_line or "", features=dict(r.features or {}), ledger_row_id=r.id)


def _archive_rows(db: Session) -> list[CheckRow]:
    """自对账：以每份已归档合同为锚，一行 = 一个业务包里的一个合同号。"""
    reqs = bundle_service.requirements_map(db)
    rows: list[CheckRow] = []
    seen: set[str] = set()
    for b in db.query(Bundle).order_by(Bundle.id).all():
        rep = bundle_service.bundle_report(db, b, reqs, None)
        for g in rep["groups"]:
            if not [a for a in g["anchors"] if bundle_service.is_contract_role(a["role"])]:
                continue
            key = norm_no(g["contract_no"]) or f"bundle-{b.id}"
            if key in seen:
                continue
            seen.add(key)
            # 与业务包采用相同的结算依据，缺少结算金额时采用合同金额
            term = int(settings.RECON_DEFAULT_TERM_DAYS or 0)
            rows.append(CheckRow(contract_no=g["contract_no"], customer=rep["customer"],
                                 amount=g["amount"], sign_date=g["sign_date"],
                                 our_entity=rep["our_entity"],
                                 due_total=g["due_sum"],
                                 direction=rep["direction"],
                                 term_days=term, due_date=_due_date(g["sign_date"], term)))
    return rows


def _check_interest(db: Session, run: ReconRun, counts: dict, carried: dict,
                    ledgers: list[Ledger]) -> None:
    """跨端利息勾稽：同一业务线同时有采购与销售合同时，销售结算 − 采购结算 应等于利息。

    利息取行 extra 里的应收利息 / 实收利息（任一命中即可），容差 1% 或 1 元；
    台账没有利息列时静默跳过。
    """
    for ledger in ledgers:
        groups: dict[str, list[LedgerRow]] = {}
        for r in ledger.rows:
            bl = (r.business_line or "").strip()
            if bl:
                groups.setdefault(bl, []).append(r)
        for bl, rows in groups.items():
            dirs = {_norm_direction(r.direction) for r in rows}
            if "sale" not in dirs or "purchase" not in dirs:
                continue
            sale = sum((r.settlement_total if r.settlement_total is not None else (r.amount or 0))
                       for r in rows if _norm_direction(r.direction) == "sale")
            purchase = sum((r.settlement_total if r.settlement_total is not None else (r.amount or 0))
                           for r in rows if _norm_direction(r.direction) == "purchase")
            spread = round(float(sale) - float(purchase), 2)
            interests: dict[str, float] = {}
            for r in rows:
                ex = r.extra or {}
                for key in ("interest_receivable", "interest_received"):
                    if key in interests:
                        continue
                    v = to_decimal(ex.get(key))
                    if v is not None:
                        interests[key] = v
            if not interests:
                continue
            if any(abs(spread - v) <= max(1.0, abs(v) * 0.01) for v in interests.values()):
                continue
            label = {"interest_receivable": "应收利息", "interest_received": "实收利息"}
            actual = "、".join(f"{label.get(k, k)} {v:,.2f}" for k, v in interests.items())
            _emit(db, run, counts, carried, ReconDiff(
                run_id=run.id, key=f"{norm_no(bl)}|interest_mismatch|-",
                diff_type="interest_mismatch", severity="warn", contract_no=bl, customer="",
                expected=f"销售结算合计 − 采购结算合计 = {spread:,.2f}（业务线：{bl}）",
                actual=f"台账利息：{actual}",
                detail={"business_line": bl, "contracts": [r.contract_no for r in rows],
                        "spread": spread, "interests": interests}))


def _resolve_source(db: Session, source: str) -> str:
    src = (source or "auto").strip().lower()
    has_ledger = db.query(Ledger).filter(Ledger.enabled.is_(True)).count() > 0
    if src == "ledger":
        if not has_ledger:
            if db.query(Ledger).count() > 0:
                raise ValueError("台账已全部停用，请先在台账列表启用要用于对账的那一份")
            raise ValueError("选择台账对账但还没有台账，请先上传业务台账 Excel")
        return "ledger"
    if src == "archive":
        return "archive"
    return "ledger" if has_ledger else "archive"


def run_reconciliation(db: Session, ledger_id: int | None = None,
                       source: str = "auto", as_of: str | None = None) -> ReconRun:
    mode = _resolve_source(db, source)
    docs = build_doc_index(db)
    as_of = (as_of or date.today().isoformat())

    ledgers: list[Ledger] = []
    rows: list = []
    if mode == "ledger":
        q = db.query(Ledger)
        if ledger_id:
            q = q.filter(Ledger.id == ledger_id)
        else:
            # 默认只用「启用」的台账，取最新一份；只有全部未启用时才报错
            q = q.filter(Ledger.enabled.is_(True))
            current_ledgers = q.order_by(Ledger.id.desc()).all()
            if not current_ledgers:
                raise ValueError("没有启用的台账，请先上传或在台账列表中启用手头这份 Excel")
            latest_id = current_ledgers[0].id
            if len(current_ledgers) > 1 or not current_ledgers[0].is_current:
                db.query(Ledger).filter(Ledger.id != latest_id).update({Ledger.is_current: False})
                current_ledgers[0].is_current = True
                db.commit()
            q = db.query(Ledger).filter(Ledger.id == latest_id)
        ledgers = q.all()
        if not ledgers:
            raise ValueError("还没有台账，请先上传业务台账 Excel")
        rows = [_checkrow_from_ledger(r) for l in ledgers for r in l.rows]
    else:
        rows = _archive_rows(db)

    run = ReconRun(ledger_id=ledgers[0].id if ledgers else None, status="running",
                   total_rows=len(rows), total_docs=len(docs), source=mode, as_of=as_of)
    db.add(run)
    db.flush()

    # 结转上一期“已处理”标记：同 key 的差异不再重复打扰
    prev_run = (db.query(ReconRun).filter(ReconRun.status == "completed", ReconRun.id != run.id)
                .order_by(ReconRun.id.desc()).first())
    carried = {d.key: d for d in (prev_run.diffs if prev_run else []) if d.resolved}
    counts: dict[str, int] = {}
    reqs = bundle_service.requirements_map(db)

    if mode == "ledger":
        known: set[str] = set()
        used: set[int] = set()
        for row in rows:
            ledger_obj = next((r for l in ledgers for r in l.rows if r.id == row.ledger_row_id), None)
            m = match_row(docs, ledger_obj, db) if ledger_obj is not None else match_row(docs, row, db)
            used |= m.doc_ids
            if m.candidates:
                used |= {int(did) for c in m.candidates for did in (c.get("document_ids") or [])}
            known |= contract_variants(row.contract_no)
            _check_row(db, run, counts, carried, row, m, reqs, as_of=as_of)
        ledger_nos = [row.contract_no for row in rows if row.contract_no]
        for d in docs:
            if not d.contract_no or d.id in used or (d.variants & known):
                continue
            # 短号写法（台账写全号、档案写短号）仍算有台账，别报成多余文档
            if any(same_contract(d.contract_no, n) for n in ledger_nos):
                continue
            _emit(db, run, counts, carried, ReconDiff(
                run_id=run.id, key=diff_key(d.contract_no, "extra_doc", d.id),
                diff_type="extra_doc", severity="warn", contract_no=d.contract_no,
                customer=d.customer, document_id=d.id,
                expected="台账中应存在该合同编号", actual=f"文档 {d.filename} 无对应台账",
                detail={"file": d.filename}))
        _check_interest(db, run, counts, carried, ledgers)
    else:
        for row in rows:
            _check_row(db, run, counts, carried, row, match_contract(docs, row.contract_no), reqs,
                       as_of=as_of)

    # 与上一期对比 key 集合：定时巡检变了什么（新增/已关闭）
    db.flush()
    cur_keys = [d.key for d in db.query(ReconDiff).filter(ReconDiff.run_id == run.id).all()]
    cur_set = set(cur_keys)
    prev_keys = {d.key for d in prev_run.diffs} if prev_run is not None else set()
    # 第一期没有可比对象：不算“新增”，避免首次对账就弹变化横幅
    new_keys = [k for k in cur_keys if k not in prev_keys] if prev_run is not None else []
    gone_keys = sorted(prev_keys - cur_set)
    by_contract: dict[str, dict[str, int]] = {}

    def _bump_change(contract: str, field: str) -> None:
        if not contract:
            contract = "-"
        slot = by_contract.setdefault(contract, {"new": 0, "gone": 0})
        slot[field] += 1

    for k in new_keys:
        _bump_change(k.split("|", 1)[0], "new")
    for k in gone_keys:
        _bump_change(k.split("|", 1)[0], "gone")
    run.changes = {"new": new_keys[:200], "gone": gone_keys[:200],
                   "new_count": len(new_keys), "gone_count": len(gone_keys),
                   "by_contract": by_contract, "ack": False}
    run.counts = counts
    run.status = "completed"
    run.finished_at = datetime.now()
    db.commit()
    logger.info("对账完成 run#%s source=%s 差异 %s", run.id, mode, counts)
    return run


def diffs_query(db: Session, run_id: int, only_open: bool = False, diff_type: str | None = None):
    q = db.query(ReconDiff).filter(ReconDiff.run_id == run_id)
    if only_open:
        q = q.filter(ReconDiff.resolved.is_(False))
    if diff_type:
        q = q.filter(ReconDiff.diff_type == diff_type)
    # severity 是字符串，直接 desc() 得到 warn > info > error，最严重的反而垫底
    rank = case((ReconDiff.severity == "error", 0), (ReconDiff.severity == "warn", 1), else_=2)
    return q.order_by(rank, ReconDiff.id).all()


def resolve_diff(db: Session, diff: ReconDiff, note: str = "") -> None:
    diff.resolved = True
    diff.resolution_note = note[:500]
    db.commit()
    recount_run(db, run_of(db, diff))


def run_of(db: Session, diff: ReconDiff) -> ReconRun | None:
    """差异所属的对账期；resolve/recheck 之后用它重算 counts。"""
    return db.get(ReconRun, diff.run_id)


def recount_run(db: Session, run: ReconRun | None) -> dict:
    """按当前差异重算本期 counts：KPI 只统计未处理的，和界面所见一致。"""
    if not run:
        return {}
    counts: dict[str, int] = {}
    for d in run.diffs:
        if d.resolved:
            continue
        counts[d.diff_type] = counts.get(d.diff_type, 0) + 1
    run.counts = counts
    db.commit()
    return counts


def _doc_names(db: Session, ids: list[int]) -> dict[int, str]:
    if not ids:
        return {}
    from backend.models import Document

    return {d.id: (d.current_filename or d.original_filename)
            for d in db.query(Document).filter(Document.id.in_(ids)).all()}


def _closed_note(ids: list[int], names: dict[int, str], label: str) -> str:
    if not ids:
        return f"{label}已补齐"
    head = ids[:2]
    txt = "、".join(f"#{i}《{names.get(i, '?')}》" for i in head)
    if len(ids) > 2:
        txt += f" 等 {len(ids)} 份"
    return f"由文档 {txt} 自动补齐{label}"


def recheck_diff(db: Session, diff: ReconDiff) -> dict:
    """就地复核：条件满足就自动关闭并留痕文档 id，不满足则写明仍缺什么。"""
    if diff.resolved:
        detail = diff.detail or {}
        return {"resolved": True, "changed": False, "remaining": [],
                "note": diff.resolution_note, "closed_by": detail.get("closed_by") or []}

    docs = build_doc_index(db)
    m = match_contract(docs, diff.contract_no)
    detail = dict(diff.detail or {})
    closed_by: list[int] = []
    remaining: list[str] = []
    label = ""

    if diff.diff_type == "missing_required":
        role = detail.get("required_role") or ""
        need = int(detail.get("min_count") or 1)
        before = {int(x) for x in (detail.get("docs") or [])}
        got = m.of_role(role)
        label = role
        if len(got) >= need:
            closed_by = [d.id for d in got if d.id not in before] or [d.id for d in got]
        else:
            remaining = [role]
    elif diff.diff_type == "missing_doc":
        got = m.settle or m.anchors
        label = "单据"
        if got:
            closed_by = [d.id for d in got][:3]
        else:
            remaining = ["单据"]
    elif diff.diff_type == "amount_mismatch":
        # 与 worst_amount_bucket 同一口径：只和当初报错的那一类单据比，别把发票+结算叠一起
        expected = to_decimal(diff.expected)
        bucket = detail.get("doc_type") or ""
        group = [d for d in m.settle if (d.doc_type or "其他") == bucket] if bucket else list(m.settle)
        total = sum(d.amount or 0 for d in group)
        label = bucket or "单据"
        if not group or amount_close(total, expected):
            before = {int(x) for x in (detail.get("docs") or [])}
            closed_by = [d.id for d in group if d.id not in before]
            if not closed_by:
                remaining = []
        else:
            remaining = ["金额"]
    elif diff.diff_type in PAYMENT_DIFF_TYPES:
        # 用与首轮同一套算式复算：凭证出现 → 账证一致 → 差额进入容差，逐层放行
        st = _payment_state(due=detail.get("due"), paid_ledger=detail.get("paid_ledger"),
                            pay_docs=m.pay, direction=detail.get("direction") or "",
                            ledger_mode=detail.get("mode") == "ledger")
        label = st["voucher"]
        if st["state"] == "ok":
            before = {int(x) for x in (detail.get("docs") or [])}
            closed_by = [d.id for d in m.pay if d.id not in before] or [d.id for d in m.pay]
            if not closed_by:
                closed_by = sorted(before)
        else:
            remaining = [st["voucher"]]
            detail["reason"] = st["state"]
            detail["gap"] = st["gap"]
            detail["docs"] = st["docs"]
            diff.expected = st["expected"][:200]
            diff.actual = st["actual"][:200]
    elif diff.diff_type == "date_suspect":
        rec = next((d for d in docs if d.id == diff.document_id), None)
        sign = detail.get("sign_date") or ""
        if rec is None:
            remaining = ["单据"]
        elif not sign or not rec.doc_date or rec.doc_date >= sign:
            closed_by = [rec.id]
            label = "日期"
        else:
            remaining = ["日期"]
    elif diff.diff_type == "seal_missing":
        from backend.models import Document

        doc = db.get(Document, diff.document_id) if diff.document_id else None
        if doc is None or doc.has_seal:
            closed_by = [diff.document_id] if doc else []
            label = "盖章件"
        else:
            remaining = ["盖章件"]
    else:
        return {"resolved": False, "changed": False, "remaining": [],
                "note": "该类型需人工处理", "closed_by": []}

    names = _doc_names(db, closed_by)
    if closed_by:
        diff.resolved = True
        diff.resolution_note = _closed_note(closed_by, names, label)[:500]
        detail["closed_by"] = closed_by
        detail.pop("still_missing", None)
    else:
        detail["still_missing"] = remaining
    diff.detail = detail
    db.commit()
    recount_run(db, run_of(db, diff))
    return {"resolved": bool(diff.resolved), "changed": bool(closed_by),
            "remaining": remaining, "note": diff.resolution_note if closed_by else "",
            "closed_by": closed_by}


def confirm_content_match(db: Session, diff: ReconDiff, *, bundle_id: int | None = None,
                          document_ids: list[int] | None = None,
                          archive_contract_no: str = "", note: str = "") -> dict:
    """保存一次内容匹配的人工确认，后续台账上传/对账按 ContractLink 稳定复用。"""
    if diff.diff_type != "content_match_pending":
        raise ValueError("该差异不是待确认的内容匹配")
    if diff.resolved:
        return {"ok": True, "resolved": True, "bundle_id": (diff.detail or {}).get("confirmed_bundle_id")}
    run = run_of(db, diff)
    if not run or not run.ledger_id:
        raise ValueError("该差异没有对应的台账期")
    row = (db.query(LedgerRow).filter(LedgerRow.ledger_id == run.ledger_id,
                                       LedgerRow.contract_no == diff.contract_no).first())
    if row is None:
        rows = db.query(LedgerRow).filter(LedgerRow.ledger_id == run.ledger_id).all()
        row = next((r for r in rows if same_contract(r.contract_no, diff.contract_no)), None)
    if row is None:
        raise ValueError("找不到待确认的台账行")
    detail = dict(diff.detail or {})
    candidates = detail.get("candidates") or []
    requested_ids = {int(x) for x in (document_ids or [])}
    candidate = next((c for c in candidates if
                      (bundle_id is not None and c.get("bundle_id") == bundle_id) or
                      (requested_ids and requested_ids.intersection(int(x) for x in c.get("document_ids", [])))), None)
    if bundle_id is None and candidates:
        candidate = candidates[0]
        bundle_id = candidate.get("bundle_id")
    bundle = db.get(Bundle, bundle_id) if bundle_id else None
    if bundle is None:
        if candidate is None:
            raise ValueError("请选择有效的业务包或文档候选")
        bundle = bundle_service.create_bundle(
            db, name=(candidate.get("contract_no") or row.contract_no) + " · " + (row.customer or ""))
        bundle_id = bundle.id
    if candidate is None and candidates:
        candidate = candidates[0]
    ids = [int(x) for x in (document_ids or (candidate or {}).get("document_ids") or [])]
    if ids:
        existing_ids = {i.document_id for i in db.query(BundleItem).filter(
            BundleItem.bundle_id == bundle.id, BundleItem.document_id.in_(ids)).all()}
        missing_ids = [did for did in ids if did not in existing_ids]
        if missing_ids:
            bundle_service.add_documents(db, bundle, missing_ids)
    archive_no = (archive_contract_no or (candidate or {}).get("contract_no") or "").strip()
    link = (db.query(ContractLink).filter(ContractLink.ledger_contract_key == norm_no(row.contract_no),
                                           ContractLink.customer_key == norm_text(row.customer)).first())
    if link is None:
        link = ContractLink(ledger_contract_no=row.contract_no,
                            ledger_contract_key=norm_no(row.contract_no),
                            customer=row.customer or "", customer_key=norm_text(row.customer),
                            our_entity=row.our_entity or "")
        db.add(link)
    link.archive_contract_no = archive_no
    link.archive_contract_key = norm_no(archive_no)
    link.bundle_id = bundle.id
    link.direction = _norm_direction(row.direction)
    link.match_method = "content_features_manual"
    link.match_score = (candidate or {}).get("score")
    link.matched_features = (candidate or {}).get("matched_features") or []
    link.evidence = {"candidate": candidate or {}, "note": note[:500], "ledger_row_id": row.id}
    if row.business_line:
        bundle.business_line = row.business_line
        bundle.business_line_ledger_id = run.ledger_id
    for item in db.query(BundleItem).filter(BundleItem.bundle_id == bundle.id).all():
        if not ids or item.document_id in ids:
            item.match_method = "content_features_manual"
            item.match_score = link.match_score
            item.matched_features = link.matched_features
            item.match_evidence = link.evidence
    detail.update({"confirmed_bundle_id": bundle.id, "archive_contract_no": archive_no,
                   "confirmed_document_ids": ids, "match_method": link.match_method,
                   "match_score": link.match_score, "matched_features": link.matched_features})
    diff.detail = detail
    diff.resolved = True
    diff.resolution_note = (note or f"已人工确认业务包 #{bundle.id}")[:500]
    db.commit()
    recount_run(db, run)
    return {"ok": True, "resolved": True, "bundle_id": bundle.id,
            "archive_contract_no": archive_no, "evidence": diff_evidence(db, diff)}


def diff_evidence(db: Session, diff: ReconDiff) -> dict:
    """一条差异的依据：所属业务包 + 已匹配文档 + 仍缺项（含上传入口所需信息）。"""
    run = run_of(db, diff)
    detail = diff.detail or {}
    bundle = diff_bundle(db, diff)

    rep = bundle_service.bundle_report(db, bundle) if bundle else None
    group = None
    if rep:
        want = contract_variants(diff.contract_no)
        for g in rep["groups"]:
            if want & contract_variants(g["contract_no"]):
                group = g
                break
        if group is None and len(rep["groups"]) == 1:
            group = rep["groups"][0]

    matched = (group["anchors"] + group["attachments"]) if group else []
    for row in matched:
        row["is_anchor"] = bundle_service.is_contract_role(row["role"])
    missing = [q for q in (group["required"] if group else []) if not q["ok"]]
    candidates = detail.get("candidates") or []
    if diff.diff_type == "content_match_pending" and candidates:
        index = {d.id: d for d in build_doc_index(db)}
        seen = {d.get("document_id") for d in matched}
        for candidate in candidates:
            for did in candidate.get("document_ids") or []:
                rec = index.get(int(did))
                if rec and rec.id not in seen:
                    matched.append({"document_id": rec.id, "filename": rec.filename,
                                    "role": rec.role, "amount": rec.amount,
                                    "doc_date": rec.doc_date, "contract_no": rec.contract_no,
                                    "match_candidate": True})
                    seen.add(rec.id)
    role = detail.get("required_role") or ""
    if group is None and role:
        # 没有包上下文时，只能按差异自己记录的缺项类型显示
        missing = [{"role": role, "present": 0, "min_count": detail.get("min_count") or 1,
                    "ok": False, "amount_check": detail.get("amount_check", True),
                    "expected": None, "actual": None, "amount_ok": None}]

    payment = None
    if diff.diff_type in PAYMENT_DIFF_TYPES:
        voucher, due_word, paid_word, short_word, _money = _pay_words(detail.get("direction") or "")
        due = detail.get("due")
        pay_rows = [d for d in (group["attachments"] if group else []) if d["role"] in PAY_DOC_TYPES]
        paid = sum(d.get("amount") or 0 for d in pay_rows)
        if not group and detail.get("docs"):
            ids = {int(x) for x in detail["docs"] if str(x).lstrip("-").isdigit()}
            paid = sum(d.amount or 0 for d in build_doc_index(db) if d.id in ids)
        paid_ledger = detail.get("paid_ledger")
        effective = max(paid, paid_ledger or 0.0)
        payment = {"due": due, "paid": paid, "paid_ledger": paid_ledger, "effective": effective,
                   "outstanding": round(due - effective, 2) if due else None,
                   "uncleared": round(due - paid, 2) if due else None,
                   "voucher": voucher, "due_word": due_word, "paid_word": paid_word,
                   "short_word": short_word, "reason": detail.get("reason") or ""}
        if not any(q.get("role") in PAY_DOC_TYPES for q in missing):
            missing = list(missing) + [{
                "role": "银行回单", "present": len(pay_rows), "min_count": 1, "ok": False,
                "amount_check": True, "expected": due, "actual": paid, "amount_ok": False,
                "label": voucher}]

    return {
        "diff": {"id": diff.id, "type": diff.diff_type,
                 "label": DIFF_TYPE_LABEL.get(diff.diff_type, diff.diff_type),
                 "role": role, "severity": diff.severity, "contract_no": diff.contract_no,
                 "customer": diff.customer, "expected": diff.expected, "actual": diff.actual,
                 "resolved": diff.resolved, "resolution_note": diff.resolution_note,
                 "detail": detail},
        "run": {"id": run.id if run else None, "source": run.source if run else "ledger",
                "status": run.status if run else ""},
        "bundle": ({k: v for k, v in rep.items() if k != "groups"} if rep else None),
        "bundle_id": bundle.id if bundle else None,
        "group": group,
        "payment": payment,
        "docs": matched,
        "candidates": candidates,
        "business_line": detail.get("business_line") or "",
        "missing": missing,
        "still_missing": detail.get("still_missing") or [],
    }


DIFF_TYPE_LABEL = {
    "missing_doc": "缺结算/发票单据",
    "missing_required": "缺必备单据",
    "missing_payment": "未回款/缺凭证",
    "payment_shortfall": "收付金额不符",
    "payment_mismatch": "凭证与台账不符",
    "amount_mismatch": "金额不符",
    "extra_doc": "文档无对应台账",
    "date_suspect": "日期可疑",
    "seal_missing": "合同疑似缺章",
    "insufficient_data": "数据不足，无法判定",
    "not_yet_due": "账期未到",
    "content_match_pending": "内容匹配待确认",
    "business_line_conflict": "业务线冲突",
    "interest_mismatch": "跨端利息不符",
}


def export_diffs_csv(db: Session, run_id: int) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf)
    from backend.utils.spreadsheet import csv_safe_row

    w.writerow(csv_safe_row(["类型", "严重度", "台账合同编号", "客户", "业务线", "匹配方式", "匹配度", "期望", "实际", "文档ID", "状态", "备注"]))
    for d in diffs_query(db, run_id):
        detail = d.detail or {}
        w.writerow(csv_safe_row([DIFF_TYPE_LABEL.get(d.diff_type, d.diff_type), d.severity, d.contract_no,
                    d.customer, detail.get("business_line", ""), detail.get("match_method", ""), detail.get("match_score", detail.get("match_confidence", "")), d.expected, d.actual, d.document_id or "",
                    "已处理" if d.resolved else "未处理", d.resolution_note]))
    return buf.getvalue().encode("utf-8-sig")


def export_diffs_xlsx(db: Session, run_id: int) -> bytes:
    import openpyxl

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "差异明细"
    from backend.utils.spreadsheet import append_text_safe

    append_text_safe(ws, ["类型", "严重度", "台账合同编号", "客户", "业务线", "匹配方式", "匹配度", "期望", "实际", "文档ID", "状态", "备注"])
    for d in diffs_query(db, run_id):
        detail = d.detail or {}
        append_text_safe(ws, [DIFF_TYPE_LABEL.get(d.diff_type, d.diff_type), d.severity, d.contract_no,
                   d.customer, detail.get("business_line", ""), detail.get("match_method", ""), detail.get("match_score", detail.get("match_confidence", "")), d.expected, d.actual, d.document_id or "",
                   "已处理" if d.resolved else "未处理", d.resolution_note])
    run = db.get(ReconRun, run_id)
    ws2 = wb.create_sheet("汇总")
    append_text_safe(ws2, ["差异类型", "数量"])
    for k, v in (run.counts or {}).items() if run else []:
        append_text_safe(ws2, [DIFF_TYPE_LABEL.get(k, k), v])
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


# ---------------- 定时巡检 ----------------

_thread: threading.Thread | None = None
_stop = threading.Event()
_active_interval: int | None = None
_status: dict = {"running": False, "last_run": None, "last_run_id": None, "error": ""}


def _loop(stop: threading.Event) -> None:
    from backend.database import SessionLocal

    while not stop.is_set():
        try:
            with maintenance.access(), SessionLocal() as db:
                run = run_reconciliation(db)
                _status.update(last_run=datetime.now().isoformat(timespec="seconds"),
                               last_run_id=run.id, error="")
        except Exception as e:  # noqa: BLE001
            logger.warning("定时对账失败: %s", e)
            _status["error"] = str(e)
        stop.wait(max(10, settings.RECON_INTERVAL_MINUTES) * 60)
    if stop is _stop:
        _status["running"] = False


def sync_scheduler() -> bool:
    global _thread, _stop, _active_interval
    if settings.RECON_ENABLED:
        interval = max(10, settings.RECON_INTERVAL_MINUTES)
        if _thread and _thread.is_alive():
            if _active_interval == interval:
                return True
            _stop.set()
            _thread.join(timeout=2)
        _stop = threading.Event()
        _active_interval = interval
        _thread = threading.Thread(target=_loop, args=(_stop,), name="recon-scheduler", daemon=True)
        _status["running"] = True
        _thread.start()
        return True
    _stop.set()
    if _thread and _thread.is_alive():
        _thread.join(timeout=2)
    _active_interval = None
    return False
