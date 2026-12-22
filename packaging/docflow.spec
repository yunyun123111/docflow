# -*- mode: python ; coding: utf-8 -*-
"""DocFlow 桌面版打包配置（PyInstaller --onedir，无控制台窗口）。

在项目根目录执行：
    python -m PyInstaller packaging/docflow.spec --noconfirm
产物：dist/DocFlow/DocFlow.exe（旁边 _internal/ 是内置运行时与前端资源）

要点
- desktop_app.py 是同进程起 uvicorn + pywebview 原生窗口的入口；backend 整包收集。
- frontend/dist 作为数据打进 _internal，config.RES_DIR 在打包后正好指向那里。
- OCR（rapidocr + onnxruntime + opencv）与 PDF（PyMuPDF）都打进包里，装完即用，不联网下载。
"""
import glob
import os
import re

from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs, collect_submodules

ROOT = os.path.abspath(os.path.dirname(SPECPATH))  # SPECPATH = packaging/
APP_NAME = "DocFlow"
VERSION_INFO = os.path.join(ROOT, "packaging", "version_info.txt")


def _resolve_version():
    """版本号唯一真源是 backend/config.py 的 VERSION，这里只校验，不再抄一份常量。

    以前这里写着 VERSION = "2.4.0"，既没人用也没人更新，很快就和实际版本脱节。
    现在从 config.py 读版本号，并核对 version_info.txt 的 FileVersion/ProductVersion，
    对不上就直接让打包失败，免得 exe 属性面板带着旧版本号出货。
    """
    with open(os.path.join(ROOT, "backend", "config.py"), encoding="utf-8") as fh:
        found = re.search(r"(?m)^VERSION\s*=\s*['\"]([^'\"]+)['\"]", fh.read())
    if not found:
        raise SystemExit("docflow.spec: backend/config.py 里没找到 VERSION")
    version = found.group(1)
    with open(VERSION_INFO, encoding="utf-8") as fh:
        info = fh.read()
    for key in ("FileVersion", "ProductVersion"):
        got = re.search(r"StringStruct\('%s',\s*'([^']*)'\)" % key, info)
        if not got or got.group(1) != version:
            raise SystemExit(
                "docflow.spec: version_info.txt 的 %s=%r 与 config.py 的 VERSION=%s 不一致；"
                "跑 packaging/release.ps1 会自动重写 version_info.txt"
                % (key, got.group(1) if got else None, version)
            )
    return version


VERSION = _resolve_version()

# ---- 可选：署名封印二进制化（先跑 packaging/build_brand_module.ps1）----
# 生成过 brand_guard*.pyd 时，把该模块从 PYZ 字节码里剔除、改为携带二进制，
# 让「作者名」不再以可读常量出现在解包产物中；没生成过则一切照旧。
BRAND_PYD = None
for _cand in sorted(glob.glob(os.path.join(ROOT, "backend", "services", "brand_guard*.pyd"))):
    BRAND_PYD = _cand

hiddenimports = [m for m in collect_submodules("backend") if "tests" not in m]
hiddenimports += [
    "uvicorn.logging",
    "uvicorn.loops.auto",
    "uvicorn.loops.asyncio",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.http.h11_impl",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.protocols.websockets.wsproto_impl",
    "uvicorn.lifespan.on",
    "uvicorn.lifespan.off",
    "sqlalchemy.dialects.sqlite",
    "sqlalchemy.dialects.sqlite.pysqlite",
    "pysqlite2",
    "websockets",
    "pythonnet",
    "clr",
]
hiddenimports += collect_submodules("webview")
hiddenimports += collect_submodules("pystray")
hiddenimports += collect_submodules("rapidocr_onnxruntime")

datas = [(os.path.join(ROOT, "frontend", "dist"), os.path.join("frontend", "dist"))]
# 许可证打进 _internal（= 打包后的 config.RES_DIR），
# 「关于与授权」页的许可全文由后端回读该目录，缺失只会显示「未找到 LICENSE 文件」
for _lic in ("LICENSE", "LICENSE.zh.txt"):
    _lic_path = os.path.join(ROOT, _lic)
    if os.path.exists(_lic_path):
        datas.append((_lic_path, "."))
# 系统托盘图标（desktop_app._tray_image 从 RES_DIR 读取；缺失时会现画一个）
_app_icon = os.path.join(ROOT, "packaging", "app.png")
if os.path.exists(_app_icon):
    datas.append((_app_icon, "."))
datas += collect_data_files("rapidocr_onnxruntime")      # *.onnx 模型 + default_config.yaml
datas += collect_data_files("webview")                   # win32 JS/C# 资源
datas += collect_data_files("pythonnet")
datas += collect_data_files("pymupdf")
binaries = collect_dynamic_libs("pythonnet")
if BRAND_PYD:
    hiddenimports = [m for m in hiddenimports if m != "backend.services.brand_guard"]
    binaries = binaries + [(BRAND_PYD, os.path.join("backend", "services"))]
    print(f"[docflow.spec] 已携带二进制署名封印：{BRAND_PYD}")
else:
    print("[docflow.spec] 未找到 brand_guard*.pyd，署名封印以字节码形式打包（可选强化："
          "先跑 packaging/build_brand_module.ps1）")

excludes = [
    "pytest", "_pytest", "tkinter", "IPython", "notebook", "matplotlib",
    "scipy", "pandas", "PyQt5", "PyQt6", "PySide2", "PySide6", "setuptools",
    "backend.tests", "tests",
]
# 二进制封印存在时，源码版模块必须从依赖图里彻底摘掉，否则 PYZ 里的字节码会优先被导入
if BRAND_PYD:
    excludes = excludes + ["backend.services.brand_guard"]

a = Analysis(
    [os.path.join(ROOT, "desktop_app.py")],
    pathex=[ROOT],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name=APP_NAME,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,                       # 桌面形态：不弹黑框
    disable_windowed_traceback=False,
    icon=os.path.join(ROOT, "packaging", "app.ico"),
    version=VERSION_INFO,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name=APP_NAME,
)
