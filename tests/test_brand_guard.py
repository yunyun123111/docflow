# -*- coding: utf-8 -*-
"""署名封印与版本时效回归：换皮的包必须被拒，正常的包必须一路放行。

覆盖三层
* 编码层：改一个字符就解不开，且抛的是可读的 BrandTamperError 而不是裸 traceback；
* 启动层：判定阻断后接口 403、自检接口仍可达、exe 形态不吃调试出口；
* 时效层：到期只提示不报废，并且改系统时间绕不过水位线。
"""
from __future__ import annotations

import json
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

from backend import config
from backend.services import brand, brand_guard

CHECK_IDS = {
    "identity_seal", "identity_shape", "license_en_notice",
    "license_zh_notice", "usage_notice", "frontend_meta_author",
}


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    """状态文件与指纹都落到临时目录，并保证缓存不跨用例串味。"""
    monkeypatch.setattr(config, "BASE_DIR", tmp_path / "data")
    monkeypatch.delenv("DOCFLOW_BRAND_GUARD", raising=False)
    brand_guard.reset_caches()
    brand.reset_install_cache()
    yield
    brand_guard.reset_caches()
    brand.reset_install_cache()


def _tamper_payload(monkeypatch) -> None:
    """模拟二道贩子的「查找替换」：动了署名内容，但没重算封印。"""
    blob = brand_guard._SEAL_PAYLOAD_B32
    flip = "A" if blob[40] != "A" else "B"
    monkeypatch.setattr(brand_guard, "_SEAL_PAYLOAD_B32", blob[:40] + flip + blob[41:])


# ---------------- 编码层 ----------------
def test_identity_decodes_to_brand_constants():
    idn = brand_guard.identity()
    assert idn["author"] == brand.AUTHOR
    assert idn["author"] == idn["author_url"].rstrip("/").split("/")[-1]
    assert idn["license_name"] == brand.LICENSE_NAME
    assert brand.COPYRIGHT_LINE.startswith(f"© {idn['copyright_year']} {idn['author']}")
    assert brand.REQUIRED_NOTICE == (
        f"Required Notice: Copyright {idn['copyright_year']} {idn['author']} ({idn['repo_url']})"
    )


def test_seal_module_contains_no_plaintext_author():
    """封印模块里不允许出现明文作者名，否则「搜索替换」这条路又被打开了。"""
    source = Path(str(brand_guard.__file__))
    if not source.is_file():  # 已编译成二进制（packaging/build_brand_module.ps1）时无源码可读
        pytest.skip("封印模块已编译为二进制，无源码可检")
    text = source.read_text(encoding="utf-8")
    assert brand.AUTHOR not in text
    assert "gen_brand_guard" in text  # 真源位置要在文件里说清楚


def test_tampered_payload_blocks_and_keeps_official_pointer(monkeypatch):
    _tamper_payload(monkeypatch)
    rep = brand_guard.enforce()
    assert rep["verified"] is False and rep["blocked"] is True
    is_blocked, reason = brand_guard.blocked()
    assert is_blocked and "封印" in reason
    msg = brand_guard.block_message()
    assert msg["code"] == "brand_seal_failed"
    # 主封印被改坏时，兜底地址必须还能把用户指回原作者仓库
    assert msg["official"]["repo_url"] == brand_guard.official_channels()["repo_url"]
    assert msg["official"]["repo_url"].startswith(f"https://github.com/{brand.AUTHOR}/")
    assert "免费下载最新版" in {x["label"] for x in msg["official_lines"]}


@pytest.mark.parametrize("bad", ["!!!!not base32!!!!", "", "ABCDEFGH"])
def test_broken_blob_raises_typed_error(monkeypatch, bad):
    monkeypatch.setattr(brand_guard, "_SEAL_PAYLOAD_B32", bad)
    with pytest.raises(brand_guard.BrandTamperError):
        brand_guard.identity(force=True)


def test_report_exposes_seal_form():
    rep = brand_guard.report(force=True)
    assert rep["seal_compiled"] == brand_guard.seal_compiled()


def test_checks_distinguish_fatal_from_warning():
    items = brand_guard.checks(force=True)
    assert {c["id"] for c in items} == CHECK_IDS
    assert all(c["ok"] for c in items if c["fatal"]), "致命项必须全绿"
    # 只有构建产物/随包文本这类环境差异允许是提示级，不许升级为阻断
    assert {c["id"] for c in items if not c["ok"]} <= {"frontend_meta_author", "usage_notice"}


def test_replaced_license_text_is_warning_not_brick(monkeypatch):
    """换皮者把 LICENSE 里的名字改掉：要报出来，但不能让正版用户开不了工。"""
    real = brand_guard._shipped_text

    def fake(name):
        if name == "LICENSE":
            return "Copyright (c) 2026 someone-else (https://github.com/someone-else/x)", "LICENSE"
        return real(name)

    monkeypatch.setattr(brand_guard, "_shipped_text", fake)
    hit = next(c for c in brand_guard.checks(force=True) if c["id"] == "license_en_notice")
    assert hit["ok"] is False and hit["fatal"] is False
    rep = brand_guard.report(force=True)
    assert rep["blocked"] is False and rep["warning_count"] >= 1


# ---------------- 启动层 ----------------
def test_source_mode_keeps_a_debug_escape_hatch(monkeypatch):
    _tamper_payload(monkeypatch)
    monkeypatch.setenv("DOCFLOW_BRAND_GUARD", "off")
    rep = brand_guard.enforce()
    assert rep["verified"] is False and rep["bypass"] is True and rep["blocked"] is False


def test_frozen_exe_ignores_the_escape_hatch(monkeypatch):
    """倒卖者若在启动脚本里塞 DOCFLOW_BRAND_GUARD=off，exe 形态必须照旧拒绝。"""
    _tamper_payload(monkeypatch)
    monkeypatch.setenv("DOCFLOW_BRAND_GUARD", "off")
    monkeypatch.setattr(config, "IS_FROZEN", True)
    rep = brand_guard.enforce()
    assert rep["bypass"] is False and rep["blocked"] is True


def test_blocked_copy_refuses_to_serve_but_keeps_integrity_open(client, monkeypatch):
    _tamper_payload(monkeypatch)
    brand_guard.enforce()

    api = client.get("/api/documents")
    assert api.status_code == 403 and api.json()["code"] == "brand_seal_failed"

    page = client.get("/")
    assert page.status_code == 403
    assert "github.com" in page.text and "免费" in page.text
    assert client.get("/api/system/integrity").status_code == 200


def test_integrity_endpoint_contract(client):
    body = client.get("/api/system/integrity").json()
    assert {"verified", "blocked", "reason", "warning_count", "checks", "mode",
            "stale", "release_date", "stale_after_days", "notice", "checked_at"} <= set(body)
    assert body["verified"] is True and body["blocked"] is False
    assert all({"id", "ok", "fatal", "detail"} <= set(c) for c in body["checks"])
    assert body["release_date"] and date.fromisoformat(body["release_date"]) <= date.today()


def test_brand_info_carries_integrity_and_official_channel():
    info = brand.brand_info()
    assert info["integrity_verified"] is True and info["integrity_warnings"] == 0
    assert info["stale"] is False and info["update_hint"] == ""
    assert info["releases_url"].endswith("/releases/latest")


# ---------------- 时效层 ----------------
def test_fresh_release_is_not_flagged():
    st = brand_guard.staleness()
    assert st["stale"] is False and st["notice"] == "" and st["age_days"] >= 0


def test_old_release_nags_without_bricking(monkeypatch):
    idn = brand_guard.identity()
    idn["release_date"] = (
        date.today() - timedelta(days=idn["stale_after_days"] + 30)
    ).isoformat()
    monkeypatch.setattr(brand_guard, "_identity_cache", idn)

    st = brand_guard.staleness()
    assert st["stale"] is True and st["age_days"] > st["stale_after_days"]
    assert "免费" in st["notice"] and "github.com" in st["notice"]

    rep = brand_guard.report(force=False)
    assert rep["stale"] is True and rep["blocked"] is False, "过时只提示，不允许报废正版用户"


def test_clock_rollback_cannot_clear_the_notice():
    idn = brand_guard.identity()
    future = date.today() + timedelta(days=idn["stale_after_days"] + 60)
    brand_guard._write_state({"max_seen_date": future.isoformat()})

    today, suspect = brand_guard.effective_today()
    assert suspect is True and today == future, "水位线必须盖过往回拨的系统时间"

    idn["release_date"] = (future - timedelta(days=idn["stale_after_days"] + 5)).isoformat()
    brand_guard._identity_cache = idn
    assert brand_guard.staleness()["stale"] is True


def test_unwritable_state_dir_degrades_silently(tmp_path, monkeypatch):
    """数据目录被普通文件占住（等价于写不进去）时，时效检查只能降级不能报错。"""
    blocker = tmp_path / "data"
    blocker.write_text("not a directory", encoding="utf-8")
    monkeypatch.setattr(config, "BASE_DIR", blocker)

    today, suspect = brand_guard.effective_today()
    assert today == date.today() and suspect is False
    rep = brand_guard.report(force=True)
    assert rep["verified"] is True and rep["blocked"] is False


# ---------------- 生成器一致性 ----------------
def test_seal_generator_agrees_with_module():
    """封印块与 packaging/gen_brand_guard.py 的 IDENTITY 必须完全对得上。"""
    root = Path(brand_guard.__file__).resolve().parents[2]
    proc = subprocess.run(
        [sys.executable, "packaging/gen_brand_guard.py", "--check"],
        cwd=str(root), capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr