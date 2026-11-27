# -*- coding: utf-8 -*-
"""品牌与授权信息：署名常量、安装指纹、许可证原文。

三件事：
1. 品牌常量：产品名、作者、许可证。改署名只需要改这里，
   后端接口、FastAPI 元数据、前端关于页全部引用本模块。
2. 安装指纹：首次运行时在数据目录生成 install.json（随机 ID + 机器摘要），
   仅在「关于与授权」页展示，用于授权核实与举证。只在本机生成、只存本机、
   不联网上传、不包含任何文档内容。
3. 许可证文本：回读随包的 LICENSE / LICENSE.zh.txt，前端不另存副本，
   避免界面文本与真实许可证文件不同步。

设计约束：**只记录，不阻断**。指纹缺失、数据目录只读、注册表读不到、
许可证文件没打进包时，一律降级并在接口里如实标注，绝不因授权信息影响正常使用。
注意与 services/fingerprint.py（文档版面指纹）不是同一概念。
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import sys
import threading
import uuid
from datetime import datetime
from pathlib import Path

from backend import config

# 刻意不在模块级绑定 BASE_DIR / RES_DIR / VERSION：测试与迁移工具会改这些值，
# 早期绑定会让「读指纹」写到真实数据目录里去。

APP_TITLE_CN = "DocFlow 文流"
APP_TITLE_EN = "DocFlow"
APP_SUBTITLE = "本地优先的智能文档整理：机器处理确定的事，人处理不确定的事"

AUTHOR = "yunyun123111"
AUTHOR_URL = "https://github.com/yunyun123111"
REPO_URL = "https://github.com/yunyun123111/docflow"
COPYHOLDER = "© 2026 yunyun123111"
COPYRIGHT_LINE = f"{COPYHOLDER} · 保留所有权利"

LICENSE_ID = "PolyForm-Noncommercial-1.0.0"
LICENSE_NAME = "PolyForm Noncommercial License 1.0.0"
LICENSE_URL = "https://polyformproject.org/licenses/noncommercial/1.0.0"
LICENSE_NOTE = "本软件供非商业使用。出售、转卖、打包收费分发均须取得作者书面授权。"
REQUIRED_NOTICE = f"Required Notice: Copyright 2026 {AUTHOR} ({REPO_URL})"

FINGERPRINT_PREFIX = "DF"

_LOCK = threading.Lock()
_install_cache: dict | None = None


def license_file(name: str = "LICENSE") -> Path:
    """许可证文件位置：桌面版在 _internal，源码版在项目根，exe 同目录作为兜底。

    按优先级返回第一个真实存在的路径；全都不存在时返回首选路径，
    由调用方按「读不到就留空」处理，不抛异常。
    """
    candidates = [config.RES_DIR / name, config.BASE_DIR / name]
    if config.IS_FROZEN:
        candidates.append(Path(sys.executable).resolve().parent / name)
    for cand in candidates:
        try:
            if cand.is_file():
                return cand
        except OSError:
            continue
    return candidates[0]


def install_file() -> Path:
    """安装指纹文件位置。

    放在数据目录而不是程序目录：桌面版升级会整个替换程序目录，
    但 %LOCALAPPDATA%\\DocFlow 下的数据明确保留，因此升级后指纹稳定。
    """
    return config.BASE_DIR / "data" / "install.json"


def _machine_digest() -> str:
    """机器摘要（不可逆，且不含机型以外的个人信息）。

    Windows 优先取系统安装期生成的 MachineGuid；读不到（非 Windows、
    无权限、精简系统）时退回主机名 + 登录名，保证任何环境都能产出稳定值。
    """
    parts: list[str] = []
    if os.name == "nt":
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography"
            ) as key:
                guid, _ = winreg.QueryValueEx(key, "MachineGuid")
                if guid:
                    parts.append(str(guid))
        except Exception:  # noqa: BLE001
            pass
    if not parts:
        parts.append(platform.node() or "unknown-host")
    parts.append(os.environ.get("USERNAME") or os.environ.get("USER") or "unknown-user")
    parts.append(platform.system().lower())
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:32]


def _make_fingerprint(install_id: str, machine_digest: str) -> str:
    """把安装 ID 与机器摘要合成便于抄录的短码：DF-XXXX-XXXX。"""
    raw = f"{install_id}|{machine_digest}|{APP_TITLE_EN}|{config.VERSION}"
    short = hashlib.sha256(raw.encode("utf-8")).hexdigest().upper()[:8]
    return f"{FINGERPRINT_PREFIX}-{short[:4]}-{short[4:]}"


def _new_install() -> dict:
    install_id = uuid.uuid4().hex
    digest = _machine_digest()
    return {
        "install_id": install_id,
        "machine_digest": digest,
        "fingerprint": _make_fingerprint(install_id, digest),
        # licensee 预留：日后改为「每个接收方一份独立包」时，在打包期写入
        # 授权对象名称与编号，用于定位泄露来源；当前统一包形态下保持空串。
        "licensee": "",
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "app_version": config.VERSION,
    }


def _persist(info: dict) -> bool:
    path = install_file()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {k: v for k, v in info.items() if k not in {"persisted", "note"}}
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return True
    except Exception:  # noqa: BLE001
        return False


def get_install_info() -> dict:
    """读取安装指纹，首运生成。结果按进程缓存，重复调用返回同一指纹。"""
    global _install_cache
    with _LOCK:
        if _install_cache is not None:
            return dict(_install_cache)
        path = install_file()
        info: dict | None = None
        try:
            if path.is_file():
                raw = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and raw.get("install_id"):
                    info = {
                        "install_id": str(raw["install_id"]),
                        "machine_digest": str(raw.get("machine_digest", "")),
                        "fingerprint": str(
                            raw.get("fingerprint")
                            or _make_fingerprint(
                                str(raw["install_id"]), str(raw.get("machine_digest", ""))
                            )
                        ),
                        "licensee": str(raw.get("licensee", "")),
                        "created_at": str(raw.get("created_at", "")),
                        "app_version": str(raw.get("app_version", config.VERSION)),
                    }
        except Exception:  # noqa: BLE001
            info = None
        if info is None:
            info = _new_install()
            info["persisted"] = _persist(info)
            if not info["persisted"]:
                info["note"] = "数据目录不可写，本次指纹未持久化"
        else:
            info["persisted"] = True
        _install_cache = info
        return dict(info)


def reset_install_cache() -> None:
    """清除进程内缓存，供测试使用。"""
    global _install_cache
    with _LOCK:
        _install_cache = None


def brand_info() -> dict:
    """关于页与品牌位所需的全部信息（不含任何密钥或个人文档数据）。"""
    info = get_install_info()
    return {
        "title": APP_TITLE_CN,
        "title_en": APP_TITLE_EN,
        "subtitle": APP_SUBTITLE,
        "version": config.VERSION,
        "mode": "desktop_exe" if config.IS_FROZEN else "source",
        "author": AUTHOR,
        "author_url": AUTHOR_URL,
        "repo_url": REPO_URL,
        "copyright": COPYRIGHT_LINE,
        "copyright_holder": COPYHOLDER,
        "license_id": LICENSE_ID,
        "license_name": LICENSE_NAME,
        "license_url": LICENSE_URL,
        "license_note": LICENSE_NOTE,
        "required_notice": REQUIRED_NOTICE,
        "fingerprint": info["fingerprint"],
        "fingerprint_persisted": bool(info.get("persisted", True)),
        "fingerprint_note": info.get("note", ""),
        "licensee": info.get("licensee", ""),
        "install_created_at": info.get("created_at", ""),
        "install_id_prefix": info["install_id"][:8],
    }


def license_texts() -> dict:
    """回读许可证原文；文件缺失时返回空串并由前端提示，不抛异常。"""

    def _read(path: Path) -> str:
        try:
            # utf-8-sig：LICENSE.zh.txt 带 BOM
            return path.read_text(encoding="utf-8-sig").strip()
        except Exception:  # noqa: BLE001
            return ""

    en = license_file("LICENSE")
    zh = license_file("LICENSE.zh.txt")
    return {
        "id": LICENSE_ID,
        "name": LICENSE_NAME,
        "url": LICENSE_URL,
        "text": _read(en),
        "zh_text": _read(zh),
        "filename": en.name,
        "zh_filename": zh.name,
        "bundled": bool(_read(en)),
    }
