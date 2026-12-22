"""Pydantic 请求模型（响应统一返回结构化 dict，形状见各端点注释）。"""
from __future__ import annotations

from pydantic import BaseModel, Field


class LoginRequest(BaseModel):
    password: str


class RenameRequest(BaseModel):
    filename: str


class DocumentPatchRequest(BaseModel):
    document_type: str | None = None
    title: str | None = None
    suggested_category_id: int | None = None
    fields: dict[str, str] | None = None
    filename: str | None = None


class ReviewApproveRequest(BaseModel):
    category_id: int | None = None
    document_type: str | None = None
    filename: str | None = None
    save_as_sample: bool = False
    rename_template_id: int | None = None


class SamplePatchRequest(BaseModel):
    document_type: str | None = None
    category_id: int | None = None
    enabled: bool | None = None
    note: str | None = None


class TemplatePatchRequest(BaseModel):
    category_id: int | None = None
    require_fields: list[str] | None = None
    enabled: bool | None = None
    note: str | None = None


class NamingPatternPatchRequest(BaseModel):
    pattern: str | None = None
    document_type: str | None = None
    enabled: bool | None = None
    note: str | None = None


class BatchIds(BaseModel):
    ids: list[int]


class RecycleBatchRequest(BaseModel):
    item_ids: list[int]


class RecycleBatchPurgeRequest(BaseModel):
    item_ids: list[int]
    confirm: bool = False


class BatchApproveRequest(BaseModel):
    ids: list[int]
    category_id: int | None = None


class ClusterConfirmRequest(BaseModel):
    fingerprint: str
    category_id: int | None = None
    document_type: str | None = None
    base_filename: str | None = None
    ids: list[int] | None = None


class BatchDeleteRequest(BaseModel):
    ids: list[int]
    reason: str = "批量删除"


class ExportZipRequest(BaseModel):
    ids: list[int]
    zip_name: str = "导出文档"


class RelocateRequest(BaseModel):
    search_roots: list[str] | None = None
    by_hash: bool = False
    dry_run: bool = False


class LedgerConfigRequest(BaseModel):
    enabled: bool | None = None
    name: str | None = None
    sheet_map: dict | None = None
    column_map: dict | None = None


class LedgerMatchTestRequest(BaseModel):
    contract_no: str = ""
    customer: str = ""
    amount: float | None = None
    features: dict | None = None


class UrgeRequest(BaseModel):
    contract_no: str
    role: str = ""
    note: str = ""


class ProcessRequest(BaseModel):
    source_dir: str | None = None
    recursive: bool = True


class DryRunConfirmItem(BaseModel):
    source_path: str
    source_sha256: str
    source_size: int = 0
    action: str = "archive"          # archive | need_review | duplicate
    document_type: str = ""
    category_id: int | None = None
    filename: str = ""               # 用户可改建议名
    duplicate_reason: str = ""
    target_path: str = ""
    transfer_mode: str = ""


class DryRunConfirmRequest(BaseModel):
    source_dir: str | None = None
    items: list[DryRunConfirmItem]


class CategoryIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    parent_id: int | None = None
    color: str = ""


class KeywordsIn(BaseModel):
    keywords: list[str]


class RuleIn(BaseModel):
    name: str
    pattern: str
    match_type: str = "keyword"
    field: str = "any"
    category_id: int | None = None
    document_type: str = ""
    confidence: float = 0.9
    priority: int = 100
    enabled: bool = True


class FilenameRuleIn(BaseModel):
    name: str
    kind: str = "clean"            # clean=清洗文件名 | direct=文件名直达分类（跳过 OCR/AI）
    regex: str
    replacement: str = ""
    category_id: int | None = None
    document_type: str = ""
    confidence: float | None = None
    priority: int = 100
    enabled: bool = True


class RenameTemplateIn(BaseModel):
    name: str
    pattern: str
    document_type: str = ""
    is_default: bool = False


class SimulateRequest(BaseModel):
    filename: str = ""
    text: str = ""


class HistorySimulateRequest(BaseModel):
    limit: int = 200
    statuses: list[str] | None = None


class SettingsIn(BaseModel):
    document_root: str | None = None
    inbox_root: str | None = None
    archive_template: str | None = None
    rename_template: str | None = None
    auto_archive_threshold: float | None = None
    review_threshold: float | None = None
    w_rule: float | None = None
    w_field: float | None = None
    w_keyword: float | None = None
    w_ai: float | None = None
    allow_overwrite: bool | None = None
    keep_original_files: bool | None = None
    recycle_retention_days: int | None = None
    max_workers: int | None = None
    queue_worker_processes: int | None = Field(default=None, ge=1, le=4)
    max_upload_mb: int | None = None
    ocr_enabled: bool | None = None
    ocr_max_pages: int | None = None
    ai_enabled: bool | None = None
    ai_base_url: str | None = None
    ai_api_key: str | None = None
    ai_model: str | None = None
    ai_timeout: int | None = None
    ai_disable_thinking: bool | None = None
    access_password: str | None = None
    host: str | None = None
    watch_enabled: bool | None = None
    watch_dirs: list[str] | None = None
    watch_interval: int | None = None
    seal_detect_enabled: bool | None = None
    our_company: str | None = None
    recon_payment_tolerance_pct: float | None = None
    email_enabled: bool | None = None
    email_imap_host: str | None = None
    email_imap_port: int | None = None
    email_ssl: bool | None = None
    bundle_merge_suggest_enabled: bool | None = None
    bundle_merge_amount_tolerance: float | None = None
    bundle_merge_date_window_days: int | None = None
    email_user: str | None = None
    email_password: str | None = None
    email_poll_interval: int | None = None
    email_sender_whitelist: str | None = None
    email_subject_prefix: str | None = None
    recon_enabled: bool | None = None
    recon_interval_minutes: int | None = None
    auto_backup_enabled: bool | None = None
    auto_backup_keep: int | None = None
    update_check_enabled: bool | None = None
    update_check_url: str | None = None


class UpdateIgnoreRequest(BaseModel):
    version: str = ""


class BackupCreateRequest(BaseModel):
    include_documents: bool = False


class BackupInspectRequest(BaseModel):
    include_documents: bool = True
    target_roots: dict[str, str] | None = None


class BackupRestoreRequest(BaseModel):
    include_documents: bool = True
    target_roots: dict[str, str] | None = None
    conflict_mode: str = "overwrite"  # overwrite | skip


class LedgerCreateRequest(BaseModel):
    name: str
    sheet_map: dict[str, str] | None = None


class ReconRunRequest(BaseModel):
    ledger_id: int | None = None
    source: str = "auto"          # auto | ledger | archive
    as_of: str | None = None      # 对账截止日 YYYY-MM-DD；空=今天


class BundleCreateRequest(BaseModel):
    name: str = ""
    note: str = ""


class BundlePatchRequest(BaseModel):
    name: str | None = None
    note: str | None = None
    status: str | None = None
    term_days: int | None = None


class BundleItemsRequest(BaseModel):
    document_ids: list[int]
    role: str | None = None


class BundleItemPatchRequest(BaseModel):
    role: str


class BundleMergeRequest(BaseModel):
    target_id: int
    note: str = ""


class DocRequirementIn(BaseModel):
    contract_role: str
    required_role: str
    min_count: int = 1
    amount_check: bool = True
    enabled: bool = True


class ResolveRequest(BaseModel):
    note: str = ""


class MatchConfirmRequest(BaseModel):
    bundle_id: int | None = None
    document_ids: list[int] = []
    archive_contract_no: str = ""
    note: str = ""


class SmartSearchQueryRequest(BaseModel):
    query: str = Field(min_length=1, max_length=500)
    selected_company: str | None = None
    include_all_companies: bool = False


class CompanyIn(BaseModel):
    standard_name: str = Field(min_length=1, max_length=200)
    aliases: str = ""
    role: str = "双边"


class CompanyPatchRequest(BaseModel):
    standard_name: str | None = None
    aliases: str | None = None
    role: str | None = None


class FieldDefinitionIn(BaseModel):
    document_type: str = ""
    name: str = Field(min_length=1, max_length=80)
    aliases: list[str] = Field(default_factory=list)
    field_type: str = "text"
    unit: str = ""
    required_when: str = "none"
    extract_mode: str = "label"
    extract_pattern: str = ""
    validation_rule: dict = Field(default_factory=dict)
    sort_order: int = 100
    enabled: bool = True


class RuleEvaluateRequest(BaseModel):
    candidate_rule: RuleIn | None = None
    rule_id: int | None = None
    action: str = "test"
    doc_ids: list[int] | None = None
    document_type: str = ""
    limit: int = 200


class RuleApplyRequest(BaseModel):
    candidate_rule: RuleIn | None = None
    rule_id: int | None = None
    action: str = "apply"
    label: str = ""
    eval_summary: dict | None = None


class SnapshotCreateRequest(BaseModel):
    label: str = "手动配置快照"


class TodoRecheckRequest(BaseModel):
    todo_key: str = ""
    todo_keys: list[str] | None = None
    as_of: str = ""


class TodoCloseRequest(BaseModel):
    todo_key: str
    note: str = ""
    as_of: str = ""


class TodoReopenRequest(BaseModel):
    todo_key: str


class ContractTermPatchRequest(BaseModel):
    term_days: int = Field(ge=0, le=3650)
