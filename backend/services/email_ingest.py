"""邮箱接收：IMAP 轮询 → 附件流式落盘（防重名/去重）→ 触发整理。

主题路由：`整理[分类名]: 说明` → 附件按该分类提示归档（发件人白名单内的可信来源）。
"""
from __future__ import annotations

import email
import base64
import binascii
import imaplib
import io
import os
import quopri
import tempfile
import threading
from datetime import datetime
from email.header import decode_header
from email.parser import BytesFeedParser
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


def _send_imap_id(m: imaplib.IMAP4) -> None:
    """登录后发送 IMAP ID 命令（RFC 2971）。

    163/188 等网易邮箱在 SELECT 前缺少 ID 信息会返回 "SELECT Unsafe Login"。
    imaplib 的 Commands 表不包含 ID（_simple_command 会直接 KeyError），
    所以这里手动构造原始命令字节发送；服务器不支持时静默忽略，不阻断收件。
    """
    try:
        from backend.config import VERSION

        tag = m._new_tag()
        params = (
            f'"name" "DocFlow" "version" "{VERSION}" "vendor" "DocFlow" '
            f'"support-email" "support@docflow.local"'
        ).encode("ascii", "replace")
        m.send(tag + b" ID (" + params + b")\r\n")
        typ, data = m._get_tagged_response(tag)
        if typ == "OK":
            logger.info("IMAP ID 信息已发送（RFC 2971）")
        else:
            logger.debug("IMAP ID 服务器未接受: %s %s", typ, data)
    except Exception as e:  # noqa: BLE001
        logger.debug("IMAP ID 命令发送失败（忽略，继续）: %s", e)


def _connect() -> imaplib.IMAP4:
    connection = imaplib.IMAP4_SSL if settings.EMAIL_SSL else imaplib.IMAP4
    m = connection(settings.EMAIL_IMAP_HOST, settings.EMAIL_IMAP_PORT, timeout=20)
    try:
        m.login(settings.EMAIL_USER, settings.EMAIL_PASSWORD)
        # 网易（163/188 等）要求登录后、SELECT 前带上 IMAP ID 信息
        _send_imap_id(m)
        typ, data = m.select("INBOX")
        if typ != "OK":
            # 把服务端原始错误透出，便于定位（如 163 的 "SELECT Unsafe Login"）
            parts: list[str] = []
            for item in (data or []):
                if isinstance(item, bytes):
                    parts.append(item.decode("utf-8", "ignore"))
                elif item is not None:
                    parts.append(str(item))
            detail = " ".join(p for p in parts if p).strip() or "SELECT failed"
            raise RuntimeError(f"IMAP 选择收件箱失败：{detail}")
    except Exception:
        try:
            m.shutdown()
        except Exception:  # noqa: BLE001
            pass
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


def _write_part_stream(part, target: Path) -> tuple[bool, int]:
    """分块解码 MIME 附件到临时文件；超限时马上停止并删除半成品。"""
    payload = part.get_payload(decode=False)
    if not isinstance(payload, str) or not payload:
        return False, 0
    limit = settings.MAX_UPLOAD_MB * 1024 * 1024
    encoding = (part.get("Content-Transfer-Encoding") or "").strip().lower()
    temp_path = target.with_name(target.name + ".part")
    total = 0

    def write_bytes(out, block: bytes) -> bool:
        nonlocal total
        total += len(block)
        if total > limit:
            return False
        out.write(block)
        return True

    try:
        with temp_path.open("xb") as out:
            if encoding == "base64":
                carry = b""
                for pos in range(0, len(payload), 64 * 1024):
                    carry += payload[pos:pos + 64 * 1024].encode("ascii", "ignore").translate(None, b" \t\r\n")
                    block_len = (len(carry) // 4) * 4
                    if block_len:
                        block, carry = carry[:block_len], carry[block_len:]
                        if not write_bytes(out, base64.b64decode(block)):
                            return False, total
                if carry and not write_bytes(out, base64.b64decode(carry)):
                    return False, total
            elif encoding == "quoted-printable":
                for line in io.StringIO(payload):
                    if not write_bytes(out, quopri.decodestring(line.encode("ascii", "replace"))):
                        return False, total
            else:
                charset = part.get_content_charset() or "utf-8"
                for pos in range(0, len(payload), 64 * 1024):
                    piece = payload[pos:pos + 64 * 1024]
                    try:
                        block = piece.encode(charset, "replace")
                    except LookupError:
                        block = piece.encode("utf-8", "replace")
                    if not write_bytes(out, block):
                        return False, total
            out.flush()
            os.fsync(out.fileno())
        if total == 0:
            return False, 0
        os.replace(temp_path, target)
        return True, total
    finally:
        temp_path.unlink(missing_ok=True)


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
        target = unique_filename(settings.inbox_root, safe_filename(Path(fname).stem, Path(fname).suffix))
        try:
            written, size = _write_part_stream(part, target)
        except (OSError, ValueError, binascii.Error) as exc:
            logger.warning("邮件附件解码/落盘失败 %s: %s", fname, exc)
            continue
        if not written:
            logger.warning("跳过空附件或超大附件（限制 %s MB）：%s", settings.MAX_UPLOAD_MB, fname)
            continue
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
                fetch_error = ""
                settings.temp_dir.mkdir(parents=True, exist_ok=True)
                fd, spool_name = tempfile.mkstemp(prefix="mail-", suffix=".eml", dir=settings.temp_dir)
                spool = Path(spool_name)
                try:
                    offset = 0
                    chunk_size = 64 * 1024
                    with os.fdopen(fd, "wb") as out:
                        while True:
                            typ, msgdata = m.uid("fetch", uid, f"(BODY.PEEK[]<{offset}.{chunk_size}>)")
                            if typ != "OK" or not msgdata or not isinstance(msgdata[0], tuple):
                                fetch_error = "部分邮件读取失败，未收取的邮件将在下次重试"
                                break
                            block = msgdata[0][1]
                            if not block:
                                break
                            out.write(block)
                            offset += len(block)
                            if offset > settings.MAX_UPLOAD_MB * 1024 * 1024:
                                fetch_error = "邮件正文超过本机单附件大小上限，已跳过"
                                break
                            if len(block) < chunk_size or len(block) > chunk_size:
                                break
                    if fetch_error:
                        error = fetch_error
                        continue
                    parser = BytesFeedParser()
                    with spool.open("rb") as source:
                        while block := source.read(chunk_size):
                            parser.feed(block)
                    msg = parser.close()
                finally:
                    spool.unlink(missing_ok=True)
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
