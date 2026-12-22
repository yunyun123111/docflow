"""整理流水线：注册 → 去重 → 解析/OCR → 字段/规则/样例/AI → 置信度 → 自动归档或送审。

改进点（相对旧版）：
- 递归扫描 + 文件稳定性门槛（避免抓正在写入的文件）；
- 全文落库不截断（document_texts），旧版正文截 5000 字；
- 任务内存注册 + init_db 崩溃恢复（running → interrupted）；
- 失败原因分类记录，可按类别重试。
"""
from __future__ import annotations

import os
import multiprocessing
import threading
import time
from datetime import datetime
from pathlib import Path

from sqlalchemy import update
from sqlalchemy.orm import Session

from backend.database import SessionLocal

from backend.config import settings
from backend.models import (
    Document, DocumentField, DocumentText, OperationLog, ProcessingItem, ProcessingJob,
    QueueControl, RecognitionRun,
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
from backend.services.parser import ParseResult, get_file_type, parse_file
from backend.services import rules as rules_service
from backend.services.seal import check as seal_check
from backend.utils.fs import safe_filename, unique_filename
from backend.utils.logger import get_logger

logger = get_logger("pipeline")
_JOB_SETTINGS = (
    "DOCUMENT_ROOT", "INBOX_ROOT", "RECYCLE_ROOT", "ARCHIVE_TEMPLATE", "RENAME_TEMPLATE",
    "AUTO_ARCHIVE_THRESHOLD", "REVIEW_THRESHOLD", "W_RULE", "W_FIELD", "W_KEYWORD", "W_AI",
    "KEEP_ORIGINAL_FILES", "ALLOW_OVERWRITE", "NAMING_LEARN_ENABLED",
    "NAMING_LEARN_MIN_COVERAGE", "NAMING_MIN_FIELD_CONFIDENCE", "SEAL_DETECT_ENABLED",
    "OCR_ENABLED", "OCR_MAX_PAGES", "OCR_DPI", "OCR_MIN_SCORE", "OCR_WARN_SCORE",
    "AI_ENABLED", "AI_BASE_URL", "AI_MODEL", "AI_DISABLE_THINKING", "AI_TIMEOUT",
    "AI_MAX_RETRIES", "AI_MAX_TEXT_LENGTH", "OUR_COMPANY",
)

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
        self._lock = threading.Lock()
        self._runtime_thread: threading.Thread | None = None
        self._runtime_stop = threading.Event()
        self._worker_processes: list[tuple[object, object]] = []
        self._restart_workers_requested = False

    # ---------- 任务入口 ----------
    def has_running(self) -> bool:
        try:
            with SessionLocal() as db:
                return db.query(ProcessingJob.id).filter(
                    ProcessingJob.status.in_(("queued", "running"))
                ).first() is not None
        except Exception:  # noqa: BLE001
            with self._lock:
                return bool(self._runtime_thread and self._runtime_thread.is_alive())

    def start_dir_job(self, db: Session, source_dir: str | None = None, recursive: bool = True,
                      kind: str = "batch") -> ProcessingJob:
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
        job = ProcessingJob(source=source, kind=kind, total=len(files),
                            status="running" if files else "completed",
                            priority=self._priority(kind),
                            settings_snapshot={name: getattr(settings, name) for name in _JOB_SETTINGS},
                            ended_at=None if files else datetime.now())
        db.add(job)
        db.commit()
        db.refresh(job)
        hint_map = hints or {}
        for i, path in enumerate(files):
            db.add(ProcessingItem(
                job_id=job.id, ordinal=i, file_path=str(path),
                category_hint=hint_map.get(str(path), ""),
                document_id=document_ids[i] if document_ids else None,
            ))
        db.commit()
        return job

    @staticmethod
    def _priority(kind: str) -> int:
        return {"batch": 100, "upload": 100, "retry": 100, "reprocess": 100,
                "email": 50, "watch": 40}.get(kind, 20)

    def start_workers(self) -> None:
        """启动由父进程监管的持久队列 worker 子进程。"""
        with self._lock:
            if self._runtime_thread and self._runtime_thread.is_alive():
                return
            self._runtime_stop.clear()
            self._restart_workers_requested = False
            self._runtime_thread = threading.Thread(target=self._supervise_workers,
                                                    name="queue-supervisor", daemon=True)
            self._runtime_thread.start()

    def stop_workers(self, timeout: float = 15.0) -> bool:
        with self._lock:
            thread = self._runtime_thread
            if not thread:
                return True
            self._runtime_stop.set()
            processes = list(self._worker_processes)
            for _proc, event in processes:
                event.set()
        thread.join(timeout=max(0.1, timeout))
        alive = bool(thread.is_alive())
        if not alive:
            with self._lock:
                self._runtime_thread = None
                self._worker_processes.clear()
        return not alive

    def restart_workers(self) -> None:
        """设置变更后在文件边界重启子进程，使新设置生效并保留排队项目。"""
        should_start = False
        with self._lock:
            thread = self._runtime_thread
            if not thread or not thread.is_alive():
                should_start = True
            else:
                self._restart_workers_requested = True
                for _proc, event in self._worker_processes:
                    event.set()
        if should_start:
            self.start_workers()

    def _supervise_workers(self) -> None:
        from backend.services.queue_worker import run_worker

        ctx = multiprocessing.get_context("spawn")
        local: list[tuple[object, object]] = []

        def spawn(count: int) -> list[tuple[object, object]]:
            children: list[tuple[object, object]] = []
            for index in range(count):
                child_stop = ctx.Event()
                proc = ctx.Process(target=run_worker, args=(child_stop, f"worker-{index + 1}"),
                                   name=f"docflow-worker-{index + 1}", daemon=True)
                proc.start()
                children.append((proc, child_stop))
            with self._lock:
                self._worker_processes = children
            return children

        local = spawn(max(1, min(4, int(settings.QUEUE_WORKER_PROCESSES))))
        while not self._runtime_stop.wait(0.25):
            with self._lock:
                restarting = self._restart_workers_requested
            if restarting:
                for _proc, child_stop in local:
                    child_stop.set()
                for proc, _child_stop in local:
                    proc.join(timeout=0.1)
                if all(not proc.is_alive() for proc, _child_stop in local):
                    if self._runtime_stop.is_set():
                        break
                    with self._lock:
                        self._restart_workers_requested = False
                    local = spawn(max(1, min(4, int(settings.QUEUE_WORKER_PROCESSES))))
                continue
            for i, (proc, _child_stop) in enumerate(local):
                if not proc.is_alive():
                    proc.join(timeout=0)
                    if self._runtime_stop.is_set():
                        continue
                    logger.warning("worker 子进程退出，正在重启：%s", proc.name)
                    ev = ctx.Event()
                    replacement = ctx.Process(target=run_worker, args=(ev, proc.name),
                                              name=proc.name, daemon=True)
                    replacement.start()
                    local[i] = (replacement, ev)
                    with self._lock:
                        self._worker_processes = local
        for proc, child_stop in local:
            child_stop.set()
        deadline = time.monotonic() + 15
        for proc, _child_stop in local:
            proc.join(timeout=max(0.1, deadline - time.monotonic()))
            if proc.is_alive():
                proc.terminate()
                proc.join(timeout=2)
        with self._lock:
            self._worker_processes.clear()

    def cancel(self, job_id: int) -> bool:
        with SessionLocal() as db:
            job = db.get(ProcessingJob, job_id)
            if not job or job.status not in ("queued", "running", "paused"):
                return False
            job.message = "cancel_requested"
            db.query(ProcessingItem).filter_by(job_id=job_id, status="queued").update(
                {"status": "cancelled", "ended_at": datetime.now()}, synchronize_session=False)
            active = db.query(ProcessingItem.id).filter_by(job_id=job_id, status="processing").first()
            if active:
                job.status = "running"
            else:
                job.status = "cancelled"
                job.ended_at = datetime.now()
            db.commit()
            return True

    def pause(self, job_id: int) -> bool:
        with SessionLocal() as db:
            job = db.get(ProcessingJob, job_id)
            if not job or job.status not in ("queued", "running"):
                return False
            job.status = "paused"
            db.commit()
            return True

    def resume(self, job_id: int) -> bool:
        with SessionLocal() as db:
            job = db.get(ProcessingJob, job_id)
            if not job or job.status != "paused":
                return False
            job.status = "running"
            job.message = ""
            db.commit()
            return True

    # ---------- 单文件核心（上传/批量/监控/邮箱共用） ----------
    def process_file(self, db: Session, path: Path, job_id: int | None = None,
                     category_hint: str = "", document_id: int | None = None,
                     count_job: bool = True) -> Document | None:
        """单文件全流程；重复内容只记 duplicate 并计数。category_hint 来自邮箱主题路由。"""
        doc = self.register(db, path, job_id, document_id=document_id)
        if doc is None:
            if count_job:
                self._bump(db, job_id, "failed")
            return None
        if doc.status == STATUS_DUPLICATE:
            if job_id:
                if count_job:
                    self._bump(db, job_id, "duplicate")
            return doc
        return self.recognize(db, doc, job_id, category_hint=category_hint, count_job=count_job)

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
        raw_name = path.name
        clean_name = raw_name
        try:
            # 清洗规则（文件名规则 kind=clean）：只改展示名与后续识别用的名字，磁盘原路径保留可追溯
            cleaned_stem = rules_service.apply_filename_rules(db, path.stem).strip()
            if cleaned_stem and cleaned_stem != path.stem:
                clean_name = cleaned_stem + path.suffix
                safe_name = safe_filename(cleaned_stem, path.suffix)
        except Exception as exc:  # noqa: BLE001
            logger.warning("文件名清洗失败 %s: %s", raw_name, exc)
        doc = Document(
            original_filename=raw_name, current_filename=safe_name,
            original_path=str(path), current_path=str(path),
            file_type=ftype, mime_type=_mime(ftype),
            file_size=path.stat().st_size, sha256=digest,
            status=STATUS_PENDING, job_id=job_id,
        )
        db.add(doc)
        db.commit()
        db.refresh(doc)
        log_operation(db, "import", document_id=doc.id, old_path=str(path), new_path=str(path),
                      detail=f"文件名清洗：{raw_name} → {clean_name}" if clean_name != raw_name else "")
        db.commit()
        return doc

    def recognize(self, db: Session, doc: Document, job_id: int | None = None,
                  category_hint: str = "", count_job: bool = True) -> Document:
        run_started = time.perf_counter()
        run = RecognitionRun(document_id=doc.id, document_type=doc.document_type or "未识别")
        db.add(run)
        db.commit()
        doc.status = STATUS_PROCESSING
        db.commit()
        path = Path(doc.current_path or doc.original_path)
        # 证据只用用户上传时的原始名：current_filename 是上一次识别自己拼出来的，
        # 拿它再喂回去，被判成「发票_20260512_…pdf」的合同就永远翻不回来。
        # 原始名先过一遍清洗规则（副本、(1) 之类），再交给直达规则与字段/分类。
        probe_name = rules_service.apply_filename_rules(
            db, doc.original_filename or doc.current_filename or "")
        direct = rules_service.match_direct_rule(db, probe_name)
        direct_ok = bool(direct and direct.confidence >= settings.AUTO_ARCHIVE_THRESHOLD)
        if direct_ok:
            # 文件名直达：用户显式约定的最短通道，不解析、不 OCR、不调 AI
            parsed = ParseResult(text="", pages=0, ocr_used=False, warnings=[],
                                 page_starts=[], needs_review=False)
        else:
            try:
                parsed = parse_file(path)
            except Exception as e:  # noqa: BLE001
                doc.status = STATUS_FAILED
                doc.error = f"parse: {e}"
                run.status = STATUS_FAILED
                run.duration_ms = int((time.perf_counter() - run_started) * 1000)
                run.ended_at = datetime.now()
                run.ocr_attempted = bool(settings.OCR_ENABLED and doc.file_type in ("pdf", "image"))
                run.ocr_failed = run.ocr_attempted
                db.commit()
                if count_job:
                    self._bump(db, job_id, "failed")
                return doc

        from backend.models import space_cjk

        db.merge(DocumentText(document_id=doc.id, text=parsed.text,
                              text_spaced=space_cjk(parsed.text)))
        doc.parse_warnings = list(parsed.warnings)
        extracted = fields_service.extract(probe_name, parsed.text, db=db)
        cls = classify(db, probe_name, parsed.text, extracted.values)
        if cls.document_type:
            extracted = fields_service.extract(probe_name, parsed.text, db=db, document_type=cls.document_type)
        if direct_ok:
            cls.detail["skipped_ocr"] = True
        ledger_hit = None
        if not direct_ok:
            try:
                from backend.services.reconciliation import match_ledger_for_doc

                ledger_hit = match_ledger_for_doc(db, extracted.values, cls.document_type)
            except Exception as exc:  # noqa: BLE001
                logger.warning("台账比对失败（忽略，继续）: %s", exc)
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
        # 视觉 KIE 兜底（默认关闭）：OCR 质量差或合同编号/金额缺失、低置信度时，把扫描页交给多模态模型
        kie_fields: dict[str, str] = {}
        if not direct_ok:
            kie_out = None
            try:
                from backend.services import ocr_kie

                kie_out = ocr_kie.run_kie(path, doc.file_type, parsed, extracted.values)
            except Exception as exc:  # noqa: BLE001
                logger.warning("视觉 KIE 兜底失败（忽略，继续）: %s", exc)
            if kie_out is not None:
                detail = dict(doc.confidence_detail or {})
                detail["kie"] = {"triggered": True, "reason": kie_out.get("reason", ""),
                                 "ok": bool(kie_out.get("ok")), "applied": []}
                if kie_out.get("ok"):
                    kconf = min(0.9, float(kie_out.get("confidence") or 0.8))
                    applied: list[str] = []
                    for name, value in (kie_out.get("fields") or {}).items():
                        if name not in ocr_kie.KIE_FIELDS:
                            continue
                        cur = extracted.values.get(name)
                        cur_val = str(cur[0]) if cur else ""
                        cur_conf = float(cur[1]) if cur and cur[1] is not None else 0.0
                        if cur_val.strip() and cur_conf >= float(settings.OCR_KIE_MIN_SCORE):
                            continue  # 规则已有把握的字段不动
                        existing = db.query(DocumentField).filter(
                            DocumentField.document_id == doc.id, DocumentField.name == name).first()
                        if existing is not None and existing.source == "manual":
                            continue  # 人工填过的不动
                        self._set_field(db, doc.id, name, str(value), "kie", kconf, {"source": "kie"})
                        kie_fields[name] = str(value)
                        applied.append(name)
                    detail["kie"]["applied"] = applied
                    if applied:
                        detail["kie"]["confidence"] = kconf
                doc.confidence_detail = detail
        # 上一轮误判写错的字段必须清掉：重新识别只覆盖同名项，不删就会一直挂着假的「公司名称/金额」
        keep_names = set(extracted.values) | set(cls.ai_fields) | set(kie_fields)
        for stale in [x for x in doc.fields
                      if x.source != "manual" and x.name not in keep_names]:
            db.delete(stale)
        db.flush()

        if ledger_hit:
            from backend.services.reconciliation import ledger_overrides

            live_now = {f.name: f for f in db.query(DocumentField)
                        .filter(DocumentField.document_id == doc.id).all()}
            applied: list[str] = []
            skipped_manual: list[str] = []
            for ov in ledger_overrides(ledger_hit, {k: f.value for k, f in live_now.items()}):
                cur = live_now.get(ov["name"])
                if cur is not None and cur.source == "manual":
                    skipped_manual.append(ov["name"])
                    continue
                self._set_field(db, doc.id, ov["name"], ov["value"], "ledger", 0.95, ov["evidence"])
                applied.append(ov["name"])
            db.flush()
            detail = dict(doc.confidence_detail or {})
            detail["ledger"] = {"matched": True, "row_id": ledger_hit["row_id"],
                                "ledger_id": ledger_hit["ledger_id"], "method": ledger_hit["method"],
                                "score": ledger_hit["score"], "applied": applied,
                                "skipped_manual": skipped_manual}
            doc.confidence_detail = detail

        from backend.services import field_defs

        live_rows = db.query(DocumentField).filter(DocumentField.document_id == doc.id).all()
        live_map = {f.name: (f.value, f.confidence) for f in live_rows}
        live_ev = {f.name: dict(f.evidence or {}) for f in live_rows}
        # 直达规则是用户显式约定「这类文件名一定是 X」：不因必填字段缺失被拦回审核
        field_issues = [] if direct_ok else field_defs.validate_fields(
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
        candidate_values = {name: str(value) for name, (value, _conf) in extracted.values.items()}
        candidate_values.update({name: str(value) for name, (value, _conf) in cls.ai_fields.items()
                                 if name not in candidate_values})
        for _name, _val in kie_fields.items():
            candidate_values.setdefault(_name, str(_val))
        ocr_markers = ("OCR", "扫描识别")
        run.ocr_used = bool(parsed.ocr_used)
        run.ocr_attempted = bool(parsed.ocr_used or (settings.OCR_ENABLED and doc.file_type in ("pdf", "image")
                                  and any(any(mark in warning for mark in ocr_markers)
                                          for warning in parsed.warnings)))
        run.ocr_failed = bool(run.ocr_attempted and parsed.needs_review)
        run.predicted_type = doc.document_type or ""
        run.predicted_category_id = doc.suggested_category_id
        run.candidate_values = candidate_values
        threshold = settings.REVIEW_THRESHOLD if hint_cat else settings.AUTO_ARCHIVE_THRESHOLD
        if (direct_ok or (not parsed.needs_review and not field_issues)) and cls.confidence >= threshold:
            self.archive_auto(db, doc, cls, probe_name=probe_name)
            if count_job:
                self._bump(db, job_id, "archived")
        else:
            doc.status = STATUS_NEED_REVIEW
            db.commit()
            if count_job:
                self._bump(db, job_id, "need_review")
        run.document_type = doc.document_type or "未识别"
        run.status = doc.status
        run.duration_ms = int((time.perf_counter() - run_started) * 1000)
        run.ended_at = datetime.now()
        db.commit()
        return doc

    def archive_auto(self, db: Session, doc: Document, cls, probe_name: str | None = None) -> None:
        db.flush()
        # 命中的样本/模板记一票：学习页靠它判断哪条记忆在真正干活
        record_hit(db, cls.detail)
        ext = Path(doc.current_path).suffix
        fields_map = self._fields_map(db, doc)
        choice = naming.resolve_choice(db, doc.document_type)
        # 兜底原名用清洗后的名字（副本 / (1) 不该被拼进归档文件名）
        original = Path(probe_name or doc.original_filename).stem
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
        base = rules_service.apply_filename_rules(db, base).strip() or base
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
        original = Path(rules_service.apply_filename_rules(db, doc.original_filename or "")
                        or doc.original_filename).stem
        new_name = render_name(choice.pattern, self._fields_map(db, doc), src.suffix,
                               doc.document_type, cat.path if cat else "", datetime.now(),
                               original, aliases=aliases)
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
