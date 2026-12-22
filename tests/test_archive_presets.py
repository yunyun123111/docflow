"""T11 归档模板预设：后端内置 5 个预设，全部能渲染出合法路径并经 /api/settings 下发。"""
from __future__ import annotations

from datetime import datetime


def _fields():
    return {
        "合同编号": ("HXCG-2026-088", 0.95),
        "公司名称": ("华信实业有限公司", 0.95),
        "日期": ("2026-03-05", 0.95),
        "金额": ("128600", 0.95),
    }


def test_archive_presets_render_valid_paths():
    from backend.config import ARCHIVE_TEMPLATE_PRESETS
    from backend.services.naming import render_path

    assert len(ARCHIVE_TEMPLATE_PRESETS) == 5
    values = [p["value"] for p in ARCHIVE_TEMPLATE_PRESETS]
    assert len(set(values)) == 5
    assert values[0] == "{category}/{year}/{month}"
    now = datetime(2026, 12, 22)
    for preset in ARCHIVE_TEMPLATE_PRESETS:
        assert preset["label"] and preset["value"]
        segments = render_path(preset["value"], _fields(), "采购合同", "采购合同",
                               now=now, original="扫描件.pdf")
        assert segments, preset
        assert all(seg and "{" not in seg and "}" not in seg for seg in segments), (preset, segments)
        # 首段恒为类别；除默认模板外都带出了合同号或公司
        assert segments[0] == "采购合同"


def test_archive_presets_exposed_by_settings_api(client):
    from backend.config import ARCHIVE_TEMPLATE_PRESETS

    r = client.get("/api/settings")
    assert r.status_code == 200
    body = r.json()
    assert body["archive_template_presets"] == ARCHIVE_TEMPLATE_PRESETS
    assert body["archive_template"] in [p["value"] for p in ARCHIVE_TEMPLATE_PRESETS]