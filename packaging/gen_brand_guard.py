# -*- coding: utf-8 -*-
"""生成 backend/services/brand_guard.py 里的署名封印块（XOR + Base32 + HMAC）。

用法
    python packaging/gen_brand_guard.py                      用今天的日期重新生成封印
    python packaging/gen_brand_guard.py --release-date 2026-12-01
                                                             指定发布日期（发布脚本用）
    python packaging/gen_brand_guard.py --check               只校验现有封印，不写文件
                                                             退出码非 0 = 封印与 IDENTITY 不一致

要点
* 想改作者名/仓库/许可文本：改下面的 IDENTITY → 重跑本脚本 → 跑 pytest tests/test_brand_guard.py。
* 直接手改 backend/services/brand_guard.py 的封印块会让 HMAC 对不上，程序会拒绝启动——这是故意的。
* 封印块里不含明文作者名，所以打包产物 strings 搜不到 yunyun123111；
  分享源码包时若要更稳，连 packaging/ 目录一起排除（生成器本身是明文真源）。
* release_date 决定「版本过时提示」何时出现：倒卖者卖的旧包到期后会自然把用户导回官方渠道。
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import re
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TARGET = ROOT / "backend" / "services" / "brand_guard.py"
TWEAK = "dfb1-9c4e7ab2"

BEGIN = "# >>> BRAND-SEAL:BEGIN"
END = "# <<< BRAND-SEAL:END <<<"

# ---- 署名真源：全项目只有这里出现明文作者名（生成产物里没有） ----
IDENTITY: dict = {
    "author": "yunyun123111",
    "author_url": "https://github.com/yunyun123111",
    "repo_url": "https://github.com/yunyun123111/docflow",
    "title_cn": "DocFlow 文流",
    "title_en": "DocFlow",
    "subtitle": "本地优先的智能文档整理：机器处理确定的事，人处理不确定的事",
    "copyright_year": "2026",
    "license_id": "PolyForm-Noncommercial-1.0.0",
    "license_name": "PolyForm Noncommercial License 1.0.0",
    "license_url": "https://polyformproject.org/licenses/noncommercial/1.0.0",
    "license_note": "本软件供非商业使用。出售、转卖、打包收费分发均须取得作者书面授权。",
    "release_date": "",            # 空 = 沿用文件里已有的日期；发布脚本会写入当天
    "stale_after_days": 180,       # 超过这么多天没更新 → 关于页出现「回官方免费拿新版」提示
}

# 主封印被改坏时用来指路的兜底地址（单独编码、单独封印）
OFFICIAL: dict = {
    "author": IDENTITY["author"],
    "repo_url": IDENTITY["repo_url"],
    "releases_url": IDENTITY["repo_url"] + "/releases/latest",
    "license_url": IDENTITY["license_url"],
}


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


def _b32(data: bytes) -> str:
    return base64.b32encode(data).decode("ascii")


def _pair(payload: dict, payload_key: bytes, digest_key: bytes) -> tuple[str, str]:
    body = _canonical(payload)
    digest = hmac.new(digest_key, body, hashlib.sha256).hexdigest().encode("ascii")
    return _b32(_xor(body, payload_key)), _b32(_xor(digest, digest_key))


def _read_release_date() -> str:
    """从现有封印里回读发布日期，避免每次生成都把时间戳刷成今天。"""
    sys.path.insert(0, str(ROOT))
    try:
        from backend.services import brand_guard

        brand_guard.reset_caches()
        return str(brand_guard.identity().get("release_date", ""))
    except Exception:  # noqa: BLE001 - 首次生成或封印本就无效
        return ""


def _quoted(name: str, value: str, width: int = 66) -> str:
    if len(value) <= width:
        return f'{name} = "{value}"\n'
    chunks = [value[i:i + width] for i in range(0, len(value), width)]
    lines = [f"{name} = ("] + [f'    "{chunk}"' for chunk in chunks] + [")\n"]
    return "\n".join(lines)


def build_block(release_date: str) -> str:
    keys = _derive_keys(TWEAK)
    payload = dict(IDENTITY)
    payload["release_date"] = release_date
    payload_b32, digest_b32 = _pair(payload, keys["payload"], keys["digest"])
    official_b32, official_digest_b32 = _pair(OFFICIAL, keys["official"], keys["official_digest"])
    body = (
        f'{BEGIN}（勿手改，改署名请编辑 packaging/gen_brand_guard.py）>>>\n'
        f'_SEAL_TWEAK = "{TWEAK}"\n'
        + _quoted("_SEAL_PAYLOAD_B32", payload_b32)
        + _quoted("_SEAL_DIGEST_B32", digest_b32)
        + _quoted("_OFFICIAL_B32", official_b32)
        + _quoted("_OFFICIAL_DIGEST_B32", official_digest_b32)
        + f"# 生成时间 {date.today().isoformat()} · 发布日期 {release_date} · 阈值 {payload['stale_after_days']} 天\n"
        + f"{END}"
    )
    return body


def _verify() -> None:
    """重新导入生成后的模块并校验：解码结果必须与 IDENTITY/OFFICIAL 完全一致。"""
    for mod in [m for m in list(sys.modules) if m.startswith("backend")]:
        del sys.modules[mod]
    sys.path.insert(0, str(ROOT))
    from backend.services import brand_guard

    brand_guard.reset_caches()
    got = brand_guard.identity()
    want = dict(IDENTITY)
    want["release_date"] = got.get("release_date", "")
    if got != want:
        raise SystemExit(f"gen_brand_guard: 封印解码结果与 IDENTITY 不一致：{got != want}\n{got}")
    if brand_guard.official_channels() != OFFICIAL:
        raise SystemExit("gen_brand_guard: 兜底地址解码结果不一致")
    fatal = [c for c in brand_guard.checks() if c["fatal"] and not c["ok"]]
    if fatal:
        raise SystemExit(f"gen_brand_guard: 自检未通过 {fatal}")
    if brand_guard.blocked()[0]:
        raise SystemExit("gen_brand_guard: 阻断状态未复位")
    print(f"OK  author={got['author']}  release_date={got['release_date']}  "
          f"stale_after={got['stale_after_days']}d")


def main() -> int:
    ap = argparse.ArgumentParser(description="生成/校验 DocFlow 署名封印块")
    ap.add_argument("--release-date", default="", help="YYYY-MM-DD，默认沿用现有值")
    ap.add_argument("--today", action="store_true", help="把发布日期写成今天（发布时用）")
    ap.add_argument("--check", action="store_true", help="只校验，不写文件")
    args = ap.parse_args()

    if args.check:
        _verify()
        print("封印校验通过")
        return 0

    release = args.release_date or (date.today().isoformat() if args.today else "")
    if not release:
        release = _read_release_date()
    if not release:
        release = date.today().isoformat()
    try:
        date.fromisoformat(release)
    except ValueError:
        raise SystemExit(f"gen_brand_guard: --release-date 不是 YYYY-MM-DD：{release}")

    text = TARGET.read_text(encoding="utf-8")
    if BEGIN not in text or END not in text:
        raise SystemExit("gen_brand_guard: 目标文件里找不到封印块标记")
    new_text = re.sub(
        re.escape(BEGIN) + r".*?" + re.escape(END),
        lambda _: build_block(release),
        text,
        flags=re.S,
    )
    if new_text != text:
        TARGET.write_text(new_text, encoding="utf-8", newline="\n")
        print(f"已写入封印块：{TARGET}")
    else:
        print("封印块无变化")
    _verify()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())