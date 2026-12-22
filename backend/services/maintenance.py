"""单进程内协调后台写入、前台请求和整库操作。

规则：
- 普通请求（共享）可并发；整库操作（排他：备份/恢复/撤销/修复）要求无其他活跃请求。
- 冲突时不再立刻 409，而是等待（默认 8 秒，settings.MAINTENANCE_LOCK_TIMEOUT 可配）：
  排他请求等所有共享请求结束；排他等待期间新来的共享请求排队，避免排他请求被饿死。
- 超时仍抛 Busy，由 middleware 转成 409；此时请求尚未执行，客户端重试安全。
"""
from __future__ import annotations

from collections import deque
from contextlib import contextmanager
from threading import Condition, Lock, current_thread, local
from time import monotonic

from backend.config import settings


class Busy(RuntimeError):
    pass


_cond = Condition(Lock())
_active = 0
_exclusive = False
_waiting_exclusive: deque[object] = deque()   # 排他等待队列（FIFO）
_waiting_shared = 0
_tls = local()


def _timeout() -> float:
    try:
        return float(getattr(settings, "MAINTENANCE_LOCK_TIMEOUT", 8.0))
    except (TypeError, ValueError):
        return 8.0


def _token() -> object:
    tok = getattr(_tls, "token", None)
    if tok is None:
        tok = object()
        _tls.token = tok
    return tok


def acquire(exclusive: bool = False, timeout: float | None = None) -> object:
    """获取访问许可；冲突时阻塞等待，超时抛 Busy。返回释放时使用的令牌。"""
    global _active, _exclusive, _waiting_shared
    wait = _timeout() if timeout is None else float(timeout)
    deadline = monotonic() + max(0.0, wait)
    token = _token()
    with _cond:
        if exclusive:
            _waiting_exclusive.append(token)
        else:
            _waiting_shared += 1
        try:
            while True:
                if exclusive:
                    ready = (not _exclusive and _active == 0
                             and bool(_waiting_exclusive) and _waiting_exclusive[0] is token)
                else:
                    ready = (not _exclusive and not _waiting_exclusive)
                if ready:
                    break
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise Busy("正在备份、恢复或处理其他请求，请稍后重试")
                _cond.wait(remaining)
            _active += 1
            _exclusive = exclusive
            return token
        finally:
            if exclusive:
                try:
                    _waiting_exclusive.remove(token)
                except ValueError:
                    pass
            else:
                _waiting_shared = max(0, _waiting_shared - 1)
            _cond.notify_all()


def release(token: object = None, exclusive: bool | None = None) -> None:
    """释放访问许可。exclusive 参数仅为兼容旧调用；优先按令牌对应的模式释放。"""
    global _active, _exclusive
    with _cond:
        if _active > 0:
            _active -= 1
        if exclusive or (exclusive is None and _active == 0):
            _exclusive = False
        _cond.notify_all()


@contextmanager
def access(exclusive: bool = False, timeout: float | None = None):
    token = acquire(exclusive, timeout)
    try:
        yield
    finally:
        release(token, exclusive)


def stats() -> dict:
    """诊断用快照：当前活跃共享数、是否排他、等待队列长度。"""
    with _cond:
        return {"active": _active, "exclusive": _exclusive,
                "waiting_exclusive": len(_waiting_exclusive), "waiting_shared": _waiting_shared}