"""智能查账大模型路由、SQL 生成/纠错与业务结论润色。"""
from __future__ import annotations

import json
import re
from datetime import date

from backend.services.ai import AiError, _chat

_JSON_RE = re.compile(r"\{.*\}", re.S)

SCHEMA_DESCRIPTION = """【本地 SQLite 数据库只读视图与表结构】
1. v_company_summary(company_id, standard_name, aliases, role, contract_count, total_contract_amount, total_delivery_amount, total_settled_amount, total_invoiced_amount, total_received, total_paid, total_unknown_payment, total_payment_amount, archived_doc_count, need_review_count, ledger_contract_count, ledger_contract_amount, ledger_settlement_total, ledger_received_total)
   -- 优先使用此视图查往来单位汇总账：金额单位均为元，已分别按公司聚合，避免多表 JOIN 翻倍。
   -- 注意：total_received 统计销售(sale)方向回单，total_paid 统计采购(purchase)方向回单，total_unknown_payment 统计方向未知回单，total_payment_amount 统计全部银行回单/收付款凭证总额。
2. v_contract_summary(contract_no, counterparty, counterparty_norm, direction, bundle_status, sign_date, contract_amount, delivery_amount, settled_amount, invoiced_amount, payment_amount, doc_count)
   -- 合同额(contract_amount)、履约额(delivery_amount：出货/入库/提货)、结算额(settled_amount：结算单)、开票额(invoiced_amount：发票)、收付额(payment_amount)分别统计。收款仅计 sale，付款仅计 purchase。按合同编号聚合的合同台账摘要（bundle_status: 'open' 执行中 / 'settled' 已结清）。
3. v_doc_facts(doc_id, file_name, file_path, doc_type, status, is_stamped, counterparty, counterparty_norm, our_company, contract_no, biz_date, amount, unit_price, bundle_id, bundle_role, direction, bundle_status, created_at, archived_at)
   -- 单据明细视图（已排除回收站和重复件）：
   -- doc_type 常见值：'合同','采购合同','销售合同','框架合同','补充协议','结算单','发票','银行回单','收付款凭证','出货单','入库单','提货单','订单','报价单','其他'
   -- status 常见值：'archived'（已归档，默认只查已归档）, 'need_review'（待审核）
   -- biz_date 为 'YYYY-MM-DD' 字符串；is_stamped: 1 已盖章 / 0 未盖章；amount 为元（REAL）。
4. companies(id, standard_name, normalized_name, aliases, role)
5. ledger_rows(id, ledger_id, contract_no, customer, our_entity, direction, amount, sign_date, settlement_total, received_total)"""

ROUTER_SYSTEM_PROMPT = f"""你是一个精准的企业财务与文档台账 SQLite 查询助手。请根据用户问题和下方数据库结构，返回严格的 JSON 格式结果（不要输出多余解释文本）。

{SCHEMA_DESCRIPTION}

【路由与 SQL 规则】
1. 涉及数量、金额、汇总、日期筛选、盖章、收付款/发票/结算/合同清单或状态查询时，intent 设为 "sql_query"，生成只读的 SQLite SELECT（或 WITH ... SELECT）语句。
2. 涉及查询合同或单据正文的非结构化条款细节（如违约金、交货期、质量标准、付款方式、违约责任、运费承担等），intent 设为 "fts_search"，提取简短精准的中文关键词 keyword（如 "违约金"）和相关公司名 company_name。
3. 严禁生成任何 INSERT/UPDATE/DELETE/DROP/ALTER/ATTACH/PRAGMA 语句。
4. 若 intent 为 "sql_query"，必须同时提供 "evidence_sql"，用于查出本次回答所依据的原始文档 ID 列表（仅返回一列 `SELECT DISTINCT doc_id FROM v_doc_facts WHERE ... LIMIT 100`），以便前端展示原件溯源列表。
5. 金额展示可用 ROUND(val, 2)；涉及明细查询默认加上 `status = 'archived'`（除非用户明确询问待审核单据）。

【输出 JSON 格式】
{{
  "intent": "sql_query",
  "sql": "SELECT ...",
  "evidence_sql": "SELECT DISTINCT doc_id FROM v_doc_facts WHERE ... LIMIT 100",
  "keyword": "",
  "company_name": ""
}}"""


def _extract_json(raw: str) -> dict:
    m = _JSON_RE.search((raw or "").strip())
    if not m:
        raise ValueError("大模型返回内容未包含有效 JSON")
    data = json.loads(m.group(0))
    if not isinstance(data, dict):
        raise ValueError("大模型返回 JSON 不是对象")
    return data


def route_and_generate(query: str, company_context: str) -> dict:
    """步骤 3：调用大模型做意图路由，并生成只读 SQL + 溯源 SQL 或 FTS 关键词。"""
    today = date.today().isoformat()
    prompt = (
        f"当前日期：{today}\n"
        f"实体上下文：{company_context}\n"
        f"用户问题：{query}\n"
        f"请输出 JSON："
    )
    raw = _chat(prompt, max_tokens=800, system=ROUTER_SYSTEM_PROMPT)
    data = _extract_json(raw)
    intent = str(data.get("intent") or "").strip()
    if intent not in ("sql_query", "fts_search"):
        intent = "sql_query" if data.get("sql") else "fts_search"
    return {
        "intent": intent,
        "sql": str(data.get("sql") or "").strip(),
        "evidence_sql": str(data.get("evidence_sql") or "").strip(),
        "keyword": str(data.get("keyword") or "").strip(),
        "company_name": str(data.get("company_name") or "").strip(),
    }


def repair_sql(query: str, company_context: str, bad_sql: str, error_msg: str) -> dict:
    """SQL 执行报错后的 1 次自动纠错重试。"""
    prompt = (
        f"实体上下文：{company_context}\n"
        f"用户问题：{query}\n"
        f"上次生成的 SQL：{bad_sql}\n"
        f"SQLite 报错信息：{error_msg}\n"
        f"请修复该 SQL（仅允许只读 SELECT/WITH），按同样 JSON 格式返回（含 intent、sql、evidence_sql、keyword、company_name）："
    )
    raw = _chat(prompt, max_tokens=800, system=ROUTER_SYSTEM_PROMPT)
    data = _extract_json(raw)
    return {
        "intent": "sql_query",
        "sql": str(data.get("sql") or "").strip(),
        "evidence_sql": str(data.get("evidence_sql") or "").strip(),
        "keyword": str(data.get("keyword") or "").strip(),
        "company_name": str(data.get("company_name") or "").strip(),
    }


POLISH_SYSTEM_PROMPT = """你是企业财务与文档台账查账助手。请严格根据本地 SQLite 查出的精确 JSON 数据，用简明、自然的中文回答用户问题。
规则：
1. 绝对不要自行做加减乘除或编造数据中不存在的金额、数量、日期和公司名。
2. 关键数字（如金额保留两位小数并加“元”或“¥”）、合同数、日期请直接清晰列出。
3. 若查询结果为空或全为 0，明确告知“未查询到符合条件的已归档记录”，不要猜测原因或虚构记录。
4. 尽量控制在 2~5 句话内，重点突出，方便直接复制发给同事。"""


def polish_answer(
    query: str,
    company_context: str,
    intent: str,
    rows: list[dict],
    evidence_count: int,
    truncated: bool = False,
) -> str:
    """步骤 5：将本地算出的精确 JSON 发回大模型润色为中文业务结论。"""
    payload = {
        "intent": intent,
        "row_count": len(rows),
        "truncated": truncated,
        "evidence_doc_count": evidence_count,
        "rows": rows[:40],
    }
    prompt = (
        f"用户问题：{query}\n"
        f"实体上下文：{company_context}\n"
        f"本地精确查询结果 JSON：\n{json.dumps(payload, ensure_ascii=False, default=str)}\n"
        f"请生成简明中文业务答复："
    )
    reply = _chat(prompt, max_tokens=500, system=POLISH_SYSTEM_PROMPT)
    return (reply or "").strip()


__all__ = ["AiError", "polish_answer", "repair_sql", "route_and_generate"]
