"""配置模板守护：.env.example 里每个可启用配置行都必须是合法的 KEY=VALUE 且键在 Settings 中存在。"""
from __future__ import annotations

import re
from pathlib import Path

from backend.config import Settings

ROOT = Path(__file__).resolve().parent.parent
ENV_EXAMPLE = ROOT / ".env.example"
LINE_RE = re.compile(r"^#?\s*([A-Z][A-Z0-9_]*)=(.*)$")


def _lines():
    return ENV_EXAMPLE.read_text(encoding="utf-8").splitlines()


def test_env_example_has_no_corrupted_lines():
    for i, line in enumerate(_lines(), 1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#") and "=" not in stripped:
            continue
        # 注释掉的配置行去掉前导 "#" 后必须符合 KEY=VALUE
        candidate = stripped[1:].strip() if stripped.startswith("#") else stripped
        if "=" not in candidate:
            continue
        assert "***" not in line, f"第 {i} 行疑似被脱敏污染: {line!r}"
        if not LINE_RE.match(candidate) and not candidate[:1].isascii():
            continue  # 纯中文说明行（如「# 回收站保留天数（0=永不自动清理）」）
        assert LINE_RE.match(candidate), f"第 {i} 行格式异常: {line!r}"


def test_env_example_keys_all_exist_in_settings():
    fields = set(Settings.model_fields)
    keys = []
    for i, line in enumerate(_lines(), 1):
        stripped = line.strip()
        candidate = stripped[1:].strip() if stripped.startswith("#") else stripped
        assert "***" not in line, f"第 {i} 行疑似被脱敏污染: {line!r}"
        m = LINE_RE.match(candidate)
        if not m:
            continue
        key = m.group(1)
        keys.append(key)
        assert key in fields, f"第 {i} 行 {key} 不是 Settings 配置项"
    # 关键配置必须在模板中有说明
    for expected in ("MAX_UPLOAD_MB", "AI_ENABLED", "AI_MODEL", "EMAIL_ENABLED",
                     "EMAIL_SENDER_WHITELIST", "WATCH_ENABLED", "RECON_ENABLED",
                     "AUTO_BACKUP_ENABLED", "RECYCLE_RETENTION_DAYS"):
        assert expected in keys, f".env.example 缺少 {expected}"