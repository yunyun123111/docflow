# -*- coding: utf-8 -*-
r"""署名封印与授权自校验：把「作者是谁」从一次查找替换变成一件需要逆向才能干的事。

为什么有这个模块
----------------
DocFlow 免费分发，闲鱼/淘宝上有人把它改名换皮后收费卖。以前署名是明文常量
`AUTHOR = "<作者名>"`，对二道贩子来说就是一次「查找替换」的成本，所以在这里：

* 作者、仓库、许可文本以 XOR + Base32 编码存放，并用 HMAC-SHA256 封印；
* 改任何一个字段而不重算封印 → 校验失败，程序拒绝运行（见 blocked()）；
* 想重算封印就得先还原编码算法与密钥派生，不是改个字符串能糊弄过去的；
* 官方渠道地址单独编码、单独封印：即使主封印被改坏，界面仍然指向原作者仓库。

诚实的边界
----------
算法和密钥都在本机，理论上可以逆向，所以这是**提高成本的威慑**，不是 DRM。
它挡得住「查找替换改名就出货」的大多数人手，挡不住决心逆向的工程师。
真正有法律效力的是 LICENSE（PolyForm Noncommercial 1.0.0）+ 公开首发时间戳 +
平台侵权投诉，流程见 docs/防倒卖与维权.md。

与 brand.py 的分工
------------------
brand.py 负责「对外呈现」：安装指纹、许可证原文、关于页数据；本模块负责
「身份是否可信」。brand.py 的署名常量全部来自这里，不再是可明文编辑的常量。
注意 services/seal.py 是盖章检测，和这里的「封印」无关。

行为约定
--------
* 身份封印失败 → 硬阻断：桌面版弹窗退出，接口返回 403 说明页（唯一放行的
  接口是 /api/system/integrity，否则界面就没地方告诉用户发生了什么）。
* 随包文件（LICENSE / 使用说明 / 前端 meta）署名缺失 → 软告警，不阻断：
  这些文件会被打包工具改行尾、加 BOM，硬阻断只会误伤正常用户。
* 版本过旧 → 只提示不报废（见 staleness()），把倒卖出去的旧包导流回官方渠道。
* 源码形态可用 DOCFLOW_BRAND_GUARD=off 关掉硬阻断（作者自己调试用）；
  打包成 exe 后该变量无效，免得倒卖者在启动脚本里加一行就绕开。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import sys
import threading
from datetime import date, datetime
from pathlib import Path

from backend import config

# ---- 封印块：由 packaging/gen_brand_guard.py 生成，手改会让程序拒绝启动 ----
# >>> BRAND-SEAL:BEGIN（勿手改，改署名请编辑 packaging/gen_brand_guard.py）>>>
_SEAL_TWEAK = "dfb1-9c4e7ab2"
_SEAL_PAYLOAD_B32 = (
    "AZIP6D7DK64URGRADY5AVPKYNWY4PLOINHRTSKYTSOWT5RC3GISSEB7MC22QL5CSZR"
    "XEYMCF7QHH7NUC66HDV7DLMZJJ5NJ63ZFCQOKMICWUXJQO6QLJU6KTGMDKCSD7W6BM"
    "BAR5WN5CWBMT7Z5YEBL7PNPR55YZ6JI2KX7HONMGCRPROF33HD6ZSQVL6JKHKDP26J"
    "G5LY4CKHQ374LLUDXYBKLCUHTPLW7UQ652TDWJ4B54NFSFVE7WNHQFYMJOHMO6YF5X"
    "OG4VJW3VKEXBVIKCOG7JVP5XGGYW2Z2M2TWHVHQDONTV6XV4C37FZM2UZN7WGLIQU5"
    "CDVZOUPFT7IOVVU3NQU6VPB2ULJSXDS4F7Y44HJTPALJO327LTBIM2HJYSKHWMPTVY"
    "TPSZOHTVLPWLWT67G6HTATNFVP26R2FKXS3KYSIFSEYQNK6U7D7ATYFCTRBG23R4BG"
    "OPAKJBPORSQMPPHIPBTFO2T7SCOV6HXWXQEQVVHWFPF3PEAOAIBAAPEWFNDW7E5TDK"
    "J54VB7CRO6ZY76MUFK7XQ62Q3OUSRRA5GISRUXPSCP2FVOCJ3VURGLIQXVBHPMU37K"
    "ETXO3JMUIIBYT3TYBX6627AD5RN4S6UVP6O7S5G4NPCGZ25XDK3TLV4M5CID4J5ZTZ"
    "EQJYE4JC32YI7MO6YGGQNZEDGDHJBY33RH7LSMW3AJTKKDOOGMWFLUSCEE2DVRE2MD"
    "XHCXOHKXZFCO6FMOXT2TWI6ON6NVLF5V5YF3BGYOJWAQA3YQFGA7TBNGTJJEQQXOSV"
    "OS5NJJOZXZHKJ3FDAEUPOKGW3DPZV2A2TQHIKPVZAX6KVREZOKBP4SSCPBV54PNUSP"
    "MS25VOFGN3R47ZSUHPY4E6PDPRNAG33H5TPG4TGBFBGH7CNDW23O2WLTGVJC6QWDON"
    "Y66UBXMEZPS4UC3WCU7RKVY2XGX2UQ53YKRTDX22GKHWL4ZCAXMUBD6XDCSXDCKDQS"
    "BKBO7UIR52TC64C6UWM5VHTXNDHSJE4==="
)
_SEAL_DIGEST_B32 = (
    "3ZH2HN7YN55FF7L65NJHTTUW2PBHZOBLCQZGW66GGCN3OMJUVFFNQR76WSUD2LABV4"
    "T32ALQZKLYTTTZXB6BGMJSPLCDBSVWM467WQY="
)
_OFFICIAL_B32 = (
    "I33TGJVINRMXF4FABMWXD3YOKOBHUFJ5S3NMSV26ULBIETCJ6FXFRCRHEGYCMDBCXL"
    "XF2JDXXNMATHBEJN34DBEKDABPFQMBJJH6WM2SU42XZMDNKVS3Z2KME4V66GCIR4SE"
    "UY6CTGNRYE7MQHNACHFRFUP7S4BBXFUFGYNB75NAW4PTDMCNM2KPPLJZXC2PLWX4TA"
    "S3ITVH6E5WHU7PG7KDN2V66R3FG2ZEMF65MRBWDRENSQNALL64RZBUT7TOLCTH2P55"
    "OBJXHJVYAV3HNZAHJGZT4VLCQXI5UHIG6TPJQFIDWB5FJIJ2E27CUVLPX62VAILK7A"
    "BERXLZCQ7ZNWWXCEO6HSEHIBN32YA="
)
_OFFICIAL_DIGEST_B32 = (
    "S5OKPRISJIXB5BBY7IJJUALX6UEBU6L7XKUTN5X63AXIXCRYDONZED5HYBARW6Q2QM"
    "5PYEM6KETKKWYVFR5OZL3O6XY5Y6OZRFRBTTA="
)
# 生成时间 2026-12-08 · 发布日期 2026-12-08 · 阈值 180 天
# <<< BRAND-SEAL:END <<<

_LOCK = threading.RLock()
_identity_cache: dict | None = None
_official_cache: dict | None = None
_report_cache: dict | None = None
_blocked: dict | None = None


class BrandTamperError(RuntimeError):
    """署名封印校验失败。"""


# ---------------- 编解码（必须与 packaging/gen_brand_guard.py 保持一致） ----------------
def _derive_keys(tweak: str) -> dict[str, bytes]:
    seed = tweak.encode("utf-8")
    return {
        "payload": hashlib.sha256(seed + b"\x01payload").digest(),
        "digest": hashlib.sha256(seed + b"\x01digest").digest(),
        "official": hashlib.sha256(seed + b"\x01official").digest(),
        "official_digest": hashlib.sha256(seed + b"\x01officiald").digest(),
    }


def _xor(data: bytes, key: bytes) -> bytes:
    kl = len(key)
    return bytes(b ^ key[i % kl] for i, b in enumerate(data))


def _canonical(payload: dict) -> bytes:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def _unpack(blob: str, key: bytes) -> dict:
    """解一段 XOR+Base32 文本。任何解不开的情况都归为「被改动过」。

    刻意不把 binascii/UnicodeDecodeError 之类原样抛出去：那会在界面上留下
    traceback，正版用户只会以为程序坏了；而换皮者改一个字符也应当得到
    同一条「封印校验失败 + 官方渠道」的说明。
    """
    try:
        raw = _xor(base64.b32decode(blob, casefold=True), key)
        data = json.loads(raw.decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise BrandTamperError("封印内容无法解码（署名常量被人改动过）") from exc
    if not isinstance(data, dict):
        raise BrandTamperError("封印内容格式非法")
    return data


def _sealed_map(blob: str, digest_blob: str, payload_key: bytes, digest_key: bytes) -> dict:
    data = _unpack(blob, payload_key)
    try:
        want = _xor(base64.b32decode(digest_blob, casefold=True), digest_key).decode("ascii")
    except Exception as exc:  # noqa: BLE001
        raise BrandTamperError("封印摘要无法解码（署名常量被人改动过）") from exc
    got = hmac.new(digest_key, _canonical(data), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(want, got):
        raise BrandTamperError("封印摘要与内容不匹配（署名常量被人改动过）")
    return data


# ---------------- 身份常量 ----------------
def seal_compiled() -> bool:
    """署名封印模块是否已编译为二进制（Nuitka / Cython 的产物）。

    关于页据此显示「封印形态：二进制 / 源码」。注意 Nuitka 会把 __file__ 仍报成
    原 .py 路径，所以判定依据是 loader 类型而不是文件名。
    """
    loader = globals().get("__loader__")
    name = f"{type(loader).__module__}.{type(loader).__name__}".lower()
    return "nuitka" in name or "extension" in name or "cython" in name


def identity(force: bool = False) -> dict:
    """解码后的署名常量。命中进程缓存时不再重复校验；force=True 强制重解码。"""
    global _identity_cache
    with _LOCK:
        if _identity_cache is not None and not force:
            return dict(_identity_cache)
        if force:
            _identity_cache = None
        if not _SEAL_TWEAK or not _SEAL_PAYLOAD_B32:
            raise BrandTamperError("封印块未生成，请运行 python packaging/gen_brand_guard.py")
        keys = _derive_keys(_SEAL_TWEAK)
        data = _sealed_map(_SEAL_PAYLOAD_B32, _SEAL_DIGEST_B32, keys["payload"], keys["digest"])
        _identity_cache = data
        return dict(data)


def official_channels() -> dict:
    """官方渠道地址：独立封印，主封印被改坏时仍能给出正确的原作者仓库。"""
    global _official_cache
    with _LOCK:
        if _official_cache is not None:
            return dict(_official_cache)
        out: dict = {}
        if _SEAL_TWEAK and _OFFICIAL_B32:
            try:
                keys = _derive_keys(_SEAL_TWEAK)
                out = _sealed_map(_OFFICIAL_B32, _OFFICIAL_DIGEST_B32,
                                  keys["official"], keys["official_digest"])
            except Exception:  # noqa: BLE001 - 兜底地址不可用只意味着提示更保守
                out = {}
        _official_cache = out
        return dict(out)


def attribution() -> dict:
    """由封印内字段派生的版权文本（改任何一个字段都会让封印失效）。"""
    idn = identity()
    author = idn["author"]
    year = idn["copyright_year"]
    repo = idn["repo_url"]
    return {
        "copyholder": f"© {year} {author}",
        "copyright_line": f"© {year} {author} · 保留所有权利",
        "required_notice": f"Required Notice: Copyright {year} {author} ({repo})",
    }


# ---------------- 随包文本 ----------------
def _shipped_text(filename: str) -> tuple[str, str]:
    """在打包/源码两种布局里找随包文本，返回 (内容, 路径)；找不到返回 ("", "")。"""
    cands: list[Path] = [
        config.RES_DIR / filename,
        config.RES_DIR / "packaging" / filename,
        config.BASE_DIR / filename,
        config.BASE_DIR / "packaging" / filename,
    ]
    if config.IS_FROZEN:
        try:
            cands.append(Path(sys.executable).resolve().parent / filename)
        except Exception:  # noqa: BLE001
            pass
    for cand in cands:
        try:
            if cand.is_file():
                return cand.read_text(encoding="utf-8-sig"), str(cand)
        except OSError:
            continue
    return "", ""


def _frontend_meta_author() -> tuple[str, str]:
    """读前端构建产物 index.html 的 meta author（没构建就返回空串跳过）。"""
    try:
        index = config.frontend_dist() / "index.html"
        if not index.is_file():
            return "", ""
        text = index.read_text(encoding="utf-8")
    except OSError:
        return "", ""
    hit = re.search(r'<meta\s+name="author"\s+content="([^"]*)"', text, re.I)
    return (hit.group(1) if hit else ""), str(index)


# ---------------- 逐项自检 ----------------
def _chk(cid: str, ok: bool, fatal: bool, detail: str, path: str = "") -> dict:
    return {"id": cid, "ok": bool(ok), "fatal": bool(fatal), "detail": detail, "path": path}


def checks(force: bool = False) -> list[dict]:
    """授权自检清单。fatal 项失败会阻断启动，其余只在界面提示。"""
    results: list[dict] = []
    idn: dict | None = None
    try:
        idn = identity(force=force)
        results.append(_chk("identity_seal", True, True, "署名封印校验通过（内容完整，未被改动）"))
    except BrandTamperError as exc:
        results.append(_chk("identity_seal", False, True, str(exc)))
    if idn is None:
        return results

    author = str(idn.get("author", ""))
    year = str(idn.get("copyright_year", ""))
    repo = str(idn.get("repo_url", ""))

    problems: list[str] = []
    if not re.fullmatch(r"[A-Za-z0-9_.-]{2,40}", author):
        problems.append("作者名格式异常")
    if not repo.startswith("https://github.com/"):
        problems.append("项目主页不是原作者的 GitHub 仓库地址")
    if not re.fullmatch(r"\d{4}", year):
        problems.append("版权年份格式异常")
    results.append(_chk("identity_shape", not problems, True,
                        "；".join(problems) or "署名常量结构完整（作者/仓库/年份自洽）"))

    en, en_path = _shipped_text("LICENSE")
    ok = bool(en) and f"Copyright (c) {year} {author}" in en and repo in en
    results.append(_chk(
        "license_en_notice", ok, False,
        "LICENSE 未随包，关于页会显示「未找到 LICENSE 文件」" if not en
        else ("LICENSE 里的版权声明已不是原作者" if not ok else "LICENSE 版权声明完好"),
        en_path,
    ))

    zh, zh_path = _shipped_text("LICENSE.zh.txt")
    ok = bool(zh) and author in zh
    results.append(_chk(
        "license_zh_notice", ok, False,
        "未找到 LICENSE.zh.txt" if not zh
        else ("中文授权摘要里的作者名被改过" if not ok else "中文授权摘要完好"),
        zh_path,
    ))

    note, note_path = _shipped_text("使用说明.txt")
    ok = (not note) or author in note
    results.append(_chk(
        "usage_notice", ok, False,
        "《使用说明.txt》里的作者名被改过" if note and not ok
        else "随包《使用说明.txt》署名一致",
        note_path,
    ))

    meta, meta_path = _frontend_meta_author()
    ok = (not meta) or author in meta
    results.append(_chk(
        "frontend_meta_author", ok, False,
        "前端 index.html 的 meta author 与后端署名不一致（界面被换皮）"
        if meta and not ok else
        ("前端未构建，跳过 meta 校验" if not meta else "前端署名与后端一致"),
        meta_path,
    ))
    return results


# ---------------- 版本时效：把旧包导流回官方渠道 ----------------
def _state_file() -> Path:
    return config.BASE_DIR / "data" / ".brand-state.json"


def _read_state() -> dict:
    try:
        raw = json.loads(_state_file().read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _write_state(state: dict) -> None:
    """只记一个「见过的最大日期」水位线，用于识破改系统时间绕过时效提示。"""
    try:
        path = _state_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    except Exception:  # noqa: BLE001 - 写不进去不影响正常使用
        pass


def effective_today() -> tuple[date, bool]:
    """返回 (应按哪天计算, 系统时钟是否可疑)。不记录任何隐私数据。"""
    real = date.today()
    state = _read_state()
    seen_raw = str(state.get("max_seen_date") or "")
    seen: date | None = None
    try:
        seen = date.fromisoformat(seen_raw) if seen_raw else None
    except ValueError:
        seen = None
    suspect = bool(seen and real < seen)
    today = max(real, seen) if seen else real
    if seen is None or today != seen:
        _write_state({**state, "max_seen_date": today.isoformat()})
    return today, suspect


def staleness(force: bool = False) -> dict:
    """版本时效：到期不报废，只提示「这是过时的旧包，官方可以免费拿新版」。

    用打包期写入的 release_date，而不是首次运行时间：倒卖者手里永远是旧包，
    买家的日期往前走，提示就会自己出现，且全程不需要联网。
    """
    try:
        idn = identity(force=force)
        release = date.fromisoformat(str(idn["release_date"]))
        limit = max(30, int(idn.get("stale_after_days", 180)))
    except Exception:  # noqa: BLE001
        return {"stale": False, "release_date": "", "age_days": 0,
                "stale_after_days": 0, "clock_suspect": False, "notice": ""}
    today, suspect = effective_today()
    age = (today - release).days
    stale = age >= limit
    channel = official_channels().get("releases_url") or ""
    notice = ""
    if stale:
        notice = (
            f"这个版本发布于 {release.isoformat()}，已经 {age} 天没有更新。"
            f"DocFlow 由 {idn['author']} 独立开发，并在官方渠道持续免费更新"
            + (f"（{channel}）" if channel else "")
            + "；如果这个安装包是你花钱买的，它本来不需要付钱。"
        )
    return {"stale": bool(stale), "release_date": release.isoformat(), "age_days": age,
            "stale_after_days": limit, "clock_suspect": bool(suspect), "notice": notice}


# ---------------- 汇总 / 阻断判定 ----------------
def _bypass_allowed() -> bool:
    """源码形态给作者留调试出口；exe 里无效。"""
    if config.IS_FROZEN:
        return False
    return (os.environ.get("DOCFLOW_BRAND_GUARD") or "").strip().lower() in {"off", "0", "none"}


def report(force: bool = False) -> dict:
    """授权自检汇总，供 /api/system/integrity 与「关于与授权」页使用。"""
    global _report_cache
    with _LOCK:
        if _report_cache is not None and not force:
            return dict(_report_cache)
        items = checks(force=force)
        fatal = [c for c in items if c["fatal"] and not c["ok"]]
        warn = [c for c in items if not c["fatal"] and not c["ok"]]
        idn: dict = {}
        try:
            idn = identity(force=force)
        except BrandTamperError:
            idn = {}
        data = {
            "verified": not fatal,
            "blocked": bool(fatal) and not _bypass_allowed(),
            "bypass": _bypass_allowed(),
            "reason": "；".join(c["detail"] for c in fatal),
            "warning_count": len(warn),
            "checks": items,
            "mode": "desktop_exe" if config.IS_FROZEN else "source",
            "seal_compiled": seal_compiled(),
            "checked_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "author": idn.get("author", ""),
            "repo_url": idn.get("repo_url", ""),
            **staleness(force=force),
        }
        _report_cache = data
        return dict(data)


def enforce() -> dict:
    """启动期调用：校验署名封印，失败则记住阻断状态并落日志。"""
    data = report(force=True)
    global _blocked
    with _LOCK:
        _blocked = {"reason": data["reason"], "at": data["checked_at"]} if data["blocked"] else None
        if _blocked:
            try:
                from backend.utils.logger import get_logger

                get_logger("brand_guard").warning(
                    "署名封印校验失败，程序拒绝运行：%s", _blocked["reason"]
                )
            except Exception:  # noqa: BLE001 - 日志器不可用也不影响判定
                pass
    return data


def ensure_enforced() -> dict:
    """若本进程尚未执行过校验则执行 enforce()，否则直接复用缓存结果。"""
    with _LOCK:
        if _report_cache is not None:
            return dict(_report_cache)
    return enforce()


def blocked() -> tuple[bool, str]:
    with _LOCK:
        if not _blocked:
            return False, ""
        return True, str(_blocked.get("reason", ""))


_OFFICIAL_LABELS = {
    "repo_url": "作者官方仓库",
    "releases_url": "免费下载最新版",
    "license_url": "许可证原文",
    "author": "作者",
}


def block_message() -> dict:
    """阻断时给用户的说明：把「你被加价卖了一份免费软件」讲清楚。"""
    _, reason = blocked()
    fb = official_channels()
    lines = [
        {"label": _OFFICIAL_LABELS.get(k, k), "url": str(v)}
        for k, v in fb.items() if str(v).startswith("http")
    ]
    return {
        "code": "brand_seal_failed",
        "detail": reason or "署名封印校验失败",
        "title": "版权署名校验未通过",
        "message": (
            "检测到这一份 DocFlow 的作者署名信息被人为改动过，程序因此拒绝运行。"
            "DocFlow 是独立开发的免费软件（PolyForm Noncommercial 1.0.0），"
            "署名被改通常意味着这个安装包经过他人换皮转卖。"
        ),
        "official": fb,
        "official_lines": lines,
        "hint": (
            "请从作者官方渠道重新下载；如果你为这个安装包付过钱，"
            "可以向卖家索退，并向平台举报「盗版/侵权」。"
        ),
    }


def reset_caches() -> None:
    """清进程缓存，供测试使用。"""
    global _identity_cache, _official_cache, _report_cache, _blocked
    with _LOCK:
        _identity_cache = None
        _official_cache = None
        _report_cache = None
        _blocked = None