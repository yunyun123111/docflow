"""只读 SQLite 查询沙箱：URI mode=ro + PRAGMA query_only + authorizer 白名单 + 步数限制。"""
from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from typing import Any

ALLOWED_TABLES = frozenset({
    "v_doc_facts",
    "v_contract_summary",
    "v_company_summary",
    "companies",
    "bundles",
    "bundle_items",
    "ledgers",
    "ledger_rows",
    "documents",
    "document_fields",
    "document_texts",
    "categories",
})

_FORBIDDEN_KEYWORDS = re.compile(
    r"\b(?:INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|REPLACE|ATTACH|DETACH|PRAGMA|VACUUM|REINDEX|ANALYZE|LOAD_EXTENSION)\b",
    re.I,
)
_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", re.S)
_LINE_COMMENT_RE = re.compile(r"--[^\n]*")
_STR_LITERAL_RE = re.compile(r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"")

_ALLOWED_ACTIONS = frozenset({
    sqlite3.SQLITE_SELECT,
    sqlite3.SQLITE_READ,
    sqlite3.SQLITE_FUNCTION,
})
_BLOCKED_FUNCTIONS = frozenset({"load_extension", "fts5_source_id"})


class SqlSandboxError(ValueError):
    """SQL 未通过只读校验或执行失败。"""


def _strip_literals_and_comments(sql: str) -> str:
    s = _BLOCK_COMMENT_RE.sub(" ", sql)
    s = _LINE_COMMENT_RE.sub(" ", s)
    return _STR_LITERAL_RE.sub(" '' ", s)


def validate_readonly_sql(sql: str) -> str:
    raw = (sql or "").strip()
    if not raw:
        raise SqlSandboxError("SQL 不能为空")
    if raw.endswith(";"):
        raw = raw[:-1].strip()
    stripped = _strip_literals_and_comments(raw).strip()
    if not stripped:
        raise SqlSandboxError("SQL 无有效语句")
    if ";" in stripped:
        raise SqlSandboxError("禁止执行多条 SQL 语句")
    upper = stripped.upper()
    if not (upper.startswith("SELECT") or upper.startswith("WITH")):
        raise SqlSandboxError("只允许 SELECT 或 WITH 只读查询")
    m = _FORBIDDEN_KEYWORDS.search(stripped)
    if m:
        raise SqlSandboxError(f"检测到禁止的关键字：{m.group(0).upper()}")
    return raw


def _make_authorizer():
    def _auth(action: int, arg1: str | None, arg2: str | None, _db: str | None, _trig: str | None) -> int:
        if action == sqlite3.SQLITE_SELECT:
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_FUNCTION:
            if (arg2 or "").lower() in _BLOCKED_FUNCTIONS:
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_READ:
            # 视图展开或内部表达式偶发空表名，其余一律按白名单放行
            if not arg1 or arg1.lower() in ALLOWED_TABLES:
                return sqlite3.SQLITE_OK
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_DENY

    return _auth


def execute_readonly_sql(
    db_path: str | Path,
    sql: str,
    *,
    max_rows: int = 200,
    max_steps: int = 600_000,
) -> tuple[list[str], list[dict[str, Any]], bool]:
    """在严格只读沙箱中执行 SQL，返回 (columns, rows, truncated)。"""
    clean_sql = validate_readonly_sql(sql)
    path = Path(db_path).resolve()
    if not path.is_file():
        raise SqlSandboxError(f"数据库文件不存在：{path}")

    uri = f"file:{path.as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0, check_same_thread=False)
    try:
        conn.execute("PRAGMA query_only = ON")
        conn.set_authorizer(_make_authorizer())
        steps = 0

        def _progress() -> int:
            nonlocal steps
            steps += 10_000
            return 1 if steps > max_steps else 0

        conn.set_progress_handler(_progress, 10_000)
        cur = conn.cursor()
        try:
            cur.execute(clean_sql)
            cols = [d[0] for d in (cur.description or [])]
            fetched = cur.fetchmany(max_rows + 1)
            truncated = len(fetched) > max_rows
            rows_raw = fetched[:max_rows]
            rows = [dict(zip(cols, r)) for r in rows_raw]
            return cols, rows, truncated
        finally:
            cur.close()
    except sqlite3.Error as exc:
        raise SqlSandboxError(f"SQL 执行错误：{exc}") from exc
    finally:
        conn.close()
