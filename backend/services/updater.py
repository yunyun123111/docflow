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

import html as html_lib
import json
import re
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
            assets.append({
                "name": str(raw.get("name") or Path(dl).name),
                "size": int(raw.get("size") or 0),
                "download_url": dl,
                "sha256": "",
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
