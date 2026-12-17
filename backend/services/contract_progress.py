"""合同进度与工作台待办：约定量、履约量、结算、开票、收付、账期、缺件及复核闭环。"""
from __future__ import annotations

import csv
import io
import re
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal

from openpyxl import Workbook
from sqlalchemy.orm import Session

from backend.config import settings
from backend.models import (
    Bundle, Document, DocumentField, DocumentText, Ledger, LedgerRow,
    STATUS_ARCHIVED, STATUS_NEED_REVIEW, WorkspaceTodoState, normalize_company_name,
)
from backend.services import archive_ledger, bundles as bundle_service, quantities
from backend.services.archive import log_operation
from backend.services.fields import FIELD_AMOUNT, FIELD_CONTRACT_NO, FIELD_COUNTERPARTY
from backend.services.reconciliation import _due_date, norm_no, pay_close, to_date, to_decimal
from backend.utils.spreadsheet import append_text_safe, csv_safe_row

_TERM_DAYS_RE = re.compile(
    r"(?:账期|付款期限|信用期|结算周期|结算账期|货到后?|发票到后?)[：:\s]*(\d{1,3})\s*(?:个?工作)?[天日]"
)

_DISCREPANCY_TODO_CODES = (
    "settlement_contract_gap",
    "invoice_due_gap",
    "payment_gap",
    "unknown_payment_direction",
)


def _today_str(as_of: str = "") -> str:
    parsed = to_date(as_of)
    return parsed or date.today().isoformat()


def _scope_key(contract_key: str, counterparty: str, same_no_diff_party: bool) -> str:
    if same_no_diff_party:
        pnorm = normalize_company_name(counterparty) or "__UNSPECIFIED__"
        return f"{contract_key}::{pnorm}"
    return contract_key


def _delivery_progress(contract_qtys: list[dict], delivery_qtys: list[dict]) -> dict:
    """对比约定量与履约量，尽量按统一度量单位计算完成率与余量；异量纲（如干/湿吨）不强行换算。"""
    if not contract_qtys and not delivery_qtys:
        return {
            "unit": "", "contracted": None, "delivered": None, "remaining": None,
            "pct": None, "state": "none", "comparable": False,
        }
    if not contract_qtys:
        if len(delivery_qtys) == 1:
            dv = float(quantities.number(str(delivery_qtys[0]["value"])) or 0)
            return {
                "unit": delivery_qtys[0]["unit"], "contracted": None, "delivered": dv,
                "remaining": None, "pct": None, "state": "no_contract_qty", "comparable": False,
            }
        return {
            "unit": "", "contracted": None, "delivered": None, "remaining": None,
            "pct": None, "state": "no_contract_qty", "comparable": False,
        }

    # 尝试把全部约定量和履约量统一折算到约定主单位
    target_unit = contract_qtys[0]["unit"] or (delivery_qtys[0]["unit"] if delivery_qtys else "")
    contract_sum = Decimal(0)
    for q in contract_qtys:
        conv = quantities.convert(str(q["value"]), q.get("unit", ""), target_unit)
        if conv is None:
            return {
                "unit": "", "contracted": None, "delivered": None, "remaining": None,
                "pct": None, "state": "unit_mismatch", "comparable": False,
            }
        contract_sum += conv[0]

    delivered_sum = Decimal(0)
    for q in delivery_qtys:
        conv = quantities.convert(str(q["value"]), q.get("unit", ""), target_unit)
        if conv is None:
            return {
                "unit": target_unit, "contracted": float(contract_sum), "delivered": None,
                "remaining": None, "pct": None, "state": "unit_mismatch", "comparable": False,
            }
        delivered_sum += conv[0]

    c_val = round(float(contract_sum), 4)
    d_val = round(float(delivered_sum), 4)
    rem = round(max(0.0, c_val - d_val), 4)
    pct = round(d_val / c_val * 100, 1) if c_val > 0 else None
    tol = max(0.001, 0.001 * abs(c_val))
    if d_val <= 0:
        state = "none"
    elif c_val > 0 and d_val >= c_val - tol and d_val <= c_val + tol:
        state = "complete"
    elif c_val > 0 and d_val > c_val + tol:
        state = "over"
    else:
        state = "partial"
    return {
        "unit": target_unit,
        "contracted": c_val,
        "delivered": d_val,
        "remaining": rem,
        "pct": pct,
        "state": state,
        "comparable": True,
    }


def _extract_term_days(text: str) -> int:
    for m in _TERM_DAYS_RE.finditer(text or ""):
        days = int(m.group(1))
        if 1 <= days <= 3650:
            return days
    return 0


def _latest_ledger_terms(db: Session) -> dict[str, int]:
    latest = db.query(Ledger).order_by(Ledger.id.desc()).first()
    if not latest:
        return {}
    out: dict[str, int] = {}
    for row in db.query(LedgerRow).filter(LedgerRow.ledger_id == latest.id).all():
        days = int((row.extra or {}).get("term_days") or 0)
        key = norm_no(row.contract_no)
        if key and days > 0 and key not in out:
            out[key] = days
    return out


def _due_state(
    *,
    sign_date: str,
    term_days: int,
    payment_state: str,
    bundle_status: str,
    as_of_str: str,
) -> tuple[str, str, int, int | None]:
    """返回 (due_date, due_status, overdue_days, days_left)。"""
    due_date = _due_date(sign_date, term_days)
    if payment_state in ("settled", "over") or bundle_status == "settled":
        return due_date, "settled", 0, 0
    if not due_date:
        return "", "unset", 0, None
    try:
        due_d = date.fromisoformat(due_date)
        ref_d = date.fromisoformat(as_of_str)
    except ValueError:
        return due_date, "unset", 0, None
    delta = (due_d - ref_d).days
    if delta < 0:
        return due_date, "overdue", -delta, delta
    if delta <= 7:
        return due_date, "due_soon", 0, delta
    return due_date, "not_due", 0, delta


def _todo_kind_label(kind: str) -> str:
    return {
        "review": "待审核",
        "missing": "缺件",
        "due": "到期",
        "discrepancy": "差额",
    }.get(kind, kind)


def _pretty_closed_title(key: str, ckey: str) -> str:
    parts = key.split(":")
    kind = parts[0]
    if kind == "review" and len(parts) >= 2:
        return f"文档 #{parts[1]} 审核通过"
    if kind == "missing" and len(parts) >= 3:
        return f"{ckey or parts[1]} · 补齐{parts[2]}"
    if kind == "due":
        return f"{ckey or (parts[1] if len(parts) >= 2 else '')} · 到期/款项结清"
    if kind == "discrepancy" and len(parts) >= 3:
        code_map = {
            "settlement_contract_gap": "结算与合同差额",
            "invoice_due_gap": "开票差额",
            "payment_gap": "收付未结清差额",
            "unknown_payment_direction": "未知方向收付",
        }
        return f"{ckey or parts[1]} · {code_map.get(parts[2], parts[2])}"
    return key


def _sync_todos_with_state(db: Session, active_todos: list[dict]) -> tuple[list[dict], list[dict]]:
    """把实时计算出的待办与持久化复核/关闭状态对齐，撤销或变更后自动重开。"""
    states = {row.todo_key: row for row in db.query(WorkspaceTodoState).all()}
    active_keys = {t["todo_key"] for t in active_todos}
    open_todos: list[dict] = []
    closed_todos: list[dict] = []
    dirty = False

    for todo in active_todos:
        key = todo["todo_key"]
        saved = states.get(key)
        if saved and saved.status == "closed":
            if saved.closed_mode == "recheck":
                # 曾由系统复核关闭，如今条件再次出现（撤销/回收站/移出包）→ 必须自动重开
                saved.status = "open"
                saved.closed_at = None
                saved.closed_by_docs = []
                saved.note = "原满足条件已回退（如撤销或移除单据），待办已自动重新打开"
                saved.fingerprint = todo["fingerprint"]
                dirty = True
                todo["status"] = "open"
                todo["reopened"] = True
                todo["last_note"] = saved.note
                open_todos.append(todo)
                continue
            if saved.closed_mode == "manual":
                if saved.fingerprint == todo["fingerprint"]:
                    closed_todos.append({
                        **todo,
                        "status": "closed",
                        "closed_mode": saved.closed_mode,
                        "note": saved.note,
                        "closed_by_docs": saved.closed_by_docs or [],
                        "closed_at": saved.closed_at.isoformat(timespec="seconds") if saved.closed_at else "",
                    })
                    continue
                saved.status = "open"
                saved.closed_at = None
                saved.note = "合同单据或金额已变更，原手动关闭待办已自动重新打开"
                saved.fingerprint = todo["fingerprint"]
                dirty = True
                todo["status"] = "open"
                todo["reopened"] = True
                todo["last_note"] = saved.note
                open_todos.append(todo)
                continue

        if saved and saved.status == "open" and saved.note:
            todo["reopened"] = True
            todo["last_note"] = saved.note
        open_todos.append(todo)

    # 已解决并持久留痕的关闭项，保留到 closed_todos 供追溯或手动重开
    for key, saved in states.items():
        if key in active_keys or saved.status != "closed":
            continue
        closed_todos.append({
            "todo_key": key,
            "kind": saved.todo_kind or key.split(":", 1)[0],
            "kind_label": _todo_kind_label(saved.todo_kind or key.split(":", 1)[0]),
            "severity": "info",
            "contract_key": saved.contract_key,
            "contract_no": saved.contract_key,
            "scope_key": "",
            "bundle_id": None,
            "counterparty": "",
            "document_id": None,
            "doc_ids": saved.closed_by_docs or [],
            "field": "",
            "title": _pretty_closed_title(key, saved.contract_key),
            "detail": saved.note or "已复核关闭",
            "required_role": "",
            "due_date": "",
            "overdue_days": 0,
            "gap_amount": None,
            "status": "closed",
            "closed_mode": saved.closed_mode,
            "note": saved.note,
            "closed_by_docs": saved.closed_by_docs or [],
            "closed_at": saved.closed_at.isoformat(timespec="seconds") if saved.closed_at else "",
        })

    if dirty:
        db.commit()

    sev_rank = {"error": 0, "warn": 1, "info": 2}
    kind_rank = {"due": 0, "review": 1, "missing": 2, "discrepancy": 3}
    open_todos.sort(key=lambda t: (
        sev_rank.get(t.get("severity", "info"), 2),
        kind_rank.get(t.get("kind", ""), 9),
        -(t.get("overdue_days") or 0),
        t.get("contract_no") or "",
    ))
    closed_todos.sort(key=lambda t: t.get("closed_at") or "", reverse=True)
    return open_todos, closed_todos


def _compute_workspace_data(db: Session, as_of: str = "") -> dict:
    """底层全量计算（供查询与复核共用，不包含前端过滤裁剪）。"""
    as_of_str = _today_str(as_of)
    ledger_data = archive_ledger.generate(db)

    all_stage_rows = (
        ledger_data["contracts"]
        + ledger_data["deliveries"]
        + ledger_data["settlements"]
        + ledger_data["invoices"]
        + ledger_data["payments"]
    )
    row_by_doc: dict[int, dict] = {r["document_id"]: r for r in all_stage_rows}

    all_doc_ids = [r["document_id"] for r in all_stage_rows]
    texts_by_doc: dict[int, str] = {}
    if all_doc_ids:
        for dt in db.query(DocumentText).filter(DocumentText.document_id.in_(all_doc_ids)).all():
            texts_by_doc[dt.document_id] = dt.text or ""

    bundle_by_id: dict[int, Bundle] = {}
    bundle_ids = sorted({s["bundle_id"] for s in ledger_data["summaries"] if s.get("bundle_id")})
    if bundle_ids:
        for b in db.query(Bundle).filter(Bundle.id.in_(bundle_ids)).all():
            bundle_by_id[b.id] = b

    ledger_terms = _latest_ledger_terms(db)
    reqs = bundle_service.requirements_map(db)
    default_term_days = int(settings.RECON_DEFAULT_TERM_DAYS or 0)

    # 待审核文档映射（同时关联回相应合同号）
    review_docs = (
        db.query(Document)
        .filter(Document.status == STATUS_NEED_REVIEW)
        .order_by(Document.id.desc())
        .all()
    )
    review_ids = [d.id for d in review_docs]
    review_fmap: dict[int, dict[str, str]] = defaultdict(dict)
    if review_ids:
        for df in db.query(DocumentField).filter(DocumentField.document_id.in_(review_ids)).all():
            review_fmap[df.document_id][df.name] = df.value or ""

    review_by_ckey: dict[str, list[int]] = defaultdict(list)
    active_todos: list[dict] = []

    for d in review_docs:
        f = review_fmap.get(d.id, {})
        cno = f.get(FIELD_CONTRACT_NO, "")
        ckey = norm_no(cno)
        if ckey:
            review_by_ckey[ckey].append(d.id)
        fname = d.current_filename or d.original_filename
        reason_parts: list[str] = []
        if d.parse_warnings:
            reason_parts.extend(str(w) for w in d.parse_warnings[:2])
        if d.confidence is not None:
            reason_parts.append(f"置信度 {int(round(d.confidence * 100))}%")
        reason_text = "；".join(reason_parts) or "需人工核对后归档"
        amt = to_decimal(f.get(FIELD_AMOUNT, ""))
        active_todos.append({
            "todo_key": f"review:{d.id}",
            "kind": "review",
            "kind_label": "待审核",
            "severity": "warn",
            "contract_key": ckey,
            "contract_no": cno,
            "scope_key": ckey,
            "bundle_id": None,
            "counterparty": f.get(FIELD_COUNTERPARTY, ""),
            "document_id": d.id,
            "doc_ids": [d.id],
            "field": "",
            "title": fname,
            "detail": f"{d.document_type or '未分类'} · {reason_text}",
            "document_type": d.document_type or "",
            "confidence": d.confidence,
            "required_role": "",
            "due_date": "",
            "overdue_days": 0,
            "gap_amount": amt,
            "status": "open",
            "reopened": False,
            "last_note": "",
            "fingerprint": f"status={d.status}|type={d.document_type}|cno={ckey}|amt={amt}",
        })

    contracts_out: list[dict] = []
    for s in ledger_data["summaries"]:
        ckey = s["contract_key"]
        cno = s["contract_no"]
        counterparty = s["counterparty"]
        scope_key = _scope_key(ckey, counterparty, s["same_no_diff_party"])
        doc_rows = [row_by_doc[did] for did in s["doc_ids"] if did in row_by_doc]
        c_rows = [r for r in doc_rows if r["stage"] == "contract"]
        d_rows = [r for r in doc_rows if r["stage"] == "delivery"]
        s_rows = [r for r in doc_rows if r["stage"] == "settlement"]
        i_rows = [r for r in doc_rows if r["stage"] == "invoice"]
        p_rows = [r for r in doc_rows if r["stage"] == "payment"]

        direction = s["direction"]
        if direction == "sale":
            net_paid = s["received_amount"] or 0.0
        elif direction == "purchase":
            net_paid = s["paid_amount"] or 0.0
        else:
            net_paid = round((s["received_amount"] or 0.0) + (s["paid_amount"] or 0.0), 2)

        due_amount = s["due_amount"]
        outstanding = s["outstanding_amount"]
        invoiced = s["invoiced_amount"]

        if due_amount is None or due_amount <= 0:
            payment_state = "unknown"
            payment_pct = None
        elif abs(net_paid) <= 0.005 and len(p_rows) == 0:
            payment_state = "none"
            payment_pct = 0.0
        elif pay_close(net_paid, due_amount):
            payment_state = "settled"
            payment_pct = round(net_paid / due_amount * 100, 1)
        elif net_paid > due_amount:
            payment_state = "over"
            payment_pct = round(net_paid / due_amount * 100, 1)
        else:
            payment_state = "partial"
            payment_pct = round(net_paid / due_amount * 100, 1)

        invoice_pct = round((invoiced or 0.0) / due_amount * 100, 1) if due_amount and due_amount > 0 else None
        invoice_gap = round(due_amount - (invoiced or 0.0), 2) if due_amount is not None else None

        delivery_prog = _delivery_progress(s["contract_quantities"], s["delivery_quantities"])

        bundle = bundle_by_id.get(s["bundle_id"]) if s.get("bundle_id") else None
        bundle_status = bundle.status if bundle else "open"

        # 账期来源优先级：业务包手动设置 > 台账账期列 > 合同/结算文本 > 全局默认配置
        term_days = 0
        term_source = "none"
        if bundle and bundle.term_days and bundle.term_days > 0:
            term_days = int(bundle.term_days)
            term_source = "bundle"
        elif ledger_terms.get(ckey, 0) > 0:
            term_days = ledger_terms[ckey]
            term_source = "ledger"
        else:
            for r in (c_rows + s_rows):
                td = _extract_term_days(texts_by_doc.get(r["document_id"], ""))
                if td > 0:
                    term_days = td
                    term_source = "contract_text"
                    break
            if term_days == 0 and default_term_days > 0:
                term_days = default_term_days
                term_source = "default"

        base_date = s["sign_date"] or next((r["doc_date"] for r in s_rows if r["doc_date"]), "")
        due_date, due_status, overdue_days, days_left = _due_state(
            sign_date=base_date,
            term_days=term_days,
            payment_state=payment_state,
            bundle_status=bundle_status,
            as_of_str=as_of_str,
        )

        # 缺件检查：对照必备单据清单（缺合同原件也单独提示）
        anchor_roles = sorted({
            r["role"] for r in c_rows if bundle_service.is_contract_role(r["role"])
        })
        if not anchor_roles and c_rows:
            anchor_roles = sorted({r["role"] for r in c_rows})

        required_list: list[dict] = []
        missing_roles: list[str] = []
        seen_req: set[str] = set()
        if not c_rows and (d_rows or s_rows or i_rows or p_rows):
            missing_roles.append("合同原件")
            required_list.append({
                "role": "合同原件", "present": 0, "min_count": 1, "ok": False,
                "amount_check": False, "doc_ids": [],
            })

        attach_rows = d_rows + s_rows + i_rows + p_rows
        for arole in anchor_roles:
            for req in reqs.get(arole, []):
                if req.required_role in seen_req:
                    continue
                seen_req.add(req.required_role)
                matched = [r for r in attach_rows if r["role"] == req.required_role]
                need = max(1, int(req.min_count or 1))
                ok = len(matched) >= need
                required_list.append({
                    "role": req.required_role,
                    "present": len(matched),
                    "min_count": need,
                    "ok": ok,
                    "amount_check": bool(req.amount_check),
                    "doc_ids": [r["document_id"] for r in matched],
                })
                if not ok:
                    missing_roles.append(req.required_role)

        # 生成工作台待办（缺件 / 到期 / 差额）
        for req_item in required_list:
            if req_item["ok"]:
                continue
            rrole = req_item["role"]
            active_todos.append({
                "todo_key": f"missing:{scope_key}:{rrole}",
                "kind": "missing",
                "kind_label": "缺件",
                "severity": "error" if rrole in ("发票", "结算单", "合同原件") else "warn",
                "contract_key": ckey,
                "contract_no": cno,
                "scope_key": scope_key,
                "bundle_id": s["bundle_id"],
                "counterparty": counterparty,
                "document_id": s["doc_ids"][0] if s["doc_ids"] else None,
                "doc_ids": s["doc_ids"],
                "field": "单据类型",
                "title": f"{cno} 缺{rrole}",
                "detail": f"必备单据要求至少 {req_item['min_count']} 份{rrole}，当前已归档 {req_item['present']} 份",
                "required_role": rrole,
                "due_date": due_date,
                "overdue_days": overdue_days,
                "gap_amount": due_amount,
                "status": "open",
                "reopened": False,
                "last_note": "",
                "fingerprint": f"present={req_item['present']}|min={req_item['min_count']}|docs={s['doc_ids']}",
            })

        if due_status in ("overdue", "due_soon") and due_amount is not None and due_amount > 0:
            is_over = due_status == "overdue"
            active_todos.append({
                "todo_key": f"due:{scope_key}",
                "kind": "due",
                "kind_label": "到期",
                "severity": "error" if is_over else "warn",
                "contract_key": ckey,
                "contract_no": cno,
                "scope_key": scope_key,
                "bundle_id": s["bundle_id"],
                "counterparty": counterparty,
                "document_id": s["doc_ids"][0] if s["doc_ids"] else None,
                "doc_ids": [r["document_id"] for r in (c_rows + s_rows + p_rows)] or s["doc_ids"],
                "field": "日期",
                "title": f"{cno} {'已逾期 ' + str(overdue_days) + ' 天' if is_over else ('今日到期' if days_left == 0 else str(days_left) + ' 天后到期')}",
                "detail": (
                    f"到期日 {due_date}（账期 {term_days} 天），依据：{s['due_basis_label']} "
                    f"{due_amount:.2f}，已收付 {net_paid:.2f}，待结清 {outstanding or 0:.2f}"
                ),
                "required_role": "银行回单",
                "due_date": due_date,
                "overdue_days": overdue_days,
                "days_left": days_left,
                "due_status": due_status,
                "gap_amount": outstanding,
                "status": "open",
                "reopened": False,
                "last_note": "",
                "fingerprint": f"due={due_date}|term={term_days}|out={outstanding}|paid={net_paid}|docs={sorted(r['document_id'] for r in p_rows)}",
            })

        for disc in s["discrepancies"]:
            code = disc["code"]
            if code not in _DISCREPANCY_TODO_CODES:
                continue
            gap_val = None
            if code == "settlement_contract_gap" and s["settled_amount"] is not None and s["contract_amount"] is not None:
                gap_val = round(s["settled_amount"] - s["contract_amount"], 2)
            elif code == "invoice_due_gap" and s["invoiced_amount"] is not None and due_amount is not None:
                gap_val = round(s["invoiced_amount"] - due_amount, 2)
            elif code == "payment_gap":
                gap_val = outstanding
            elif code == "unknown_payment_direction":
                gap_val = s["unknown_payment_amount"]
            active_todos.append({
                "todo_key": f"discrepancy:{scope_key}:{code}",
                "kind": "discrepancy",
                "kind_label": "差额",
                "severity": "error" if code == "payment_gap" and due_status == "overdue" else "warn",
                "code": code,
                "contract_key": ckey,
                "contract_no": cno,
                "scope_key": scope_key,
                "bundle_id": s["bundle_id"],
                "counterparty": counterparty,
                "document_id": (disc["doc_ids"] or s["doc_ids"] or [None])[0],
                "doc_ids": disc["doc_ids"] or s["doc_ids"],
                "field": disc["field"],
                "title": f"{cno} {disc['label']}",
                "detail": f"涉及字段：{disc['field']}；计算依据：{s['due_basis_label']}",
                "required_role": "银行回单" if code == "payment_gap" else "",
                "due_date": due_date,
                "overdue_days": overdue_days,
                "gap_amount": gap_val,
                "status": "open",
                "reopened": False,
                "last_note": "",
                "fingerprint": f"code={code}|gap={gap_val}|due={due_amount}|docs={sorted(disc['doc_ids'])}",
            })

        c_reviews = review_by_ckey.get(ckey, [])
        completeness_need = len(required_list)
        completeness_have = sum(1 for r in required_list if r["ok"])

        contracts_out.append({
            "scope_key": scope_key,
            "contract_key": ckey,
            "contract_no": cno,
            "bundle_id": s["bundle_id"],
            "bundle_status": bundle_status,
            "same_no_diff_party": s["same_no_diff_party"],
            "counterparty": counterparty,
            "our_entity": s["our_entity"],
            "direction": direction,
            "sign_date": s["sign_date"],
            "contract_quantities": s["contract_quantities"],
            "delivery_quantities": s["delivery_quantities"],
            "settled_quantities": s["settled_quantities"],
            "invoiced_quantities": s["invoiced_quantities"],
            "delivery_progress": delivery_prog,
            "delivery_batches": len(d_rows),
            "payment_batches": len(p_rows),
            "contract_amount": s["contract_amount"],
            "delivery_amount": s["delivery_amount"],
            "settled_amount": s["settled_amount"],
            "invoiced_amount": invoiced,
            "invoice_pct": invoice_pct,
            "invoice_gap": invoice_gap,
            "due_amount": due_amount,
            "due_basis": s["due_basis"],
            "due_basis_label": s["due_basis_label"],
            "is_estimated": s["is_estimated"],
            "received_amount": s["received_amount"],
            "paid_amount": s["paid_amount"],
            "net_paid": net_paid,
            "unknown_payment_amount": s["unknown_payment_amount"],
            "outstanding_amount": outstanding,
            "payment_pct": payment_pct,
            "payment_state": payment_state,
            "term_days": term_days,
            "term_source": term_source,
            "due_date": due_date,
            "due_status": due_status,
            "overdue_days": overdue_days,
            "days_left": days_left,
            "required": required_list,
            "missing_roles": missing_roles,
            "completeness_have": completeness_have,
            "completeness_need": completeness_need,
            "review_doc_ids": c_reviews,
            "doc_ids": s["doc_ids"],
            "counts": s["counts"],
            "discrepancies": s["discrepancies"],
            "docs_by_stage": {
                "contracts": c_rows,
                "deliveries": d_rows,
                "settlements": s_rows,
                "invoices": i_rows,
                "payments": p_rows,
            },
        })

    open_todos, closed_todos = _sync_todos_with_state(db, active_todos)

    open_by_scope: dict[str, int] = defaultdict(int)
    for t in open_todos:
        if t.get("scope_key"):
            open_by_scope[t["scope_key"]] += 1

    for c in contracts_out:
        c["open_todo_count"] = open_by_scope.get(c["scope_key"], 0) + len(c["review_doc_ids"])
        if c["due_status"] == "overdue":
            c["overall_status"] = "overdue"
        elif (
            c["missing_roles"]
            or c["review_doc_ids"]
            or c["due_status"] == "due_soon"
            or any(d["code"] in _DISCREPANCY_TODO_CODES for d in c["discrepancies"])
        ):
            c["overall_status"] = "attention"
        elif c["payment_state"] in ("settled", "over") and c["delivery_progress"]["state"] in ("complete", "over", "none"):
            c["overall_status"] = "completed"
        else:
            c["overall_status"] = "in_progress"

    return {
        "as_of": as_of_str,
        "contracts": contracts_out,
        "open_todos": open_todos,
        "closed_todos": closed_todos,
    }


def overview(
    db: Session,
    *,
    q: str = "",
    status: str = "",
    direction: str = "",
    as_of: str = "",
    include_closed: bool = True,
) -> dict:
    raw = _compute_workspace_data(db, as_of=as_of)
    all_contracts = raw["contracts"]
    open_todos = raw["open_todos"]
    closed_todos = raw["closed_todos"]

    q_low = (q or "").strip().lower()
    filtered = []
    for c in all_contracts:
        if direction and c["direction"] != direction:
            continue
        if status == "overdue" and c["due_status"] != "overdue":
            continue
        elif status == "missing" and not c["missing_roles"]:
            continue
        elif status == "attention" and c["overall_status"] not in ("overdue", "attention"):
            continue
        elif status == "completed" and c["overall_status"] != "completed":
            continue
        elif status == "in_progress" and c["overall_status"] != "in_progress":
            continue
        if q_low:
            hay = " ".join([
                c["contract_no"], c["counterparty"], c["our_entity"],
                " ".join(c["missing_roles"]),
            ]).lower()
            if q_low not in hay:
                continue
        filtered.append(c)

    todo_counts = {
        "review": sum(1 for t in open_todos if t["kind"] == "review"),
        "missing": sum(1 for t in open_todos if t["kind"] == "missing"),
        "due": sum(1 for t in open_todos if t["kind"] == "due"),
        "discrepancy": sum(1 for t in open_todos if t["kind"] == "discrepancy"),
        "total_open": len(open_todos),
        "closed": len(closed_todos),
    }
    summary = {
        "contract_count": len(all_contracts),
        "overdue_count": sum(1 for c in all_contracts if c["due_status"] == "overdue"),
        "due_soon_count": sum(1 for c in all_contracts if c["due_status"] == "due_soon"),
        "missing_contract_count": sum(1 for c in all_contracts if c["missing_roles"]),
        "completed_count": sum(1 for c in all_contracts if c["overall_status"] == "completed"),
        "total_due_amount": round(sum(c["due_amount"] or 0.0 for c in all_contracts), 2),
        "total_paid_amount": round(sum(c["net_paid"] or 0.0 for c in all_contracts), 2),
        "total_outstanding_amount": round(sum(c["outstanding_amount"] or 0.0 for c in all_contracts), 2),
        "todo_counts": todo_counts,
    }
    return {
        "as_of": raw["as_of"],
        "summary": summary,
        "contracts": filtered,
        "todos": open_todos,
        "closed_todos": closed_todos if include_closed else [],
        "note": "采购销售关联和毛利计算需要另行确认成本与税费口径，暂不纳入自动计算。",
    }


def _find_closed_docs_for_key(key: str, raw: dict) -> list[int]:
    parts = key.split(":")
    kind = parts[0]
    if kind == "review" and len(parts) >= 2 and parts[1].isdigit():
        return [int(parts[1])]
    scope_key = parts[1] if len(parts) >= 2 else ""
    contract = next((c for c in raw["contracts"] if c["scope_key"] == scope_key), None)
    if not contract:
        return []
    if kind == "missing" and len(parts) >= 3:
        role = parts[2]
        req = next((r for r in contract["required"] if r["role"] == role), None)
        if req and req.get("doc_ids"):
            return req["doc_ids"]
    if kind in ("due", "discrepancy"):
        pay_ids = [r["document_id"] for r in contract["docs_by_stage"]["payments"]]
        if pay_ids:
            return pay_ids
    return contract["doc_ids"]


def recheck_todos(db: Session, keys: list[str], as_of: str = "") -> list[dict]:
    """处理后复核关闭：实时重算，满足才关闭并留痕文档ID，否则保持打开并写明仍缺条件。"""
    raw = _compute_workspace_data(db, as_of=as_of)
    active_map = {t["todo_key"]: t for t in raw["open_todos"]}
    results: list[dict] = []

    for key in keys:
        k = (key or "").strip()
        if not k:
            continue
        saved = db.query(WorkspaceTodoState).filter(WorkspaceTodoState.todo_key == k).first()
        active = active_map.get(k)
        parts = k.split(":")
        kind = parts[0]
        ckey = parts[1].split("::", 1)[0] if len(parts) >= 2 else ""

        if active is not None:
            # 仍存在未决问题，绝不误关
            if saved is None:
                saved = WorkspaceTodoState(
                    todo_key=k, todo_kind=kind, contract_key=ckey,
                    status="open", fingerprint=active["fingerprint"],
                )
                db.add(saved)
            else:
                saved.status = "open"
                saved.fingerprint = active["fingerprint"]
            results.append({
                "todo_key": k,
                "closed": False,
                "status": "open",
                "message": f"未满足关闭条件：{active['title']}（{active['detail']}）",
                "detail": active["detail"],
            })
            continue

        # 实时状态中该待办已消除 → 复核通过并关闭
        if kind == "review" and len(parts) >= 2 and parts[1].isdigit():
            doc = db.get(Document, int(parts[1]))
            if doc and doc.status == STATUS_NEED_REVIEW:
                results.append({
                    "todo_key": k, "closed": False, "status": "open",
                    "message": "文档仍处于待审核状态",
                })
                continue

        closed_docs = _find_closed_docs_for_key(k, raw)
        note = "复核通过：条件已满足，自动关闭"
        if closed_docs:
            note = f"复核通过：已由文档 #{', #'.join(str(x) for x in closed_docs[:5])} 满足条件并关闭"
        now_dt = datetime.now()
        if saved is None:
            saved = WorkspaceTodoState(
                todo_key=k, todo_kind=kind, contract_key=ckey,
                status="closed", closed_mode="recheck", note=note,
                closed_by_docs=closed_docs, closed_at=now_dt,
            )
            db.add(saved)
        else:
            saved.status = "closed"
            saved.closed_mode = "recheck"
            saved.note = note
            saved.closed_by_docs = closed_docs
            saved.closed_at = now_dt
        log_operation(db, "workspace_todo_recheck", detail=f"{k} · {note}")
        results.append({
            "todo_key": k,
            "closed": True,
            "status": "closed",
            "closed_by_docs": closed_docs,
            "message": note,
        })

    db.commit()
    return results


def close_todo_manual(db: Session, todo_key: str, note: str = "", as_of: str = "") -> dict:
    raw = _compute_workspace_data(db, as_of=as_of)
    active = next((t for t in raw["open_todos"] if t["todo_key"] == todo_key), None)
    parts = todo_key.split(":")
    kind = active["kind"] if active else parts[0]
    ckey = active["contract_key"] if active else (parts[1].split("::", 1)[0] if len(parts) >= 2 else "")
    fp = active["fingerprint"] if active else ""
    docs = active["doc_ids"] if active else []

    saved = db.query(WorkspaceTodoState).filter(WorkspaceTodoState.todo_key == todo_key).first()
    now_dt = datetime.now()
    clean_note = (note or "人工确认关闭")[:500]
    if saved is None:
        saved = WorkspaceTodoState(
            todo_key=todo_key, todo_kind=kind, contract_key=ckey,
            status="closed", closed_mode="manual", note=clean_note,
            closed_by_docs=docs, fingerprint=fp, closed_at=now_dt,
        )
        db.add(saved)
    else:
        saved.status = "closed"
        saved.closed_mode = "manual"
        saved.note = clean_note
        saved.closed_by_docs = docs
        saved.fingerprint = fp
        saved.closed_at = now_dt
    log_operation(db, "workspace_todo_close", detail=f"{todo_key} · {clean_note}")
    db.commit()
    return {"ok": True, "todo_key": todo_key, "status": "closed", "note": clean_note}


def reopen_todo(db: Session, todo_key: str) -> dict:
    saved = db.query(WorkspaceTodoState).filter(WorkspaceTodoState.todo_key == todo_key).first()
    if saved is not None:
        saved.status = "open"
        saved.closed_at = None
        saved.closed_by_docs = []
        saved.note = "人工重新打开"
        log_operation(db, "workspace_todo_reopen", detail=todo_key)
        db.commit()
    return {"ok": True, "todo_key": todo_key, "status": "open"}


def _fmt_qty(qlist: list[dict]) -> str:
    return "；".join(f"{q['value']}{q['unit']}" for q in qlist)


def export_contracts_xlsx(data: dict) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "合同进度汇总"
    headers = [
        "合同编号", "对方单位", "我方主体", "业务方向", "签订日期",
        "约定量", "履约量", "履约进度(%)", "履约批次数",
        "合同金额", "履约金额", "结算金额", "已开票金额", "开票进度(%)",
        "依据金额", "计算依据", "已收付金额", "未结清差额", "收付进度(%)",
        "账期(天)", "付款到期日", "到期状态", "逾期天数", "缺件清单", "未关闭待办数",
    ]
    append_text_safe(ws, headers)
    dir_cn = {"sale": "销售", "purchase": "采购", "mixed": "购销一体", "": "未知"}
    due_cn = {"overdue": "已逾期", "due_soon": "即将到期", "not_due": "未到期", "settled": "已结清", "unset": "未设账期"}
    for c in data["contracts"]:
        dp = c["delivery_progress"]
        append_text_safe(ws, [
            c["contract_no"], c["counterparty"], c["our_entity"],
            dir_cn.get(c["direction"], c["direction"]), c["sign_date"],
            _fmt_qty(c["contract_quantities"]), _fmt_qty(c["delivery_quantities"]),
            dp["pct"] if dp["pct"] is not None else "",
            c["delivery_batches"],
            c["contract_amount"], c["delivery_amount"], c["settled_amount"], c["invoiced_amount"],
            c["invoice_pct"] if c["invoice_pct"] is not None else "",
            c["due_amount"], c["due_basis_label"], c["net_paid"], c["outstanding_amount"],
            c["payment_pct"] if c["payment_pct"] is not None else "",
            c["term_days"] or "", c["due_date"], due_cn.get(c["due_status"], c["due_status"]),
            c["overdue_days"], "、".join(c["missing_roles"]), c["open_todo_count"],
        ])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def export_contracts_csv(data: dict) -> bytes:
    sbuf = io.StringIO()
    writer = csv.writer(sbuf)
    writer.writerow([
        "合同编号", "对方单位", "业务方向", "约定量", "履约量", "履约进度(%)",
        "合同金额", "结算金额", "已开票金额", "已收付金额", "未结清差额",
        "账期(天)", "付款到期日", "到期状态", "缺件清单",
    ])
    due_cn = {"overdue": "已逾期", "due_soon": "即将到期", "not_due": "未到期", "settled": "已结清", "unset": "未设账期"}
    for c in data["contracts"]:
        dp = c["delivery_progress"]
        writer.writerow(csv_safe_row([
            c["contract_no"], c["counterparty"], c["direction"],
            _fmt_qty(c["contract_quantities"]), _fmt_qty(c["delivery_quantities"]),
            dp["pct"] if dp["pct"] is not None else "",
            c["contract_amount"] if c["contract_amount"] is not None else "",
            c["settled_amount"] if c["settled_amount"] is not None else "",
            c["invoiced_amount"] if c["invoiced_amount"] is not None else "",
            c["net_paid"], c["outstanding_amount"] if c["outstanding_amount"] is not None else "",
            c["term_days"] or "", c["due_date"], due_cn.get(c["due_status"], c["due_status"]),
            "、".join(c["missing_roles"]),
        ]))
    return ("\ufeff" + sbuf.getvalue()).encode("utf-8")
