"""桌面壳：桥接对象必须可被 pywebview 安全反射；窗口卡死要能自动退到浏览器界面。"""
from __future__ import annotations

import sys
import threading
import types

import pytest


# ---------- pywebview 反射的等价复刻（webview/util.py: get_functions） ----------
def crawl(obj, prefix="", depth=0, seen=None, out=None):
    seen = set() if seen is None else seen
    out = [] if out is None else out
    if id(obj) in seen or depth > 6:
        return out
    seen.add(id(obj))
    for name in dir(obj):
        if name.startswith("_"):
            continue
        full = f"{prefix}.{name}" if prefix else name
        try:
            attr = getattr(obj, name)
        except Exception:      # noqa: BLE001
            continue
        if callable(attr) or isinstance(attr, (str, int, float, bool, type(None))):
            continue
        out.append(full)
        crawl(attr, full, depth + 1, seen, out)
    return out


def test_bridge_is_reflection_safe():
    import desktop_app

    bridge = desktop_app.Bridge(desktop_app.Log(None))
    assert crawl(bridge) == []


def test_crawler_detects_the_original_bug():
    """守卫本身要有效：把 Window 挂到桥上就该被爬出来（这正是“无响应”的成因）。"""

    class Native:
        @property
        def CoreWebView2(self):  # noqa: N802
            raise ValueError("can only be accessed from the UI thread")

    class Window:
        native = Native()

    class BadBridge:
        def __init__(self):
            self.window = Window()

    names = crawl(BadBridge())
    assert any("window" in n for n in names)


# ---------- run_window 走 expose，不走 js_api ----------
class _Event:
    def __init__(self):
        self.handlers = []

    def __iadd__(self, fn):
        self.handlers.append(fn)
        return self

    def fire(self, *args, **kwargs):
        results = []
        for fn in self.handlers:
            results.append(fn(*args, **kwargs))
        return results


class _Events:
    def __init__(self):
        self.loaded = _Event()
        self.closed = _Event()
        self.closing = _Event()


class _FakeWindow:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.events = _Events()
        self.exposed: list[str] = []
        self.loaded_urls: list[str] = []
        self.hidden = False
        self.shown = False
        self.restored = False
        self.destroyed = False
        self.closing_results: list = []

    def expose(self, *fns):
        self.exposed.extend(f.__name__ for f in fns)

    def load_url(self, url):
        self.loaded_urls.append(url)
        self.events.loaded.fire()

    def evaluate_js(self, script):
        return None

    def hide(self):
        self.hidden = True

    def show(self):
        self.hidden = False
        self.shown = True

    def restore(self):
        self.restored = True

    def destroy(self):
        # 真 pywebview 里关闭/销毁窗口都会先触发 closing；返回 False 会取消销毁
        self.closing_results = self.events.closing.fire()
        if False in self.closing_results:
            return
        self.destroyed = True


class _FakeServer:
    thread = None

    def __init__(self, port: int = 9):
        self.port = port
        self.started = False
        self.stopped = False

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True


@pytest.fixture()
def fake_webview(monkeypatch, tmp_path):
    created: list[_FakeWindow] = []
    mod = types.ModuleType("webview")
    mod.settings = {}
    mod.windows = []

    def create_window(*args, **kwargs):
        win = _FakeWindow(**kwargs)
        created.append(win)
        mod.windows.append(win)
        return win

    def start(*args, **kwargs):
        # 模拟真实时序：导航完成后 pywebview 注入 JS 并触发 loaded，然后窗口被关闭、start 返回
        created[0].events.loaded.fire()

    mod.create_window = create_window
    mod.start = start
    monkeypatch.setitem(sys.modules, "webview", mod)
    monkeypatch.setattr("desktop_app.apply_webview_flags", lambda: "")
    monkeypatch.setattr("backend.config.BASE_DIR", tmp_path, raising=False)
    monkeypatch.delenv("DOCFLOW_SHELL", raising=False)
    monkeypatch.setenv("DOCFLOW_TRAY", "0")      # 默认关闭真实托盘，托盘行为用例单独开
    return created


def test_run_window_exposes_methods_without_js_api(fake_webview, monkeypatch):
    import desktop_app

    server = _FakeServer()
    opened = []
    monkeypatch.setattr(desktop_app.webbrowser, "open", lambda u: opened.append(u))
    assert desktop_app.run_window("http://127.0.0.1:9", desktop_app.Log(None), server) == 0
    win = fake_webview[0]
    assert "js_api" not in win.kwargs
    assert sorted(win.exposed) == sorted(
        ["info", "pick_directory", "quit", "open_document", "open_external", "reveal_document"])
    assert opened == []            # 窗口正常，不该去开浏览器
    assert server.stopped is True
    assert desktop_app._read_window_state(desktop_app.Log(None))["pending"] is False


def test_watchdog_falls_back_and_blocks_next_launch(monkeypatch, tmp_path):
    import desktop_app

    monkeypatch.setattr("backend.config.BASE_DIR", tmp_path, raising=False)
    log_lines = []
    log = desktop_app.Log(None)
    monkeypatch.setattr(log, "__call__", lambda msg: log_lines.append(msg))
    opened = []
    monkeypatch.setattr(desktop_app.webbrowser, "open", lambda u: opened.append(u))

    ok = desktop_app.watch_window_ready(threading.Event(), threading.Event(), log,
                                        "http://127.0.0.1:9", timeout=0.2)
    assert ok is False
    assert opened == ["http://127.0.0.1:9"]
    assert desktop_app.shell_mode(log) == "browser"          # 下次启动不再赌原生窗口
    monkeypatch.setenv("DOCFLOW_SHELL", "webview")
    assert desktop_app.shell_mode(log) == "webview"          # 但保留手动重试的逃生口


def test_watchdog_stays_quiet_when_window_loads(monkeypatch, tmp_path):
    import desktop_app

    monkeypatch.setattr("backend.config.BASE_DIR", tmp_path, raising=False)
    opened = []
    monkeypatch.setattr(desktop_app.webbrowser, "open", lambda u: opened.append(u))
    ready = threading.Event()
    ready.set()
    assert desktop_app.watch_window_ready(ready, threading.Event(), desktop_app.Log(None),
                                          "http://127.0.0.1:9", timeout=0.3) is True
    assert opened == []


def test_pending_attempt_from_previous_hang_forces_browser(monkeypatch, tmp_path):
    """上次进程被强杀（窗口卡死典型结局）→ 本次直接浏览器界面。"""
    import desktop_app

    monkeypatch.setattr("backend.config.BASE_DIR", tmp_path, raising=False)
    monkeypatch.delenv("DOCFLOW_SHELL", raising=False)
    log = desktop_app.Log(None)
    desktop_app._write_window_state(log, pending=True, blocked=False, reason="窗口启动中")
    assert desktop_app.shell_mode(log) == "browser"


# ---------- pick_directory：按已装 pywebview 的真实签名传参 ----------
class _Win6:
    """pywebview 6.x：create_file_dialog 已经没有 title 形参，传了就是 TypeError。"""

    def __init__(self, chosen):
        self.chosen = chosen
        self.calls: dict = {}

    def create_file_dialog(self, dialog_type=10, directory="", allow_multiple=False,
                           save_filename="", file_types=()):
        self.calls = {"dialog_type": dialog_type, "directory": directory}
        return self.chosen


class _Win5(_Win6):
    """pywebview 5.x：还有 title，得继续带上。"""

    def create_file_dialog(self, dialog_type=10, directory="", allow_multiple=False,
                           save_filename="", file_types=(), title=""):
        super().create_file_dialog(dialog_type, directory, allow_multiple, save_filename, file_types)
        self.calls["title"] = title
        return self.chosen


def _fake_webview(monkeypatch):
    import enum

    class FileDialog(enum.IntEnum):
        OPEN = 10
        FOLDER = 20
        SAVE = 30

    mod = types.ModuleType("webview")
    mod.FileDialog = FileDialog
    monkeypatch.setitem(sys.modules, "webview", mod)
    return FileDialog


def test_pick_directory_matches_installed_signature(monkeypatch, tmp_path):
    import desktop_app

    folder = _fake_webview(monkeypatch).FOLDER
    target = tmp_path / "归档"
    target.mkdir()

    win = _Win6([str(target)])
    bridge = desktop_app.Bridge(desktop_app.Log(None))
    monkeypatch.setattr(bridge, "_win", lambda: win)
    assert bridge.pick_directory("选择归档根目录", str(tmp_path)) == {"ok": True, "path": str(target)}
    assert win.calls["dialog_type"] == folder
    assert win.calls["directory"] == str(tmp_path)     # 直接开在当前配置的目录

    win5 = _Win5([str(target)])
    monkeypatch.setattr(bridge, "_win", lambda: win5)
    assert bridge.pick_directory("选择待整理目录", str(tmp_path))["ok"] is True
    assert win5.calls["title"] == "选择待整理目录"


def test_pick_directory_without_window_or_on_cancel(monkeypatch):
    import desktop_app

    _fake_webview(monkeypatch)
    bridge = desktop_app.Bridge(desktop_app.Log(None))
    monkeypatch.setattr(bridge, "_win", lambda: None)
    assert bridge.pick_directory()["ok"] is False

    monkeypatch.setattr(bridge, "_win", lambda: _Win6(None))   # 用户按了取消
    r = bridge.pick_directory("选择目录", "")
    assert r == {"ok": True, "path": ""}


def test_run_window_defer_start_shows_splash_then_loads_url(monkeypatch, tmp_path):
    """先弹出内联启动动画页，后台服务就绪后再在同一窗口切到正式 URL。"""
    import desktop_app

    created: list[_FakeWindow] = []
    mod = types.ModuleType("webview")
    mod.settings = {}
    mod.windows = []

    def create_window(*args, **kwargs):
        win = _FakeWindow(**kwargs)
        created.append(win)
        mod.windows.append(win)
        return win

    def start(*args, **kwargs):
        win = created[0]
        win.events.loaded.fire()                 # 先触发启动动画页自己的 loaded
        for _ in range(100):
            if win.loaded_urls:
                break
            threading.Event().wait(0.02)

    mod.create_window = create_window
    mod.start = start
    monkeypatch.setitem(sys.modules, "webview", mod)
    monkeypatch.setattr("desktop_app.apply_webview_flags", lambda: "")
    monkeypatch.setattr("backend.config.BASE_DIR", tmp_path, raising=False)
    monkeypatch.delenv("DOCFLOW_SHELL", raising=False)
    monkeypatch.setenv("DOCFLOW_TRAY", "0")
    monkeypatch.setattr(desktop_app, "wait_ready", lambda url, timeout=90, log=None: True)

    server = _FakeServer(port=18888)
    assert desktop_app.run_window("http://127.0.0.1:18888", desktop_app.Log(None),
                                  server, defer_start=True) == 0
    win = created[0]
    assert win.kwargs["html"] == desktop_app.SPLASH_HTML
    assert "url" not in win.kwargs
    assert server.started is True
    assert win.loaded_urls == ["http://127.0.0.1:18888"]
    assert server.stopped is True
    assert desktop_app._read_window_state(desktop_app.Log(None))["pending"] is False


def test_port_busy_detects_bound_and_free_ports():
    import socket

    import desktop_app

    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    s.listen(1)
    port = s.getsockname()[1]
    try:
        assert desktop_app.port_busy("127.0.0.1", port) is True
    finally:
        s.close()
    assert desktop_app.port_busy("127.0.0.1", port) is False


def test_window_state_self_heals_after_single_failure(monkeypatch, tmp_path):
    """单次超时/异常只退回浏览器一次，下次自动恢复原生窗口；连续两次才保持浏览器模式。"""
    import desktop_app

    monkeypatch.setattr("backend.config.BASE_DIR", tmp_path, raising=False)
    monkeypatch.delenv("DOCFLOW_SHELL", raising=False)
    log = desktop_app.Log(None)
    monkeypatch.setattr(desktop_app.webbrowser, "open", lambda u: None)

    # 第 1 次超时：下次退回浏览器，但自动复位，再下次恢复 webview
    assert desktop_app.watch_window_ready(threading.Event(), threading.Event(), log,
                                          "http://127.0.0.1:9", timeout=0.05) is False
    assert desktop_app.shell_mode(log) == "browser"
    assert desktop_app.shell_mode(log) == "webview"

    # 第 2 次超时（累计 fails == 2）：持续留在浏览器模式
    assert desktop_app.watch_window_ready(threading.Event(), threading.Event(), log,
                                          "http://127.0.0.1:9", timeout=0.05) is False
    assert desktop_app.shell_mode(log) == "browser"
    assert desktop_app.shell_mode(log) == "browser"


def test_existing_instance_focuses_window_without_opening_browser(monkeypatch, tmp_path):
    """已有桌面窗口存活时，二次启动直接唤醒原生窗口，不再打开浏览器。"""
    import desktop_app

    log = desktop_app.Log(None)
    lock = desktop_app.InstanceLock(tmp_path / ".lock", log)
    lock.acquire(18756)
    opened = []
    focused = []
    monkeypatch.setattr(desktop_app.webbrowser, "open", lambda u: opened.append(u))
    monkeypatch.setattr(desktop_app, "_focus_process_window",
                        lambda pid: focused.append(pid) or True)

    assert desktop_app._handle_existing_instance(lock.read(), lock, log) is True
    assert focused == [lock.read()["pid"]]
    assert opened == []


def test_existing_instance_recovers_when_old_process_just_exited(monkeypatch, tmp_path):
    """旧实例刚在关停途中、很快退出并释放端口时，应清理锁并继续启动新窗口。"""
    import desktop_app

    log = desktop_app.Log(None)
    lock = desktop_app.InstanceLock(tmp_path / ".lock", log)
    lock.path.write_text('{"pid": 54321, "port": 18756}', encoding="utf-8")
    opened = []
    monkeypatch.setattr(desktop_app.webbrowser, "open", lambda u: opened.append(u))
    monkeypatch.setattr(desktop_app, "_focus_process_window", lambda pid: False)
    monkeypatch.setattr(desktop_app, "pid_alive", lambda pid: False)

    assert desktop_app._handle_existing_instance(lock.read(), lock, log) is False
    assert not lock.path.exists()
    assert opened == []


@pytest.mark.parametrize("argument, opens_browser", [("--serve", False), ("--no-window", True)])
def test_serve_runs_without_opening_a_browser(argument, opens_browser, monkeypatch, tmp_path):
    import desktop_app
    from backend.services import brand_guard

    class FinishedServer(_FakeServer):
        def __init__(self, host, port, log):
            super().__init__(port)
            self.thread = types.SimpleNamespace(is_alive=lambda: False)

    opened = []
    monkeypatch.setattr("backend.config.BASE_DIR", tmp_path)
    monkeypatch.setattr(brand_guard, "enforce", lambda: None)
    monkeypatch.setattr(brand_guard, "blocked", lambda: (False, ""))
    monkeypatch.setattr(brand_guard, "report", lambda: {})
    monkeypatch.setattr(desktop_app, "Server", FinishedServer)
    monkeypatch.setattr(desktop_app, "wait_ready", lambda *args: True)
    monkeypatch.setattr(desktop_app, "free_port", lambda port, host: port)
    monkeypatch.setattr(desktop_app, "local_ip", lambda: "127.0.0.1")
    monkeypatch.setattr(desktop_app.webbrowser, "open", opened.append)
    assert desktop_app.main([argument, "--port", "18888"]) == 0
    assert bool(opened) is opens_browser


# ---------- 关闭最小化到托盘 ----------
class _FakeTray:
    def __init__(self, window, log, on_quit):
        self.window = window
        self.log = log
        self.on_quit_cb = on_quit
        self.hide_calls = 0
        self.stop_calls = 0

    def start(self):
        return True

    def hide_to_tray(self):
        self.hide_calls += 1

    def stop(self):
        self.stop_calls += 1


def test_tray_enabled_env_switch(monkeypatch):
    import os

    import desktop_app

    if os.name != "nt":
        pytest.skip("托盘仅 Windows 启用")
    monkeypatch.delenv("DOCFLOW_TRAY", raising=False)
    assert desktop_app.tray_enabled() is True
    for value in ("0", "false", "OFF", "no"):
        monkeypatch.setenv("DOCFLOW_TRAY", value)
        assert desktop_app.tray_enabled() is False
    monkeypatch.setenv("DOCFLOW_TRAY", "1")
    assert desktop_app.tray_enabled() is True


def test_closing_window_hides_to_tray_and_tray_quit_exits(fake_webview, monkeypatch):
    import desktop_app

    monkeypatch.delenv("DOCFLOW_TRAY", raising=False)
    trays: list[_FakeTray] = []
    bridges = []
    base_bridge = desktop_app.Bridge

    class TrackBridge(base_bridge):
        def __init__(self, log):
            super().__init__(log)
            bridges.append(self)

    def fake_create_tray(window, log, on_quit):
        tray = _FakeTray(window, log, on_quit)
        trays.append(tray)
        return tray

    monkeypatch.setattr(desktop_app, "Bridge", TrackBridge)
    monkeypatch.setattr(desktop_app, "create_tray", fake_create_tray)

    win = fake_webview  # 占位，下面用 sys.modules 里的真实 start
    mod = sys.modules["webview"]

    def start(*args, **kwargs):
        w = mod.windows[0]
        w.events.loaded.fire()
        # 点右上角关闭：closing 返回 False → 窗口不关闭，改由托盘隐藏
        assert w.events.closing.fire() == [False]
        assert w.destroyed is False
        assert trays[0].hide_calls == 1
        # 托盘「打开主界面」
        trays[0].window.show()
        trays[0].window.restore()
        assert w.shown is True and w.restored is True
        # 托盘「退出 DocFlow」：放行 closing 并真正销毁窗口
        trays[0].on_quit_cb()
        assert w.destroyed is True
        assert w.closing_results == [None]

    monkeypatch.setattr(mod, "start", start)
    closed_called = []
    server = _FakeServer()
    assert desktop_app.run_window("http://127.0.0.1:9", desktop_app.Log(None), server,
                                  on_close=lambda: closed_called.append(1)) == 0
    assert len(trays) == 1 and trays[0].stop_calls >= 1
    assert server.stopped is True
    assert closed_called == [1]
    # 桥接对象的 _quit_hook 必须以下划线开头，且退出按钮要走真正退出
    assert len(bridges) == 1
    assert crawl(bridges[0]) == []


def test_bridge_quit_uses_hook_when_present(monkeypatch):
    import desktop_app

    bridge = desktop_app.Bridge(desktop_app.Log(None))
    hit = threading.Event()
    bridge._quit_hook = hit.set
    assert bridge.quit() == {"ok": True}
    assert hit.wait(2)
    assert crawl(bridge) == []


def test_tray_start_failure_falls_back_quietly(monkeypatch, capsys):
    import desktop_app

    class BrokenIcon:
        def __init__(self, *args, **kwargs):
            raise RuntimeError("no tray")

    broken = types.SimpleNamespace(Icon=BrokenIcon, Menu=lambda *a: None, MenuItem=lambda *a, **k: None)
    monkeypatch.setitem(sys.modules, "pystray", broken)
    assert desktop_app.create_tray(_FakeWindow(), desktop_app.Log(None), lambda: None) is None
    assert "系统托盘初始化失败" in capsys.readouterr().out
