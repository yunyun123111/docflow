# -*- coding: utf-8 -*-
r"""DocFlow 桌面版启动器：双击 DocFlow.exe 就是一个原生窗口应用。

行为
1. 自动挑一个空闲端口，在本进程内起 uvicorn（不弹黑框、不依赖系统 Python）。
2. 用 pywebview（系统 WebView2）打开原生窗口；缺依赖或创建失败时自动回退为浏览器模式。
3. 单实例：再次双击会直接打开已有实例的窗口地址，不重复起服务。
4. 数据目录：打包后在 %LOCALAPPDATA%\DocFlow（换 exe、升级都不丢数据）；源码运行在项目 data/。
5. 关闭窗口默认最小化到系统托盘继续后台运行，托盘菜单可打开主界面或真正退出；
   设 DOCFLOW_TRAY=0 可恢复「关闭窗口即退出」的旧行为。

命令行：
    DocFlow.exe                 桌面窗口（默认）
    DocFlow.exe --serve         只起服务不建窗口（后台/开机自启，用 DOCFLOW_PORT 固定端口）
    DocFlow.exe --lan           监听 0.0.0.0（首次会自动生成访问密码并打印）
    DocFlow.exe --no-window     起服务并打开系统浏览器
"""
from __future__ import annotations

import ctypes
import json
import os
import secrets
import socket
import sys
import threading
import time
import traceback
import urllib.request
import webbrowser
from pathlib import Path
from typing import Any

IS_FROZEN = bool(getattr(sys, "frozen", False))
WINDOW_TITLE = "DocFlow 文流 · 智能文档整理"


# ---------------- 基础工具 ----------------
def _redirect_streams() -> None:
    """窗口版冻结包没有可用控制台：stdout/stderr 要么是 None，要么指向一个随时
    会失效的句柄（PyMuPDF 光打一条弃用警告就能让整份 PDF 解析失败，报 [Errno 22]）。
    所以只要被打包成 exe 就一律接回日志文件，顺便让库日志不再丢。"""
    if not IS_FROZEN:
        return
    try:
        from backend.config import BASE_DIR

        log_dir = BASE_DIR / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        fh = open(log_dir / "server.log", "a", encoding="utf-8", buffering=1)
        sys.stdout = sys.stderr = fh
    except Exception:
        class _Null:
            def write(self, *a, **k): return 0
            def flush(self): pass
        sys.stdout = sys.stderr = _Null()


class Log:
    """桌面启动日志：既打屏也落盘，方便「配置自检」失败时排障。"""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path

    def __call__(self, msg: str) -> None:
        line = f"[{time.strftime('%H:%M:%S')}] {msg}"
        try:
            print(line, flush=True)
        except Exception:
            pass
        if not self.path:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n")
        except OSError:
            pass


def free_port(preferred: int = 0, host: str = "127.0.0.1") -> int:
    raw = os.environ.get("DOCFLOW_PORT", "").strip()
    if raw.isdigit() and 0 < int(raw) < 65536:
        return int(raw)
    if preferred and not port_busy(host, preferred):
        return preferred
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def port_busy(host: str, port: int) -> bool:
    """判断端口是否被占用。本机地址优先 bind 瞬时探测，避免 connect_ex 空等超时。"""
    if host in ("127.0.0.1", "localhost", "0.0.0.0", ""):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                try:
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                except OSError:
                    pass
            try:
                s.bind(("0.0.0.0", port))
                return False
            except OSError:
                return True
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.15)
        return s.connect_ex((host, port)) == 0


def local_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "127.0.0.1"


def pid_alive(pid: int) -> bool:
    """跨平台存活判断。Windows 上绝不能用 os.kill(pid, 0)（会终止目标进程）。"""
    if pid <= 0:
        return False
    if os.name == "nt":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h:
            return False
        try:
            code = ctypes.c_ulong()
            if k32.GetExitCodeProcess(h, ctypes.byref(code)):
                return code.value == STILL_ACTIVE
            return True
        finally:
            k32.CloseHandle(h)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


class InstanceLock:
    """单实例锁：记录 pid + port，供二次启动复用已有服务。"""

    def __init__(self, path: Path, log: Log) -> None:
        self.path = path
        self.log = log

    def read(self) -> dict:
        try:
            raw = self.path.read_text(encoding="utf-8").strip()
            data = json.loads(raw)
            if isinstance(data, dict):
                return data
        except (OSError, ValueError):
            pass
        return {}

    def existing(self) -> dict | None:
        """有实例的判断以「进程是否存活」为准：端口可能还在启动中，不能据此误判为陈旧锁。"""
        info = self.read()
        if not info:
            return None
        if pid_alive(int(info.get("pid") or 0)):
            return info
        self.path.unlink(missing_ok=True)
        return None

    def acquire(self, port: int) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps({"pid": os.getpid(), "port": port,
                                             "started": int(time.time())}), encoding="utf-8")
        except OSError as e:
            self.log(f"锁文件不可写（不影响启动）：{e}")

    def release(self) -> None:
        try:
            if int(self.read().get("pid") or 0) == os.getpid():
                self.path.unlink(missing_ok=True)
        except (OSError, ValueError):
            pass


_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def wait_ready(url: str, timeout: float = 90.0, log: Log | None = None) -> bool:
    """等服务端口可用：绕过系统代理短超时探测，/api/system/health 返回 <500 即认为就绪。"""
    started = time.time()
    deadline = started + timeout
    told = False
    target = url.rstrip("/") + "/api/system/health"
    while time.time() < deadline:
        try:
            with _NO_PROXY_OPENER.open(target, timeout=0.25) as r:
                if r.status < 500:
                    return True
        except urllib.error.HTTPError as e:
            if e.code < 500:
                return True
        except Exception as e:
            if not told and log and (time.time() - started) > 2.0:
                log(f"等待服务就绪：{type(e).__name__}: {str(e)[:80]}")
                told = True
        time.sleep(0.08)
    return False


# ---------------- 后端服务（同进程线程） ----------------
class Server:
    def __init__(self, host: str, port: int, log: Log) -> None:
        self.host, self.port, self.log = host, port, log
        self.server = None
        self.thread: threading.Thread | None = None

    def start(self) -> None:
        import uvicorn

        from backend.app import app

        config = uvicorn.Config(app, host=self.host, port=self.port,
                                log_level="warning", lifespan="on")
        self.server = uvicorn.Server(config)
        # 关掉 uvicorn 自己的信号处理（GUI 主线程接管）
        self.server.install_signal_handlers = lambda: None
        self.thread = threading.Thread(target=self.server.run, name="uvicorn", daemon=True)
        self.thread.start()
        self.log(f"服务线程已启动 http://{self.host}:{self.port}")

    def stop(self) -> None:
        if self.server:
            self.server.should_exit = True
        if self.thread:
            self.thread.join(timeout=15)
            if self.thread.is_alive():
                self.log("服务线程未在 15 秒内退出，随进程结束")


# ---------------- 桌面桥（网页 → 本机能力） ----------------
class Bridge:
    """给前端用的原生能力：选目录、在资源管理器中显示、打开外部链接、退出。

    非桌面形态（浏览器访问）时这些接口不存在，前端会自动隐藏对应按钮。
    """

    def __init__(self, log: Log) -> None:
        self.log = log

    def _win(self):
        """窗口只在需要时从 pywebview 取，绝不存成属性。

        存成属性会被 pywebview 的 js_api 反射（dir()+getattr 递归）走到
        window.native 这条 WinForms/COM 属性链上，轻则刷
        “CoreWebView2 can only be accessed from the UI thread”，
        重则在递归里无限下钻（AccessibilityObject.Bounds.Empty.Empty…）把进程挂死，
        现象就是双击 exe 后窗口“无响应”。
        """
        import webview

        return webview.windows[0] if webview.windows else None

    def info(self) -> dict:
        from backend.config import runtime_info

        return {"ok": True, **runtime_info()}

    def pick_directory(self, title: str = "选择目录", start_path: str = "") -> dict:
        try:
            import inspect

            import webview

            win = self._win()
            if not win:
                return {"ok": False, "error": "窗口未就绪"}
            folder = getattr(webview, "FileDialog", None)
            kind = folder.FOLDER if folder is not None else webview.FOLDER_DIALOG
            params = inspect.signature(win.create_file_dialog).parameters
            kwargs: dict[str, Any] = {}
            if "title" in params:            # pywebview 5.x 有，6.x 已移除，按签名传
                kwargs["title"] = title
            initial = Path(start_path) if start_path else None
            if "directory" in params and initial is not None and initial.is_dir():
                kwargs["directory"] = str(initial)   # 直接开在当前配置的目录上
            res = win.create_file_dialog(kind, **kwargs)
            return {"ok": True, "path": str(res[0]) if res else ""}
        except Exception as e:  # noqa: BLE001
            self.log(f"选择目录失败：{e}")
            return {"ok": False, "error": str(e)[:160]}

    def reveal_document(self, doc_id: int) -> dict:
        """在资源管理器中定位归档后的文件（只接受数据库里的文档 id，路径经守卫校验）。"""
        try:
            from backend.database import SessionLocal
            from backend.models import Document
            from backend.services.preview import PreviewError, resolve_path

            with SessionLocal() as db:
                doc = db.get(Document, int(doc_id))
                if not doc:
                    return {"ok": False, "error": "文档不存在"}
                try:
                    real = resolve_path(doc.current_path or doc.original_path, db)
                except PreviewError as e:
                    return {"ok": False, "error": str(e)[:160]}
            if os.name == "nt":
                import subprocess

                subprocess.Popen(["explorer", "/select,", str(real)])
            else:
                os.startfile(str(real.parent))  # type: ignore[attr-defined]
            return {"ok": True, "path": str(real)}
        except Exception as e:  # noqa: BLE001
            self.log(f"定位文件失败：{e}")
            return {"ok": False, "error": str(e)[:160]}

    def open_document(self, doc_id: int) -> dict:
        """使用系统默认程序打开原件（只接受数据库文档 id，路径经守卫校验）。"""
        try:
            from backend.database import SessionLocal
            from backend.models import Document
            from backend.services.preview import PreviewError, resolve_path

            with SessionLocal() as db:
                doc = db.get(Document, int(doc_id))
                if not doc:
                    return {"ok": False, "error": "文档不存在"}
                try:
                    real = resolve_path(doc.current_path or doc.original_path, db)
                except PreviewError as e:
                    return {"ok": False, "error": str(e)[:160]}
            if os.name == "nt":
                os.startfile(str(real))  # type: ignore[attr-defined]
            else:
                import subprocess
                import sys as _sys

                opener = "open" if _sys.platform == "darwin" else "xdg-open"
                subprocess.Popen([opener, str(real)])
            return {"ok": True, "path": str(real)}
        except Exception as e:  # noqa: BLE001
            self.log(f"打开原件失败：{e}")
            return {"ok": False, "error": str(e)[:160]}

    def open_external(self, url: str) -> dict:
        try:
            if str(url).startswith(("http://", "https://", "file://")):
                webbrowser.open(str(url))
                return {"ok": True}
            return {"ok": False, "error": "只允许 http/https/file 链接"}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": str(e)[:160]}

    def quit(self) -> dict:
        threading.Thread(target=self._close, daemon=True).start()
        return {"ok": True}

    def _close(self) -> None:
        hook = getattr(self, "_quit_hook", None)
        if callable(hook):
            hook()
            return
        try:
            win = self._win()
            if win:
                win.destroy()
        except Exception:
            os._exit(0)


# ---------------- 系统托盘 ----------------
def tray_enabled() -> bool:
    """Windows 原生窗口默认启用「关闭到托盘」；DOCFLOW_TRAY=0/false/off 可关掉。"""
    if os.name != "nt":
        return False
    raw = os.environ.get("DOCFLOW_TRAY", "").strip().lower()
    return raw not in ("0", "false", "off", "no")


def _tray_image():
    """托盘图标：优先用随包的 app.png，缺失时就地画一个简单的蓝底图标。"""
    from PIL import Image, ImageDraw

    candidates: list[Path] = []
    try:
        from backend.config import BASE_DIR, RES_DIR

        candidates += [Path(RES_DIR) / "app.png", Path(RES_DIR) / "packaging" / "app.png",
                       Path(BASE_DIR) / "packaging" / "app.png"]
    except Exception:  # noqa: BLE001
        pass
    if IS_FROZEN:
        candidates.append(Path(sys.executable).resolve().parent / "_internal" / "app.png")
    candidates.append(Path(__file__).resolve().parent / "packaging" / "app.png")
    for path in candidates:
        try:
            if path.is_file():
                img = Image.open(path).convert("RGBA")
                img.thumbnail((64, 64))
                return img
        except Exception:  # noqa: BLE001
            pass
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle((4, 4, 60, 60), radius=12, fill=(37, 99, 235, 255))
    draw.rectangle((18, 16, 27, 48), fill="white")
    draw.pieslice((18, 16, 48, 48), start=-90, end=90, fill="white")
    draw.rectangle((40, 46, 48, 48), fill=(37, 99, 235, 255))
    return img


class TrayController:
    """系统托盘：关闭按钮隐藏窗口到托盘，托盘菜单负责恢复窗口和真正退出。"""

    def __init__(self, window: Any, log: Log, on_quit: Any) -> None:
        self.window = window
        self.log = log
        self.on_quit = on_quit
        self._icon: Any = None
        self._lock = threading.Lock()
        self._stopped = False

    def start(self) -> bool:
        try:
            import pystray

            self._icon = pystray.Icon(
                "docflow",
                _tray_image(),
                "DocFlow 文流",
                menu=pystray.Menu(
                    pystray.MenuItem("打开主界面", self._on_show, default=True),
                    pystray.MenuItem("退出 DocFlow", self._on_quit),
                ),
            )
            self._icon.run_detached()
            return True
        except Exception as e:  # noqa: BLE001
            self._icon = None
            self.log(f"系统托盘初始化失败，关闭窗口仍将直接退出：{e}")
            return False

    def _show_window(self) -> None:
        try:
            self.window.show()
            self.window.restore()
        except Exception as e:  # noqa: BLE001
            self.log(f"从托盘恢复窗口失败：{e}")

    def _on_show(self, icon: Any = None, item: Any = None) -> None:
        threading.Thread(target=self._show_window, name="tray-show", daemon=True).start()

    def show(self) -> None:
        """供测试与外部调用的同步恢复入口。"""
        self._show_window()

    def hide_to_tray(self) -> None:
        """关闭事件触发时调用：等关闭动作被取消后再把窗口藏起来，避免和 WinForms 关闭流程打架。"""
        def _hide() -> None:
            time.sleep(0.05)
            try:
                self.window.hide()
            except Exception as e:  # noqa: BLE001
                self.log(f"隐藏到托盘失败：{e}")
                return
            try:
                if self._icon is not None:
                    self._icon.notify("DocFlow 仍在后台运行，点击托盘图标可恢复窗口", "DocFlow")
            except Exception:  # noqa: BLE001
                pass

        threading.Thread(target=_hide, name="tray-hide", daemon=True).start()

    def _on_quit(self, icon: Any = None, item: Any = None) -> None:
        self.stop()
        threading.Thread(target=self.on_quit, name="tray-quit", daemon=True).start()

    def stop(self) -> None:
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
        icon, self._icon = self._icon, None
        if icon is not None:
            try:
                icon.stop()
            except Exception:  # noqa: BLE001
                pass


def create_tray(window: Any, log: Log, on_quit: Any) -> TrayController | None:
    """工厂：方便测试替换；托盘不可用时返回 None，行为退回「关闭即退出」。"""
    tray = TrayController(window, log, on_quit)
    return tray if tray.start() else None


# ---------------- 主流程 ----------------
def resolve_startup(argv: list[str]) -> tuple[str, int, bool, bool]:
    """返回 (host, port, lan, no_window)。"""
    lan = "--lan" in argv
    no_window = ("--no-window" in argv or "--serve" in argv
                 or os.environ.get("DOCFLOW_HEADLESS") == "1")
    port = 0
    for i, a in enumerate(argv):
        if a in ("--port", "-p") and i + 1 < len(argv) and argv[i + 1].isdigit():
            port = int(argv[i + 1])
    host = os.environ.get("DOCFLOW_HOST", "").strip()
    if not host:
        host = "0.0.0.0" if lan else "127.0.0.1"
    return host, port, lan, no_window


def ensure_lan_password(lan: bool, log: Log) -> None:
    """局域网模式下强制有访问密码（源码版 run.py 的同款保护）。"""
    from backend.config import settings

    if not lan or settings.ACCESS_PASSWORD:
        return
    pw = secrets.token_urlsafe(9)
    settings.update(ACCESS_PASSWORD=pw)
    log(f"局域网模式已自动生成访问密码：{pw}")
    log("请在登录框输入该密码；可在「设置 → 安全与网络」修改")


def _brand_block_dialog(msg: dict) -> None:
    """桌面版没有控制台：署名校验失败时用系统弹窗说明，而不是静默闪退。"""
    lines = [msg.get("title", ""), "", msg.get("message", "")]
    for item in msg.get("official_lines") or []:
        lines += ["", f"{item['label']}：{item['url']}"]
    lines += ["", msg.get("hint", ""), "", f"（{msg.get('detail', '')}）"]
    text = "\n".join(x for x in lines if x is not None)
    MB_OK, MB_ICONERROR = 0x0, 0x10
    try:
        ctypes.windll.user32.MessageBoxW(None, text, "DocFlow · 版权署名校验",
                                         MB_OK | MB_ICONERROR | 0x40000)  # MB_TOPMOST
    except Exception:
        try:
            print(text)
        except Exception:
            pass


def _focus_process_window(target_pid: int) -> bool:
    """将已有 DocFlow 桌面窗口恢复并置前（Windows）。找不到可见窗口时返回 False。"""
    if os.name != "nt" or target_pid <= 0:
        return False
    try:
        user32 = ctypes.windll.user32
        enum_proc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
        matched: list[tuple[bool, int]] = []

        def _cb(hwnd, _lparam):
            pid = ctypes.c_ulong()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value == target_pid and user32.IsWindow(hwnd):
                length = user32.GetWindowTextLengthW(hwnd)
                if length > 0:
                    buf = ctypes.create_unicode_buffer(length + 1)
                    user32.GetWindowTextW(hwnd, buf, length + 1)
                    if "DocFlow" in buf.value:
                        visible = bool(user32.IsWindowVisible(hwnd))
                        matched.append((visible, hwnd))
                        if visible:
                            return False
            return True

        user32.EnumWindows(enum_proc(_cb), 0)
        if not matched:
            return False
        visible = [hwnd for is_visible, hwnd in matched if is_visible]
        # 窗口可能被收进系统托盘（Hide 后 IsWindowVisible=False），二次双击也要能拉回来
        hwnd = visible[0] if visible else matched[0][1]
        try:
            user32.AllowSetForegroundWindow(target_pid)
        except Exception:  # noqa: BLE001
            pass
        SW_RESTORE = 9
        if user32.IsIconic(hwnd) or not user32.IsWindowVisible(hwnd):
            user32.ShowWindow(hwnd, SW_RESTORE)
        user32.SetForegroundWindow(hwnd)
        return True
    except Exception:  # noqa: BLE001
        return False


def _handle_existing_instance(existing: dict, lock: InstanceLock, log: Log) -> bool:
    """处理已有运行中实例。返回 True 表示已接管并应退出当前进程，False 表示旧实例已结束可继续启动。"""
    existing_pid = int(existing.get("pid") or 0)
    url = f"http://127.0.0.1:{existing['port']}"
    if _focus_process_window(existing_pid):
        log(f"已有实例在运行（pid={existing_pid}）：已唤醒原生窗口")
        return True
    log(f"已有实例在运行（pid={existing_pid}）：{url}")
    # 若旧实例刚启动尚未画出窗口，短暂等待后再尝试唤醒窗口
    deadline = time.time() + 3.0
    while time.time() < deadline:
        if _focus_process_window(existing_pid):
            log(f"已唤醒现有原生窗口（pid={existing_pid}）")
            return True
        if not pid_alive(existing_pid):
            lock.path.unlink(missing_ok=True)
            log("上一实例已退出，继续启动新窗口")
            return False
        time.sleep(0.15)
    if wait_ready(url, 5.0, log):
        if _focus_process_window(existing_pid):
            return True
        log("未找到可见原生窗口（可能处于后台服务/浏览器模式），改为在浏览器打开")
        webbrowser.open(url)
        return True
    # 服务端口不可达：若旧进程仍在关停中则稍候，已退出就接管启动
    wait_exit = time.time() + 3.0
    while time.time() < wait_exit and pid_alive(existing_pid):
        time.sleep(0.15)
    if not pid_alive(existing_pid):
        lock.path.unlink(missing_ok=True)
        log("上一实例已关闭，继续启动新窗口")
        return False
    log(f"已有实例（pid={existing_pid}）服务未响应，未打开空白浏览器页面")
    return True


def main(argv: list[str]) -> int:
    host, port, lan, no_window = resolve_startup(argv)
    from backend.config import BASE_DIR

    log = Log(BASE_DIR / "logs" / "desktop.log")
    log("=" * 52)
    log(f"DocFlow 桌面版启动（frozen={IS_FROZEN}）数据目录 {BASE_DIR}")

    # 署名封印自检：改名换皮的副本直接拒绝启动并弹窗指路官方免费渠道。
    # 放在拿单实例锁之前，避免坏包把锁文件留成脏状态。
    from backend.services import brand_guard

    brand_guard.enforce()
    is_blocked, reason = brand_guard.blocked()
    if is_blocked:
        msg = brand_guard.block_message()
        log(f"署名封印校验失败，拒绝启动：{reason}")
        _brand_block_dialog(msg)
        return 3
    rep = brand_guard.report()
    if rep.get("stale"):
        log(f"版本时效提示：{rep['notice']}")

    lock = InstanceLock(BASE_DIR / ".desktop.lock", log)
    if existing := lock.existing():
        if _handle_existing_instance(existing, lock, log):
            return 0

    port = free_port(port or (8756 if not lan else 8000), host=host)
    lock.acquire(port)
    url = f"http://127.0.0.1:{port}"
    try:
        ensure_lan_password(lan, log)
        server = Server(host, port, log)
        if not no_window and shell_mode(log) == "webview":
            return run_window(url, log, server, defer_start=True, on_close=lock.release)
        server.start()
        if not wait_ready(url, 90, log):
            log("服务 90 秒内未就绪，请把上面的日志贴出来排查")
            log(f"排障可手动执行：{sys.executable} --serve --port {port}")
            server.stop()
            return 1
        log(f"本机访问 {url} · 局域网 http://{local_ip()}:{port}")
        if no_window:
            if "--serve" not in argv:
                webbrowser.open(url)
            log("后台服务模式：Ctrl+C 退出" if "--serve" in argv else "浏览器模式：Ctrl+C 退出")
            while server.thread and server.thread.is_alive():
                time.sleep(1)
            return 0
        return run_window(url, log, server, on_close=lock.release)
    except KeyboardInterrupt:
        log("已中断，正在退出")
        return 0
    except Exception:
        log("未预期异常：\n" + traceback.format_exc())
        return 1
    finally:
        lock.release()


# WebView2 默认会对「被其他窗口挡住」的窗口做节流：停止合成、推迟 rAF 与定时器，
# 结果就是桌面版窗口挂在后面时界面卡在占位符、图表画不出来。
# 这是我们自己要长期挂在后台的本地工具，必须关掉这套节流。
WEBVIEW_KEEP_ACTIVE = (
    "--disable-features=CalculateNativeWinOcclusion,BackgroundingOccludedWindowsForDisplay "
    "--disable-backgrounding-occluded-windows --disable-renderer-backgrounding "
    "--disable-background-timer-throttling"
)


def apply_webview_flags() -> str:
    """合并三处参数：调用方已设的 -> 用户追加的 DOCFLOW_WEBVIEW_FLAGS -> 我们的保活参数。

    DOCFLOW_WEBVIEW_FLAGS 是给「远程桌面 / 无显卡虚拟机上窗口画不出来」这类环境留的
    逃生口，例如设成 --disable-gpu --disable-software-rasterizer。
    """
    parts = [os.environ.get("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS", "").strip(),
             os.environ.get("DOCFLOW_WEBVIEW_FLAGS", "").strip(),
             WEBVIEW_KEEP_ACTIVE]
    merged = " ".join(x for x in parts if x)
    os.environ["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"] = merged
    return merged


WINDOW_READY_TIMEOUT = 20      # 秒：原生窗口在该时间内没有 loaded 事件即视为卡死
WINDOW_STATE = ".window-state"


def _read_window_state(_log: Log) -> dict:
    try:
        from backend.config import BASE_DIR

        raw = json.loads((BASE_DIR / WINDOW_STATE).read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_window_state(log: Log, **fields) -> None:
    """记录窗口健康状态；写失败不影响启动。"""
    try:
        from backend.config import BASE_DIR

        state = {**_read_window_state(log), **fields, "ts": time.strftime("%Y-%m-%d %H:%M:%S")}
        (BASE_DIR / WINDOW_STATE).write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    except OSError as e:
        log(f"窗口状态写入失败（不影响使用）：{e}")


def shell_mode(log: Log) -> str:
    """本次用原生窗口还是浏览器界面。

    DOCFLOW_SHELL=webview|browser 强制指定；否则若上一次窗口卡死/未加载完成，
    本次先回退浏览器界面保证可用，但单次偶发失败会在本次回退后自动复位（fails < 2），
    版本升级后也会自动重新尝试原生窗口，避免永久卡在浏览器模式。
    """
    forced = os.environ.get("DOCFLOW_SHELL", "").strip().lower()
    if forced in ("webview", "browser"):
        return forced
    state = _read_window_state(log)
    from backend.config import VERSION

    recorded_ver = state.get("version")
    if recorded_ver and recorded_ver != VERSION:
        _write_window_state(log, pending=False, blocked=False, fails=0, version=VERSION, reason="版本更新复位")
        return "webview"
    if state.get("blocked") or state.get("pending"):
        fails = int(state.get("fails") or 0)
        if not state.get("blocked") and state.get("pending"):
            fails += 1
        log(f"上次原生窗口异常（{state.get('reason') or '未加载完成就退出'}），本次先使用浏览器界面")
        if fails < 2:
            # 偶发卡顿/强杀只退回一次，下次启动自动重新尝试原生窗口
            _write_window_state(log, pending=False, blocked=False, fails=fails, version=VERSION)
        else:
            log(f"连续 {fails} 次原生窗口异常，已保持浏览器模式；"
                f"想重试原生窗口：删除数据目录下的 {WINDOW_STATE}，或设 DOCFLOW_SHELL=webview")
        return "browser"
    return "webview"


def browser_mode(url: str, log: Log, server: Server) -> int:
    webbrowser.open(url)
    log("浏览器模式：界面异常时推荐用这个；结束 DocFlow 进程即停止服务")
    while server.thread and server.thread.is_alive():
        time.sleep(1)
    return 0


def _record_window_failure(log: Log, reason: str) -> None:
    from backend.config import VERSION

    prev = _read_window_state(log)
    fails = int(prev.get("fails") or 0) + 1
    _write_window_state(log, pending=False, blocked=True, fails=fails,
                        version=VERSION, reason=reason)


def watch_window_ready(ready: threading.Event, closed: threading.Event, log: Log, url: str,
                       timeout: float = WINDOW_READY_TIMEOUT) -> bool:
    """窗口看门狗。返回 True 表示无需处理（已加载或用户已关窗）。

    说明：最恶劣的 COM 死锁会把整个进程（含本线程）一起冻住，这里只能尽力自救；
    根因由“不把 Window 放进桥接对象 + window.expose”消除。
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        if ready.wait(0.3) or closed.is_set():
            return True
    log(f"原生窗口 {int(timeout)} 秒内没有响应，已切换到浏览器界面：{url}")
    log("若窗口反复无响应：更新显卡驱动与「Microsoft Edge WebView2 运行时」，"
        f"或删除数据目录下的 {WINDOW_STATE} 后重试")
    _record_window_failure(log, f"{int(timeout)} 秒未加载完成")
    try:
        webbrowser.open(url)
    except Exception:  # noqa: BLE001
        pass
    return False


SPLASH_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>DocFlow · 启动中</title>
<style>
  :root{--bg:#e9eaf2;--card:#ffffff;--ink:#16211c;--muted:#64748b;--accent:#3eb75a;--track:#dde3ee}
  @media (prefers-color-scheme:dark){
    :root{--bg:#101419;--card:#171d25;--ink:#e9eff0;--muted:#8a95a6;--accent:#46c46a;--track:#232c37}
  }
  *{box-sizing:border-box}
  html,body{height:100%;margin:0;background:var(--bg);color:var(--ink);
    font:14px/1.6 "Microsoft YaHei UI","PingFang SC",system-ui,sans-serif;overflow:hidden}
  .wrap{height:100%;display:grid;place-items:center;padding:24px}
  .panel{width:min(380px,90vw);padding:34px 30px 30px;border-radius:24px;background:var(--card);
    box-shadow:0 22px 48px -28px rgba(15,23,42,.35);text-align:center;
    animation:pop .32s cubic-bezier(.2,.8,.2,1) both}
  .logo{width:72px;height:72px;margin:0 auto 16px;animation:float 2.4s ease-in-out infinite}
  .title{margin:0;font-size:21px;font-weight:700;letter-spacing:.3px}
  .title small{font-weight:500;font-size:13px;color:var(--muted);margin-left:4px}
  .sub{margin:4px 0 22px;font-size:12.5px;color:var(--muted)}
  .bar{height:5px;border-radius:999px;background:var(--track);overflow:hidden;position:relative}
  .bar::after{content:"";position:absolute;inset:0;width:42%;border-radius:999px;
    background:linear-gradient(90deg,#0E7490,var(--accent));
    animation:slide 1.25s ease-in-out infinite}
  .status{margin:14px 0 0;font-size:12.5px;color:var(--muted);min-height:20px}
  @keyframes pop{from{opacity:0;transform:translateY(8px) scale(.98)}to{opacity:1;transform:none}}
  @keyframes float{0%,100%{transform:translateY(0)}50%{transform:translateY(-4px)}}
  @keyframes slide{0%{transform:translateX(-110%)}100%{transform:translateX(260%)}}
</style>
</head>
<body>
<div class="wrap">
  <div class="panel">
    <svg class="logo" viewBox="0 0 64 64" aria-hidden="true">
      <rect x="2.5" y="2.5" width="59" height="59" rx="11.25" fill="#1F2937"/>
      <rect x="9.375" y="15.625" width="20" height="5.625" rx="2.5" fill="#0E7490"/>
      <rect x="9.375" y="18.75" width="45.625" height="33.75" rx="3.75" fill="#0E7490"/>
      <path d="M19.375 22.5 23.125 18.75 47.5 18.75 47.5 46.25 19.375 46.25Z" fill="#E2E8F0"/>
      <g fill="#0E7490" fill-opacity=".75">
        <rect x="22.5" y="28.125" width="18.75" height="2.125" rx="1.06"/>
        <rect x="22.5" y="33.125" width="18.75" height="2.125" rx="1.06"/>
        <rect x="22.5" y="38.125" width="18.75" height="2.125" rx="1.06"/>
        <rect x="22.5" y="43.125" width="11.25" height="2.125" rx="1.06"/>
      </g>
      <path d="M15.625 24.375 19.375 20.625 43.75 20.625 43.75 48.125 15.625 48.125Z" fill="#F8FAFC"/>
      <g fill="#0E7490" fill-opacity=".75">
        <rect x="18.75" y="30" width="18.75" height="2.125" rx="1.06"/>
        <rect x="18.75" y="35" width="18.75" height="2.125" rx="1.06"/>
        <rect x="18.75" y="40" width="18.75" height="2.125" rx="1.06"/>
        <rect x="18.75" y="45" width="11.25" height="2.125" rx="1.06"/>
      </g>
      <circle cx="48.125" cy="46.875" r="8.125" fill="#22D3EE"/>
      <g transform="rotate(-45 48.125 46.875)" fill="#1F2937">
        <rect x="43.6" y="45.75" width="7.4" height="2.25" rx="1.1"/>
        <path d="M49.6 42.9 54.2 46.875 49.6 50.85Z"/>
      </g>
    </svg>
    <h1 class="title">DocFlow <small>文流</small></h1>
    <p class="sub">本地优先的智能文档整理</p>
    <div class="bar" aria-hidden="true"></div>
    <p class="status" id="df-status">正在打开工作台…</p>
  </div>
</div>
</body>
</html>
"""


def _set_splash_status(window: Any, text: str) -> None:
    try:
        window.evaluate_js(
            f"var e=document.getElementById('df-status');if(e)e.textContent={json.dumps(text)};"
        )
    except Exception:  # noqa: BLE001
        pass


def _start_server_then_browser(url: str, log: Log, server: Server) -> int:
    server.start()
    if not wait_ready(url, 90, log):
        log("服务 90 秒内未就绪，请把上面的日志贴出来排查")
        server.stop()
        return 1
    from urllib.parse import urlparse

    p = urlparse(url).port or server.port
    log(f"本机访问 {url} · 局域网 http://{local_ip()}:{p}")
    return browser_mode(url, log, server)


def run_window(url: str, log: Log, server: Server, defer_start: bool = False,
               on_close: Any = None) -> int:
    if shell_mode(log) == "browser":
        return _start_server_then_browser(url, log, server) if defer_start else browser_mode(url, log, server)
    bridge = Bridge(log)
    os.environ["DOCFLOW_DESKTOP"] = "1"
    try:
        import webview
    except Exception as e:  # noqa: BLE001
        log(f"未安装 pywebview，回退浏览器模式：{e}")
        return _start_server_then_browser(url, log, server) if defer_start else browser_mode(url, log, server)
    try:
        webview.settings["ALLOW_DOWNLOADS"] = True
    except Exception:  # noqa: BLE001
        pass
    apply_webview_flags()
    ready = threading.Event()
    closed = threading.Event()
    navigated = threading.Event()
    splash_ready = threading.Event()
    if not defer_start:
        navigated.set()

    def _on_loaded() -> None:
        if defer_start and not navigated.is_set():
            splash_ready.set()
            return
        from backend.config import VERSION

        _write_window_state(log, pending=False, blocked=False, fails=0, version=VERSION)
        if not ready.is_set():
            log("原生窗口已就绪")
        ready.set()

    try:
        # 不传 js_api：改用 window.expose() 精确登记这几个方法。
        # js_api 会触发 pywebview 对桥接对象的递归反射（见 Bridge._win 注释），
        # 一旦桥接对象能碰到 Window/native，就会把窗口拖进 COM 死锁 —— 窗口“无响应”。
        create_kwargs: dict[str, Any] = {
            "width": 1440,
            "height": 900,
            "min_size": (1000, 700),
            "text_select": True,
        }
        if defer_start:
            create_kwargs["html"] = SPLASH_HTML
        else:
            create_kwargs["url"] = url
        window = webview.create_window(WINDOW_TITLE, **create_kwargs)
        window.expose(bridge.info, bridge.pick_directory, bridge.reveal_document,
                      bridge.open_document, bridge.open_external, bridge.quit)
        window.events.loaded += _on_loaded
        _write_window_state(log, pending=True, blocked=False, reason="窗口启动中")
        log("正在打开原生窗口（WebView2）…")
    except Exception as e:  # noqa: BLE001
        log(f"窗口创建失败，回退浏览器模式：{e}")
        log(traceback.format_exc())
        _record_window_failure(log, "窗口创建失败")
        return _start_server_then_browser(url, log, server) if defer_start else browser_mode(url, log, server)

    tray: TrayController | None = None
    quitting = threading.Event()

    def _really_quit() -> None:
        """真正退出：放行关闭拦截并销毁窗口，让 webview.start 返回后走正常清理。"""
        quitting.set()
        if tray is not None:
            tray.stop()
        try:
            window.destroy()
        except Exception:  # noqa: BLE001
            os._exit(0)

    def _on_closing() -> bool | None:
        if quitting.is_set() or tray is None:
            return None
        tray.hide_to_tray()
        return False

    if tray_enabled():
        tray = create_tray(window, log, _really_quit)
        if tray is not None:
            window.events.closing += _on_closing
            bridge._quit_hook = _really_quit

    if defer_start:
        def _bootstrap() -> None:
            server.start()
            if splash_ready.is_set():
                _set_splash_status(window, "正在等待服务就绪…")
            if not wait_ready(url, 90, log):
                log("服务 90 秒内未就绪，请把上面的日志贴出来排查")
                log(f"排障可手动执行：{sys.executable} --serve --port {server.port}")
                if splash_ready.is_set():
                    _set_splash_status(window, "服务启动超时，请关闭窗口后查看 logs/desktop.log")
                server.stop()
                return
            if closed.is_set():
                return
            log(f"本机访问 {url} · 局域网 http://{local_ip()}:{server.port}")
            if splash_ready.is_set():
                _set_splash_status(window, "服务已就绪，正在进入工作台…")
            navigated.set()
            threading.Thread(target=watch_window_ready, args=(ready, closed, log, url),
                             name="window-watch", daemon=True).start()
            try:
                window.load_url(url)
            except Exception as exc:  # noqa: BLE001
                log(f"切换工作台地址失败：{exc}")

        threading.Thread(target=_bootstrap, name="desktop-bootstrap", daemon=True).start()
    else:
        threading.Thread(target=watch_window_ready, args=(ready, closed, log, url),
                         name="window-watch", daemon=True).start()

    try:
        webview.start(debug=os.environ.get("DOCFLOW_DEBUG") == "1")
    except Exception as e:  # noqa: BLE001
        log(f"原生窗口启动异常，回退浏览器模式：{e}")
        log(traceback.format_exc())
        closed.set()
        if tray is not None:
            tray.stop()
        _record_window_failure(log, "窗口启动异常")
        if defer_start and not server.thread:
            return _start_server_then_browser(url, log, server)
        return browser_mode(url, log, server)
    closed.set()
    if tray is not None:
        tray.stop()
    if on_close:
        try:
            on_close()
        except Exception:  # noqa: BLE001
            pass
    if ready.is_set():
        from backend.config import VERSION

        _write_window_state(log, pending=False, blocked=False, fails=0, version=VERSION)
    else:
        # 窗口没加载就被正常关掉了（例如手快误关）：只清 pending，不判定为卡死。
        # 真正需要警惕的是 pending 残留 —— 那说明进程是在窗口卡死时被强杀的。
        _write_window_state(log, pending=False)
    log("窗口已关闭，正在停止服务…")
    server.stop()
    log("已退出")
    return 0


def cli() -> list[str]:
    argv = sys.argv[1:]
    if argv and argv[0] in ("-h", "--help"):
        print(__doc__)
        sys.exit(0)
    return argv


if __name__ == "__main__":
    import multiprocessing

    multiprocessing.freeze_support()
    _redirect_streams()
    sys.exit(main(cli()))
