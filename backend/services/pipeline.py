"""整理流水线：注册 → 去重 → 解析/OCR → 字段/规则/样例/AI → 置信度 → 自动归档或送审。

改进点（相对旧版）：
- 递归扫描 + 文件稳定性门槛（避免抓正在写入的文件）；
- 全文落库不截断（document_texts），旧版正文截 5000 字；
- 任务内存注册 + init_db 崩溃恢复（running → interrupted）；
- 失败原因分类记录，可按类别重试。
"""
from __future__ import annotations

import os
import threading
import time
from datetime import datetime
from pathlib import Path

from sqlalchemy import update
from sqlalchemy.orm import Session

from backend.database import SessionLocal

from backend.config import settings
from backend.models import (
    Document, DocumentField, DocumentText, OperationLog, ProcessingJob,
    STATUS_ARCHIVED, STATUS_DUPLICATE, STATUS_FAILED, STATUS_NEED_REVIEW,
    STATUS_PENDING, STATUS_PROCESSING, STATUS_RECYCLED,
)
from backend.services import fields as fields_service
from backend.services.archive import log_operation, move_file, place_file, sha256_file, should_preserve_source
from backend.services.classifier import classify
from backend.services.fingerprint import fingerprint as make_fp
from backend.services.memory import record_hit
from backend.services import naming, naming_memory
from backend.services.naming import render_name, render_path
from backend.services.parser import get_file_type, parse_file
from backend.services.seal import check as seal_check
from backend.utils.fs import safe_filename, unique_filename
from backend.utils.logger import get_logger

logger = get_logger("pipeline")

SKIP_SCAN_PREFIXES = (".", "~$", "._")
TRANSIENT_SUFFIXES = (".part", ".crdownload", ".tmp", ".download")


def _iter_candidates(root: Path, recursive: bool) -> list[Path]:
    it = root.rglob("*") if recursive else root.iterdir()
    out = []
    for p in it:
        try:
            if not p.is_file():
                continue
        except OSError:
            continue
        name = p.name
        if name.startswith(SKIP_SCAN_PREFIXES) or name.lower().endswith(TRANSIENT_SUFFIXES):
            continue
        if get_file_type(p) == "unknown":
            continue
        out.append(p)
    return out


def _is_stable(p: Path) -> bool:
    try:
        st = p.stat()
    except OSError:
        return False
    return max(0.0, time.time() - max(st.st_mtime, st.st_ctime)) >= settings.MIN_FILE_AGE_SECONDS


class Pipeline:
    def __init__(self) -> None:
        self._cancel: dict[int, threading.Event] = {}
        self._threads: dict[int, threading.Thread] = {}
        self._lock = threading.Lock()

    # ---------- 任务入口 ----------
    def has_running(self) -> bool:
        with self._lock:
            return any(t.is_alive() for t in self._threads.values())

    def start_dir_job(self, db: Session, source_dir: str | None = None, recursive: bool = True,
                      kind: str = "batch") -> ProcessingJob:
        if self.has_running():
            raise RuntimeError("已有整理任务在运行，请等待完成或取消")
        src = Path(source_dir).resolve() if source_dir else settings.inbox_root
        recycle = settings.recycle_root.resolve()
        if src == recycle or recycle in src.parents:
            raise ValueError("回收站目录不能作为整理源")
        if not src.is_dir():
            raise FileNotFoundError(f"目录不存在: {src}")
        files = [p for p in _iter_candidates(src, recursive) if _is_stable(p)]
        files = self._drop_known(db, files)
        return self._launch(db, files, str(src), kind)

    def start_files_job(self, db: Session, files: list[Path], kind: str = "upload",
                        source: str = "", hints: dict[str, str] | None = None,
                        document_ids: list[int] | None = None) -> ProcessingJob:
        """显式文件列表（上传/监控/邮箱共用）；hints=路径→分类提示。

        重试和重新识别传入与文件一一对应的文档 ID，避免同路径的历史记录相互认领。
        """
        return self._launch(db, files, source or "upload", kind, hints=hints, document_ids=document_ids)

    def _drop_known(self, db: Session, files: list[Path]) -> list[Path]:
        """跳过已定性（归档/审核/重复）且内容相同的路径；同名不同内容仍处理。"""
        known: dict[str, set[str]] = {}
        for path, digest in db.query(Document.original_path, Document.sha256).filter(
                Document.status.in_((STATUS_ARCHIVED, STATUS_NEED_REVIEW, STATUS_DUPLICATE))).all():
            if path and digest:
                known.setdefault(_norm_path(path), set()).add(digest)
        kept: list[Path] = []
        for p in files:
            hashes = known.get(_norm_path(p))
            if hashes:
                try:
                    if sha256_file(p) in hashes:
                        continue
                except OSError:
                    continue
            kept.append(p)
        return kept

    def _launch(self, db: Session, files: list[Path], source: str, kind: str,
                hints: dict[str, str] | None = None,
                document_ids: list[int] | None = None) -> ProcessingJob:
        if document_ids is not None and len(document_ids) != len(files):
            raise ValueError("文档与文件数量不符")
        job = ProcessingJob(source=source, kind=kind, total=len(files), status="running")
        db.add(job)
        db.commit()
        db.refresh(job)
        cancel = threading.Event()
        with self._lock:
            self._cancel[job.id] = cancel
        t = threading.Thread(target=self._run,
                             args=(job.id, files, cancel, hints or {}, document_ids),
                             name=f"pipeline-{job.id}", daemon=True)
        with self._lock:
            self._threads[job.id] = t
        t.start()
        return job

    def cancel(self, job_id: int) -> bool:
        with self._lock:
            ev = self._cancel.get(job_id)
        if not ev:
            return False
        ev.set()
        return True

    # ---------- worker ----------
    def _run(self, job_id: int, files: list[Path], cancel: threading.Event,
             hints: dict[str, str], document_ids: list[int] | None = None) -> None:
        from concurrent.futures import ThreadPoolExecutor, as_completed

        workers = max(1, min(settings.MAX_WORKERS, len(files) or 1))
        try:
            with ThreadPoolExecutor(max_workers=workers) as ex:
                futs = {ex.submit(self._one, job_id, p, cancel, hints.get(str(p), ""),
                                  document_ids[i] if document_ids else None): p
                        for i, p in enumerate(files)}
                for fut in as_completed(futs):
                    if cancel.is_set():
                        break
                    try:
                        fut.result()
                    except Exception as e:  # noqa: BLE001
                        logger.exception("worker 异常: %s", e)
        finally:
            with SessionLocal() as db:
                job = db.get(ProcessingJob, job_id)
                if job:
                    job.status = "cancelled" if cancel.is_set() else "completed"
                    job.ended_at = datetime.now()
                    db.commit()
            with self._lock:
                self._cancel.pop(job_id, None)
                self._threads.pop(job_id, None)

    def _one(self, job_id: int, path: Path, cancel: threading.Event, hint: str = "",
             document_id: int | None = None) -> None:
        if cancel.is_set():
            return
        with SessionLocal() as db:
            try:
                self.process_file(db, path, job_id, category_hint=hint, document_id=document_id)
            except Exception as e:  # noqa: BLE001
                logger.exception("处理失败 %s: %s", path, e)
                db.rollback()
                db.execute(update(Document).where(
                    Document.job_id == job_id, Document.status == STATUS_PROCESSING,
                    Document.current_path == str(path)
                ).values(status=STATUS_FAILED, error=str(e)[:500]))
                self._bump(db, job_id, "failed")

    # ---------- 单文件核心（上传/批量/监控/邮箱共用） ----------
    def process_file(self, db: Session, path: Path, job_id: int | None = None,
                     category_hint: str = "", document_id: int | None = None) -> Document | None:
        """单文件全流程；重复内容只记 duplicate 并计数。category_hint 来自邮箱主题路由。"""
        doc = self.register(db, path, job_id, document_id=document_id)
        if doc is None:
            self._bump(db, job_id, "failed")
            return None
        if doc.status == STATUS_DUPLICATE:
            if job_id:
                self._bump(db, job_id, "duplicate")
            return doc
        return self.recognize(db, doc, job_id, category_hint=category_hint)

    def register(self, db: Session, path: Path, job_id: int | None = None,
                 document_id: int | None = None) -> Document | None:
        """入库登记 + 去重。重试在原记录上处理，取消或未开始时保留原状态。"""
        if not path.is_file():
            return None
        if settings.recycle_root.resolve() in path.resolve().parents:
            return None
        if document_id is not None:
            mine = db.get(Document, document_id, populate_existing=True)
            if (not mine or mine.status in (STATUS_RECYCLED, STATUS_PROCESSING)
                    or Path(mine.current_path or mine.original_path) != path):
                return None
            digest = sha256_file(path)
            claim = db.execute(update(Document).where(
                Document.id == document_id, Document.status == mine.status,
                Document.current_path == mine.current_path
            ).values(status=STATUS_PROCESSING, job_id=job_id, error="", current_path=str(path),
                     sha256=digest, file_size=path.stat().st_size))
            if not claim.rowcount:
                db.rollback()
                return None
            return mine
        ftype = get_file_type(path)
        if ftype == "unknown":
            return None
        try:
            digest = sha256_file(path)
        except OSError as e:
            logger.warning("读取失败 %s: %s", path, e)
            return None
        twin = (db.query(Document).filter(Document.sha256 == digest)
                .filter(Document.status.notin_([STATUS_RECYCLED]))
                .order_by(Document.status.in_([STATUS_ARCHIVED, STATUS_NEED_REVIEW]).desc(),
                          Document.id.desc()).first())
        if twin:
            dup = Document(original_filename=path.name, current_filename=path.name,
                           original_path=str(path), current_path=str(path),
                           file_type=ftype, file_size=path.stat().st_size, sha256=digest,
                           status=STATUS_DUPLICATE, job_id=job_id,
                           duplicate_primary_id=twin.duplicate_primary_id or twin.id, duplicate_kind="exact",
                           error=f"与 #{twin.id} {twin.current_filename or twin.original_filename} 内容相同")
            db.add(dup)
            db.commit()
            return dup
        safe_name = safe_filename(path.stem, path.suffix)
        doc = Document(
            original_filename=path.name, current_filename=safe_name,
            original_path=str(path), current_path=str(path),
            file_type=ftype, mime_type=_mime(ftype),
            file_size=path.stat().st_size, sha256=digest,
            status=STATUS_PENDING, job_id=job_id,
        )
        db.add(doc)
        db.commit()
        db.refresh(doc)
        log_operation(db, "import", document_id=doc.id, old_path=str(path), new_path=str(path))
        db.commit()
        return doc

    def recognize(self, db: Session, doc: Document, job_id: int | None = None,
                  category_hint: str = "") -> Document:
        doc.status = STATUS_PROCESSING
        db.commit()
        path = Path(doc.current_path or doc.original_path)
        try:
            parsed = parse_file(path)
        except Exception as e:  # noqa: BLE001
            doc.status = STATUS_FAILED
            doc.error = f"parse: {e}"
            db.commit()
            self._bump(db, job_id, "failed")
            return doc

        from backend.models import space_cjk

        db.merge(DocumentText(document_id=doc.id, text=parsed.text,
                              text_spaced=space_cjk(parsed.text)))
        doc.parse_warnings = list(parsed.warnings)
        # 证据只用用户上传时的原始名：current_filename 是上一次识别自己拼出来的，
        # 拿它再喂回去，被判成「发票_20260512_…pdf」的合同就永远翻不回来。
        probe_name = doc.original_filename or doc.current_filename or ""
        extracted = fields_service.extract(probe_name, parsed.text, db=db)
        cls = classify(db, probe_name, parsed.text, extracted.values)
        if cls.document_type:
            extracted = fields_service.extract(probe_name, parsed.text, db=db, document_type=cls.document_type)
        doc.document_type = cls.document_type
        doc.suggested_category_id = cls.category_id
        doc.title = (doc.current_filename or doc.original_filename).rsplit(".", 1)[0]
        doc.confidence = cls.confidence
        doc.confidence_detail = cls.detail
        doc.fingerprint = make_fp(parsed.text)
        doc.has_seal = seal_check(path, doc.file_type)
        for name, (value, conf) in extracted.values.items():
            ev = dict(extracted.evidence.get(name) or {})
            if ev.get("where") == "text":
                from backend.services.parser import page_at

                page = page_at(parsed.page_starts, ev.get("start", -1))
                if page:
                    ev["page"] = page
            self._set_field(db, doc.id, name, str(value), "rule", conf, ev)
        for name, (value, conf) in cls.ai_fields.items():
            if name not in extracted.values:
                self._set_field(db, doc.id, name, str(value), "ai", conf)
        # 上一轮误判写错的字段必须清掉：重新识别只覆盖同名项，不删就会一直挂着假的「公司名称/金额」
        keep_names = set(extracted.values) | set(cls.ai_fields)
        for stale in [x for x in doc.fields
                      if x.source != "manual" and x.name not in keep_names]:
            db.delete(stale)
        db.flush()

        from backend.services import field_defs

        live_rows = db.query(DocumentField).filter(DocumentField.document_id == doc.id).all()
        live_map = {f.name: (f.value, f.confidence) for f in live_rows}
        live_ev = {f.name: dict(f.evidence or {}) for f in live_rows}
        field_issues = field_defs.validate_fields(
            db, doc.document_type, live_map, target_status="archived", evidences=live_ev,
        )
        if field_issues:
            detail = dict(doc.confidence_detail or {})
            detail["field_issues"] = field_issues
            doc.confidence_detail = detail
            warns = list(doc.parse_warnings or [])
            for issue in field_issues:
                if issue["message"] not in warns:
                    warns.append(issue["message"])
            doc.parse_warnings = warns
        doc.processed_at = datetime.now()

        hint_cat = None
        if category_hint:
            hint_cat = self._find_category(db, category_hint)
            if hint_cat:
                doc.suggested_category_id = hint_cat.id
                cls.category_id = hint_cat.id
                cls.category_path = hint_cat.path
        threshold = settings.REVIEW_THRESHOLD if hint_cat else settings.AUTO_ARCHIVE_THRESHOLD
        if not parsed.needs_review and not field_issues and cls.confidence >= threshold:
            self.archive_auto(db, doc, cls)
            self._bump(db, job_id, "archived")
        else:
            doc.status = STATUS_NEED_REVIEW
            db.commit()
            self._bump(db, job_id, "need_review")
        return doc

    def archive_auto(self, db: Session, doc: Document, cls) -> None:
        db.flush()
        # 命中的样本/模板记一票：学习页靠它判断哪条记忆在真正干活
        record_hit(db, cls.detail)
        ext = Path(doc.current_path).suffix
        fields_map = self._fields_map(db, doc)
        choice = naming.resolve_choice(db, doc.document_type)
        original = Path(doc.original_filename).stem
        from backend.services import field_defs

        aliases = field_defs.alias_map(db, doc.document_type)
        new_name = render_name(choice.pattern, fields_map, ext,
                               doc.document_type, cls.category_path, datetime.now(), original, aliases=aliases)
        segments = render_path(settings.ARCHIVE_TEMPLATE, fields_map,
                               doc.document_type, cls.category_path, datetime.now(), original, aliases=aliases)
        self.apply_archive(db, doc, segments, new_name)
        naming.record_usage(db, choice)

    # ---------- 供审核确认复用 ----------
    def apply_archive(self, db: Session, doc: Document, segments: list[str], new_name: str) -> Path:
        src = Path(doc.current_path)
        target = self.archive_target(doc, segments, new_name)
        old = str(src)
        _, copied = place_file(src, target)
        doc.current_path = str(target)
        doc.current_filename = target.name
        doc.archived_category_id = doc.suggested_category_id
        doc.status = STATUS_ARCHIVED
        doc.archived_at = datetime.now()
        detail = "/".join(segments) + ("（复制，原文件保留）" if copied else "")
        log_operation(db, "archive", document_id=doc.id, old_path=old, new_path=str(target),
                      detail=detail)
        db.commit()
        try:
            from backend.services import bundles as bundle_service

            bundle_service.attach_document(db, doc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("归档后自动入包失败 doc=%s: %s", doc.id, exc)
        return target

    @staticmethod
    def archive_target(doc: Document, segments: list[str], new_name: str) -> Path:
        src = Path(doc.current_path or doc.original_path)
        directory = Path(settings.document_root, *segments)
        name = safe_filename(new_name, src.suffix)
        return src if src == directory / name else unique_filename(directory, name)

    def rename(self, db: Session, doc: Document, base: str) -> str:
        """手动重命名（托管目录内原地改名；外部原文件改复制到待整理区，保留原件）；顺手学习命名习惯。"""
        src = Path(doc.current_path or doc.original_path)
        new_name = safe_filename(base, src.suffix)
        if new_name == src.name:
            return new_name
        preserve = should_preserve_source(src)
        dest_dir = settings.inbox_root if preserve else src.parent
        target = unique_filename(dest_dir, new_name)
        old = str(src)
        _, copied = place_file(src, target)
        doc.current_path = str(target)
        doc.current_filename = target.name
        log_operation(db, "rename", document_id=doc.id, old_path=old, new_path=str(target),
                      detail="复制并重命名，原文件保留" if copied else "")
        db.commit()
        try:
            # 用户亲手改的名字就是「这类文件该怎么叫」的一次标注：反推成命名格式存起来
            naming_memory.learn(db, doc, target.name)
        except Exception as exc:  # noqa: BLE001
            logger.warning("命名格式学习失败 doc=%s: %s", doc.id, exc)
        return target.name

    def rerender_name(self, db: Session, doc: Document) -> str | None:
        """字段被人工修正后按当前模板重算归档名。

        不学习：这是机器按模板重算，不是用户亲手标注的命名习惯，喂给学习会污染格式库。
        只在已归档时动文件；待审核的还在收件区，等确认归档时再取名。
        """
        if doc.status != STATUS_ARCHIVED:
            return None
        from backend.models import Category
        from backend.utils.fs import unique_filename as _u

        src = Path(doc.current_path or doc.original_path)
        cat = db.get(Category, doc.archived_category_id) if doc.archived_category_id else None
        choice = naming.resolve_choice(db, doc.document_type)
        from backend.services import field_defs

        aliases = field_defs.alias_map(db, doc.document_type)
        new_name = render_name(choice.pattern, self._fields_map(db, doc), src.suffix,
                               doc.document_type, cat.path if cat else "", datetime.now(),
                               Path(doc.original_filename).stem, aliases=aliases)
        if new_name == src.name:
            return None
        target = _u(src.parent, new_name)
        old = str(src)
        place_file(src, target)
        doc.current_path = str(target)
        doc.current_filename = target.name
        log_operation(db, "rename", document_id=doc.id, old_path=old, new_path=str(target),
                      detail="字段修正后按模板重算文件名")
        db.commit()
        return target.name

    @staticmethod
    def _find_category(db: Session, name: str):
        from backend.models import Category

        return (db.query(Category).filter(Category.name == name).first()
                or db.query(Category).filter(Category.path.like(f"%{name}%")).first())

    def _set_field(self, db: Session, doc_id: int, name: str, value: str, source: str, conf: float,
                   evidence: dict | None = None) -> None:
        f = db.query(DocumentField).filter(DocumentField.document_id == doc_id,
                                           DocumentField.name == name).first()
        if f:
            if f.source == "manual" and source != "manual":
                return   # 人工填过的值优先：重新识别不该把用户手工修正冲回规则值
            f.value, f.source, f.confidence = value[:500], source, conf
            # 出处跟着值走：换成 AI 值却留着上一轮的规则出处，比没有出处更误导
            f.evidence = evidence or {}
        else:
            db.add(DocumentField(document_id=doc_id, name=name, value=value[:500], source=source,
                                 confidence=conf, evidence=evidence or {}))

    def _fields_map(self, db: Session, doc: Document) -> dict:
        """直接查库：同一 session 里刚写入的字段不会自动进 doc.fields 关系缓存，
        渲染命名时读到旧集合就会漏掉合同号，文件名里留下 .pdf-1 这种上传残留。
        """
        rows = db.query(DocumentField).filter(DocumentField.document_id == doc.id).all()
        return {f.name: (f.value, f.confidence) for f in rows}

    COUNTERS = ("archived", "need_review", "duplicate", "failed")

    def _bump(self, db: Session | None, job_id: int | None, counter: str) -> None:
        if not job_id or counter not in self.COUNTERS:
            return
        d = db or SessionLocal()
        try:
            # 4 条线程各自读一遍再 +1 会丢增量（进度条停在 16/19）：交给 SQL 原子累加
            d.execute(update(ProcessingJob).where(ProcessingJob.id == job_id)
                      .values(**{counter: getattr(ProcessingJob, counter) + 1}))
            d.execute(update(ProcessingJob).where(ProcessingJob.id == job_id).values(
                processed=(ProcessingJob.archived + ProcessingJob.need_review
                         + ProcessingJob.duplicate + ProcessingJob.failed)))
            d.commit()
        finally:
            if db is None:
                d.close()

    def retry_failed(self, db: Session, only: str | None = None) -> ProcessingJob | None:
        """重试 failed 文档；only=parse|ocr|ai|read 可按失败类别过滤。"""
        q = db.query(Document).filter(Document.status == STATUS_FAILED)
        files = []
        ids = []
        for doc in q.all():
            if only and not (doc.error or "").startswith(only):
                continue
            p = Path(doc.current_path or doc.original_path)
            if p.is_file():
                ids.append(doc.id)
                files.append(p)
        if not files:
            return None
        return self._launch(db, files, "retry", "retry", document_ids=ids)


def _norm_path(raw: str | Path) -> str:
    try:
        return os.path.normcase(str(Path(raw).resolve()))
    except OSError:
        return os.path.normcase(str(raw))


def _mime(ftype: str) -> str:
    from backend.services.parser import MIME

    return MIME.get(ftype, "application/octet-stream")


pipeline = Pipeline()
