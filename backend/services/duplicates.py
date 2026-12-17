"""重复件与版本关联。扫描只读，人工选择主件后保留全部原件，可撤回处理。"""
from __future__ import annotations

import json
import re
from collections import defaultdict
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path

from sqlalchemy.orm import Session

from backend.models import (
    Bundle, BundleItem, Document, DocumentText, OperationLog,
    STATUS_ARCHIVED, STATUS_DUPLICATE, STATUS_NEED_REVIEW, STATUS_PROCESSING, STATUS_RECYCLED,
)
from backend.services.archive import log_operation, sha256_file
from backend.services.recycle import find_file


class DuplicateError(ValueError):
    pass


def business_documents(docs: list[Document]) -> list[Document]:
    """同一摘要的已归档原件只贡献一次业务金额，兼容历史重复归档。"""
    seen: set[str] = set()
    result = []
    for doc in sorted(docs, key=lambda d: d.id):
        if doc.status in (STATUS_RECYCLED, STATUS_DUPLICATE) or doc.duplicate_primary_id:
            continue
        if doc.status == STATUS_ARCHIVED and doc.sha256:
            if doc.sha256 in seen:
                continue
            seen.add(doc.sha256)
        result.append(doc)
    return result


def _brief(doc: Document, digest: str = "") -> dict:
    path = find_file(doc)
    return {
        "id": doc.id, "filename": doc.current_filename or doc.original_filename,
        "path": str(path) if path else doc.current_path or doc.original_path,
        "status": doc.status, "document_type": doc.document_type, "has_seal": doc.has_seal,
        "sha256": digest or doc.sha256, "file_exists": path is not None,
        "primary_id": doc.duplicate_primary_id, "relation_kind": doc.duplicate_kind,
        "previous_status": doc.duplicate_previous_status,
        "fields": {f.name: f.value for f in doc.fields},
    }


def _normalized_text(body: str) -> str:
    return re.sub(r"\W+", "", body).lower()[:20000]


def scan(db: Session) -> dict:
    docs = db.query(Document).filter(Document.status.notin_((STATUS_RECYCLED, STATUS_PROCESSING))).order_by(Document.id).all()
    hashes: dict[str, list[Document]] = defaultdict(list)
    briefs: dict[int, dict] = {}
    unreadable = []
    for doc in docs:
        path = find_file(doc)
        try:
            if path is None:
                raise OSError("文件缺失")
            digest = sha256_file(path)
            hashes[digest].append(doc)
            briefs[doc.id] = _brief(doc, digest)
        except OSError as exc:
            unreadable.append({"id": doc.id, "filename": doc.current_filename or doc.original_filename, "reason": str(exc)})

    exact = []
    for digest, group in hashes.items():
        if len(group) < 2:
            continue
        primary = next((d for d in group if any(x.duplicate_primary_id == d.id for x in group)), None)
        primary = primary or min(group, key=lambda d: (d.status != STATUS_ARCHIVED, d.id))
        exact.append({"sha256": digest, "primary_id": primary.id, "items": [briefs[d.id] for d in group]})

    texts = {t.document_id: _normalized_text(t.text) for t in db.query(DocumentText).all()}
    buckets: dict[tuple, list[Document]] = defaultdict(list)
    for doc in docs:
        if doc.id not in briefs:
            continue
        fields = briefs[doc.id]["fields"]
        contract = re.sub(r"\W+", "", fields.get("合同编号", "")).lower()
        if contract:
            buckets[("contract", contract, doc.document_type)].append(doc)
        stem = re.sub(r"(草稿|盖章|扫描|修订|定稿|终稿|副本|复印件|版本|draft|signed|final|scan|v\d+)|[\W_]+", "",
                      Path(doc.current_filename or doc.original_filename).stem, flags=re.I)
        if len(stem) >= 3:
            buckets[("name", stem)].append(doc)
        body = texts.get(doc.id, "")
        if len(body) >= 40:
            buckets[("text", body[:16], doc.document_type)].append(doc)

    suggestions = []
    seen_pairs: set[tuple[int, int]] = set()
    comparisons = 0
    truncated = False
    for key, group in buckets.items():
        for i, left in enumerate(group):
            for right in group[i + 1:]:
                pair = (left.id, right.id)
                if pair in seen_pairs:
                    continue
                seen_pairs.add(pair)
                comparisons += 1
                if comparisons > 20000 or len(suggestions) >= 100:
                    truncated = True
                    break
                a, b = briefs[left.id], briefs[right.id]
                if a["sha256"] == b["sha256"] or left.duplicate_primary_id == right.id or right.duplicate_primary_id == left.id:
                    continue
                if left.duplicate_primary_id and left.duplicate_primary_id == right.duplicate_primary_id:
                    continue
                ta, tb = texts.get(left.id, ""), texts.get(right.id, "")
                score = 0.0
                if min(len(ta), len(tb)) >= 40:
                    matcher = SequenceMatcher(None, ta, tb, autojunk=False)
                    if matcher.quick_ratio() >= 0.86:
                        score = matcher.ratio()
                if key[0] == "text" and score < 0.86:
                    continue
                kind = "similar" if score >= 0.86 else "version"
                reason = f"正文相似度 {score:.0%}" if kind == "similar" else ("合同编号和单据类型相同" if key[0] == "contract" else "文件名去除版本标记后相同")
                suggestions.append({"kind": kind, "score": round(score, 4), "reason": reason,
                                    "items": [a, b]})
            if truncated:
                break
        if truncated:
            break

    by_primary: dict[int, list[dict]] = defaultdict(list)
    for doc in docs:
        if doc.duplicate_primary_id:
            by_primary[doc.duplicate_primary_id].append(briefs.get(doc.id) or _brief(doc))
    # 新版本可加入已有副本组，确认清单需包含组内全部原件。
    for suggestion in suggestions:
        expanded = {item["id"]: item for item in suggestion["items"]}
        for item in list(expanded.values()):
            root_id = item["primary_id"] or item["id"]
            root = db.get(Document, root_id)
            if root:
                expanded[root_id] = briefs.get(root_id) or _brief(root)
            for child in by_primary.get(root_id, []):
                expanded[child["id"]] = child
        suggestion["items"] = list(expanded.values())
    linked = []
    for primary_id, children in by_primary.items():
        primary = db.get(Document, primary_id)
        if primary:
            linked.append({"primary_id": primary_id, "items": [briefs.get(primary_id) or _brief(primary), *children]})
    history = db.query(OperationLog).filter(OperationLog.op == "duplicate_primary").order_by(OperationLog.id.desc()).limit(30).all()
    return {
        "exact": exact, "suggestions": suggestions, "linked": linked, "unreadable": unreadable,
        "suggestions_truncated": truncated, "scanned": len(docs),
        "history": [{"id": op.id, "created_at": op.created_at.isoformat(), "undone": op.undone_at is not None,
                     "primary_id": op.document_id} for op in history],
    }


_STATE_FIELDS = ("status", "duplicate_primary_id", "duplicate_kind", "duplicate_previous_status", "sha256", "error")


def _state(doc: Document) -> dict:
    return {name: getattr(doc, name) for name in _STATE_FIELDS}


def choose_primary(db: Session, primary_id: int, expected: dict[int, str], kind: str) -> dict:
    if kind not in ("exact", "version") or len(expected) < 2 or primary_id not in expected:
        raise DuplicateError("请选择至少两份文件及其中一份主件")
    docs = db.query(Document).filter(Document.id.in_(expected)).order_by(Document.id).all()
    if len(docs) != len(expected):
        raise DuplicateError("文档已变化，请重新扫描")
    members = set(expected)
    related = db.query(Document).filter(Document.duplicate_primary_id.in_(members)).all()
    if any(d.id not in members for d in related) or any(d.duplicate_primary_id and d.duplicate_primary_id not in members for d in docs):
        raise DuplicateError("文件已有其他关联，请在已关联组中选择主件或先撤回原处理")
    digests = {}
    for doc in docs:
        if doc.status in (STATUS_PROCESSING, STATUS_RECYCLED):
            raise DuplicateError("文档正在处理或已进入回收站，请重新扫描")
        path = find_file(doc)
        try:
            digest = sha256_file(path) if path else ""
        except OSError as exc:
            raise DuplicateError(f"文件无法读取，请重新扫描 #{doc.id}") from exc
        if not digest or digest != expected[doc.id]:
            raise DuplicateError(f"源文件内容已变化，请重新扫描 #{doc.id}")
        digests[doc.id] = digest
    if kind == "exact" and len(set(digests.values())) != 1:
        raise DuplicateError("内容不同，不能作为完全重复件处理")
    before = {str(d.id): _state(d) for d in docs}
    for doc in docs:
        doc.sha256 = digests[doc.id]
        doc.duplicate_primary_id = None if doc.id == primary_id else primary_id
        doc.duplicate_kind = "" if doc.id == primary_id else kind
        if doc.id == primary_id:
            if doc.status == STATUS_DUPLICATE:
                doc.status = doc.duplicate_previous_status or STATUS_NEED_REVIEW
            doc.duplicate_previous_status = ""
            doc.error = ""
        else:
            if doc.status != STATUS_DUPLICATE:
                doc.duplicate_previous_status = doc.status
            doc.status = STATUS_DUPLICATE
            doc.error = f"{'相同内容副本' if kind == 'exact' else '关联版本'}，主件 #{primary_id}，原件保留"
    after = {str(d.id): _state(d) for d in docs}
    op = log_operation(db, "duplicate_primary", document_id=primary_id,
                       detail=json.dumps({"kind": kind, "before": before, "after": after}, ensure_ascii=False))
    _refresh_bundles(db, list(members))
    db.commit()
    return {"ok": True, "operation_id": op.id, "primary_id": primary_id,
            "primary_status": next(d.status for d in docs if d.id == primary_id)}


def _refresh_bundles(db: Session, ids: list[int]) -> None:
    from backend.services.bundles import refresh_bundle

    db.flush()
    bundle_ids = {row.bundle_id for row in db.query(BundleItem).filter(BundleItem.document_id.in_(ids))}
    for bundle_id in bundle_ids:
        bundle = db.get(Bundle, bundle_id)
        if bundle:
            refresh_bundle(db, bundle)


def undo(db: Session, operation_id: int) -> dict:
    op = db.get(OperationLog, operation_id)
    if not op or op.op != "duplicate_primary":
        raise DuplicateError("处理记录不存在")
    if op.undone_at:
        return {"ok": True, "already_undone": True}
    payload = json.loads(op.detail)
    docs = {}
    for doc_id, expected in payload["after"].items():
        doc = db.get(Document, int(doc_id))
        if not doc or _state(doc) != expected:
            raise DuplicateError("文档在处理后发生变化，请先撤回后续处理并核对回收站")
        path = find_file(doc)
        if path is None or sha256_file(path) != expected["sha256"]:
            raise DuplicateError("原件已变化或缺失，请核对后再恢复")
        docs[doc_id] = doc
    for doc_id, state in payload["before"].items():
        for name, value in state.items():
            setattr(docs[doc_id], name, value)
    op.undone_at = datetime.now()
    _refresh_bundles(db, [d.id for d in docs.values()])
    log_operation(db, "duplicate_restore", document_id=op.document_id, detail=f"撤回重复件或版本处理 #{op.id}")
    db.commit()
    return {"ok": True}


def relations(db: Session, doc: Document) -> list[dict]:
    primary_id = doc.duplicate_primary_id or doc.id
    rows = db.query(Document).filter((Document.id == primary_id) | (Document.duplicate_primary_id == primary_id)).all()
    return [_brief(d) for d in rows] if len(rows) > 1 else []
