"""统一解析接口：按扩展名分派；扫描件/图片自动走 OCR。"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from backend.utils.fs import fs_path

EXT_TYPES = {
    ".pdf": "pdf", ".jpg": "image", ".jpeg": "image", ".png": "image",
    ".docx": "docx", ".doc": "doc", ".xlsx": "xlsx", ".xls": "xls",
    ".txt": "txt", ".csv": "csv",
}
MIME = {
    "pdf": "application/pdf", "image": "image/jpeg", "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "doc": "application/msword", "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "xls": "application/vnd.ms-excel", "txt": "text/plain", "csv": "text/csv", "unknown": "application/octet-stream",
}


def get_file_type(path: Path) -> str:
    return EXT_TYPES.get(path.suffix.lower(), "unknown")


@dataclass
class ParseResult:
    text: str = ""
    pages: int = 0
    ocr_used: bool = False
    warnings: list[str] = field(default_factory=list)
    # 每页正文在 text 里的起始偏移：字段证据的字符偏移靠它换算成页码。
    # 空列表表示这份文件没有页的概念（Excel/纯文本），不猜页码。
    page_starts: list[int] = field(default_factory=list)
    needs_review: bool = False
    # OCR 质量汇总（仅走 OCR 的页有值）：{"avg_score": float, "pages": int, "min_score": float}
    quality: dict | None = None


def page_at(page_starts: list[int], offset: int) -> int | None:
    """字符偏移 → 页码（1 起）；没有页映射时返回 None。"""
    from bisect import bisect_right

    if not page_starts or offset < 0:
        return None
    return bisect_right(page_starts, offset) or None


def parse_file(path: Path) -> ParseResult:
    kind = get_file_type(path)
    if kind == "pdf":
        res = _parse_pdf(path)
    elif kind in ("docx", "doc"):
        res = _parse_word(path)
    elif kind in ("xlsx", "xls"):
        res = _parse_excel(path)
    elif kind in ("txt", "csv"):
        res = _parse_text(path)
    elif kind == "image":
        res = _parse_image(path)
    else:
        raise ValueError(f"不支持的文件类型: {path.suffix}")
    # OCR 文本二次清洗：只对走过 OCR 的文本做（数字纠错 / 日期统一 / 公司名模糊归一）
    if res.ocr_used and res.text:
        from backend.config import settings

        if settings.OCR_CLEAN_ENABLED:
            from backend.services.ocr_clean import get_known_companies, ocr_cleaner

            try:
                known = _known_companies()
                cleaned = ocr_cleaner.clean(res.text, known_companies=known)
                res.text = cleaned.text
            except Exception:  # noqa: BLE001 清洗失败不影响原文
                pass
    return res


def _known_companies() -> list[str]:
    try:
        from backend.database import SessionLocal
        from backend.services.ocr_clean import get_known_companies

        with SessionLocal() as db:
            return get_known_companies(db)
    except Exception:  # noqa: BLE001
        return []


def _parse_text(path: Path) -> ParseResult:
    raw = Path(fs_path(path)).read_bytes()
    for enc in ("utf-8-sig", "utf-8", "gbk", "gb18030"):
        try:
            return ParseResult(text=raw.decode(enc), pages=1)
        except UnicodeDecodeError:
            continue
    return ParseResult(text=raw.decode("utf-8", "ignore"), pages=1, warnings=["编码无法识别，已按 utf-8 忽略错误解码"])


def _parse_pdf(path: Path) -> ParseResult:
    import pymupdf

    from backend.config import settings

    out: list[str] = []
    page_starts: list[int] = []
    used = 0
    ocr_pages = 0
    ocr_skipped = 0
    ocr_empty = 0
    ocr_unavailable = 0
    low_quality_pages = 0
    ocr_scores: list[float] = []
    max_ocr = max(0, int(settings.OCR_MAX_PAGES))
    with pymupdf.open(fs_path(path)) as doc:
        for page in doc:
            page_starts.append(used)
            t = page.get_text("text").strip()
            piece = t
            if len(t) < 20:
                if OCR_AVAILABLE():
                    if ocr_pages < max_ocr:
                        r = ocr_page_image(page)
                        if r:
                            piece = r
                            ocr_pages += 1
                            from backend.services import ocr as ocr_service

                            q = ocr_service.take_quality()
                            if q:
                                ocr_scores.append(float(q.get("avg_score", 0.0) or 0.0))
                            if q and q.get("avg_score", 1.0) < float(settings.OCR_WARN_SCORE):
                                low_quality_pages += 1
                        else:
                            ocr_empty += 1
                    else:
                        ocr_skipped += 1
                else:
                    # 扫描页没有文字层、OCR 又没开：从前静默返回空文本，界面上看起来
                    # 像「识别成功但没字段」。必须明说一个字都没读出来以及为什么。
                    ocr_unavailable += 1
            out.append(piece)
            used += len(piece) + 1      # +1 是 join 用的换行
        pages = doc.page_count
    res = ParseResult(text="\n".join(out), pages=pages, ocr_used=ocr_pages > 0,
                      page_starts=page_starts,
                      needs_review=bool(ocr_skipped or ocr_unavailable or ocr_empty or low_quality_pages),
                      quality=({"avg_score": round(sum(ocr_scores) / len(ocr_scores), 3),
                                "pages": len(ocr_scores), "min_score": round(min(ocr_scores), 3)}
                               if ocr_scores else None))
    if ocr_pages:
        res.warnings.append(f"{ocr_pages}/{pages} 页由 OCR 识别")
    if ocr_skipped:
        res.warnings.append(f"已达 OCR 页数上限（{max_ocr} 页），跳过 {ocr_skipped} 页扫描识别")
    if ocr_unavailable:
        res.warnings.append(f"{ocr_unavailable} 页为扫描件（无文字层），但 OCR 未启用，未识别到任何文字")
    if ocr_empty:
        res.warnings.append(f"{ocr_empty} 页 OCR 未产出文字（引擎缺失或初始化失败），请到设置页检查 OCR")
    if low_quality_pages:
        res.warnings.append(f"{low_quality_pages} 页 OCR 平均置信度低于 "
                            f"{settings.OCR_WARN_SCORE}，识别质量差，字段可能不准")
    return res


def _parse_word(path: Path) -> ParseResult:
    import docx

    if path.suffix.lower() == ".doc":
        # python-docx 读不了旧二进制 .doc；给出可操作的提示而不是一个看不懂的异常
        raise ValueError("旧版 .doc 无法直接解析，请先用 Word/WPS 另存为 .docx 再整理")
    d = docx.Document(fs_path(path))
    parts = [p.text for p in d.paragraphs if p.text.strip()]
    for table in d.tables:
        for row in table.rows:
            parts.append("\t".join(c.text.strip() for c in row.cells))
    # 合同号/日期常写在页眉页脚，只读正文会漏
    for section in d.sections:
        for hf in (section.header, section.footer):
            for p in hf.paragraphs:
                if p.text.strip():
                    parts.append(p.text)
    return ParseResult(text="\n".join(parts), pages=1)


def _parse_excel(path: Path) -> ParseResult:
    import openpyxl

    wb = openpyxl.load_workbook(fs_path(path), read_only=True, data_only=True)
    parts: list[str] = []
    for ws in wb.worksheets:
        parts.append(f"# {ws.title}")
        for row in ws.iter_rows(values_only=True):
            cells = [str(c) for c in row if c is not None]
            if cells:
                parts.append("\t".join(cells))
    wb.close()
    return ParseResult(text="\n".join(parts), pages=len(wb.sheetnames) if hasattr(wb, "sheetnames") else 1)


def _parse_image(path: Path) -> ParseResult:
    if not OCR_AVAILABLE():
        raise ValueError("图片文件需要 OCR，但 OCR 未启用或依赖缺失")
    from backend.services.ocr import ocr_image, take_quality
    from backend.config import settings

    text = ocr_image(path)
    quality = take_quality()
    warnings = []
    if not text.strip():
        warnings.append("图片 OCR 未识别到文字，请核对原件")
    elif quality and quality.get("avg_score", 1.0) < settings.OCR_WARN_SCORE:
        warnings.append("图片 OCR 识别质量差，请核对字段")
    return ParseResult(text=text, pages=1, ocr_used=True, warnings=warnings,
                       needs_review=bool(warnings), quality=quality or None)


def OCR_AVAILABLE() -> bool:
    from backend.config import settings
    return settings.OCR_ENABLED


def ocr_page_image(page) -> str:
    from backend.config import settings
    from backend.services.ocr import ocr_pixmap
    import pymupdf

    scale = max(1.0, float(settings.OCR_DPI) / 72.0)
    pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale))
    return ocr_pixmap(pix)
