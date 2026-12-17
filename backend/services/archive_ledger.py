"""由档案生成业务台账：先生成合同/履约/结算/开票/收付明细，再按统一口径汇总并支持 Excel 模板导出。"""
from __future__ import annotations

import csv
import io
import re
from collections import defaultdict
from datetime import datetime
from urllib.parse import quote

from openpyxl import Workbook
from sqlalchemy.orm import Session

from backend.config import settings
from backend.utils.spreadsheet import append_text_safe, csv_safe_row
from backend.models import (
    Bundle, BundleItem, Document, DocumentField, DocumentText,
    STATUS_ARCHIVED, normalize_company_name,
)
from backend.services import bundles as bundle_service, quantities
from backend.services.duplicates import business_documents
from backend.services.fields import (
    FIELD_AMOUNT, FIELD_COMPANY, FIELD_CONTRACT_NO, FIELD_COUNTERPARTY,
    FIELD_DATE, FIELD_DOC_NO, FIELD_GOODS, FIELD_QUANTITY, FIELD_QUANTITY_UNIT,
    FIELD_UNIT_PRICE, FIELD_VESSEL,
)
from backend.services.recycle import doc_file_missing
from backend.services.reconciliation import _due_date, norm_no, to_date, to_decimal

_REFUND_RE = re.compile(r"退款|退回货款|退货款|退回款项|冲红|红字|退补款")


def is_refund_doc(doc: Document, text: str = "", amount: float | None = None) -> bool:
    if amount is not None and amount < 0:
        return True
    probe = "\n".join([
        doc.original_filename or "",
        doc.current_filename or "",
        doc.title or "",
        (text or "")[:600],
    ])
    return bool(_REFUND_RE.search(probe))


def signed_payment_amount(doc: Document, amount: float | None, text: str = "") -> tuple[float | None, bool]:
    if amount is None:
        return None, False
    refund = is_refund_doc(doc, text, amount)
    if refund:
        return round(-abs(amount), 2), True
    return round(amount, 2), False


def _infer_direction(doc: Document, role: str, bundle: Bundle | None) -> str:
    if bundle and bundle.direction in ("sale", "purchase"):
        return bundle.direction
    if role == "销售合同":
        return "sale"
    if role == "采购合同":
        return "purchase"
    probe = f"{doc.original_filename or ''} {doc.current_filename or ''} {doc.document_type or ''}"
    if "销售" in probe or "收款" in probe or "销货" in probe:
        return "sale"
    if "采购" in probe or "付款" in probe or "购货" in probe:
        return "purchase"
    return ""


def _stage_of(doc: Document, role: str) -> str:
    dtype = (doc.document_type or "").strip()
    if bundle_service.is_contract_role(role) or ("合同" in dtype or "协议" in dtype):
        return "contract"
    if role in ("出货单", "入库单", "提货单") or dtype in ("出货单", "入库单", "提货单"):
        return "delivery"
    if role == "结算单" or dtype == "结算单":
        return "settlement"
    if role == "发票" or dtype == "发票":
        return "invoice"
    if role in ("银行回单", "收付款凭证") or dtype in ("银行回单", "收付款凭证"):
        return "payment"
    return "other"


def generate(db: Session) -> dict:
    """从已归档原件生成五类业务明细 + 统一口径汇总 + 未知方向单列明细。"""
    raw_docs = (db.query(Document)
                .filter(Document.status == STATUS_ARCHIVED)
                .order_by(Document.id)
                .all())
    docs = business_documents(raw_docs)
    doc_ids = [d.id for d in docs]

    fields_by_doc: dict[int, dict[str, dict]] = defaultdict(dict)
    if doc_ids:
        for df in db.query(DocumentField).filter(DocumentField.document_id.in_(doc_ids)).all():
            fields_by_doc[df.document_id][df.name] = {
                "value": df.value,
                "source": df.source,
                "confidence": df.confidence,
                "evidence": df.evidence or {},
            }

    text_by_doc: dict[int, str] = {}
    if doc_ids:
        for dt in db.query(DocumentText).filter(DocumentText.document_id.in_(doc_ids)).all():
            text_by_doc[dt.document_id] = dt.text or ""

    bundle_by_doc: dict[int, tuple[BundleItem, Bundle]] = {}
    if doc_ids:
        rows = (db.query(BundleItem, Bundle)
                .join(Bundle, Bundle.id == BundleItem.bundle_id)
                .filter(BundleItem.document_id.in_(doc_ids))
                .all())
        for bi, b in rows:
            bundle_by_doc[bi.document_id] = (bi, b)

    contracts: list[dict] = []
    deliveries: list[dict] = []
    settlements: list[dict] = []
    invoices: list[dict] = []
    payments: list[dict] = []
    unknown_payments: list[dict] = []

    all_rows: list[dict] = []
    term_days_default = int(settings.RECON_DEFAULT_TERM_DAYS or 0)

    for doc in docs:
        fdetail = fields_by_doc.get(doc.id, {})
        fval = {k: v["value"] for k, v in fdetail.items()}
        pair = bundle_by_doc.get(doc.id)
        bi, bundle = pair if pair else (None, None)
        role = bi.role if bi and bi.role else bundle_service.derive_role(db, doc)
        stage = _stage_of(doc, role)

        cno = fval.get(FIELD_CONTRACT_NO, "") or (bi.contract_no if bi else "")
        ckey = norm_no(cno)
        counterparty = fval.get(FIELD_COUNTERPARTY, "") or (bundle.customer if bundle else "")
        counterparty_norm = normalize_company_name(counterparty)
        our_entity = fval.get(FIELD_COMPANY, "") or (bundle.our_entity if bundle else "")
        direction = _infer_direction(doc, role, bundle)
        doc_date = to_date(fval.get(FIELD_DATE, ""))
        amount = to_decimal(fval.get(FIELD_AMOUNT, ""))
        unit_price = to_decimal(fval.get(FIELD_UNIT_PRICE, ""))
        qty = fval.get(FIELD_QUANTITY, "")
        qty_unit = fval.get(FIELD_QUANTITY_UNIT, "")
        body = text_by_doc.get(doc.id, "")

        signed_amt = amount
        is_refund = False
        payment_kind = ""
        if stage == "payment":
            signed_amt, is_refund = signed_payment_amount(doc, amount, body)
            if direction == "sale":
                payment_kind = "销售退款" if is_refund else "收款"
            elif direction == "purchase":
                payment_kind = "采购退款" if is_refund else "付款"
            else:
                payment_kind = "未知方向退款" if is_refund else "未知方向"

        row = {
            "document_id": doc.id,
            "filename": doc.current_filename or doc.original_filename,
            "bundle_id": bundle.id if bundle else None,
            "stage": stage,
            "role": role,
            "document_type": doc.document_type or "",
            "contract_no": cno,
            "contract_key": ckey,
            "counterparty": counterparty,
            "counterparty_norm": counterparty_norm,
            "our_entity": our_entity,
            "direction": direction,
            "doc_date": doc_date,
            "due_date": _due_date(doc_date, term_days_default) if stage == "contract" else "",
            "doc_no": fval.get(FIELD_DOC_NO, ""),
            "goods": fval.get(FIELD_GOODS, ""),
            "vessel": fval.get(FIELD_VESSEL, ""),
            "quantity": qty,
            "quantity_unit": qty_unit,
            "unit_price": unit_price,
            "amount": amount,
            "signed_amount": signed_amt,
            "is_refund": is_refund,
            "payment_kind": payment_kind,
            "has_seal": doc.has_seal,
            "file_exists": not doc_file_missing(doc),
            "field_sources": fdetail,
        }
        all_rows.append(row)
        if stage == "contract":
            contracts.append(row)
        elif stage == "delivery":
            deliveries.append(row)
        elif stage == "settlement":
            settlements.append(row)
        elif stage == "invoice":
            invoices.append(row)
        elif stage == "payment":
            payments.append(row)
            if direction not in ("sale", "purchase"):
                unknown_payments.append(row)

    # 合同分组：同合同号若对应不同往来主体，按 (contract_key, counterparty_norm) 拆行，避免混算
    parties_by_ckey: dict[str, set[str]] = defaultdict(set)
    for r in contracts:
        if r["contract_key"] and r["counterparty_norm"]:
            parties_by_ckey[r["contract_key"]].add(r["counterparty_norm"])

    multi_party_keys = {k for k, ps in parties_by_ckey.items() if len(ps) > 1}
    grouped: dict[tuple[str, str], list[dict]] = defaultdict(list)
    order: list[tuple[str, str]] = []

    for r in all_rows:
        ckey = r["contract_key"]
        if not ckey:
            continue
        if ckey in multi_party_keys:
            pnorm = r["counterparty_norm"] or "__UNSPECIFIED__"
            gkey = (ckey, pnorm)
        else:
            gkey = (ckey, "")
        if gkey not in grouped:
            order.append(gkey)
        grouped[gkey].append(r)

    summaries: list[dict] = []
    for ckey, pscope in order:
        rows = grouped[(ckey, pscope)]
        c_rows = [r for r in rows if r["stage"] == "contract"]
        d_rows = [r for r in rows if r["stage"] == "delivery"]
        s_rows = [r for r in rows if r["stage"] == "settlement"]
        i_rows = [r for r in rows if r["stage"] == "invoice"]
        p_rows = [r for r in rows if r["stage"] == "payment"]

        rep = (c_rows or rows)[0]
        cno = next((r["contract_no"] for r in rows if r["contract_no"]), ckey)
        customer = next((r["counterparty"] for r in (c_rows + rows) if r["counterparty"]), "")
        our_entity = next((r["our_entity"] for r in (c_rows + rows) if r["our_entity"]), "")
        direction = next((r["direction"] for r in (c_rows + rows) if r["direction"] in ("sale", "purchase")), "")
        sign_date = next((r["doc_date"] for r in c_rows if r["doc_date"]), "")

        c_amounts = [r["amount"] for r in c_rows if r["amount"] is not None]
        contract_amount = round(sum(c_amounts), 2) if len(c_amounts) > 1 else (c_amounts[0] if c_amounts else None)
        d_amounts = [r["amount"] for r in d_rows if r["amount"] is not None]
        delivery_amount = round(sum(d_amounts), 2) if d_amounts else None
        s_amounts = [r["amount"] for r in s_rows if r["amount"] is not None]
        settled_amount = round(sum(s_amounts), 2) if s_amounts else None
        i_amounts = [r["amount"] for r in i_rows if r["amount"] is not None]
        invoiced_amount = round(sum(i_amounts), 2) if i_amounts else None

        received_amount = round(sum(r["signed_amount"] or 0 for r in p_rows if r["direction"] == "sale"), 2)
        paid_amount = round(sum(r["signed_amount"] or 0 for r in p_rows if r["direction"] == "purchase"), 2)
        unknown_payment_amount = round(
            sum(r["signed_amount"] or 0 for r in p_rows if r["direction"] not in ("sale", "purchase")), 2
        )

        # 统一计算依据：有结算单取结算金额；缺结算单时回退合同金额并明确标注估算依据
        if settled_amount is not None:
            due_amount = settled_amount
            due_basis = "settled"
            due_basis_label = "结算单"
            is_estimated = False
        elif contract_amount is not None:
            due_amount = contract_amount
            due_basis = "contract_estimated"
            due_basis_label = "缺少结算单，按合同金额估算"
            is_estimated = True
        else:
            due_amount = None
            due_basis = "none"
            due_basis_label = "缺少结算与合同金额"
            is_estimated = False

        if direction == "sale":
            settled_pay = received_amount
        elif direction == "purchase":
            settled_pay = paid_amount
        else:
            settled_pay = round(received_amount + paid_amount, 2)
        outstanding_amount = round(due_amount - settled_pay, 2) if due_amount is not None else None

        def _qty_list(subset: list[dict]) -> list[dict]:
            return quantities.summarize([
                {"status": "archived", "quantity": r["quantity"] or None, "quantity_unit": r["quantity_unit"]}
                for r in subset if r["quantity"]
            ])

        discrepancies: list[dict] = []
        if ckey in multi_party_keys:
            discrepancies.append({
                "code": "same_no_diff_party",
                "label": "同合同号存在不同主体" if pscope != "__UNSPECIFIED__" else "同合同号不同主体且单据未标注对方",
                "field": "合同编号",
                "doc_ids": [r["document_id"] for r in rows],
            })
        if is_estimated:
            discrepancies.append({
                "code": "missing_settlement_estimate",
                "label": "缺少结算单，应收/应付按合同金额估算",
                "field": "金额",
                "doc_ids": [r["document_id"] for r in c_rows],
            })
        if settled_amount is not None and contract_amount is not None and abs(settled_amount - contract_amount) > max(1.0, 0.005 * max(abs(settled_amount), abs(contract_amount))):
            discrepancies.append({
                "code": "settlement_contract_gap",
                "label": f"结算({settled_amount:.2f})与合同({contract_amount:.2f})存在差额",
                "field": "金额",
                "doc_ids": [r["document_id"] for r in (c_rows + s_rows)],
            })
        if invoiced_amount is not None and due_amount is not None and abs(invoiced_amount - due_amount) > max(1.0, 0.005 * max(abs(invoiced_amount), abs(due_amount))):
            discrepancies.append({
                "code": "invoice_due_gap",
                "label": f"已开票({invoiced_amount:.2f})与依据金额({due_amount:.2f})差 {invoiced_amount - due_amount:.2f}",
                "field": "金额",
                "doc_ids": [r["document_id"] for r in (s_rows + i_rows)],
            })
        if unknown_payment_amount != 0:
            discrepancies.append({
                "code": "unknown_payment_direction",
                "label": f"存在未知方向收付 {unknown_payment_amount:.2f} 元（已单列）",
                "field": "对方单位",
                "doc_ids": [r["document_id"] for r in p_rows if r["direction"] not in ("sale", "purchase")],
            })
        if outstanding_amount is not None and abs(outstanding_amount) > max(1.0, (settings.RECON_PAYMENT_TOLERANCE_PCT or 0.01) * abs(due_amount or 0)):
            discrepancies.append({
                "code": "payment_gap",
                "label": f"未结清差额 {outstanding_amount:.2f}",
                "field": "金额",
                "doc_ids": [r["document_id"] for r in (s_rows + p_rows)],
            })

        summaries.append({
            "contract_no": cno,
            "contract_key": ckey,
            "bundle_id": rep["bundle_id"],
            "same_no_diff_party": ckey in multi_party_keys,
            "counterparty": customer,
            "our_entity": our_entity,
            "direction": direction,
            "sign_date": sign_date,
            "contract_amount": contract_amount,
            "delivery_amount": delivery_amount,
            "settled_amount": settled_amount,
            "invoiced_amount": invoiced_amount,
            "due_amount": due_amount,
            "due_basis": due_basis,
            "due_basis_label": due_basis_label,
            "is_estimated": is_estimated,
            "received_amount": received_amount,
            "paid_amount": paid_amount,
            "unknown_payment_amount": unknown_payment_amount,
            "outstanding_amount": outstanding_amount,
            "contract_quantities": _qty_list(c_rows),
            "delivery_quantities": _qty_list(d_rows),
            "settled_quantities": _qty_list(s_rows),
            "invoiced_quantities": _qty_list(i_rows),
            "counts": {
                "contracts": len(c_rows),
                "deliveries": len(d_rows),
                "settlements": len(s_rows),
                "invoices": len(i_rows),
                "payments": len(p_rows),
            },
            "doc_ids": [r["document_id"] for r in rows],
            "discrepancies": discrepancies,
        })

    totals = {
        "contract_count": len(summaries),
        "contract_amount": round(sum(s["contract_amount"] or 0 for s in summaries), 2),
        "delivery_amount": round(sum(s["delivery_amount"] or 0 for s in summaries), 2),
        "settled_amount": round(sum(s["settled_amount"] or 0 for s in summaries), 2),
        "invoiced_amount": round(sum(s["invoiced_amount"] or 0 for s in summaries), 2),
        "received_amount": round(sum(r["signed_amount"] or 0 for r in payments if r["direction"] == "sale"), 2),
        "paid_amount": round(sum(r["signed_amount"] or 0 for r in payments if r["direction"] == "purchase"), 2),
        "unknown_direction_payment": round(sum(r["signed_amount"] or 0 for r in unknown_payments), 2),
        "estimated_contract_count": sum(1 for s in summaries if s["is_estimated"]),
        "unknown_payment_count": len(unknown_payments),
    }

    return {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "totals": totals,
        "summaries": summaries,
        "contracts": contracts,
        "deliveries": deliveries,
        "settlements": settlements,
        "invoices": invoices,
        "payments": payments,
        "unknown_payments": unknown_payments,
    }


def _fmt_qty_text(qlist: list[dict]) -> str:
    return "；".join(f"{q['value']}{q['unit']}" for q in qlist)


def export_xlsx(data: dict) -> bytes:
    """按统一口径导出多工作表 Excel 台账模板（可直接作为台账重新导入）。"""
    wb = Workbook()

    ws_sum = wb.active
    ws_sum.title = "业务台账汇总"
    append_text_safe(ws_sum, [
        "合同编号", "对方单位", "我方主体", "业务类别", "签订日期",
        "合同金额", "履约金额", "结算金额", "已开票金额",
        "应收应付金额", "计算依据", "已收付金额", "已收金额", "已付金额", "未知方向收付",
        "未结清差额", "约定数量", "履约数量", "结算数量", "开票数量",
        "差异与提示", "原件ID清单",
    ])
    dir_cn = {"sale": "销售", "purchase": "采购", "": "未知"}
    for s in data["summaries"]:
        settled_pay = (
            s["received_amount"] if s["direction"] == "sale"
            else (s["paid_amount"] if s["direction"] == "purchase"
                  else round((s["received_amount"] or 0) + (s["paid_amount"] or 0), 2))
        )
        append_text_safe(ws_sum, [
            s["contract_no"], s["counterparty"], s["our_entity"],
            dir_cn.get(s["direction"], s["direction"]), s["sign_date"],
            s["contract_amount"], s["delivery_amount"], s["settled_amount"], s["invoiced_amount"],
            s["due_amount"], s["due_basis_label"], settled_pay,
            s["received_amount"], s["paid_amount"], s["unknown_payment_amount"],
            s["outstanding_amount"],
            _fmt_qty_text(s["contract_quantities"]), _fmt_qty_text(s["delivery_quantities"]),
            _fmt_qty_text(s["settled_quantities"]), _fmt_qty_text(s["invoiced_quantities"]),
            "；".join(d["label"] for d in s["discrepancies"]),
            ",".join(str(i) for i in s["doc_ids"]),
        ])

    detail_sheets = (
        ("合同明细", data["contracts"]),
        ("履约明细", data["deliveries"]),
        ("结算明细", data["settlements"]),
        ("开票明细", data["invoices"]),
    )
    for title, rows in detail_sheets:
        ws = wb.create_sheet(title)
        append_text_safe(ws, ["原件ID", "合同编号", "单据角色", "文件名", "日期", "对方单位", "货名", "船名", "数量", "数量单位", "单价", "金额", "单据编号"])
        for r in rows:
            append_text_safe(ws, [
                r["document_id"], r["contract_no"], r["role"], r["filename"],
                r["doc_date"], r["counterparty"], r["goods"], r["vessel"],
                r["quantity"], r["quantity_unit"], r["unit_price"], r["amount"], r["doc_no"],
            ])

    for title, rows in (("收付明细", data["payments"]), ("未知方向收付", data["unknown_payments"])):
        ws = wb.create_sheet(title)
        append_text_safe(ws, ["原件ID", "合同编号", "单据角色", "文件名", "收付方向", "是否退款", "日期", "对方单位", "金额", "净额(含退款)", "单据编号"])
        for r in rows:
            append_text_safe(ws, [
                r["document_id"], r["contract_no"], r["role"], r["filename"],
                r["payment_kind"], "是" if r["is_refund"] else "否",
                r["doc_date"], r["counterparty"], r["amount"], r["signed_amount"], r["doc_no"],
            ])

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def export_csv(data: dict) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([
        "合同编号", "对方单位", "业务类别", "签订日期", "合同金额", "履约金额",
        "结算金额", "已开票金额", "应收应付金额", "计算依据", "已收金额", "已付金额",
        "未知方向收付", "未结清差额", "差异提示", "原件ID清单",
    ])
    for s in data["summaries"]:
        w.writerow(csv_safe_row([
            s["contract_no"], s["counterparty"], s["direction"], s["sign_date"],
            s["contract_amount"], s["delivery_amount"], s["settled_amount"], s["invoiced_amount"],
            s["due_amount"], s["due_basis_label"], s["received_amount"], s["paid_amount"],
            s["unknown_payment_amount"], s["outstanding_amount"],
            "；".join(d["label"] for d in s["discrepancies"]),
            ",".join(str(i) for i in s["doc_ids"]),
        ]))
    return ("\ufeff" + buf.getvalue()).encode("utf-8")


def content_disposition(filename: str) -> str:
    return f"attachment; filename*=UTF-8''{quote(filename)}"
