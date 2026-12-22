"""版本更新检测服务与接口回归测试。"""
from __future__ import annotations

import httpx
import pytest

from backend import config
from backend.services import updater


@pytest.fixture(autouse=True)
def _isolate_updater(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "BASE_DIR", tmp_path / "data")
    monkeypatch.setattr(config.settings, "UPDATE_CHECK_ENABLED", True)
    monkeypatch.setattr(config.settings, "UPDATE_CHECK_URL", "")
    updater.reset_cache()
    yield
    updater.reset_cache()


def _fake_resp(status_code: int = 200, json_data=None, exc: Exception | None = None):
    def _get(url, **kwargs):
        if exc is not None:
            raise exc
        req = httpx.Request("GET", url)
        return httpx.Response(status_code=status_code, json=json_data, request=req)

    return _get


# ---------------- 版本号比较 ----------------
def test_version_compare_and_prerelease():
    assert updater.is_newer_version("2.5.2", "2.5.1") is True
    assert updater.is_newer_version("v2.5.10", "2.5.2") is True
    assert updater.is_newer_version("v2.5.1", "2.5.1") is False
    assert updater.is_newer_version("2.5.0", "2.5.1") is False
    assert updater.is_newer_version("2.6.0", "2.6.0-beta.1") is True
    assert updater.is_newer_version("2.6.0-rc.1", "2.6.0-beta.2") is True
    assert updater.is_newer_version("2.6.0-beta.1", "2.6.0") is False
    assert updater.is_newer_version("not-a-version", "2.5.1") is False


# ---------------- GitHub Releases 与 latest.json 解析 ----------------
def test_check_github_release_detects_update_and_picks_asset(monkeypatch):
    monkeypatch.setattr(config, "VERSION", "2.5.1")
    payload = {
        "tag_name": "v2.6.0",
        "name": "DocFlow v2.6.0",
        "body": "新增更新检测功能",
        "html_url": "https://github.com/yunyun123111/docflow/releases/tag/v2.6.0",
        "published_at": "2026-12-10T09:00:00Z",
        "prerelease": False,
        "draft": False,
        "assets": [
            {
                "name": "DocFlow-Desktop-v2.6.0.zip",
                "size": 1024 * 1024 * 80,
                "browser_download_url": "https://example.com/DocFlow-Desktop-v2.6.0.zip",
            },
            {
                "name": "DocFlow-Setup-v2.6.0.msi",
                "size": 1024 * 1024 * 75,
                "browser_download_url": "https://example.com/DocFlow-Setup-v2.6.0.msi",
            },
        ],
    }
    monkeypatch.setattr(httpx, "get", _fake_resp(200, payload))

    res = updater.check_for_updates(force=True)
    assert res["ok"] is True
    assert res["status"] == "update_available"
    assert res["has_update"] is True
    assert res["should_notify"] is True
    assert res["latest_version"] == "2.6.0"
    assert res["tag"] == "v2.6.0"
    assert res["release_notes"] == "新增更新检测功能"
    assert res["recommended_asset"]["name"] == "DocFlow-Setup-v2.6.0.msi"
    assert len(res["assets"]) == 2


def test_check_custom_latest_json_manifest(monkeypatch):
    monkeypatch.setattr(config, "VERSION", "2.5.1")
    monkeypatch.setattr(config.settings, "UPDATE_CHECK_URL", "https://mirror.example.com/docflow/latest.json")
    manifest = {
        "version": "2.5.2",
        "tag": "v2.5.2",
        "asset": "DocFlow-Desktop-v2.5.2.zip",
        "sha256": "deadbeef",
        "size": 50000000,
        "built_at": "2026-12-10 10:00:00",
        "notes": "修复若干问题",
        "prerelease": False,
        "download": "https://mirror.example.com/docflow/DocFlow-Desktop-v2.5.2.zip",
    }
    monkeypatch.setattr(httpx, "get", _fake_resp(200, manifest))

    res = updater.check_for_updates(force=True)
    assert res["ok"] is True
    assert res["has_update"] is True
    assert res["latest_version"] == "2.5.2"
    assert res["source_url"] == "https://mirror.example.com/docflow/latest.json"
    assert res["recommended_asset"]["sha256"] == "deadbeef"


# ---------------- 缓存、自动检测开关与忽略版本 ----------------
def test_cache_and_auto_check_toggle(monkeypatch):
    monkeypatch.setattr(config, "VERSION", "2.5.1")
    calls = 0

    def fake_get(url, **kwargs):
        nonlocal calls
        calls += 1
        req = httpx.Request("GET", url)
        return httpx.Response(200, json={"tag_name": "v2.5.1", "assets": []}, request=req)

    monkeypatch.setattr(httpx, "get", fake_get)

    r1 = updater.check_for_updates(force=False)
    r2 = updater.check_for_updates(force=False)
    assert r1["status"] == "up_to_date"
    assert r2["cached"] is True
    assert calls == 1

    # force=True 绕过缓存
    r3 = updater.check_for_updates(force=True)
    assert r3["cached"] is False
    assert calls == 2

    # 关闭自动检测后，force=False 不发起网络请求；force=True 仍可手动检查
    updater.reset_cache()
    monkeypatch.setattr(config.settings, "UPDATE_CHECK_ENABLED", False)
    r4 = updater.check_for_updates(force=False)
    assert calls == 2
    assert r4["auto_check_enabled"] is False

    r5 = updater.check_for_updates(force=True)
    assert calls == 3
    assert r5["ok"] is True


def test_ignore_and_unignore_version(monkeypatch):
    monkeypatch.setattr(config, "VERSION", "2.5.1")
    monkeypatch.setattr(
        httpx,
        "get",
        _fake_resp(200, {"tag_name": "v2.6.0", "assets": []}),
    )

    res = updater.check_for_updates(force=True)
    assert res["has_update"] is True and res["should_notify"] is True

    ignored = updater.set_ignored_version("v2.6.0")
    assert ignored["has_update"] is True
    assert ignored["ignored"] is True
    assert ignored["should_notify"] is False
    assert ignored["ignored_version"] == "2.6.0"

    # 清缓存后从磁盘恢复状态，依然保持忽略
    updater.reset_cache()
    persisted = updater.get_status()
    assert persisted["ignored"] is True
    assert persisted["should_notify"] is False

    restored = updater.set_ignored_version("")
    assert restored["ignored"] is False
    assert restored["should_notify"] is True


# ---------------- 网络异常与限流回退 ----------------
def test_github_api_rate_limit_falls_back_to_web_and_atom(monkeypatch):
    monkeypatch.setattr(config, "VERSION", "2.5.1")

    def fake_get(url, **kwargs):
        req = httpx.Request("GET", url)
        if "api.github.com" in url:
            return httpx.Response(403, json={"message": "API rate limit exceeded"}, request=req)
        if url.endswith("/releases/latest"):
            return httpx.Response(
                302,
                headers={"Location": "https://github.com/yunyun123111/docflow/releases/tag/v2.6.0"},
                request=req,
            )
        if url.endswith("/releases.atom"):
            xml = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <id>tag:github.com,2008:Repository/1/v2.6.0</id>
    <updated>2026-12-10T03:00:00Z</updated>
    <link rel="alternate" type="text/html" href="https://github.com/yunyun123111/docflow/releases/tag/v2.6.0"/>
    <title>DocFlow v2.6.0</title>
    <content type="html">&lt;p&gt;无 API 限流回退成功&lt;/p&gt;</content>
  </entry>
</feed>"""
            return httpx.Response(200, text=xml, request=req)
        if "/releases/expanded_assets/" in url:
            html = """<ul><li>
<a href="/yunyun123111/docflow/releases/download/v2.6.0/DocFlow-Desktop-v2.6.0.zip">DocFlow-Desktop-v2.6.0.zip</a>
<span>sha256:abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456789</span>
<span>185 MB</span>
</li></ul>"""
            return httpx.Response(200, text=html, request=req)
        return httpx.Response(404, request=req)

    monkeypatch.setattr(httpx, "get", fake_get)
    res = updater.check_for_updates(force=True)
    assert res["ok"] is True
    assert res["has_update"] is True
    assert res["latest_version"] == "2.6.0"
    assert res["release_notes"] == "无 API 限流回退成功"
    assert res["recommended_asset"]["name"] == "DocFlow-Desktop-v2.6.0.zip"
    assert res["recommended_asset"]["sha256"] == "abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456789"


@pytest.mark.parametrize(
    ("exc", "status_code", "expected_fragment"),
    [
        (httpx.ConnectTimeout("timeout"), 200, "超时"),
        (httpx.ConnectError("dns fail"), 200, "无法连接"),
        (None, 403, "403"),
        (None, 404, "404"),
    ],
)
def test_network_failures_degrade_gracefully(monkeypatch, exc, status_code, expected_fragment):
    monkeypatch.setattr(config.settings, "UPDATE_CHECK_URL", "https://mirror.example.com/latest.json")
    monkeypatch.setattr(httpx, "get", _fake_resp(status_code=status_code, json_data={}, exc=exc))
    res = updater.check_for_updates(force=True)
    assert res["ok"] is False
    assert res["status"] == "error"
    assert res["has_update"] is False
    assert expected_fragment in res["error"]
    assert res["release_url"].startswith("https://github.com/")


# ---------------- FastAPI 接口与设置联动 ----------------
def test_update_endpoints_and_settings_roundtrip(client, monkeypatch):
    monkeypatch.setattr(config, "VERSION", "2.5.1")
    monkeypatch.setattr(
        httpx,
        "get",
        _fake_resp(
            200,
            {
                "tag_name": "v2.7.0",
                "name": "DocFlow v2.7.0",
                "body": "新特性",
                "html_url": "https://github.com/yunyun123111/docflow/releases/tag/v2.7.0",
                "assets": [],
            },
        ),
    )

    idle = client.get("/api/system/update")
    assert idle.status_code == 200
    assert idle.json()["current_version"] == "2.5.1"

    chk = client.post("/api/system/update/check")
    assert chk.status_code == 200
    data = chk.json()
    assert data["has_update"] is True
    assert data["latest_version"] == "2.7.0"
    assert data["should_notify"] is True

    ign = client.post("/api/system/update/ignore", json={"version": "2.7.0"})
    assert ign.status_code == 200
    assert ign.json()["ignored"] is True
    assert ign.json()["should_notify"] is False

    # 设置接口保存与校验
    bad = client.put("/api/settings", json={"update_check_url": "ftp://bad.example.com/x.json"})
    assert bad.status_code == 400

    put = client.put(
        "/api/settings",
        json={"update_check_enabled": False, "update_check_url": "https://mirror.example.com/latest.json"},
    )
    assert put.status_code == 200
    assert put.json()["update"]["enabled"] is False
    assert put.json()["update"]["custom_url"] == "https://mirror.example.com/latest.json"

    got = client.get("/api/settings").json()
    assert got["update"]["enabled"] is False
    assert got["update"]["custom_url"] == "https://mirror.example.com/latest.json"


# ======================= 应用内更新（T9） =======================

def test_pick_update_asset_prefers_zip():
    assets = [
        {"name": "DocFlow-Setup-9.9.9.exe", "download_url": "https://x/setup.exe", "size": 100},
        {"name": "DocFlow-9.9.9.zip", "download_url": "https://x/DocFlow-9.9.9.zip", "size": 200},
        {"name": "DocFlow-desktop-9.9.9.zip", "download_url": "https://x/desktop.zip", "size": 150},
    ]
    picked = updater.pick_update_asset(assets, assets[0])
    assert picked["name"] == "DocFlow-desktop-9.9.9.zip"
    only_exe = [assets[0]]
    assert updater.pick_update_asset(only_exe, assets[0])["name"] == "DocFlow-Setup-9.9.9.exe"
    assert updater.pick_update_asset([], None) is None


def test_parse_github_asset_digest_sha256():
    payload = {
        "tag_name": "v9.9.9",
        "assets": [
            {"name": "DocFlow-desktop-9.9.9.zip", "browser_download_url": "https://x/DocFlow-desktop-9.9.9.zip",
             "size": 123, "digest": "sha256:" + "a" * 64},
            {"name": "other.exe", "browser_download_url": "https://x/other.exe"},
        ],
    }
    out = updater._parse_release_payload(payload, "https://github.com/x/y/releases/latest")
    z = next(a for a in out["assets"] if a["name"].endswith(".zip"))
    assert z["sha256"] == "a" * 64
    assert out["recommended_asset"]["name"] == "DocFlow-desktop-9.9.9.zip"


def test_app_update_unsupported_when_not_frozen(client, monkeypatch):
    monkeypatch.setattr(config, "IS_FROZEN", False)
    updater._reset_update_state()
    r = updater.start_update()
    assert r["supported"] is False and r["state"] == "idle"
    got = client.get("/api/system/update/progress").json()
    assert got["supported"] is False
    started = client.post("/api/system/update/start").json()
    assert started["supported"] is False


def _enable_fake_frozen(monkeypatch, status_payload):
    monkeypatch.setattr(config, "IS_FROZEN", True)
    monkeypatch.setattr(updater.sys, "platform", "win32")
    monkeypatch.setattr(updater, "get_status", lambda: status_payload)
    updater._reset_update_state()


def test_app_update_aborts_on_sha256_mismatch(monkeypatch):
    asset = {"name": "DocFlow-9.9.9.zip", "download_url": "https://x/DocFlow-9.9.9.zip",
             "size": 5, "sha256": "0" * 64}
    _enable_fake_frozen(monkeypatch, {"has_update": True, "latest_version": "9.9.9", "assets": [asset]})
    launched: list = []

    def fake_download(url, dest, total_hint=0, chunk_size=0):
        dest.write_bytes(b"hello")
        updater._set_update(received=5)
        return 5, ""

    monkeypatch.setattr(updater, "_download_to_file", fake_download)
    monkeypatch.setattr(updater, "_launch_script", lambda s: launched.append(s))
    monkeypatch.setattr(updater, "_exit_process", lambda: launched.append("exit"))
    updater.start_update()
    updater._update_thread.join(timeout=5)
    snap = updater.update_progress()
    assert snap["state"] == "error" and "SHA256" in snap["message"]
    assert launched == []
    assert not (config.BASE_DIR / "updates" / "DocFlow-9.9.9.zip").exists()
    assert not (config.BASE_DIR / "updates" / "DocFlow-9.9.9.zip.part").exists()


def test_app_update_downloads_generates_script_and_exits(monkeypatch, tmp_path):
    import hashlib

    payload = b"PK\x03\x04fake-zip-content"
    sha = hashlib.sha256(payload).hexdigest()
    asset = {"name": "DocFlow-9.9.9.zip", "download_url": "https://x/DocFlow-9.9.9.zip",
             "size": len(payload), "sha256": sha}
    _enable_fake_frozen(monkeypatch, {"has_update": True, "latest_version": "9.9.9", "assets": [asset]})
    app_dir = tmp_path / "DocFlowApp"
    app_dir.mkdir()
    launched: list = []
    exited: list = []

    def fake_download(url, dest, total_hint=0, chunk_size=0):
        dest.write_bytes(payload)
        updater._set_update(received=len(payload))
        return len(payload), ""

    monkeypatch.setattr(updater, "_download_to_file", fake_download)
    monkeypatch.setattr(updater, "_app_dir", lambda: app_dir)
    monkeypatch.setattr(updater, "_exe_name", lambda: "DocFlow.exe")
    monkeypatch.setattr(updater, "_launch_script", lambda s: launched.append(s))
    monkeypatch.setattr(updater, "_exit_process", lambda: exited.append(True))
    updater.start_update()
    updater._update_thread.join(timeout=5)
    snap = updater.update_progress()
    assert snap["state"] == "applying" and snap["error"] == ""
    assert snap["received"] == len(payload) and snap["total"] == len(payload)
    zip_path = config.BASE_DIR / "updates" / "DocFlow-9.9.9.zip"
    assert zip_path.exists() and zip_path.read_bytes() == payload
    assert exited == [True] and len(launched) == 1
    script = launched[0]
    assert script.exists() and script.suffix == ".cmd"
    content = script.read_text(encoding="utf-8")
    for kw in ("tasklist", "move \"%APP_DIR%\" \"%OLD_DIR%\"", "Expand-Archive",
               "start \"\" \"%APP_DIR%\\%EXE_NAME%\"", "rmdir /s /q \"%OLD_DIR%\""):
        assert kw in content, f"更新脚本缺少关键步骤: {kw}"
    assert str(zip_path) in content
    assert str(app_dir) in content
    updater._reset_update_state()
