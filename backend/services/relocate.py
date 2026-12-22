"""文件重定位 / 重新关联：库里的记录还在，但磁盘文件被挪走或改名后按线索找回。

匹配顺序（先轻后重）：
1. 文件名 + 大小唯一命中 → 认领（移动归档目录后最常见的情况）；
2. by_hash=True 时按 sha256 相同认领（改名后也能找回，只对同大小候选算哈希）；
3. 多候选或大小不符 → 记为 ambiguous，不认领；没找到 → unresolved。

安全边界：只扫描确实存在的目录；不进入符号链接目录、不认领符号链接文件；
dry_run 只出预览不落库、不写操作日志。
"""
from __future__ import annotations

import os
from pathlib import Path

from sqlalchemy.orm import Session

from backend.config import settings
from backend.models import Document, STATUS_RECYCLED
from backend.services.archive import log_operation, sha256_file
from backend.services.recycle import find_file
from backend.utils.logger import get_logger

logger = get_logger("relocate")


def missing_documents(db: Session) -> list[Document]:
    """记录还存在、磁盘上却找不到文件的文档（不含已进回收站的）。"""
    docs = db.query(Document).filter(Document.status != STATUS_RECYCLED).order_by(Document.id).all()
    return [d for d in docs if find_file(d) is None]


def resolve_roots(roots: list[str | Path] | None = None) -> list[Path]:
    """扫描根目录：默认 归档区 + 待整理区，可追加用户传入目录；不存在的直接跳过。"""
    raw: list[str | Path] = [settings.document_root, settings.inbox_root]
    if roots:
        raw.extend(roots)
    out: list[Path] = []
    seen: set[str] = set()
    for r in raw:
        try:
            p = Path(r)
            if not p.is_dir():
                continue
            key = str(p.resolve()).lower()
        except OSError:
            continue
        if key not in seen:
            seen.add(key)
            out.append(p)
    return out


def scan_roots(roots: list[str | Path] | None = None) -> dict:
    """扫描目录建立索引：by_name（小写文件名）、by_size（字节数）、files（路径列表）。"""
    resolved = resolve_roots(roots)
    by_name: dict[str, list[Path]] = {}
    by_size: dict[int, list[Path]] = {}
    files: list[Path] = []
    seen: set[str] = set()
    for root in resolved:
        try:
            root_real = root.resolve()
        except OSError:
            continue
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            dirnames[:] = [d for d in dirnames if not os.path.islink(os.path.join(dirpath, d))]
            for fn in filenames:
                p = Path(dirpath) / fn
                try:
                    if p.is_symlink() or not p.is_file():
                        continue
                    # 防御：解析后的真实路径必须仍在扫描根目录内
                    real = p.resolve()
                    if not str(real).lower().startswith(str(root_real).lower()):
                        continue
                    key = str(real).lower()
                    if key in seen:
                        continue
                    seen.add(key)
                    size = p.stat().st_size
                except OSError:
                    continue
                files.append(p)
                by_name.setdefault(fn.lower(), []).append(p)
                by_size.setdefault(size, []).append(p)
    return {"roots": resolved, "by_name": by_name, "by_size": by_size, "files": files, "count": len(files)}


def _doc_names(doc: Document) -> list[str]:
    names: list[str] = []
    for raw in (doc.current_filename, Path(doc.current_path or "").name,
                doc.original_filename, Path(doc.original_path or "").name):
        n = (raw or "").strip().lower()
        if n and n not in names:
            names.append(n)
    return names


def relocate(db: Session, roots: list[str | Path] | None = None, by_hash: bool = False,
             dry_run: bool = False) -> dict:
    docs = missing_documents(db)
    index = scan_roots(roots)
    by_name: dict[str, list[Path]] = index["by_name"]
    by_size: dict[int, list[Path]] = index["by_size"]
    claimed: set[str] = set()
    hash_cache: dict[str, str] = {}

    def _file_hash(p: Path) -> str:
        key = str(p)
        if key not in hash_cache:
            try:
                hash_cache[key] = sha256_file(p)
            except OSError:
                hash_cache[key] = ""
        return hash_cache[key]

    items: list[dict] = []
    relinked = ambiguous = unresolved = 0
    for doc in docs:
        old_path = doc.current_path or doc.original_path or ""
        size = int(doc.file_size or 0)
        names = _doc_names(doc)

        # ① 文件名候选（收集同名文件，区分大小是否吻合）
        same_name: list[Path] = []
        seen_pool: set[str] = set()
        for n in names:
            for p in by_name.get(n, []):
                key = str(p).lower()
                if key in seen_pool or key in claimed:
                    continue
                seen_pool.add(key)
                same_name.append(p)
        pool: list[Path] = []
        for p in same_name:
            try:
                psize = p.stat().st_size
            except OSError:
                continue
            if size <= 0 or psize == size:
                pool.append(p)
        method = "name"

        base = {"id": doc.id, "original_filename": doc.original_filename,
                "current_filename": doc.current_filename, "old_path": old_path}

        if by_hash and doc.sha256:
            # ② 哈希校验：名字+大小候选须内容一致；也可按同大小全量找内容一致的文件
            hash_pool: list[Path] = []
            if size > 0:
                candidates = [p for p in by_size.get(size, []) if str(p).lower() not in claimed]
            else:
                candidates = [p for p in index["files"] if str(p).lower() not in claimed]
            for p in candidates:
                if _file_hash(p) == doc.sha256:
                    hash_pool.append(p)
            verified = [p for p in pool if p in hash_pool]
            if len(verified) == 1:
                pool, method = verified, ("name+sha256" if pool == verified else "sha256")
            elif len(hash_pool) == 1:
                pool, method = hash_pool, "sha256"
            elif len(hash_pool) > 1:
                pool = hash_pool
            else:
                # 名字+大小对得上但内容不一致（或无同名候选且无哈希命中）：都不认领
                pool = []

        def _mark(status: str, m: str = "", new_path: str = "", candidates: list[Path] | None = None):
            nonlocal relinked, ambiguous, unresolved
            if status == "relinked":
                relinked += 1
            elif status == "ambiguous":
                ambiguous += 1
            else:
                unresolved += 1
            items.append({**base, "status": status, "method": m, "new_path": new_path,
                          "candidates": [str(p) for p in (candidates or [])[:8]]})

        if len(pool) == 1:
            target = pool[0]
            claimed.add(str(target).lower())
            _mark("relinked", method, str(target), pool)
            if not dry_run:
                doc.current_path = str(target)
                doc.current_filename = target.name
                label = {"name": "文件名+大小", "sha256": "内容哈希", "name+sha256": "文件名+哈希"}.get(method, method)
                log_operation(db, "relocate", document_id=doc.id, old_path=old_path,
                              new_path=str(target), detail=f"重新关联（{label}）")
        elif len(pool) > 1:
            _mark("ambiguous", "", "", pool)
        elif same_name:
            # 有同名文件但大小不符（by_hash 时还包含内容不符）
            _mark("ambiguous", "", "", same_name)
        else:
            _mark("unresolved")

    if not dry_run and relinked:
        db.commit()
    return {"checked": len(docs), "relinked": relinked, "ambiguous": ambiguous,
            "unresolved": unresolved, "items": items, "dry_run": dry_run,
            "scanned": index["count"], "roots": [str(r) for r in index["roots"]]}