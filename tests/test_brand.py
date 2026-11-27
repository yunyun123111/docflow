"""品牌与授权回归：署名常量、安装指纹幂等、接口契约、数据目录不可写降级。

指纹的设计底线是「只记录、不阻断」：任何异常都必须能拿到一个可用指纹，
绝不允许因为授权信息导致启动或接口失败。
"""
from __future__ import annotations

import json

import pytest

from backend import config
from backend.services import brand


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path, monkeypatch):
    """把安装指纹隔离到临时目录，并清理进程内缓存。

    RES_DIR 保持指向真实项目根：许可证原文要照常读得到，
    「读不到许可证」那条降级路径由专门的用例去覆盖。
    """
    monkeypatch.setattr(config, "BASE_DIR", tmp_path / "data")
    brand.reset_install_cache()
    yield
    brand.reset_install_cache()


def test_brand_constants_are_complete():
    assert brand.LICENSE_NAME == "PolyForm Noncommercial License 1.0.0"
    assert brand.LICENSE_ID == "PolyForm-Noncommercial-1.0.0"
    info = brand.brand_info()
    for key in (
        "title", "title_en", "author", "repo_url", "copyright",
        "license_name", "license_url", "license_note", "required_notice", "fingerprint",
    ):
        assert info[key], f"{key} 不应为空"
    # 署名必须包含作者与年份，倒卖者删掉就等于直接违反许可条款
    assert brand.AUTHOR in info["copyright"]
    assert "2026" in info["copyright"]
    # 版本号只有一个真源：backend/config.py
    assert info["version"] == config.VERSION


def test_fingerprint_format():
    fp = brand.brand_info()["fingerprint"]
    prefix, head, tail = fp.split("-")
    assert prefix == brand.FINGERPRINT_PREFIX == "DF"
    assert len(head) == 4 and len(tail) == 4
    assert all(c in "0123456789ABCDEF" for c in head + tail)


def test_install_info_is_idempotent_and_persisted():
    first = brand.get_install_info()
    second = brand.get_install_info()
    assert first["fingerprint"] == second["fingerprint"]
    assert first["install_id"] == second["install_id"]
    assert first["persisted"] is True

    on_disk = json.loads(brand.install_file().read_text(encoding="utf-8"))
    assert on_disk["fingerprint"] == first["fingerprint"]
    # licensee 字段为「每买家独立编号」预留，统一包形态下必须是空串
    assert on_disk["licensee"] == ""

    # 重启进程（清缓存）后指纹不变：升级与重启都不能改变举证标识
    brand.reset_install_cache()
    assert brand.get_install_info()["fingerprint"] == first["fingerprint"]


def test_machine_digest_is_not_reversible_identity():
    """机器摘要只存哈希，不落任何原始机器名或用户名。"""
    info = brand.get_install_info()
    assert len(info["machine_digest"]) == 32
    assert set(json.loads(brand.install_file().read_text(encoding="utf-8"))) == {
        "install_id", "machine_digest", "fingerprint", "licensee", "created_at", "app_version",
    }


def test_unwritable_data_home_degrades_without_raising(monkeypatch, tmp_path):
    """数据目录不可写（这里用「路径被普通文件占用」模拟）时仍要给出指纹。"""
    blocker = tmp_path / "data"
    blocker.write_text("not a directory", encoding="utf-8")
    monkeypatch.setattr(config, "BASE_DIR", blocker)
    brand.reset_install_cache()

    info = brand.get_install_info()
    assert info["fingerprint"].startswith("DF-")
    assert info["persisted"] is False
    assert info["note"]
    payload = brand.brand_info()
    assert payload["fingerprint_persisted"] is False
    assert payload["fingerprint_note"]


def test_license_files_exist_and_match_api():
    texts = brand.license_texts()
    assert "PolyForm Noncommercial License 1.0.0" in texts["text"]
    assert brand.REQUIRED_NOTICE in texts["text"]
    assert "Noncommercial Purposes" in texts["text"]
    assert "禁止" in texts["zh_text"] or "不能" in texts["zh_text"]
    assert texts["bundled"] is True


def test_license_files_missing_returns_empty_not_error(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "RES_DIR", tmp_path / "empty")
    monkeypatch.setattr(config, "BASE_DIR", tmp_path / "empty")
    texts = brand.license_texts()
    assert texts["text"] == ""
    assert texts["zh_text"] == ""
    assert texts["bundled"] is False


def test_brand_endpoint_contract(client):
    resp = client.get("/api/system/brand")
    assert resp.status_code == 200
    body = resp.json()
    expected = {
        "title", "title_en", "subtitle", "version", "mode", "author", "author_url",
        "repo_url", "copyright", "copyright_holder", "license_id", "license_name",
        "license_url", "license_note", "required_notice", "fingerprint",
        "fingerprint_persisted", "fingerprint_note", "licensee",
        "install_created_at", "install_id_prefix",
    }
    assert expected <= set(body)
    assert body["license_id"] == brand.LICENSE_ID
    assert body["version"] == config.VERSION


def test_license_endpoint_contract(client):
    resp = client.get("/api/system/license")
    assert resp.status_code == 200
    body = resp.json()
    for key in ("id", "name", "url", "text", "zh_text", "filename", "zh_filename", "bundled"):
        assert key in body
    assert body["url"] == brand.LICENSE_URL
    assert len(body["text"]) > 1000


def test_docs_metadata_carries_authorship():
    """Swagger 元数据也带署名：直接 clone 仓库跑起来也删不掉版权信息。"""
    from backend.app import app

    assert app.contact["name"] == brand.AUTHOR
    assert app.license_info["name"] == brand.LICENSE_NAME
    assert brand.COPYRIGHT_LINE in app.description
