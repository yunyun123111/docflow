"""T13 排他锁等待：共享持有期间排他等待成功、超时 409、排他等待时新共享请求排队。"""
from __future__ import annotations

import threading
import time

import pytest

from backend.services import maintenance


def test_exclusive_waits_for_shared_holder_then_succeeds():
    order: list[str] = []
    with maintenance.access():
        def worker():
            with maintenance.access(exclusive=True, timeout=2.0):
                order.append("exclusive")
        t = threading.Thread(target=worker)
        t.start()
        time.sleep(0.3)
        assert order == []          # 共享还持有时排他只能等
    t.join(timeout=2)
    assert order == ["exclusive"]
    assert maintenance.stats()["active"] == 0 and not maintenance.stats()["exclusive"]


def test_exclusive_timeout_raises_busy_and_releases_queue():
    with maintenance.access():
        t0 = time.monotonic()
        with pytest.raises(maintenance.Busy):
            with maintenance.access(exclusive=True, timeout=0.2):
                pass
        elapsed = time.monotonic() - t0
        assert elapsed >= 0.18
        # 超时后等待队列必须清空，不能卡住后续请求
        assert maintenance.stats()["waiting_exclusive"] == 0
    with maintenance.access(exclusive=True, timeout=1.0):
        pass
    assert maintenance.stats()["active"] == 0


def test_shared_queues_while_exclusive_waits():
    """排他等待期间新来的共享请求必须排在排他后面，不能插队饿死排他。"""
    order: list[str] = []
    started = threading.Event()
    release_shared = threading.Event()

    def holder():
        with maintenance.access():
            started.set()
            release_shared.wait(3)

    def exclusive_waiter():
        with maintenance.access(exclusive=True, timeout=3.0):
            order.append("exclusive")
            time.sleep(0.15)

    def shared_late():
        # 比排他晚发起；应等排他结束后才进入
        with maintenance.access():
            order.append("shared")

    h = threading.Thread(target=holder)
    h.start()
    assert started.wait(1)
    try:
        e = threading.Thread(target=exclusive_waiter)
        e.start()
        time.sleep(0.1)            # 确保排他已进入等待队列
        assert maintenance.stats()["waiting_exclusive"] == 1
        s = threading.Thread(target=shared_late)
        s.start()
        time.sleep(0.15)
        assert maintenance.stats()["waiting_shared"] == 1   # 共享确实在排队
    finally:
        release_shared.set()
    h.join(timeout=3)
    e.join(timeout=3)
    s.join(timeout=3)
    assert order == ["exclusive", "shared"]
    assert maintenance.stats() == {"active": 0, "exclusive": False,
                                   "waiting_exclusive": 0, "waiting_shared": 0}


def test_api_returns_409_when_exclusive_lock_times_out(client, monkeypatch):
    from backend.config import settings

    monkeypatch.setattr(settings, "MAINTENANCE_LOCK_TIMEOUT", 0.15, raising=False)
    with maintenance.access():
        r = client.post("/api/system/repair/vacuum")
    assert r.status_code == 409
    assert "正在" in r.json()["detail"]
    assert maintenance.stats()["active"] == 0