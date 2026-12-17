"""邮箱接收：IMAP 轮询 → 附件流式落盘（防重名/去重）→ 触发整理。

主题路由：`整理[分类名]: 说明` → 附件按该分类提示归档（发件人白名单内的可信来源）。
"""
from __future__ import annotations

import email
import imaplib
import threading
from datetime import datetime
from email.header import decode_header
from pathlib import Path

from backend.config import settings
from backend.services import maintenance
from backend.services.parser import get_file_type
from backend.utils.fs import safe_filename, unique_filename
from backend.utils.logger import get_logger

logger = get_logger("email")

_thread: threading.Thread | None = None
_stop = threading.Event()
_active_cfg: tuple | None = None
_poll_lock = threading.Lock()
_status: dict = {"running": False, "last_poll": None, "last_new": 0, "error": ""}


def _decoded(value: str | None) -> str:
    if not value:
        return ""
    out = ""
    for text, enc in decode_header(value):
        if isinstance(text, bytes):
            try:
                out += text.decode(enc or "utf-8", "ignore")
            except LookupError:
                out += text.decode("utf-8", "ignore")
        else:
            out += text
    return out.strip()


def _seen_file() -> Path:
    return settings.log_dir.parent / "email_seen.txt"


def _load_seen() -> set[str]:
    f = _seen_file()
    return set(f.read_text(encoding="utf-8").split()) if f.exists() else set()


def _save_seen(ids: set[str]) -> None:
    ids = set(list(ids)[-5000:])
    _seen_file().write_text("\n".join(sorted(ids)), encoding="utf-8")


def _connect() -> imaplib.IMAP4:
    connection = imaplib.IMAP4_SSL if settings.EMAIL_SSL else imaplib.IMAP4
    m = connection(settings.EMAIL_IMAP_HOST, settings.EMAIL_IMAP_PORT, timeout=20)
    try:
        m.login(settings.EMAIL_USER, settings.EMAIL_PASSWORD)
        if m.select("INBOX")[0] != "OK":
            raise RuntimeError("无法打开收件箱")
    except Exception:
        m.shutdown()
        raise
    return m


def _category_hint(subject: str) -> str:
    prefix = settings.EMAIL_SUBJECT_PREFIX or "整理"
    if prefix and subject.startswith(prefix):
        rest = subject[len(prefix):]
        if rest.startswith("["):
            name, _, _ = rest[1:].partition("]")
            return name.strip()
    return ""


def _whitelisted(sender: str) -> bool:
    wl = [x.strip().lower() for x in (settings.EMAIL_SENDER_WHITELIST or "").split(",") if x.strip()]
    return (not wl) or any(w in sender.lower() for w in wl)


def _extract_attachments(msg, hint: str, saved: list[Path], hints: dict[str, str]) -> None:
    for part in msg.walk():
        if part.get_content_maintype() == "multipart":
            continue
        fname = _decoded(part.get_filename(" "))
        if not fname:
            continue
        if get_file_type(Path(fname)) == "unknown":
            logger.info("跳过不支持的附件类型: %s", fname)
            continue
        payload = part.get_payload(decode=True) or b""
        if not payload:
            continue
        if len(payload) > settings.MAX_UPLOAD_MB * 1024 * 1024:
            logger.warning("跳过超大邮件附件 (%s bytes): %s", len(payload), fname)
            continue
        target = unique_filename(settings.inbox_root, safe_filename(Path(fname).stem, Path(fname).suffix))
        target.write_bytes(payload)
        saved.append(target)
        if hint:
            hints[str(target)] = hint


def _is_seen(key: str) -> bool:
    global _seen_cache
    if _seen_cache is None:
        _seen_cache = _load_seen()
    return key in _seen_cache


def test_connection() -> dict:
    """只测试 IMAP 登录与收件箱状态，不下载附件、不标记已读、不入队。"""
    with _poll_lock:
        m = _connect()
        try:
            typ, data = m.uid("search", None, "UNSEEN")
            if typ != "OK":
                raise RuntimeError("查询未读邮件失败")
            ids = data[0].split() if data and data[0] else []
            return {"unseen": len(ids)}
        finally:
            try:
                m.logout()
            except Exception:  # noqa: BLE001
                pass


def poll_once() -> list[Path]:
    """立即收取和后台轮询串行执行，后台异常由调度循环接收。"""
    with maintenance.access(), _poll_lock:
        return _poll()


def _poll() -> list[Path]:
    if not (settings.EMAIL_ENABLED and settings.EMAIL_IMAP_HOST and settings.EMAIL_USER):
        return []
    from backend.database import SessionLocal
    from backend.services.pipeline import pipeline

    saved: list[Path] = []
    hints: dict[str, str] = {}
    pending = []
    error = ""
    try:
        m = _connect()
        try:
            typ, data = m.uid("search", None, "UNSEEN")
            if typ != "OK":
                raise RuntimeError("查询未读邮件失败")
            ids = data[0].split() if data and data[0] else []
            for uid in ids:
                key = f"{settings.EMAIL_USER}:{uid.decode()}"
                if _is_seen(key):
                    continue
                typ, msgdata = m.uid("fetch", uid, "(BODY.PEEK[])")
                if typ != "OK" or not msgdata or not isinstance(msgdata[0], tuple):
                    error = "部分邮件读取失败，未收取的邮件将在下次重试"
                    continue
                msg = email.message_from_bytes(msgdata[0][1])
                sender = _decoded(msg.get("From", ""))
                subject = _decoded(msg.get("Subject", ""))
                if not _whitelisted(sender):
                    logger.info("忽略白名单外发件人: %s", sender)
                    continue
                hint = _category_hint(subject)
                before = len(saved)
                _extract_attachments(msg, hint, saved, hints)
                pending.append((uid, key, len(saved) > before))
            # 只有整批附件已入队才确认邮件，失败时保留未读状态。
            if saved:
                with SessionLocal() as db:
                    pipeline.start_files_job(db, saved, kind="email", source="email", hints=hints)
            for uid, key, has_files in pending:
                _mark_seen(key)
                if has_files:
                    try:
                        m.uid("store", uid, "+FLAGS", "\\Seen")
                    except Exception:  # noqa: BLE001
                        pass
        finally:
            try:
                m.logout()
            except Exception:  # noqa: BLE001
                pass
        if error:
            raise RuntimeError(error)
    except Exception as e:  # noqa: BLE001
        logger.warning("邮箱轮询失败: %s", e)
        _status.update(last_poll=datetime.now().isoformat(timespec="seconds"),
                       last_new=0, error=str(e))
        raise
    _status.update(last_poll=datetime.now().isoformat(timespec="seconds"),
                   last_new=len(saved), error=error)
    return saved


_seen_cache: set[str] | None = None


def _mark_seen(key: str) -> None:
    global _seen_cache
    if _seen_cache is None:
        _seen_cache = _load_seen()
    _seen_cache.add(key)
    _save_seen(_seen_cache)


def _loop(stop: threading.Event) -> None:
    while not stop.is_set():
        try:
            poll_once()
        except Exception:  # 错误已记录，临时断网后下一轮继续
            pass
        stop.wait(max(30, settings.EMAIL_POLL_INTERVAL))
    if stop is _stop:
        _status["running"] = False


def start() -> bool:
    global _thread, _stop, _active_cfg
    cfg = (settings.EMAIL_IMAP_HOST, settings.EMAIL_IMAP_PORT, settings.EMAIL_SSL,
           settings.EMAIL_USER, settings.EMAIL_POLL_INTERVAL)
    if _thread and _thread.is_alive():
        if _active_cfg == cfg:
            return True
        stop()
    _stop = threading.Event()
    _active_cfg = cfg
    _thread = threading.Thread(target=_loop, args=(_stop,), name="email-ingest", daemon=True)
    _status["running"] = True
    _thread.start()
    return True


def stop() -> None:
    global _active_cfg
    _stop.set()
    if _thread and _thread.is_alive():
        _thread.join(timeout=2)
    _active_cfg = None


def sync_from_settings() -> bool:
    if settings.EMAIL_ENABLED and settings.EMAIL_IMAP_HOST:
        return start()
    stop()
    return False


def get_status() -> dict:
    return dict(_status)
