"""视觉 KIE 兜底：OCR 质量差或关键字段缺失/低置信度时，把扫描页交给多模态模型抽字段。

默认关闭（OCR_KIE_ENABLED=false，需同时开启 AI）。失败一律静默降级，不影响原有规则链路。
"""
from __future__ import annotations

from pathlib import Path

from backend.config import settings
from backend.utils.fs import fs_path
from backend.utils.logger import get_logger

logger = get_logger("services.ocr_kie")

KIE_FIELDS = ("合同编号", "对方单位", "公司名称", "日期", "金额")
KIE_SCHEMA = {"合同编号": str, "对方单位": str, "公司名称": str, "日期": str, "金额": float}
KIE_PROMPT = """你是票据与合同字段抽取助手。仔细看这张扫描件图片，抽取以下字段，输出 JSON（只输出 JSON）：
{"fields": {"合同编号": "", "对方单位": "", "公司名称": "", "日期": "YYYY-MM-DD", "金额": "数字"}, "confidence": 0到1}
规则：看不清或不存在的字段留空字符串，不要编造；金额只写数字（不要千分位与货币符号）；日期统一 YYYY-MM-DD；公司名写文中规范全称。"""


def kie_needed(parsed, values: dict) -> tuple[bool, str]:
    """是否需要触发视觉 KIE：返回 (是否需要, 原因)。

    条件（OCR 已用 + AI 已开 + 开关打开）：
    - OCR 整页平均质量低于告警线 OCR_WARN_SCORE；或
    - 合同编号 / 金额缺失，或其置信度 < OCR_KIE_MIN_SCORE。
    """
    if not settings.OCR_KIE_ENABLED:
        return False, "disabled"
    if not getattr(parsed, "ocr_used", False):
        return False, "no_ocr"
    from backend.services import ai

    if not ai.ai_enabled():
        return False, "ai_disabled"
    quality = getattr(parsed, "quality", None) or {}
    avg = quality.get("avg_score")
    if avg is not None and float(avg) < float(settings.OCR_WARN_SCORE):
        return True, "low_quality"
    weak: list[str] = []
    for name in ("合同编号", "金额"):
        item = values.get(name)
        value = str(item[0]) if item else ""
        conf = float(item[1]) if item and item[1] is not None else 0.0
        if not value.strip() or conf < float(settings.OCR_KIE_MIN_SCORE):
            weak.append(name)
    if weak:
        return True, "weak:" + ",".join(weak)
    return False, "ok"


def first_page_image_bytes(path, file_type: str) -> bytes | None:
    """取待抽取的图片字节：图片文件原样读；PDF 渲染第一页；其他类型返回 None。"""
    try:
        fp = Path(fs_path(path))
        if not fp.exists():
            return None
        if file_type == "image":
            data = fp.read_bytes()
            return data or None
        if file_type == "pdf":
            import pymupdf

            scale = max(1.0, float(settings.OCR_DPI) / 72.0)
            with pymupdf.open(str(fp)) as doc:
                if doc.page_count == 0:
                    return None
                pix = doc[0].get_pixmap(matrix=pymupdf.Matrix(scale, scale))
                return pix.tobytes("png")
    except Exception as exc:  # noqa: BLE001
        logger.warning("视觉 KIE 取图失败: %s", exc)
    return None


def run_kie(path, file_type: str, parsed, values: dict) -> dict | None:
    """需要时执行视觉 KIE。未触发返回 None；触发返回 {ok, reason, fields, confidence}。"""
    need, reason = kie_needed(parsed, values)
    if not need:
        return None
    img = first_page_image_bytes(path, file_type)
    if not img:
        return {"ok": False, "reason": reason, "fields": {}, "confidence": 0.0}
    from backend.services import ai

    try:
        out = ai.vision_extract(img, KIE_PROMPT, KIE_SCHEMA)
    except Exception as exc:  # noqa: BLE001
        logger.warning("视觉 KIE 调用异常（静默降级）: %s", exc)
        out = None
    if not out or not out.get("fields"):
        return {"ok": False, "reason": reason, "fields": {}, "confidence": 0.0}
    return {"ok": True, "reason": reason, "fields": out["fields"],
            "confidence": min(0.9, float(out.get("confidence") or 0.8))}