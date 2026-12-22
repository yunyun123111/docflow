# -*- coding: utf-8 -*-
"""版本更新检测服务：支持官方 GitHub Releases 与自定义 latest.json 更新源。

设计原则
--------
1. **非阻塞、不阻断**：网络不可达、超时、GitHub 限流一律优雅降级为结构化提示，
   绝不抛出未捕获异常，也不影响软件正常使用。
2. **默认指向官方渠道**：从 brand_guard.official_channels() 读取原作者仓库地址，
   用户可在设置中按需关闭自动检测或指定内网镜像源。
3. **带缓存与状态持久化**：自动检查默认 6 小时内复用缓存，避免频繁请求 GitHub API；
   支持「忽略此版本」，忽略后只静默提醒徽标，关于页仍可随时查看和下载。
"""
from __future__ import annotations

import hashlib
import html as html_lib
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from backend import config
from backend.services import brand_guard
from backend.utils.logger import get_logger

logger = get_logger("updater")

_LOCK = threading.RLock()
_cache: dict[str, Any] | None = None
_cache_ts: float = 0.0

AUTO_CHECK_TTL_SECONDS = 6 * 3600
REQUEST_TIMEOUT_SECONDS = 8.0
_FALLBACK_REPO = "https://github.com/yunyun123111/docflow"
_FALLBACK_RELEASES = f"{_FALLBACK_REPO}/releases/latest"

_SEMVER_RE = re.compile(
    r"^[vV]?(\d+(?:\.\d+)*)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$"
)


def _state_file() -> Path:
    return config.BASE_DIR / "data" / "update_state.json"


def _read_state() -> dict[str, Any]:
    try:
        path = _state_file()
        if path.is_file():
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return raw
    except Exception:  # noqa: BLE001
        pass
    return {}


def _write_state(state: dict[str, Any]) -> None:
    try:
        path = _state_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:  # noqa: BLE001 - 数据目录只读时不阻断正常使用
        pass


def normalize_version(raw: str | None) -> str:
    """去掉前导 v/V 和首尾空白。"""
    text = (raw or "").strip()
    if text[:1] in ("v", "V"):
        text = text[1:]
    return text


def parse_version(raw: str | None) -> tuple[tuple[int, ...], tuple[tuple[int, int | str], ...] | None]:
    """解析语义化版本号为可比较元组。

    稳定版 prerelease 段为 None（排序高于任何预发布版）。
    """
    text = (raw or "").strip()
    m = _SEMVER_RE.match(text)
    if not m:
        raise ValueError(f"无法解析版本号: {raw!r}")
    nums = [int(part) for part in m.group(1).split(".")]
    while len(nums) > 3 and nums[-1] == 0:
        nums.pop()
    while len(nums) < 3:
        nums.append(0)
    pre_raw = m.group(2)
    if not pre_raw:
        return tuple(nums), None
    pre_parts: list[tuple[int, int | str]] = []
    for seg in pre_raw.split("."):
        if seg.isdigit():
            pre_parts.append((0, int(seg)))
        else:
            pre_parts.append((1, seg.lower()))
    return tuple(nums), tuple(pre_parts)


def compare_versions(a: str | None, b: str | None) -> int:
    """比较版本号 a 与 b：a > b 返回 1，a < b 返回 -1，相等返回 0。"""
    nums_a, pre_a = parse_version(a)
    nums_b, pre_b = parse_version(b)
    if nums_a != nums_b:
        return 1 if nums_a > nums_b else -1
    if pre_a is None and pre_b is None:
        return 0
    if pre_a is None:
        return 1
    if pre_b is None:
        return -1
    if pre_a != pre_b:
        return 1 if pre_a > pre_b else -1
    return 0


def is_newer_version(candidate: str | None, current: str | None) -> bool:
    """判断 candidate 是否严格高于 current；任一版本号非法时安全返回 False。"""
    try:
        return compare_versions(candidate, current) > 0
    except ValueError:
        return False


def _official_repo_and_releases() -> tuple[str, str]:
    channels = brand_guard.official_channels()
    repo = str(channels.get("repo_url") or _FALLBACK_REPO).rstrip("/")
    releases = str(channels.get("releases_url") or f"{repo}/releases/latest")
    return repo, releases


def resolve_feed_url() -> tuple[str, str, bool]:
    """返回 (请求地址, 浏览器打开发布页地址, 是否自定义源)。"""
    repo, releases_url = _official_repo_and_releases()
    custom = (config.settings.UPDATE_CHECK_URL or "").strip()
    if custom:
        return custom, releases_url, True
    m = re.match(r"^https?://github\.com/([^/]+/[^/]+?)(?:\.git)?/?$", repo, re.I)
    owner_repo = m.group(1) if m else "yunyun123111/docflow"
    api_url = f"https://api.github.com/repos/{owner_repo}/releases/latest"
    return api_url, releases_url, False


def _pick_recommended_asset(assets: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not assets:
        return None
    scored: list[tuple[int, dict[str, Any]]] = []
    for item in assets:
        name = str(item.get("name") or "").lower()
        score = 10
        if name.endswith(".msi"):
            score = 100
        elif "desktop" in name and name.endswith(".zip"):
            score = 90
        elif name.endswith(".exe"):
            score = 80
        elif name.endswith(".zip"):
            score = 70
        scored.append((score, item))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    return scored[0][1]


def _parse_release_payload(payload: Any, fallback_release_url: str) -> dict[str, Any]:
    """兼容 GitHub Releases API JSON 与 packaging/release.ps1 生成的 latest.json。"""
    if not isinstance(payload, dict):
        raise ValueError("更新源返回的 JSON 不是对象")

    # 1. GitHub Releases API 格式
    if "tag_name" in payload:
        if payload.get("draft"):
            raise ValueError("最新发布仍处于草稿状态")
        tag = str(payload.get("tag_name") or "").strip()
        latest_ver = normalize_version(tag)
        if not latest_ver:
            raise ValueError("GitHub Release 缺少有效的 tag_name")
        # 校验版本号格式合法性
        parse_version(latest_ver)
        assets: list[dict[str, Any]] = []
        for raw in payload.get("assets") or []:
            if not isinstance(raw, dict):
                continue
            dl = str(raw.get("browser_download_url") or "").strip()
            if not dl:
                continue
            digest = str(raw.get("digest") or "").strip().lower()
            sha = ""
            if digest.startswith("sha256:"):
                sha = digest.split(":", 1)[1]
            elif re.fullmatch(r"[0-9a-f]{64}", digest):
                sha = digest
            assets.append({
                "name": str(raw.get("name") or Path(dl).name),
                "size": int(raw.get("size") or 0),
                "download_url": dl,
                "sha256": sha,
            })
        return {
            "latest_version": latest_ver,
            "tag": tag or f"v{latest_ver}",
            "release_name": str(payload.get("name") or tag or f"v{latest_ver}"),
            "release_notes": str(payload.get("body") or "").strip(),
            "published_at": str(payload.get("published_at") or ""),
            "prerelease": bool(payload.get("prerelease", False)),
            "release_url": str(payload.get("html_url") or fallback_release_url),
            "assets": assets,
            "recommended_asset": _pick_recommended_asset(assets),
        }

    # 2. DocFlow release/latest.json 格式
    if "version" in payload:
        latest_ver = normalize_version(str(payload.get("version") or ""))
        parse_version(latest_ver)
        tag = str(payload.get("tag") or f"v{latest_ver}").strip()
        download = str(payload.get("download") or fallback_release_url).strip()
        asset_name = str(payload.get("asset") or "").strip()
        assets = []
        if asset_name:
            asset_dl = str(payload.get("asset_url") or download).strip()
            assets.append({
                "name": asset_name,
                "size": int(payload.get("size") or 0),
                "download_url": asset_dl,
                "sha256": str(payload.get("sha256") or ""),
            })
        return {
            "latest_version": latest_ver,
            "tag": tag,
            "release_name": f"DocFlow {tag}",
            "release_notes": str(payload.get("notes") or "").strip(),
            "published_at": str(payload.get("built_at") or payload.get("published_at") or ""),
            "prerelease": bool(payload.get("prerelease", False)),
            "release_url": download or fallback_release_url,
            "assets": assets,
            "recommended_asset": _pick_recommended_asset(assets),
        }

    raise ValueError("更新源响应缺少 tag_name 或 version 字段")


def _decorate_result(raw: dict[str, Any], state: dict[str, Any], *, cached: bool) -> dict[str, Any]:
    """根据当前版本号、忽略列表和设置，实时计算最终状态字段。"""
    current = config.VERSION
    ignored_ver = normalize_version(str(state.get("ignored_version") or ""))
    feed_url, releases_url, _ = resolve_feed_url()
    latest = normalize_version(str(raw.get("latest_version") or ""))
    ok = bool(raw.get("ok", False))
    has_update = ok and bool(latest) and is_newer_version(latest, current)
    ignored = bool(has_update and ignored_ver and latest == ignored_ver)
    if not ok:
        status = raw.get("status") or "error"
    elif has_update:
        status = "update_available"
    else:
        status = "up_to_date"

    return {
        "ok": ok,
        "status": status,
        "current_version": current,
        "latest_version": latest,
        "tag": str(raw.get("tag") or (f"v{latest}" if latest else "")),
        "has_update": has_update,
        "ignored": ignored,
        "should_notify": bool(has_update and not ignored),
        "ignored_version": ignored_ver,
        "auto_check_enabled": bool(config.settings.UPDATE_CHECK_ENABLED),
        "custom_url": (config.settings.UPDATE_CHECK_URL or "").strip(),
        "source_url": str(raw.get("source_url") or feed_url),
        "release_url": str(raw.get("release_url") or releases_url),
        "release_name": str(raw.get("release_name") or ""),
        "release_notes": str(raw.get("release_notes") or ""),
        "published_at": str(raw.get("published_at") or ""),
        "prerelease": bool(raw.get("prerelease", False)),
        "assets": list(raw.get("assets") or []),
        "recommended_asset": raw.get("recommended_asset"),
        "checked_at": str(raw.get("checked_at") or ""),
        "cached": cached,
        "error": str(raw.get("error") or ""),
        "app_update_supported": is_update_supported(),
    }


def _idle_result(state: dict[str, Any], *, status: str = "idle") -> dict[str, Any]:
    feed_url, releases_url, _ = resolve_feed_url()
    ignored_ver = normalize_version(str(state.get("ignored_version") or ""))
    return {
        "ok": False,
        "status": status,
        "current_version": config.VERSION,
        "latest_version": "",
        "tag": "",
        "has_update": False,
        "ignored": False,
        "should_notify": False,
        "ignored_version": ignored_ver,
        "auto_check_enabled": bool(config.settings.UPDATE_CHECK_ENABLED),
        "custom_url": (config.settings.UPDATE_CHECK_URL or "").strip(),
        "source_url": feed_url,
        "release_url": releases_url,
        "release_name": "",
        "release_notes": "",
        "published_at": "",
        "prerelease": False,
        "assets": [],
        "recommended_asset": None,
        "checked_at": "",
        "cached": False,
        "error": "",
        "app_update_supported": is_update_supported(),
    }


def get_status() -> dict[str, Any]:
    """返回最近一次更新检测状态（不发起网络请求）。"""
    with _LOCK:
        state = _read_state()
        feed_url, _, _ = resolve_feed_url()
        if (
            _cache is not None
            and _cache.get("source_url") == feed_url
            and _cache.get("current_version") == config.VERSION
        ):
            return _decorate_result(_cache, state, cached=True)
        last = state.get("last_result")
        if (
            isinstance(last, dict)
            and last.get("source_url") == feed_url
            and last.get("current_version") == config.VERSION
        ):
            return _decorate_result(last, state, cached=True)
        return _idle_result(state)


def _parse_size_label(text: str) -> int:
    m = re.search(r"(\d+(?:\.\d+)?)\s*(Bytes|KB|MB|GB|KiB|MiB|GiB)\b", text, re.I)
    if not m:
        return 0
    val = float(m.group(1))
    unit = m.group(2).lower()
    mult = {
        "bytes": 1,
        "kb": 1024,
        "kib": 1024,
        "mb": 1024**2,
        "mib": 1024**2,
        "gb": 1024**3,
        "gib": 1024**3,
    }.get(unit, 1)
    return int(val * mult)


def _html_to_text(raw: str) -> str:
    if not raw:
        return ""
    text = re.sub(r"<\s*br\s*/?>", "\n", raw, flags=re.I)
    text = re.sub(r"</\s*(p|div|li|h[1-6]|tr)\s*>", "\n", text, flags=re.I)
    text = re.sub(r"<\s*li[^>]*>", "• ", text, flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    text = html_lib.unescape(text)
    lines = [ln.rstrip() for ln in text.splitlines()]
    return "\n".join(ln for ln in lines if ln).strip()


def _parse_releases_atom(xml_text: str, tag: str) -> dict[str, str]:
    """从 GitHub releases.atom 提取发布标题、时间与说明（无 API 限流）。"""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return {}
    ns = {"a": "http://www.w3.org/2005/Atom"}
    for entry in root.findall("a:entry", ns):
        link_el = entry.find("a:link", ns)
        href = (link_el.attrib.get("href", "") if link_el is not None else "")
        entry_id = entry.findtext("a:id", "", ns)
        if not (href.endswith(f"/tag/{tag}") or entry_id.endswith(f"/{tag}")):
            continue
        title = (entry.findtext("a:title", "", ns) or "").strip()
        updated = (entry.findtext("a:updated", "", ns) or "").strip()
        content = _html_to_text(entry.findtext("a:content", "", ns) or "")
        return {"release_name": title, "published_at": updated, "release_notes": content}
    return {}


def _parse_expanded_assets(html_text: str, owner_repo: str, tag: str) -> list[dict[str, Any]]:
    """从 GitHub expanded_assets 片段提取安装包下载链接与校验摘要。"""
    assets: list[dict[str, Any]] = []
    prefix = f"/{owner_repo}/releases/download/{tag}/"
    for block in re.findall(r"<li\b[^>]*>.*?</li>", html_text, re.S | re.I):
        m_href = re.search(r'href="([^"]*?/releases/download/[^"]+)"', block)
        if not m_href:
            continue
        rel_href = html_lib.unescape(m_href.group(1))
        if prefix.lower() not in rel_href.lower():
            continue
        dl = rel_href if rel_href.startswith("http") else f"https://github.com{rel_href}"
        name = rel_href.rsplit("/", 1)[-1]
        m_sha = re.search(r"sha256:([0-9a-f]{64})", block, re.I)
        assets.append({
            "name": name,
            "size": _parse_size_label(block),
            "download_url": dl,
            "sha256": m_sha.group(1).lower() if m_sha else "",
        })
    return assets


def _fetch_github_web_fallback(
    owner_repo: str,
    releases_url: str,
    headers: dict[str, str],
) -> dict[str, Any]:
    """当 api.github.com 触发 403/429 频率限制时，改走无 API 限额的 GitHub 网页/Atom 通道。"""
    web_headers = {**headers, "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"}
    latest_web = f"https://github.com/{owner_repo}/releases/latest"
    r_head = httpx.get(
        latest_web,
        timeout=REQUEST_TIMEOUT_SECONDS,
        follow_redirects=False,
        headers=web_headers,
    )
    loc = ""
    if r_head.status_code in (301, 302, 303, 307, 308):
        loc = str(r_head.headers.get("location") or "")
    elif r_head.status_code == 200:
        loc = str(r_head.url)
    else:
        r_head.raise_for_status()

    m_tag = re.search(r"/releases/tag/([^/?#]+)", loc)
    if not m_tag:
        raise ValueError("未找到已发布的版本标签")
    tag = m_tag.group(1).strip()
    latest_ver = normalize_version(tag)
    parse_version(latest_ver)

    meta: dict[str, str] = {}
    try:
        r_atom = httpx.get(
            f"https://github.com/{owner_repo}/releases.atom",
            timeout=5.0,
            follow_redirects=True,
            headers=web_headers,
        )
        if r_atom.status_code == 200:
            meta = _parse_releases_atom(r_atom.text, tag)
    except Exception:  # noqa: BLE001
        pass

    assets: list[dict[str, Any]] = []
    try:
        r_assets = httpx.get(
            f"https://github.com/{owner_repo}/releases/expanded_assets/{quote(tag, safe='')}",
            timeout=5.0,
            follow_redirects=True,
            headers=web_headers,
        )
        if r_assets.status_code == 200:
            assets = _parse_expanded_assets(r_assets.text, owner_repo, tag)
    except Exception:  # noqa: BLE001
        pass

    tag_url = loc if loc.startswith("http") else f"https://github.com{loc}"
    return {
        "latest_version": latest_ver,
        "tag": tag,
        "release_name": meta.get("release_name") or f"DocFlow {tag}",
        "release_notes": meta.get("release_notes") or "",
        "published_at": meta.get("published_at") or "",
        "prerelease": False,
        "release_url": tag_url or releases_url,
        "assets": assets,
        "recommended_asset": _pick_recommended_asset(assets),
    }


def _friendly_http_error(exc: Exception) -> str:
    if isinstance(exc, httpx.TimeoutException):
        return "连接更新服务器超时，可稍后重试或点击链接前往官网查看"
    if isinstance(exc, httpx.ConnectError):
        return "无法连接到更新服务器（请检查网络或代理设置）"
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        if code in (403, 429):
            return f"GitHub API 请求频率受限（HTTP {code}），可稍后再试或直接打开发布页"
        if code == 404:
            return "未在仓库找到已发布的正式版本（HTTP 404）"
        return f"更新服务器返回异常状态（HTTP {code}）"
    if isinstance(exc, ValueError):
        return f"更新信息解析失败：{str(exc)[:120]}"
    return f"检查更新失败：{str(exc)[:120]}"


def check_for_updates(force: bool = False) -> dict[str, Any]:
    """检查是否有新版本可用。

    Args:
        force: True 时忽略 TTL 缓存并忽略 auto_check_enabled=False 立即拉取；
               False 时仅在开启自动检查且缓存过期（或从未成功检查）时请求网络。
    """
    global _cache, _cache_ts

    feed_url, releases_url, _ = resolve_feed_url()
    now = time.time()

    with _LOCK:
        state = _read_state()
        if not force and not config.settings.UPDATE_CHECK_ENABLED:
            last = _cache or state.get("last_result")
            if (
                isinstance(last, dict)
                and last.get("source_url") == feed_url
                and last.get("current_version") == config.VERSION
            ):
                return _decorate_result(last, state, cached=True)
            return _idle_result(state, status="disabled")

        if not force:
            if (
                _cache is not None
                and _cache.get("source_url") == feed_url
                and _cache.get("current_version") == config.VERSION
            ):
                ttl = AUTO_CHECK_TTL_SECONDS if _cache.get("ok") else 300
                if (now - _cache_ts) < ttl:
                    return _decorate_result(_cache, state, cached=True)
            last = state.get("last_result")
            last_ts = float(state.get("last_check_ts") or 0.0)
            if (
                isinstance(last, dict)
                and last.get("ok")
                and last.get("source_url") == feed_url
                and last.get("current_version") == config.VERSION
                and (now - last_ts) < AUTO_CHECK_TTL_SECONDS
            ):
                _cache = dict(last)
                _cache_ts = last_ts
                return _decorate_result(last, state, cached=True)

    checked_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    headers = {
        "User-Agent": f"DocFlow/{config.VERSION}",
        "Accept": "application/vnd.github+json",
    }

    raw_result: dict[str, Any]
    try:
        resp = httpx.get(
            feed_url,
            timeout=REQUEST_TIMEOUT_SECONDS,
            follow_redirects=True,
            headers=headers,
        )
        m_api_repo = re.match(
            r"^https://api\.github\.com/repos/([^/]+/[^/]+)/releases/latest$",
            feed_url,
            re.I,
        )
        if resp.status_code in (403, 429) and m_api_repo:
            logger.info("GitHub API 返回 HTTP %s，自动切换无 API 限流发布页通道", resp.status_code)
            parsed = _fetch_github_web_fallback(m_api_repo.group(1), releases_url, headers)
        else:
            resp.raise_for_status()
            parsed = _parse_release_payload(resp.json(), releases_url)
        raw_result = {
            **parsed,
            "ok": True,
            "current_version": config.VERSION,
            "source_url": feed_url,
            "checked_at": checked_at,
            "error": "",
        }
    except Exception as exc:  # noqa: BLE001
        msg = _friendly_http_error(exc)
        logger.info("更新检测未成功 (%s): %s", feed_url, msg)
        raw_result = {
            "ok": False,
            "status": "error",
            "current_version": config.VERSION,
            "latest_version": "",
            "tag": "",
            "release_url": releases_url,
            "release_name": "",
            "release_notes": "",
            "published_at": "",
            "prerelease": False,
            "assets": [],
            "recommended_asset": None,
            "source_url": feed_url,
            "checked_at": checked_at,
            "error": msg,
        }

    with _LOCK:
        state = _read_state()
        _cache = dict(raw_result)
        _cache_ts = time.time()
        # 如果网络检查失败但磁盘里之前有成功的版本结果，手动强制检查时仍返回本次错误；
        # 仅在本次成功时覆盖持久化结果（或之前无持久化结果时写入）。
        if raw_result["ok"] or not isinstance(state.get("last_result"), dict):
            state["last_result"] = raw_result
            state["last_check_ts"] = _cache_ts if raw_result["ok"] else 0.0
            _write_state(state)
        return _decorate_result(raw_result, state, cached=False)


def set_ignored_version(version: str | None) -> dict[str, Any]:
    """设置或清空忽略提醒的版本号，并返回最新的状态。"""
    norm = normalize_version(version)
    with _LOCK:
        state = _read_state()
        state["ignored_version"] = norm
        _write_state(state)
        return get_status()


def reset_cache() -> None:
    """清进程内缓存，供测试使用。"""
    global _cache, _cache_ts
    with _LOCK:
        _cache = None
        _cache_ts = 0.0


# ======================= 应用内更新（仅 Windows 打包桌面版） =======================

_update_lock = threading.Lock()
_update_thread: threading.Thread | None = None
_update_state: dict[str, Any] = {
    "state": "idle", "received": 0, "total": 0, "message": "", "version": "",
    "error": "", "asset": "",
}


def is_update_supported() -> bool:
    """应用内更新仅支持 Windows 冻结桌面版；源码/非 Windows 走「前往下载页」。"""
    return bool(config.IS_FROZEN and sys.platform == "win32")


def _updates_dir() -> Path:
    return config.BASE_DIR / "updates"


def _app_dir() -> Path:
    """当前程序所在目录（更新脚本要整体改名替换的就是它）。"""
    return Path(sys.executable).resolve().parent


def _exe_name() -> str:
    return Path(sys.executable).name or "DocFlow.exe"


def pick_update_asset(assets: list[dict[str, Any]] | None, recommended: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """选更新包：zip 整包优先（桌面版方便整体替换），其次推荐项，最后任一可下载资产。"""
    cands = [a for a in (assets or []) if isinstance(a, dict) and str(a.get("download_url") or "").strip()]
    zips = [a for a in cands if str(a.get("name") or "").lower().endswith(".zip")]
    if zips:
        zips.sort(key=lambda a: (1 if "desktop" in str(a.get("name") or "").lower() else 0,
                                 int(a.get("size") or 0)), reverse=True)
        return zips[0]
    if isinstance(recommended, dict) and str(recommended.get("download_url") or "").strip():
        return recommended
    return cands[0] if cands else None


def update_progress() -> dict[str, Any]:
    with _update_lock:
        snap = dict(_update_state)
    snap["supported"] = is_update_supported()
    return snap


def _set_update(**kw: Any) -> None:
    with _update_lock:
        _update_state.update(kw)


def _reset_update_state() -> None:
    with _update_lock:
        _update_state.update({"state": "idle", "received": 0, "total": 0, "message": "",
                              "version": "", "error": "", "asset": ""})


def _download_to_file(url: str, dest: Path, total_hint: int = 0, chunk_size: int = 256 * 1024) -> tuple[int, str]:
    """流式下载到 dest，返回 (实际字节数, 响应头里的 sha256 摘要或空)。"""
    headers = {"User-Agent": f"DocFlow/{config.VERSION}"}
    received = 0
    digest_header = ""
    with httpx.stream("GET", url, timeout=httpx.Timeout(60.0, connect=15.0), follow_redirects=True,
                      headers=headers) as resp:
        resp.raise_for_status()
        digest_header = str(resp.headers.get("x-checksum-sha256") or "").strip().lower()
        cl = int(resp.headers.get("content-length") or 0)
        total = cl or total_hint
        if total and total != _update_state.get("total"):
            _set_update(total=total)
        with open(dest, "wb") as fh:
            for chunk in resp.iter_bytes(chunk_size):
                if not chunk:
                    continue
                fh.write(chunk)
                received += len(chunk)
                _set_update(received=received)
    return received, digest_header


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _script_dir_for(app_dir: Path) -> Path:
    """脚本不能放在会被整体改名的 app_dir 里面（便携版数据目录可能就在内部）。"""
    upd = _updates_dir().resolve()
    try:
        upd.relative_to(app_dir.resolve())
        return Path(tempfile.gettempdir())
    except ValueError:
        return upd


def build_update_script(zip_path: Path, app_dir: Path, exe_name: str = "DocFlow.exe",
                        version: str = "", script_dir: Path | None = None) -> Path:
    """生成更新脚本：等旧进程退出 → 现目录改名 *.old → 解压新包 → 启动新 exe → 清理 .old。"""
    sdir = script_dir or _script_dir_for(app_dir)
    sdir.mkdir(parents=True, exist_ok=True)
    script = sdir / f"apply_update_{normalize_version(version) or 'new'}.cmd"
    app = str(app_dir)
    old = app + ".old"
    zip_p = str(zip_path)
    content = "\r\n".join([
        "@echo off",
        "chcp 65001 >nul",
        "setlocal",
        f'set "APP_DIR={app}"',
        f'set "OLD_DIR={old}"',
        f'set "ZIP_FILE={zip_p}"',
        f'set "EXE_NAME={exe_name}"',
        f"rem DocFlow {normalize_version(version) or ''} 应用内更新脚本",
        "rem 1) 等待旧进程退出（最多约 60 秒）",
        "set /a WAIT_COUNT=0",
        ":wait_loop",
        'tasklist /FI "IMAGENAME eq %EXE_NAME%" 2>nul | find /I "%EXE_NAME%" >nul',
        "if not errorlevel 1 (",
        "  set /a WAIT_COUNT+=1",
        "  if %WAIT_COUNT% GEQ 60 goto do_update",
        "  timeout /t 1 /nobreak >nul",
        "  goto wait_loop",
        ")",
        ":do_update",
        "rem 2) 现有目录改名 *.old",
        'if exist "%OLD_DIR%" rmdir /s /q "%OLD_DIR%"',
        'move "%APP_DIR%" "%OLD_DIR%"',
        "rem 3) 解压新包到原目录",
        'powershell -NoProfile -ExecutionPolicy Bypass -Command "Expand-Archive -LiteralPath \'%ZIP_FILE%\' -DestinationPath \'%APP_DIR%\' -Force"',
        "rem 4) 启动新版本",
        'start "" "%APP_DIR%\\%EXE_NAME%"',
        "rem 5) 清理旧目录",
        "timeout /t 3 /nobreak >nul",
        'if exist "%OLD_DIR%" rmdir /s /q "%OLD_DIR%"',
        "endlocal",
        "exit /b 0",
        "",
    ])
    script.write_text(content, encoding="utf-8")
    return script


def _launch_script(script: Path) -> None:
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    subprocess.Popen(["cmd.exe", "/c", str(script)], creationflags=flags, close_fds=True)


def _exit_process() -> None:
    """脚本已在后台等本进程退出：直接结束，由脚本改名并重启新版本。"""
    os._exit(0)


def _update_worker(asset: dict[str, Any], version: str) -> None:
    zip_path: Path | None = None
    try:
        updates = _updates_dir()
        updates.mkdir(parents=True, exist_ok=True)
        name = f"DocFlow-{normalize_version(version) or 'new'}.zip"
        zip_path = updates / name
        part = zip_path.with_suffix(".zip.part")
        part.unlink(missing_ok=True)
        url = str(asset.get("download_url") or "")
        expected_sha = str(asset.get("sha256") or "").strip().lower()
        total = int(asset.get("size") or 0)
        _set_update(state="downloading", received=0, total=total, message="正在下载更新包…",
                    error="", version=normalize_version(version), asset=str(asset.get("name") or ""))
        _, header_sha = _download_to_file(url, part, total_hint=total)
        expected_sha = expected_sha or header_sha
        _set_update(state="verifying", message="正在校验更新包…")
        if expected_sha:
            actual = _sha256_file(part)
            if actual.lower() != expected_sha.lower():
                part.unlink(missing_ok=True)
                _set_update(state="error", message="更新包 SHA256 校验失败，已中止（请到发布页手动下载）",
                            error="sha256_mismatch")
                return
        else:
            logger.warning("更新包未提供 SHA256 摘要，跳过完整性校验: %s", url)
        part.replace(zip_path)
        script = build_update_script(zip_path, _app_dir(), _exe_name(), version)
        _set_update(state="ready", message="更新包已就绪，准备重启并应用更新…", total=total or _update_state.get("received", 0))
        _set_update(state="applying", message="正在退出并应用更新，程序将自动重启…")
        _launch_script(script)
        time.sleep(0.5)
        _exit_process()
    except Exception as exc:  # noqa: BLE001
        logger.warning("应用内更新失败: %s", exc)
        _set_update(state="error", message=f"更新失败：{str(exc)[:160]}", error="download_failed")


def start_update() -> dict[str, Any]:
    """开始下载并应用更新。仅 Windows 冻结桌面版可用；返回当前进度快照。"""
    global _update_thread
    if not is_update_supported():
        snap = update_progress()
        snap.update({"supported": False, "state": "idle",
                     "message": "仅 Windows 打包桌面版支持应用内更新，源码模式请前往发布页下载"})
        return snap
    with _LOCK:
        if _update_thread is not None and _update_thread.is_alive():
            return update_progress()
        status = get_status()
        if not status.get("has_update"):
            snap = update_progress()
            snap.update({"error": "no_update", "message": "当前没有可用更新，请先检查更新"})
            return snap
        asset = pick_update_asset(status.get("assets") or [], status.get("recommended_asset"))
        if not asset or not str(asset.get("download_url") or "").startswith(("http://", "https://")):
            snap = update_progress()
            snap.update({"state": "error", "error": "no_asset", "message": "未找到可下载的更新包，请前往发布页手动下载"})
            return snap
        version = str(status.get("latest_version") or "")
        _set_update(state="downloading", received=0, total=int(asset.get("size") or 0),
                    message="正在准备下载更新包…", error="", version=version,
                    asset=str(asset.get("name") or ""))
        _update_thread = threading.Thread(target=_update_worker, args=(asset, version),
                                          daemon=True, name="docflow-updater")
        _update_thread.start()
        return update_progress()
