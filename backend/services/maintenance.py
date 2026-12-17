"""单进程内协调后台写入、前台请求和整库操作。"""
from contextlib import contextmanager
from threading import Lock

_lock = Lock()
_active = 0
_exclusive = False


class Busy(RuntimeError):
    pass


@contextmanager
def access(exclusive=False):
    global _active, _exclusive
    with _lock:
        if _exclusive or (exclusive and _active):
            raise Busy("正在备份、恢复或处理其他请求，请稍后重试")
        _active += 1
        _exclusive = exclusive
    try:
        yield
    finally:
        with _lock:
            _active -= 1
            if exclusive:
                _exclusive = False
