"""智能查账核心编排服务：实体消歧 -> 路由/SQL沙箱 -> 原件溯源 -> 润色与离线降级。"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from sqlalchemy import text as sql_text
from sqlalchemy.engine.url import make_url
from sqlalchemy.orm import Session

from backend.config import settings
from backend.models import Company, Document, STATUS_DUPLICATE, STATUS_RECYCLED, normalize_company_name
from backend.services import entity_matcher, search as search_service, smart_search_llm
from backend.services.ai import AiError, ai_enabled
from backend.services.recycle import doc_file_missing
from backend.services.sql_sandbox import SqlSandboxError, execute_readonly_sql
from backend.utils.logger import get_logger

logger = get_logger("smart_search")

QUICK_TAGS: list[dict[str, str]] = [
    {"label": "本月已收款", "query": "本月已收款"},
    {"label": "未结清合同", "query": "未结清合同"},
    {"label": "近期回单", "query": "近期回单"},
    {"label": "待审核单据", "query": "待审核单据"},
]


def _db_path() -> Path:
    url = make_url(settings.DATABASE_URL)
    if not url.database or url.database == ":memory:":
        raise SqlSandboxError("当前数据库不是本地文件模式，无法开启只读沙箱")
    return Path(url.database)


def _format_money(val: Any) -> str:
    try:
        return f"¥{float(val):,.2f}"
    except (TypeError, ValueError):
        return str(val)


def _deterministic_answer(query: str, intent: str, rows: list[dict], evidence_docs: list[dict]) -> str:
    """AI 润色失败或快捷模板离线时，用确定性规则直接整理答复。"""
    if intent == "fts_search":
        if not evidence_docs:
            return f"未在本地归档正文中检索到与「{query}」匹配的条款或文件。"
        top = "、".join(d["file_name"] for d in evidence_docs[:3])
        more = f" 等共 {len(evidence_docs)} 份文件" if len(evidence_docs) > 3 else f"（共 {len(evidence_docs)} 份）"
        return f"为您在正文中检索到与「{query}」相关的原件：{top}{more}，可在下方列表查看命中片段并打开原件。"

    if not rows:
        return "未查询到符合条件的记录。"
    if len(rows) == 1:
        parts = [f"{k}: {_format_money(v) if 'amount' in k or 'total' in k or 'received' in k or 'paid' in k else v}"
                 for k, v in rows[0].items() if v not in (None, "")]
        base = "；".join(parts)
        return f"查询结果：{base}。共关联 {len(evidence_docs)} 份原件。" if evidence_docs else f"查询结果：{base}。"
    return f"共查到 {len(rows)} 条明细/汇总记录，关联 {len(evidence_docs)} 份原件，详情见下方「查看查询依据」与原件列表。"


def _quick_template(query: str) -> dict | None:
    q = (query or "").strip()
    if q == "本月已收款":
        return {
            "intent": "sql_query",
            "sql": (
                "SELECT COUNT(*) AS receipt_count, ROUND(COALESCE(SUM(amount), 0), 2) AS total_amount "
                "FROM v_doc_facts "
                "WHERE status = 'archived' "
                "AND doc_type IN ('银行回单', '收付款凭证') "
                "AND (direction = 'sale' OR direction = '') "
                "AND biz_date LIKE strftime('%Y-%m', 'now', 'localtime') || '%'"
            ),
            "evidence_sql": (
                "SELECT doc_id FROM v_doc_facts "
                "WHERE status = 'archived' "
                "AND doc_type IN ('银行回单', '收付款凭证') "
                "AND (direction = 'sale' OR direction = '') "
                "AND biz_date LIKE strftime('%Y-%m', 'now', 'localtime') || '%' "
                "ORDER BY biz_date DESC, doc_id DESC LIMIT 100"
            ),
            "keyword": "",
            "company_name": "",
        }
    if q == "未结清合同":
        return {
            "intent": "sql_query",
            "sql": (
                "SELECT contract_no, counterparty, sign_date, contract_amount, settled_amount, payment_amount, bundle_status "
                "FROM v_contract_summary "
                "WHERE bundle_status = 'open' OR (contract_amount > 0 AND payment_amount < contract_amount) "
                "ORDER BY sign_date DESC LIMIT 50"
            ),
            "evidence_sql": (
                "SELECT doc_id FROM v_doc_facts "
                "WHERE status = 'archived' AND contract_no IN ("
                "  SELECT contract_no FROM v_contract_summary "
                "  WHERE bundle_status = 'open' OR (contract_amount > 0 AND payment_amount < contract_amount)"
                ") ORDER BY biz_date DESC, doc_id DESC LIMIT 100"
            ),
            "keyword": "",
            "company_name": "",
        }
    if q == "近期回单":
        return {
            "intent": "sql_query",
            "sql": (
                "SELECT doc_id, file_name, counterparty, biz_date, amount, contract_no "
                "FROM v_doc_facts "
                "WHERE status = 'archived' AND doc_type IN ('银行回单', '收付款凭证') "
                "ORDER BY biz_date DESC, doc_id DESC LIMIT 20"
            ),
            "evidence_sql": (
                "SELECT doc_id FROM v_doc_facts "
                "WHERE status = 'archived' AND doc_type IN ('银行回单', '收付款凭证') "
                "ORDER BY biz_date DESC, doc_id DESC LIMIT 20"
            ),
            "keyword": "",
            "company_name": "",
        }
    if q == "待审核单据":
        return {
            "intent": "sql_query",
            "sql": (
                "SELECT doc_id, file_name, doc_type, counterparty, biz_date, amount, contract_no "
                "FROM v_doc_facts WHERE status = 'need_review' ORDER BY doc_id DESC LIMIT 50"
            ),
            "evidence_sql": (
                "SELECT doc_id FROM v_doc_facts WHERE status = 'need_review' ORDER BY doc_id DESC LIMIT 50"
            ),
            "keyword": "",
            "company_name": "",
        }
    return None


def _load_evidence_docs(
    db: Session,
    doc_ids: list[int],
    snippets: dict[int, str] | None = None,
) -> list[dict[str, Any]]:
    ordered = list(dict.fromkeys(int(x) for x in doc_ids if x))[:100]
    if not ordered:
        return []
    docs = (
        db.query(Document)
        .filter(Document.id.in_(ordered), Document.status.notin_([STATUS_RECYCLED, STATUS_DUPLICATE]))
        .all()
    )
    doc_map = {d.id: d for d in docs}
    if not doc_map:
        return []

    placeholders = ",".join(str(i) for i in doc_map)
    facts_rows = db.execute(
        sql_text(f"SELECT doc_id, file_name, doc_type, status, is_stamped, counterparty, contract_no, biz_date, amount FROM v_doc_facts WHERE doc_id IN ({placeholders})")
    ).mappings().all()
    facts_map = {int(r["doc_id"]): dict(r) for r in facts_rows}

    out: list[dict[str, Any]] = []
    for did in ordered:
        d = doc_map.get(did)
        if not d:
            continue
        f = facts_map.get(did, {})
        out.append({
            "id": did,
            "file_name": f.get("file_name") or d.current_filename or d.original_filename,
            "doc_type": f.get("doc_type") or d.document_type or "其他",
            "status": d.status,
            "is_stamped": bool(f.get("is_stamped", d.has_seal)),
            "counterparty": f.get("counterparty") or "",
            "contract_no": f.get("contract_no") or "",
            "biz_date": f.get("biz_date") or "",
            "amount": float(f.get("amount") or 0.0),
            "file_exists": not doc_file_missing(d),
            "snippet": (snippets or {}).get(did, ""),
        })
    return out


def _collect_ids_from_rows(rows: list[dict]) -> list[int]:
    ids: list[int] = []
    for r in rows:
        for key in ("doc_id", "id", "document_id"):
            val = r.get(key)
            if isinstance(val, int) and val > 0:
                ids.append(val)
                break
    return ids


def _company_fallback_doc_ids(db_path: Path, company_name: str) -> list[int]:
    norm = normalize_company_name(company_name)
    if not norm:
        return []
    safe_norm = norm.replace("'", "''")
    _, rows, _ = execute_readonly_sql(
        db_path,
        f"SELECT doc_id FROM v_doc_facts WHERE counterparty_norm = '{safe_norm}' ORDER BY biz_date DESC, doc_id DESC LIMIT 100",
    )
    return _collect_ids_from_rows(rows)


def _offline_fts_fallback(
    db: Session,
    query: str,
    reason: str,
    matched_company: Company | None = None,
    steps_log: list[str] | None = None,
) -> dict[str, Any]:
    q = (query or "").strip()
    ids, snippets = search_service.search_ids(db, q)
    if not ids:
        fuzzy = search_service.fuzzy_keyword_on_text(db, q, limit=50)
        ids = list(fuzzy.keys())
        snippets = fuzzy
    evidence_docs = _load_evidence_docs(db, ids, snippets)
    if matched_company is not None and evidence_docs:
        norm = matched_company.normalized_name
        scoped = [d for d in evidence_docs if normalize_company_name(d.get("counterparty", "")) == norm]
        if scoped:
            evidence_docs = scoped
    return {
        "status": "ok",
        "intent": "fts_fallback",
        "answer": (
            f"云端 AI 暂不可用（{reason}），已自动切换为本地关键词检索："
            f"共找到 {len(evidence_docs)} 份相关原件。"
        ),
        "sql": "",
        "raw_rows": [],
        "truncated": False,
        "evidence_docs": evidence_docs,
        "candidates": [],
        "degraded": True,
        "fallback_reason": reason,
        "matched_company": matched_company.standard_name if matched_company else None,
        "steps_log": steps_log or [],
    }


def run_smart_search(
    db: Session,
    query: str,
    *,
    selected_company: str | None = None,
    include_all_companies: bool = False,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    q = (query or "").strip()
    if not q:
        return {"status": "error", "answer": "请输入查询问题", "evidence_docs": [], "candidates": []}

    steps_log: list[str] = []
    entity_matcher.sync_companies_from_data(db)

    # 1. 本地实体消歧（快捷模板跳过消歧）
    template = _quick_template(q)
    matched_company: Company | None = None
    company_context = "未指定特定往来单位（按全局或用户提及的合同号/条件查询）"

    if template is None:
        steps_log.append("正在匹配公司...")
        if include_all_companies:
            company_context = "用户已确认【全部汇总】，请不要限定单一公司，可按所有匹配公司分别汇总或总计。"
        elif selected_company:
            matched_company = db.query(Company).filter(Company.standard_name == selected_company).first()
            if matched_company:
                company_context = (
                    f"已确认往来单位标准全称：{matched_company.standard_name} "
                    f"（归一化名 counterparty_norm = '{matched_company.normalized_name}'，company_id = {matched_company.id}）"
                )
            else:
                company_context = f"用户指定往来单位：{selected_company}"
        else:
            match = entity_matcher.match_companies_in_query(db, q)
            if match.status == "ambiguous" and match.candidates:
                return {
                    "status": "disambiguation",
                    "intent": "disambiguation",
                    "answer": f"「{q}」匹配到多家往来单位，请先选择要查询的公司：",
                    "candidates": [
                        {
                            "id": c.id,
                            "standard_name": c.standard_name,
                            "aliases": entity_matcher.parse_aliases(c.aliases),
                            "role": c.role,
                        }
                        for c in match.candidates
                    ],
                    "sql": "",
                    "raw_rows": [],
                    "evidence_docs": [],
                    "degraded": False,
                    "steps_log": steps_log,
                }
            if match.status == "matched" and match.company:
                matched_company = match.company
                company_context = (
                    f"已唯一匹配往来单位标准全称：{matched_company.standard_name} "
                    f"（归一化名 counterparty_norm = '{matched_company.normalized_name}'，company_id = {matched_company.id}）"
                )

    # 2. 意图路由（快捷模板直通 / 大模型生成 / 无AI降级）
    if template is not None:
        routed = template
        used_template = True
    else:
        used_template = False
        if not ai_enabled():
            return _offline_fts_fallback(db, q, "未启用或未配置 AI 模型", matched_company, steps_log)
        try:
            steps_log.append("正在理解意图并生成查询...")
            routed = smart_search_llm.route_and_generate(q, company_context)
        except (AiError, ValueError, Exception) as exc:
            logger.warning("智能查账意图路由失败，降级本地 FTS：%s", exc)
            return _offline_fts_fallback(db, q, str(exc)[:120], matched_company, steps_log)

    intent = routed["intent"]
    executed_sql = ""
    raw_rows: list[dict[str, Any]] = []
    truncated = False
    evidence_docs: list[dict[str, Any]] = []

    # 3. 本地执行（SQL 沙箱 + 1次纠错 / FTS5 检索）
    if intent == "sql_query":
        steps_log.append("正在查询本地台账...")
        db_path = _db_path()
        sql = routed.get("sql", "")
        try:
            _, raw_rows, truncated = execute_readonly_sql(db_path, sql)
            executed_sql = sql
        except SqlSandboxError as exc:
            if used_template or not ai_enabled():
                return _offline_fts_fallback(db, q, str(exc)[:120], matched_company, steps_log)
            logger.info("SQL 执行失败，触发 1 次自动纠错：%s", exc)
            try:
                repaired = smart_search_llm.repair_sql(q, company_context, sql, str(exc))
                sql2 = repaired.get("sql", "")
                _, raw_rows, truncated = execute_readonly_sql(db_path, sql2)
                executed_sql = sql2
                if repaired.get("evidence_sql"):
                    routed["evidence_sql"] = repaired["evidence_sql"]
            except Exception as exc2:  # noqa: BLE001
                logger.warning("SQL 纠错后仍失败，降级本地 FTS：%s", exc2)
                return _offline_fts_fallback(db, q, str(exc2)[:120], matched_company, steps_log)

        # 拉取关联原件 ID
        ev_ids: list[int] = []
        ev_sql = routed.get("evidence_sql", "")
        if ev_sql:
            try:
                _, ev_rows, _ = execute_readonly_sql(db_path, ev_sql, max_rows=100)
                ev_ids = _collect_ids_from_rows(ev_rows)
            except SqlSandboxError as exc:
                logger.info("evidence_sql 执行失败，尝试回退提取：%s", exc)
        if not ev_ids:
            ev_ids = _collect_ids_from_rows(raw_rows)
        if not ev_ids:
            target_company = matched_company.standard_name if matched_company else routed.get("company_name", "")
            if target_company:
                try:
                    ev_ids = _company_fallback_doc_ids(db_path, target_company)
                except SqlSandboxError:
                    ev_ids = []
        evidence_docs = _load_evidence_docs(db, ev_ids)
    else:
        steps_log.append("正在检索本地合同条款...")
        kw = routed.get("keyword") or q
        ids, snippets = search_service.search_ids(db, kw)
        if not ids:
            fuzzy = search_service.fuzzy_keyword_on_text(db, kw, limit=50)
            ids = list(fuzzy.keys())
            snippets = fuzzy
        evidence_docs = _load_evidence_docs(db, ids, snippets)
        target_company = matched_company.standard_name if matched_company else routed.get("company_name", "")
        if target_company and evidence_docs:
            norm = normalize_company_name(target_company)
            scoped = [d for d in evidence_docs if norm in normalize_company_name(d.get("counterparty", ""))]
            if scoped:
                evidence_docs = scoped
        raw_rows = [
            {
                "file_name": d["file_name"],
                "doc_type": d["doc_type"],
                "counterparty": d["counterparty"],
                "biz_date": d["biz_date"],
                "snippet": d["snippet"],
            }
            for d in evidence_docs[:20]
        ]

    # 4. 结论润色
    steps_log.append("正在整理答复...")
    answer = ""
    if ai_enabled() and not (used_template and not raw_rows):
        try:
            answer = smart_search_llm.polish_answer(
                q, company_context, intent, raw_rows, len(evidence_docs), truncated=truncated
            )
        except Exception as exc:  # noqa: BLE001
            logger.info("AI 润色失败，改用本地规则生成答复：%s", exc)
    if not answer:
        answer = _deterministic_answer(q, intent, raw_rows, evidence_docs)

    return {
        "status": "ok",
        "intent": intent,
        "answer": answer,
        "sql": executed_sql,
        "raw_rows": raw_rows,
        "truncated": truncated,
        "evidence_docs": evidence_docs,
        "candidates": [],
        "degraded": False,
        "fallback_reason": "",
        "matched_company": matched_company.standard_name if matched_company else None,
        "elapsed_ms": int((time.perf_counter() - t0) * 1000),
        "steps_log": steps_log,
    }
