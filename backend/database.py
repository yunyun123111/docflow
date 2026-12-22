"""数据库引擎/会话/初始化：WAL、外键、FTS5 全文索引、崩溃恢复。"""
from __future__ import annotations

import logging

from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import Session, sessionmaker

from backend.config import settings
from backend.models import Base, ProcessingItem, ProcessingJob, QueueControl

logger = logging.getLogger("db")

_connect_args = {"check_same_thread": False} if settings.DATABASE_URL.startswith("sqlite") else {}
engine = create_engine(settings.DATABASE_URL, connect_args=_connect_args, pool_pre_ping=True)

if settings.DATABASE_URL.startswith("sqlite"):
    @event.listens_for(engine, "connect")
    def _pragmas(conn, _rec):
        cur = conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA busy_timeout=8000")
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def get_db() -> Session:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


FTS_DDL = """
CREATE VIRTUAL TABLE IF NOT EXISTS documents_fts USING fts5(
    text_spaced, content='document_texts', content_rowid='document_id', tokenize='unicode61'
);
CREATE TRIGGER IF NOT EXISTS documents_fts_ai AFTER INSERT ON document_texts BEGIN
    INSERT INTO documents_fts(rowid, text_spaced) VALUES (new.document_id, new.text_spaced);
END;
CREATE TRIGGER IF NOT EXISTS documents_fts_ad AFTER DELETE ON document_texts BEGIN
    INSERT INTO documents_fts(documents_fts, rowid, text_spaced) VALUES ('delete', old.document_id, old.text_spaced);
END;
CREATE TRIGGER IF NOT EXISTS documents_fts_au AFTER UPDATE ON document_texts BEGIN
    INSERT INTO documents_fts(documents_fts, rowid, text_spaced) VALUES ('delete', old.document_id, old.text_spaced);
    INSERT INTO documents_fts(rowid, text_spaced) VALUES (new.document_id, new.text_spaced);
END;
"""

SMART_SEARCH_VIEWS_DDL = """
DROP VIEW IF EXISTS v_company_summary;
DROP VIEW IF EXISTS v_contract_summary;
DROP VIEW IF EXISTS v_doc_facts;

CREATE VIEW v_doc_facts AS
SELECT
    d.id AS doc_id,
    COALESCE(NULLIF(d.current_filename, ''), d.original_filename) AS file_name,
    COALESCE(NULLIF(d.current_path, ''), d.original_path) AS file_path,
    d.document_type AS doc_type,
    d.status AS status,
    COALESCE(d.has_seal, 0) AS is_stamped,
    COALESCE(
        NULLIF(MAX(CASE WHEN df.name = '对方单位' THEN df.value END), ''),
        NULLIF(b.customer, ''),
        ''
    ) AS counterparty,
    REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(TRIM(COALESCE(
        NULLIF(MAX(CASE WHEN df.name = '对方单位' THEN df.value END), ''),
        NULLIF(b.customer, ''),
        ''
    )), ' ', ''), '（', ''), '）', ''), '(', ''), ')', '') AS counterparty_norm,
    COALESCE(NULLIF(MAX(CASE WHEN df.name = '公司名称' THEN df.value END), ''), b.our_entity, '') AS our_company,
    COALESCE(
        NULLIF(MAX(CASE WHEN df.name = '合同编号' THEN df.value END), ''),
        NULLIF(bi.contract_no, ''),
        NULLIF(b.contract_key, ''),
        ''
    ) AS contract_no,
    COALESCE(MAX(CASE WHEN df.name = '日期' THEN df.value END), '') AS biz_date,
    ROUND(COALESCE(
        CASE
            WHEN REPLACE(REPLACE(REPLACE(COALESCE(MAX(CASE WHEN df.name = '金额' THEN df.value END), ''), ',', ''), '￥', ''), '¥', '') GLOB '*[0-9]*'
            THEN CAST(REPLACE(REPLACE(REPLACE(MAX(CASE WHEN df.name = '金额' THEN df.value END), ',', ''), '￥', ''), '¥', '') AS REAL)
            ELSE 0.0
        END,
        0.0
    ), 2) AS amount,
    COALESCE(MAX(CASE WHEN df.name = '单价' THEN df.value END), '') AS unit_price,
    b.id AS bundle_id,
    COALESCE(bi.role, '') AS bundle_role,
    COALESCE(b.direction, '') AS direction,
    COALESCE(b.status, '') AS bundle_status,
    d.created_at AS created_at,
    d.archived_at AS archived_at
FROM documents d
LEFT JOIN document_fields df ON df.document_id = d.id
LEFT JOIN bundle_items bi ON bi.document_id = d.id
LEFT JOIN bundles b ON b.id = bi.bundle_id
WHERE d.status NOT IN ('recycled', 'duplicate')
  AND d.duplicate_primary_id IS NULL
  AND (d.status <> 'archived' OR d.sha256 = '' OR d.sha256 IS NULL OR NOT EXISTS (
      SELECT 1 FROM documents same WHERE same.status = 'archived'
        AND same.sha256 = d.sha256 AND same.id < d.id
  ))
GROUP BY d.id;

CREATE VIEW v_contract_summary AS
SELECT
    f.contract_no AS contract_no,
    MAX(f.counterparty) AS counterparty,
    MAX(f.counterparty_norm) AS counterparty_norm,
    MAX(f.direction) AS direction,
    MAX(f.bundle_status) AS bundle_status,
    MIN(CASE WHEN f.doc_type LIKE '%合同%' OR f.doc_type LIKE '%协议%' THEN NULLIF(f.biz_date, '') END) AS sign_date,
    ROUND(COALESCE(MAX(CASE WHEN f.doc_type LIKE '%合同%' OR f.doc_type LIKE '%协议%' THEN f.amount END), 0.0), 2) AS contract_amount,
    ROUND(SUM(CASE WHEN COALESCE(NULLIF(f.bundle_role, ''), f.doc_type) IN ('出货单', '入库单', '提货单') THEN f.amount ELSE 0.0 END), 2) AS delivery_amount,
    ROUND(SUM(CASE WHEN COALESCE(NULLIF(f.bundle_role, ''), f.doc_type) = '结算单' THEN f.amount ELSE 0.0 END), 2) AS settled_amount,
    ROUND(SUM(CASE WHEN COALESCE(NULLIF(f.bundle_role, ''), f.doc_type) = '发票' THEN f.amount ELSE 0.0 END), 2) AS invoiced_amount,
    ROUND(SUM(CASE WHEN f.doc_type IN ('银行回单', '收付款凭证') THEN f.amount ELSE 0.0 END), 2) AS payment_amount,
    COUNT(*) AS doc_count
FROM v_doc_facts f
WHERE f.status = 'archived' AND f.contract_no <> ''
GROUP BY f.contract_no;

CREATE VIEW v_company_summary AS
SELECT
    c.id AS company_id,
    c.standard_name AS standard_name,
    c.aliases AS aliases,
    c.role AS role,
    COALESCE(ct.contract_count, 0) AS contract_count,
    ROUND(COALESCE(ct.total_contract_amount, 0.0), 2) AS total_contract_amount,
    ROUND(COALESCE(dl.total_delivery_amount, 0.0), 2) AS total_delivery_amount,
    ROUND(COALESCE(st.total_settled_amount, 0.0), 2) AS total_settled_amount,
    ROUND(COALESCE(iv.total_invoiced_amount, 0.0), 2) AS total_invoiced_amount,
    ROUND(COALESCE(py.total_received, 0.0), 2) AS total_received,
    ROUND(COALESCE(py.total_paid, 0.0), 2) AS total_paid,
    ROUND(COALESCE(py.total_unknown_payment, 0.0), 2) AS total_unknown_payment,
    ROUND(COALESCE(py.total_payment_amount, 0.0), 2) AS total_payment_amount,
    COALESCE(dc.archived_doc_count, 0) AS archived_doc_count,
    COALESCE(dc.need_review_count, 0) AS need_review_count,
    COALESCE(lg.ledger_contract_count, 0) AS ledger_contract_count,
    ROUND(COALESCE(lg.ledger_contract_amount, 0.0), 2) AS ledger_contract_amount,
    ROUND(COALESCE(lg.ledger_settlement_total, 0.0), 2) AS ledger_settlement_total,
    ROUND(COALESCE(lg.ledger_received_total, 0.0), 2) AS ledger_received_total
FROM companies c
LEFT JOIN (
    SELECT counterparty_norm,
           COUNT(*) AS contract_count,
           SUM(amount) AS total_contract_amount
    FROM v_doc_facts
    WHERE status = 'archived'
      AND counterparty_norm <> ''
      AND (doc_type LIKE '%合同%' OR doc_type LIKE '%协议%')
    GROUP BY counterparty_norm
) ct ON c.normalized_name = ct.counterparty_norm
LEFT JOIN (
    SELECT counterparty_norm,
           SUM(amount) AS total_delivery_amount
    FROM v_doc_facts
    WHERE status = 'archived'
      AND counterparty_norm <> ''
      AND COALESCE(NULLIF(bundle_role, ''), doc_type) IN ('出货单', '入库单', '提货单')
    GROUP BY counterparty_norm
) dl ON c.normalized_name = dl.counterparty_norm
LEFT JOIN (
    SELECT counterparty_norm,
           SUM(amount) AS total_settled_amount
    FROM v_doc_facts
    WHERE status = 'archived'
      AND counterparty_norm <> ''
      AND COALESCE(NULLIF(bundle_role, ''), doc_type) = '结算单'
    GROUP BY counterparty_norm
) st ON c.normalized_name = st.counterparty_norm
LEFT JOIN (
    SELECT counterparty_norm,
           SUM(amount) AS total_invoiced_amount
    FROM v_doc_facts
    WHERE status = 'archived'
      AND counterparty_norm <> ''
      AND COALESCE(NULLIF(bundle_role, ''), doc_type) = '发票'
    GROUP BY counterparty_norm
) iv ON c.normalized_name = iv.counterparty_norm
LEFT JOIN (
    SELECT counterparty_norm,
           SUM(CASE WHEN direction = 'sale' THEN amount ELSE 0.0 END) AS total_received,
           SUM(CASE WHEN direction = 'purchase' THEN amount ELSE 0.0 END) AS total_paid,
           SUM(CASE WHEN direction NOT IN ('sale', 'purchase') THEN amount ELSE 0.0 END) AS total_unknown_payment,
           SUM(amount) AS total_payment_amount
    FROM v_doc_facts
    WHERE status = 'archived'
      AND counterparty_norm <> ''
      AND doc_type IN ('银行回单', '收付款凭证')
    GROUP BY counterparty_norm
) py ON c.normalized_name = py.counterparty_norm
LEFT JOIN (
    SELECT counterparty_norm,
           SUM(CASE WHEN status = 'archived' THEN 1 ELSE 0 END) AS archived_doc_count,
           SUM(CASE WHEN status = 'need_review' THEN 1 ELSE 0 END) AS need_review_count
    FROM v_doc_facts
    WHERE counterparty_norm <> ''
    GROUP BY counterparty_norm
) dc ON c.normalized_name = dc.counterparty_norm
LEFT JOIN (
    SELECT REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(TRIM(COALESCE(customer, '')), ' ', ''), '（', ''), '）', ''), '(', ''), ')', '') AS customer_norm,
           COUNT(*) AS ledger_contract_count,
           SUM(COALESCE(amount, 0.0)) AS ledger_contract_amount,
           SUM(COALESCE(settlement_total, 0.0)) AS ledger_settlement_total,
           SUM(COALESCE(received_total, 0.0)) AS ledger_received_total
    FROM ledger_rows
    WHERE ledger_id = COALESCE((SELECT id FROM ledgers WHERE is_current = 1 ORDER BY id DESC LIMIT 1),
                               (SELECT MAX(id) FROM ledgers))
      AND TRIM(COALESCE(customer, '')) <> ''
    GROUP BY customer_norm
) lg ON c.normalized_name = lg.customer_norm;
"""


# create_all 只建新表、不会给已存在的表加列；用户库已在用，所以加列必须显式补。
# 只加不删，逐列 try/except，失败也只记日志——绝不因为一次补列失败而让程序起不来。
ADDED_COLUMNS: list[tuple[str, str, str]] = [
    ("processing_jobs", "priority", "INTEGER NOT NULL DEFAULT 20"),
    ("processing_jobs", "settings_snapshot", "JSON"),
    ("documents", "duplicate_primary_id", "INTEGER"),
    ("documents", "duplicate_kind", "VARCHAR(16) NOT NULL DEFAULT ''"),
    ("documents", "duplicate_previous_status", "VARCHAR(20) NOT NULL DEFAULT ''"),
    ("recon_runs", "source", "VARCHAR(12) NOT NULL DEFAULT 'ledger'"),
    ("recon_runs", "as_of", "VARCHAR(10) NOT NULL DEFAULT ''"),
    ("recon_runs", "changes", "JSON"),
    ("recycle_items", "prev_status", "VARCHAR(20) NOT NULL DEFAULT ''"),
    # 格式样本从「只有精确指纹」升级成「版式记忆」：多存三层特征，老样本先留空，
    # 由 /api/memory/samples/backfill 重新解析补上（解析要走 OCR，不该拖慢启动）。
    ("document_samples", "labels", "TEXT NOT NULL DEFAULT '{}'"),
    ("document_samples", "grams", "TEXT NOT NULL DEFAULT '{}'"),
    ("document_samples", "anchors", "TEXT NOT NULL DEFAULT '[]'"),
    ("document_samples", "enabled", "BOOLEAN NOT NULL DEFAULT 1"),
    ("document_samples", "usage_count", "INTEGER NOT NULL DEFAULT 0"),
    ("document_samples", "note", "VARCHAR(500) NOT NULL DEFAULT ''"),
    # 字段取数出处：老记录留空，重新识别后才有；界面据此显示「这个值从哪来」
    ("document_fields", "evidence", "TEXT NOT NULL DEFAULT '{}'"),
    # 解析/OCR 告警：老记录留空，重新识别后才有
    ("documents", "parse_warnings", "TEXT NOT NULL DEFAULT '[]'"),
    # 业务包/合同账期（天）：空表示沿用台账或系统默认账期
    ("bundles", "term_days", "INTEGER"),
    ("ledgers", "is_current", "BOOLEAN NOT NULL DEFAULT 1"),
    # 台账数据源管理：启停 / 手工列映射 / 内容哈希判重 / 原名 / 更新时间
    ("ledgers", "enabled", "BOOLEAN NOT NULL DEFAULT 1"),
    ("ledgers", "column_map", "JSON"),
    ("ledgers", "file_hash", "VARCHAR(64) NOT NULL DEFAULT ''"),
    ("ledgers", "original_filename", "VARCHAR(255) NOT NULL DEFAULT ''"),
    ("ledgers", "updated_at", "DATETIME"),
    ("ledger_rows", "business_line", "VARCHAR(200) NOT NULL DEFAULT ''"),
    ("ledger_rows", "features", "JSON"),
    ("bundles", "business_line", "VARCHAR(200) NOT NULL DEFAULT ''"),
    ("bundles", "business_line_ledger_id", "INTEGER"),
    ("bundle_items", "match_method", "VARCHAR(32) NOT NULL DEFAULT ''"),
    ("bundle_items", "match_score", "FLOAT"),
    ("bundle_items", "matched_features", "JSON"),
    ("bundle_items", "match_evidence", "JSON"),
    # 文件名规则从「只会清洗」扩成「清洗 + 直达分类」共用一张表
    ("filename_rules", "kind", "VARCHAR(12) NOT NULL DEFAULT 'clean'"),
    ("filename_rules", "category_id", "INTEGER"),
    ("filename_rules", "document_type", "VARCHAR(120) NOT NULL DEFAULT ''"),
    ("filename_rules", "confidence", "FLOAT"),
]


def _ensure_columns() -> None:
    from sqlalchemy import inspect as sa_inspect

    insp = sa_inspect(engine)
    raw = engine.raw_connection()
    try:
        for table, column, ddl in ADDED_COLUMNS:
            try:
                if not insp.has_table(table) or column in {c["name"] for c in insp.get_columns(table)}:
                    continue
                # raw_connection 是 DBAPI 层的连接，只吃字符串 SQL：传 TextClause 会抛
                # "argument 1 must be str"，于是老库的列永远补不上，读它的接口直接 500。
                cur = raw.cursor()
                try:
                    cur.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
                finally:
                    cur.close()
                raw.commit()
                logger.warning("已为 %s 补列 %s", table, column)
            except Exception as exc:  # noqa: BLE001
                logger.error("补列失败 %s.%s：%s", table, column, exc)
    finally:
        raw.close()


def _ensure_indexes() -> None:
    """给已经存在的表补新增索引：create_all 只建新表，不会动旧表。"""
    for table in Base.metadata.sorted_tables:
        for ix in table.indexes:
            try:
                ix.create(bind=engine, checkfirst=True)
            except Exception as exc:  # noqa: BLE001
                logger.error("建索引失败 %s：%s", ix.name, exc)


def _heal_bundles() -> None:
    """历史竞态把一个合同号劈成过多个包，先并掉，否则唯一索引建不上。"""
    from backend.services.bundles import repair_duplicate_bundles

    try:
        with SessionLocal() as db:
            n = repair_duplicate_bundles(db)
        if n:
            logger.warning("已合并 %d 个重复业务包", n)
    except Exception as exc:  # noqa: BLE001
        logger.error("重复业务包自愈失败：%s", exc)


def init_db() -> None:
    """建表 + 补列 + 自愈 + 索引 + FTS + 默认数据 + 崩溃恢复。"""
    settings.ensure_dirs()
    Base.metadata.create_all(bind=engine)
    _ensure_columns()
    _heal_bundles()
    _ensure_indexes()
    raw = engine.raw_connection()
    try:
        raw.executescript(FTS_DDL)   # 触发器含 BEGIN/END，必须整段执行
        raw.executescript(SMART_SEARCH_VIEWS_DDL)
        raw.commit()
    finally:
        raw.close()
    from backend.services.defaults import seed_defaults, seed_missing
    with SessionLocal() as db:
        if not db.get(QueueControl, 1):
            db.add(QueueControl(id=1, maintenance_hold=False))
        seed_defaults(db)
        seed_missing(db)   # 老库也要拿到新增的分类/规则/必备单据清单
        # 旧版本只保存了任务汇总，没有文件清单，无法续跑；新版本把领取中的项目退回队列。
        db.execute(text("UPDATE processing_items SET status='queued', claimed_at=NULL "
                        "WHERE status='processing'"))
        legacy = db.execute(text("UPDATE processing_jobs SET status='interrupted', "
                                "message='旧版本任务无持久文件清单，请重新提交', ended_at=CURRENT_TIMESTAMP "
                                "WHERE status='running' AND NOT EXISTS "
                                "(SELECT 1 FROM processing_items i WHERE i.job_id=processing_jobs.id)"))
        db.execute(text("UPDATE documents SET status='pending' WHERE status='processing'"))
        db.execute(text("UPDATE queue_control SET maintenance_hold=0 WHERE id=1"))
        if legacy.rowcount:
            logger.warning("已标记 %s 个无法续跑的旧版整理任务", legacy.rowcount)
        db.commit()
