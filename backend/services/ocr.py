"""OCR 服务：Provider 协议 + RapidOCR 内置实现，失败自动降级（返回空文本 + 告警）。

相对旧版的改进：
- 保留每行的四点框与识别置信度，不再只取文本；
- 按阅读顺序重排（先按行带聚类、行内按 x），多栏表格不会串行；
- 过滤极低置信度的噪声行，并产出整页质量指标供告警；
- 按图片字节做进程内缓存，重复整理同一文件不再重复 OCR；
- 引擎通过 OCRProvider 协议抽象，OCR_PROVIDER 选择实现（内置 rapidocr；paddle / xiaomi 预留接入位）。
"""
from __future__ import annotations

import hashlib
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

from backend.utils.fs import fs_path
from backend.utils.logger import get_logger

logger = get_logger("services.ocr")

_engine = None
_engine_failed = False
_lock = threading.Lock()
_cache_lock = threading.Lock()
_cache: OrderedDict[str, tuple[str, dict | None]] = OrderedDict()
_CACHE_MAX = 200
# 质量指标走线程局部：流水线是多线程的，全局变量会串页
_local = threading.local()
_provider: "OCRProvider | None" = None


@dataclass
class OcrLine:
    text: str
    score: float
    box: list  # 四点框 [[x,y]*4]

    @property
    def cy(self) -> float:
        return sum(p[1] for p in self.box) / len(self.box)

    @property
    def cx(self) -> float:
        return sum(p[0] for p in self.box) / len(self.box)

    @property
    def height(self) -> float:
        ys = [p[1] for p in self.box]
        return max(ys) - min(ys)


@dataclass
class OcrResult:
    text: str = ""
    lines: list[OcrLine] = field(default_factory=list)
    quality: dict = field(default_factory=dict)


@runtime_checkable
class OCRProvider(Protocol):
    """OCR 引擎协议：输入图片字节，输出文本 + 行框 + 质量指标。"""
    name: str

    def recognize(self, image_bytes: bytes) -> OcrResult: ...


class RapidOCRProvider:
    """内置 RapidOCR（onnxruntime）实现：懒加载，失败自动降级为空结果。"""
    name = "rapidocr"

    @staticmethod
    def _get_engine():
        global _engine, _engine_failed
        if _engine is not None or _engine_failed:
            return _engine
        with _lock:
            if _engine is None and not _engine_failed:
                try:
                    from rapidocr_onnxruntime import RapidOCR

                    _engine = RapidOCR()
                except Exception:  # 依赖缺失/初始化失败 → 优雅降级
                    _engine_failed = True
        return _engine

    def recognize(self, image_bytes: bytes) -> OcrResult:
        engine = _get_engine()  # 走模块级函数，测试/调用方可直接替换
        if engine is None:
            return OcrResult()
        import cv2
        import numpy as np

        from backend.config import settings

        arr = np.frombuffer(image_bytes, dtype=np.uint8)
        img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if img is None:
            return OcrResult()
        result, _ = engine(img)
        if not result:
            return OcrResult()
        lines = [OcrLine(text=str(l[1]), score=float(l[2]), box=[list(p) for p in l[0]])
                 for l in result if len(l) >= 3 and str(l[1]).strip()]
        kept = [l for l in lines if l.score >= float(settings.OCR_MIN_SCORE)]
        ordered = sort_lines(kept)
        quality = {"lines": len(lines), "kept": len(kept),
                   "avg_score": round(sum(l.score for l in kept) / len(kept), 3) if kept else 0.0,
                   "min_score": round(min((l.score for l in kept), default=0.0), 3)}
        _local.quality = quality
        return OcrResult(text="\n".join(l.text for l in ordered), lines=ordered, quality=quality)


# 向后兼容：旧调用方/测试直接替换模块级 _get_engine 控制引擎
def _get_engine():
    return RapidOCRProvider._get_engine()


# 预留：paddle / xiaomi 等引擎实现 OCRProvider 后在此注册即可（OCR_PROVIDER=paddle 等）
_PROVIDERS: dict[str, type] = {"rapidocr": RapidOCRProvider}


def get_provider() -> OCRProvider:
    """按 OCR_PROVIDER 取引擎单例；未知取值告警并回退 rapidocr。"""
    global _provider
    if _provider is None:
        from backend.config import settings

        kind = (getattr(settings, "OCR_PROVIDER", "") or "rapidocr").strip().lower()
        cls = _PROVIDERS.get(kind)
        if cls is None:
            logger.warning("未知 OCR_PROVIDER=%s，回退 rapidocr（可选：%s）", kind, "、".join(_PROVIDERS))
            cls = RapidOCRProvider
        _provider = cls()
    return _provider


def reset_provider() -> None:
    """测试/切换配置时清空引擎单例。"""
    global _provider
    _provider = None


def recognize(image_bytes: bytes) -> OcrResult:
    return get_provider().recognize(image_bytes)


def sort_lines(lines: list[OcrLine]) -> list[OcrLine]:
    """阅读顺序：先按 y 聚成行带，行带按 y、行内按 x。

    检测框的返回顺序不等于阅读顺序：两栏表格会左一句右一句交错，
    直接 join 会把「合同编号：」和别的栏的值拼到一行，字段配对全错。
    """
    if not lines:
        return []
    heights = sorted(l.height for l in lines if l.height > 0)
    tol = (heights[len(heights) // 2] if heights else 10) * 0.6 or 6
    rows: list[list[OcrLine]] = []
    for line in sorted(lines, key=lambda l: l.cy):
        if rows and abs(line.cy - sum(x.cy for x in rows[-1]) / len(rows[-1])) <= tol:
            rows[-1].append(line)
        else:
            rows.append([line])
    out: list[OcrLine] = []
    for row in rows:
        out.extend(sorted(row, key=lambda l: l.cx))
    return out


def take_quality() -> dict | None:
    """取走本线程最近一次 recognize 的质量指标（解析器据此告警）。"""
    q = getattr(_local, "quality", None)
    _local.quality = None
    return q


def _run(image_bytes: bytes) -> str:
    return recognize(image_bytes).text


def ocr_image(path) -> str:
    from pathlib import Path

    p = Path(path)
    fp = fs_path(p)
    try:
        st = Path(fp).stat()
        raw_key = f"{fp}|{st.st_mtime_ns}|{st.st_size}"
    except OSError:
        raw_key = fp
    key = hashlib.sha1(raw_key.encode("utf-8", "ignore")).hexdigest()
    with _cache_lock:
        if key in _cache:
            _cache.move_to_end(key)
            text, _local.quality = _cache[key]
            return text
    _local.quality = None
    text = _run(Path(fp).read_bytes())
    with _cache_lock:
        _cache[key] = (text, _local.quality)
        _cache.move_to_end(key)
        while len(_cache) > _CACHE_MAX:
            _cache.popitem(last=False)
    return text


def ocr_pixmap(pixmap) -> str:
    return _run(pixmap.tobytes("png"))
