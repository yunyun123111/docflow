"""撤销：按操作日志逆向恢复文件位置与状态。

一次撤销全部未撤销的整理操作。只移动当前原件，历史中间路径可能已被其他文件占用。
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

from sqlalchemy.orm import Session

from backend.config import settings
from backend.models import Document, OperationLog, STATUS_NEED_REVIEW, STATUS_PROCESSING, STATUS_RECYCLED
from backend.services.archive import log_operation, move_file, sha256_file, should_preserve_source
from backend.utils.fs import unique_filename
from backend.utils.logger import get_logger

logger = get_logger("undo")
REVERSIBLE_OPS = ("archive", "rename", "move")


class UndoError(Exception):
    pass


def undo_document(db: Session, doc: Document) -> int:
    """撤销该文档的全部可逆操作（由新到旧）。返回撤销条数。"""
    if doc.status == STATUS_PROCESSING:
        raise UndoError("文档正在识别中，请稍后再撤销")
    if doc.status == STATUS_RECYCLED:
        # 文件此刻在回收站里，动它会让回收记录指向空路径，恢复必然失败
        raise UndoError("文档在回收站中，请先在回收站恢复，再撤销整理")
    logs = (db.query(OperationLog)
            .filter(OperationLog.document_id == doc.id,
                    OperationLog.op.in_(REVERSIBLE_OPS),
                    OperationLog.result == "ok",
                    OperationLog.undone_at.is_(None))
            .order_by(OperationLog.id.desc()).all())
    if not logs:
        raise UndoError("没有可撤销的操作")
    src = Path(doc.current_path)
    dst = Path(logs[-1].old_path)
    if not src.is_file() or not dst.name:
        raise UndoError("当前文件不存在或原路径不完整，无法撤销")
    if doc.sha256:
        if sha256_file(src) != doc.sha256:
            raise UndoError("当前文件内容已变化，请先核对原件，未移动文件")
    elif src.resolve() != Path(logs[0].new_path).resolve():
        raise UndoError("当前路径与最近操作不符且缺少文件摘要，无法确认原件")
    parent = settings.inbox_root if should_preserve_source(dst) else dst.parent
    target = parent / dst.name
    if target.resolve() != src.resolve():
        target = unique_filename(parent, dst.name)
        move_file(src, target, allow_overwrite=False)
    now = datetime.now()
    for row in logs:
        row.undone_at = now
    count = len(logs)
    doc.current_path = str(target)
    doc.current_filename = target.name
    doc.status = STATUS_NEED_REVIEW
    doc.archived_category_id = None
    doc.archived_at = None
    log_operation(db, "undo", document_id=doc.id, old_path=str(src), new_path=str(target),
                  detail=f"逆向 {count} 条操作")
    try:
        db.commit()
    except Exception:
        db.rollback()
        if target != src:
            move_file(target, src, allow_overwrite=False)
        raise
    logger.info("撤销 doc#%s，共 %s 步", doc.id, count)
    return count
