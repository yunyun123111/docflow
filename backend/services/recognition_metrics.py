"""识别候选值与人工确认差异的持久记录。"""
from __future__ import annotations

from backend.models import Document, DocumentField, RecognitionRun


def record_confirmation(db, doc: Document) -> RecognitionRun | None:
    """把最终人工确认与最近一次候选结果对比，保存字段级差异。"""
    run = (db.query(RecognitionRun).filter_by(document_id=doc.id)
           .order_by(RecognitionRun.id.desc()).first())
    if not run:
        return None
    predicted = dict(run.candidate_values or {})
    fields = {field.name: field.value for field in db.query(DocumentField)
              .filter(DocumentField.document_id == doc.id).all()}
    corrections: dict = {}
    if (run.predicted_type or "") != (doc.document_type or ""):
        corrections["document_type"] = {"candidate": run.predicted_type or "",
                                           "confirmed": doc.document_type or ""}
    actual_category = doc.archived_category_id or doc.suggested_category_id
    if run.predicted_category_id != actual_category:
        corrections["category_id"] = {"candidate": run.predicted_category_id,
                                         "confirmed": actual_category}
    field_diffs = {name: {"candidate": value, "confirmed": fields.get(name, "")}
                   for name, value in predicted.items() if fields.get(name, "") != value}
    if field_diffs:
        corrections["fields"] = field_diffs
    run.corrections = corrections
    run.corrected = bool(corrections)
    run.human_confirmed = True
    return run
