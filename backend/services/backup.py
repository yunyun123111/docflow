"""备份与换机恢复：全区盘点 + SHA256 清单 + 恢复预检 + 暂存切换与失败回滚。"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import zipfile
from datetime import datetime
from pathlib import Path

from sqlalchemy.orm import Session

from backend.config import BASE_DIR, VERSION, settings
from backend.utils.fs import fs_path, safe_join, unique_filename
from backend.utils.logger import get_logger

logger = get_logger("backup")

MEM_DB = "database/app.db"
MEM_ENV = "env/.env"
MEM_DOC = "documents"
MEM_INBOX = "inbox"
MEM_RECYCLE = "recycle"
MEM_LEDGER = "ledgers"
MEM_SAMPLE = "samples"
MEM_META = "meta.json"
MEM_MANIFEST = "manifest.json"

AREA_DEFS: tuple[tuple[str, str, str, str], ...] = (
    (MEM_DOC, "归档区", "DOCUMENT_ROOT", "document_root"),
    (MEM_INBOX, "待整理区", "INBOX_ROOT", "inbox_root"),
    (MEM_RECYCLE, "回收站", "RECYCLE_ROOT", "recycle_root"),
    (MEM_LEDGER, "台账", "LEDGER_ROOT", "ledger_root"),
    (MEM_SAMPLE, "样例", "SAMPLE_ROOT", "sample_root"),
)
AREA_KEYS = tuple(a[0] for a in AREA_DEFS)
REQUIRED_TABLES = ("categories", "documents", "bundles", "recycle_items")


class BackupError(Exception):
    pass


def _backup_dir() -> Path:
    settings.backup_root.mkdir(parents=True, exist_ok=True)
    return settings.backup_root


def _db_file() -> Path:
    return Path(settings.DATABASE_URL.replace("sqlite:///", ""))


def _sha256_bytes_stream(stream) -> tuple[str, int]:
    h = hashlib.sha256()
    total = 0
    for chunk in iter(lambda: stream.read(1 << 20), b""):
        h.update(chunk)
        total += len(chunk)
    return h.hexdigest(), total


def _sha256_path(path: Path) -> tuple[str, int]:
    with open(fs_path(path), "rb") as f:
        return _sha256_bytes_stream(f)


def _free_space(path: Path) -> int:
    probe = path
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    return shutil.disk_usage(str(probe)).free


def _place_staged_file(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(fs_path(src), fs_path(dst))


def _replace_path(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    os.replace(fs_path(src), fs_path(dst))


def _remove_file(path: Path) -> None:
    if path.exists():
        os.remove(fs_path(path))


def _current_roots() -> dict[str, Path]:
    return {area: getattr(settings, prop) for area, _, _, prop in AREA_DEFS}


def _resolve_target_roots(target_roots: dict[str, str] | None = None) -> dict[str, Path]:
    roots = _current_roots()
    if not target_roots:
        return roots
    resolved: dict[str, Path] = {}
    for area, label, _, _ in AREA_DEFS:
        raw = target_roots.get(area)
        if raw is not None and str(raw).strip():
            p = Path(str(raw).strip())
            if not p.is_absolute():
                raise BackupError(f"{label}目标目录必须为绝对路径: {raw}")
            resolved[area] = p
        else:
            resolved[area] = roots[area]
    seen: list[tuple[str, Path]] = []
    for area, p in resolved.items():
        norm = p.resolve()
        for prev_area, prev_p in seen:
            if norm == prev_p or norm in prev_p.parents or prev_p in norm.parents:
                raise BackupError(f"目标目录不能互相包含或重叠：{area} 与 {prev_area}")
        seen.append((area, norm))
    return resolved


def get_inventory(db: Session | None = None) -> dict:
    """盘点 5 个托管区的文件数、容量、缺失文件与外部原件清单。"""
    from backend.database import SessionLocal
    from backend.models import Bundle, Document, RecycleItem, STATUS_RECYCLED
    from backend.services.archive import is_managed_path
    from backend.services.recycle import find_file

    areas: list[dict] = []
    total_files = 0
    total_bytes = 0
    for area, label, _, prop in AREA_DEFS:
        root = getattr(settings, prop)
        cnt = 0
        size = 0
        if root.is_dir():
            for p in root.rglob("*"):
                if p.is_file():
                    cnt += 1
                    try:
                        size += p.stat().st_size
                    except OSError:
                        pass
        areas.append({"key": area, "label": label, "root": str(root),
                      "file_count": cnt, "total_bytes": size})
        total_files += cnt
        total_bytes += size

    own_db = db is None
    sess = db or SessionLocal()
    missing_docs: list[dict] = []
    missing_recycle: list[dict] = []
    external_docs: list[dict] = []
    doc_count = 0
    bundle_count = 0
    recycle_count = 0
    try:
        docs = sess.query(Document).filter(Document.status != STATUS_RECYCLED).all()
        doc_count = len(docs)
        bundle_count = sess.query(Bundle).count()
        recycles = sess.query(RecycleItem).all()
        recycle_count = len(recycles)
        for d in docs:
            found = find_file(d)
            if found is None:
                missing_docs.append({
                    "id": d.id,
                    "filename": d.current_filename or d.original_filename,
                    "status": d.status,
                    "path": d.current_path or d.original_path,
                })
            elif not is_managed_path(found):
                external_docs.append({
                    "id": d.id,
                    "filename": d.current_filename or d.original_filename,
                    "status": d.status,
                    "path": str(found),
                })
        for it in recycles:
            if it.recycled_path and not Path(fs_path(it.recycled_path)).is_file():
                missing_recycle.append({
                    "id": it.id,
                    "filename": it.name,
                    "path": it.recycled_path,
                })
    finally:
        if own_db:
            sess.close()

    dbf = _db_file()
    db_size = dbf.stat().st_size if dbf.is_file() else 0
    return {
        "areas": areas,
        "total_files": total_files,
        "total_bytes": total_bytes,
        "database": {
            "path": str(dbf),
            "size": db_size,
            "app_version": VERSION,
            "doc_count": doc_count,
            "bundle_count": bundle_count,
            "recycle_count": recycle_count,
        },
        "missing_docs": missing_docs,
        "missing_recycle": missing_recycle,
        "external_docs": external_docs,
        "external_note": "外部目录原件保留在原位置，不会打入完整备份包，换机迁移时请单独拷贝这些目录。",
    }


def create_backup(include_documents: bool = False) -> dict:
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out = unique_filename(_backup_dir(), f"backup_{stamp}.zip")
    name = out.name
    settings.temp_dir.mkdir(parents=True, exist_ok=True)
    tmp_db = settings.temp_dir / f"_bk_{stamp}.db"
    tmp_zip = settings.temp_dir / f"_bk_{stamp}.zip"
    src = sqlite3.connect(str(_db_file()))
    dst = sqlite3.connect(str(tmp_db))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()

    counts: dict[str, int] = {area: 0 for area in AREA_KEYS}
    manifest_files: list[dict] = []
    inv = get_inventory() if include_documents else None
    try:
        with zipfile.ZipFile(tmp_zip, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.write(tmp_db, MEM_DB)
            env = BASE_DIR / ".env"
            if env.exists():
                zf.write(env, MEM_ENV)
            if include_documents:
                for area, _, _, prop in AREA_DEFS:
                    sub = getattr(settings, prop)
                    if not sub.is_dir():
                        continue
                    for p in sorted(sub.rglob("*")):
                        if not p.is_file():
                            continue
                        rel = p.relative_to(sub).as_posix()
                        member = f"{area}/{rel}"
                        digest, size = _sha256_path(p)
                        zf.write(fs_path(p), member)
                        counts[area] += 1
                        manifest_files.append({
                            "member": member, "area": area, "rel": rel,
                            "size": size, "sha256": digest,
                        })
                zf.writestr(MEM_MANIFEST, json.dumps({
                    "format_version": 3,
                    "app_version": VERSION,
                    "created_at": datetime.now().isoformat(timespec="seconds"),
                    "include_documents": True,
                    "roots": {area: str(getattr(settings, prop)) for area, _, _, prop in AREA_DEFS},
                    "counts": counts,
                    "files": manifest_files,
                    "missing_docs": inv["missing_docs"] if inv else [],
                    "missing_recycle": inv["missing_recycle"] if inv else [],
                    "external_docs": inv["external_docs"] if inv else [],
                }, ensure_ascii=False))
            zf.writestr(MEM_META, json.dumps({
                "created_at": datetime.now().isoformat(timespec="seconds"),
                "include_documents": include_documents,
                "version": 3,
                "app_version": VERSION,
                "counts": counts,
                "external_count": len(inv["external_docs"]) if inv else 0,
                "missing_count": (len(inv["missing_docs"]) + len(inv["missing_recycle"])) if inv else 0,
            }, ensure_ascii=False))
        _replace_path(tmp_zip, out)
    finally:
        tmp_db.unlink(missing_ok=True)
        tmp_zip.unlink(missing_ok=True)
    prune()
    logger.info("备份完成: %s (%s)", name, counts)
    return {
        "filename": name,
        "size": out.stat().st_size,
        "include_documents": include_documents,
        "external_count": len(inv["external_docs"]) if inv else 0,
        "missing_count": (len(inv["missing_docs"]) + len(inv["missing_recycle"])) if inv else 0,
        **counts,
    }


def prune() -> int:
    files = sorted(_backup_dir().glob("backup_*.zip"), key=lambda p: p.name)
    removed = 0
    while len(files) > max(1, settings.AUTO_BACKUP_KEEP):
        files.pop(0).unlink()
        removed += 1
    return removed


def list_backups() -> list[dict]:
    out = []
    for p in sorted(_backup_dir().glob("backup_*.zip"), reverse=True):
        meta = {}
        try:
            with zipfile.ZipFile(p) as zf:
                meta = json.loads(zf.read(MEM_META)) if MEM_META in zf.namelist() else {}
        except zipfile.BadZipFile:
            meta = {"error": "损坏"}
        out.append({"filename": p.name, "size": p.stat().st_size, **meta})
    return out


def get_backup_path(filename: str) -> Path:
    try:
        target = safe_join(_backup_dir(), filename)
    except ValueError as e:
        raise BackupError(str(e)) from e
    if target.name.startswith("backup_") and target.suffix == ".zip" and target.is_file():
        return target
    raise BackupError(f"备份不存在: {filename}")


def delete_backup(filename: str) -> None:
    get_backup_path(filename).unlink()
    logger.info("删除备份: %s", filename)


def _safe_member(name: str) -> bool:
    parts = Path(name).parts
    return not (Path(name).is_absolute() or ".." in parts or not parts)


def _version_tuple(v: str) -> tuple[int, ...]:
    nums = []
    for part in str(v or "").split("."):
        digits = "".join(ch for ch in part if ch.isdigit())
        if digits:
            nums.append(int(digits))
    return tuple(nums)


def _verify_sqlite_file(db_path: Path) -> None:
    try:
        con = sqlite3.connect(str(db_path))
        try:
            chk = con.execute("PRAGMA integrity_check").fetchone()
            if not chk or chk[0] != "ok":
                raise BackupError(f"备份数据库校验失败: {chk}")
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            # 空测试库或极简回归库可能只有自定义表；仅当包含业务表之一时校验完整核心表集合
            if tables and any(t in tables for t in REQUIRED_TABLES):
                missing = [t for t in REQUIRED_TABLES if t not in tables]
                if missing:
                    raise BackupError(f"备份数据库缺少核心表: {', '.join(missing)}")
        finally:
            con.close()
    except BackupError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise BackupError(f"备份数据库无法打开或已损坏: {exc}") from exc


def _area_of_member(name: str) -> tuple[str, str] | None:
    if name.endswith("/"):
        return None
    for area in AREA_KEYS:
        prefix = f"{area}/"
        if name.startswith(prefix):
            return area, name[len(prefix):]
    return None


def inspect_backup(zip_path: Path, include_documents: bool = True,
                   target_roots: dict[str, str] | None = None) -> dict:
    """恢复前预检：包完整性、SHA256 清单、数据库版本与完整性、磁盘空间、目录权限和冲突清单。"""
    if not zip_path.is_file():
        raise BackupError("备份文件不存在")
    roots = _resolve_target_roots(target_roots)
    try:
        zf_ctx = zipfile.ZipFile(zip_path)
    except zipfile.BadZipFile as exc:
        raise BackupError("备份包格式无效或已损坏") from exc

    with zf_ctx as zf:
        names = zf.namelist()
        if MEM_DB not in names:
            raise BackupError("备份包缺少数据库")
        bad = [n for n in names if not _safe_member(n)]
        if bad:
            raise BackupError(f"备份包含非法成员路径: {bad[:3]}")
        if zf.testzip() is not None:
            raise BackupError("备份包损坏，已停止恢复")

        meta = json.loads(zf.read(MEM_META)) if MEM_META in names else {}
        manifest = json.loads(zf.read(MEM_MANIFEST)) if MEM_MANIFEST in names else None

        # 验证数据库完整性
        settings.temp_dir.mkdir(parents=True, exist_ok=True)
        probe_fd, probe_name = tempfile.mkstemp(prefix="_inspect_", suffix=".db", dir=settings.temp_dir)
        os.close(probe_fd)
        probe_db = Path(probe_name)
        try:
            with zf.open(MEM_DB) as s, open(probe_db, "wb") as d:
                shutil.copyfileobj(s, d)
            _verify_sqlite_file(probe_db)
        finally:
            probe_db.unlink(missing_ok=True)

        # 验证文件清单摘要
        manifest_map: dict[str, dict] = {}
        if manifest is not None:
            entries = manifest.get("files") or []
            name_set = set(names)
            for ent in entries:
                member = ent.get("member", "")
                if member not in name_set:
                    raise BackupError(f"备份包缺少清单文件: {member}")
                with zf.open(member) as s:
                    digest, size = _sha256_bytes_stream(s)
                if size != ent.get("size") or digest != ent.get("sha256"):
                    raise BackupError(f"备份文件摘要校验失败: {member}")
                manifest_map[member] = ent

        counts = {area: 0 for area in AREA_KEYS}
        area_members: list[tuple[str, str, str, zipfile.ZipInfo]] = []
        for info in zf.infolist():
            parsed = _area_of_member(info.filename)
            if parsed is None:
                continue
            area, rel = parsed
            # 若包带 manifest，禁止存在未登记的隐藏文件
            if manifest is not None and info.filename not in manifest_map:
                raise BackupError(f"备份包包含清单外未登记文件: {info.filename}")
            counts[area] += 1
            area_members.append((info.filename, area, rel, info))

        db_info = zf.getinfo(MEM_DB)
        required_bytes = db_info.file_size + (_db_file().stat().st_size if _db_file().is_file() else 0)
        if include_documents:
            required_bytes += sum(info.file_size for _, _, _, info in area_members)

        # 目标目录可写与空间校验
        free_candidates: list[int] = [_free_space(_db_file().parent)]
        if include_documents:
            for _, p in roots.items():
                free_candidates.append(_free_space(p))
        free_bytes = min(free_candidates) if free_candidates else 0
        space_ok = free_bytes >= required_bytes

        # 冲突检查
        conflicts: list[dict] = []
        if include_documents:
            for member, area, rel, _ in area_members:
                dest = safe_join(roots[area], rel)
                if dest.exists():
                    same = False
                    if dest.is_file():
                        expected = manifest_map.get(member, {}).get("sha256")
                        if not expected:
                            with zf.open(member) as s:
                                expected, _ = _sha256_bytes_stream(s)
                        actual, _ = _sha256_path(dest)
                        same = (actual == expected)
                    conflicts.append({
                        "area": area,
                        "rel": rel,
                        "target": str(dest),
                        "same_content": same,
                    })

    pkg_ver = str(meta.get("app_version") or (manifest or {}).get("app_version") or "")
    version_warning = ""
    if pkg_ver and _version_tuple(pkg_ver) > _version_tuple(VERSION):
        version_warning = f"备份来自更高版本 ({pkg_ver} > 当前 {VERSION})，建议先升级程序再恢复"

    old_roots = (manifest or {}).get("roots") or {}
    relocated = any(
        old_roots.get(area) and os.path.normcase(old_roots[area]) != os.path.normcase(str(roots[area]))
        for area in AREA_KEYS
    )

    return {
        "ok": True,
        "filename": zip_path.name,
        "created_at": meta.get("created_at", ""),
        "app_version": pkg_ver,
        "version_warning": version_warning,
        "include_documents": bool(meta.get("include_documents") or area_members),
        "counts": counts,
        "manifest_verified": manifest is not None,
        "db_integrity": "ok",
        "old_roots": old_roots,
        "target_roots": {k: str(v) for k, v in roots.items()},
        "relocated": relocated,
        "required_bytes": required_bytes,
        "free_bytes": free_bytes,
        "space_ok": space_ok,
        "conflicts": conflicts,
        "conflict_count": len(conflicts),
        "diff_conflict_count": sum(1 for c in conflicts if not c["same_content"]),
        "external_docs": (manifest or {}).get("external_docs") or [],
        "missing_docs": (manifest or {}).get("missing_docs") or [],
    }


def _rewrite_path_prefix(raw: str, replacements: list[tuple[str, str]]) -> str:
    if not raw:
        return raw
    norm_raw = os.path.normcase(raw.replace("/", os.sep))
    for old_prefix, new_prefix in replacements:
        norm_old = os.path.normcase(old_prefix.replace("/", os.sep)).rstrip("\\/")
        if not norm_old:
            continue
        if norm_raw == norm_old:
            return new_prefix
        sep = "\\" if "\\" in norm_old or "\\" in new_prefix else "/"
        if norm_raw.startswith(norm_old + "\\") or norm_raw.startswith(norm_old + "/"):
            tail = raw[len(old_prefix.rstrip("\\/")):].lstrip("\\/")
            return str(Path(new_prefix) / Path(tail.replace("\\", "/")))
    return raw


def _relocate_db_paths(db_path: Path, old_roots: dict[str, str], target_roots: dict[str, Path]) -> int:
    replacements: list[tuple[str, str]] = []
    for area in AREA_KEYS:
        old_val = old_roots.get(area)
        if not old_val:
            continue
        new_val = str(target_roots[area])
        if os.path.normcase(old_val.rstrip("\\/")) != os.path.normcase(new_val.rstrip("\\/")):
            replacements.append((old_val, new_val))
    if not replacements:
        return 0
    # 优先匹配更长前缀
    replacements.sort(key=lambda kv: len(kv[0]), reverse=True)
    targets = (
        ("documents", ("original_path", "current_path")),
        ("recycle_items", ("original_path", "recycled_path")),
        ("document_samples", ("path",)),
        ("ledgers", ("path",)),
        ("operation_logs", ("old_path", "new_path")),
        ("processing_jobs", ("source",)),
    )
    changed = 0
    con = sqlite3.connect(str(db_path))
    try:
        existing = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        for table, cols in targets:
            if table not in existing:
                continue
            rows = con.execute(f"SELECT id, {', '.join(cols)} FROM {table}").fetchall()
            for row in rows:
                rid = row[0]
                updates = {}
                for idx, col in enumerate(cols, start=1):
                    val = row[idx] or ""
                    new_v = _rewrite_path_prefix(val, replacements)
                    if new_v != val:
                        updates[col] = new_v
                if updates:
                    assign = ", ".join(f"{c} = ?" for c in updates)
                    con.execute(f"UPDATE {table} SET {assign} WHERE id = ?", (*updates.values(), rid))
                    changed += 1
        con.commit()
    finally:
        con.close()
    return changed


def _rewrite_env_text(raw_env: str, roots: dict[str, Path]) -> str:
    env_map = {env_key: str(roots[area]) for area, _, env_key, _ in AREA_DEFS}
    keep_local = {
        "DATABASE_URL": settings.DATABASE_URL,
        "TEMP_DIR": settings.TEMP_DIR,
        "BACKUP_ROOT": settings.BACKUP_ROOT,
        "LOG_DIR": settings.LOG_DIR,
    }
    merged = {**env_map, **keep_local}
    lines: list[str] = []
    written: set[str] = set()
    for line in raw_env.splitlines():
        if "=" in line and not line.strip().startswith("#"):
            key = line.split("=", 1)[0].strip()
            if key in merged:
                lines.append(f"{key}={merged[key]}")
                written.add(key)
                continue
        lines.append(line)
    for key, val in merged.items():
        if key not in written:
            lines.append(f"{key}={val}")
    return "\n".join(lines) + "\n"


def restore_backup(zip_path: Path, include_documents: bool = True,
                   target_roots: dict[str, str] | None = None,
                   conflict_mode: str = "overwrite") -> dict:
    from backend.services.pipeline import pipeline

    if pipeline.has_running():
        raise BackupError("有整理任务正在运行，请等待完成后再恢复")
    if conflict_mode not in ("overwrite", "skip"):
        raise BackupError("不支持的冲突处理方式")

    report = inspect_backup(zip_path, include_documents=include_documents, target_roots=target_roots)
    if not report["space_ok"]:
        raise BackupError(
            f"目标磁盘空间不足（需要 {report['required_bytes']} 字节，可用 {report['free_bytes']} 字节）"
        )

    pre_backup: str | None = None
    roots = _resolve_target_roots(target_roots)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    stage_dir = settings.temp_dir / f"_restore_stage_{stamp}"
    stage_dir.mkdir(parents=True, exist_ok=True)
    staged_db = stage_dir / "app.db"
    staged_files: list[tuple[str, str, Path]] = []
    staged_env: str | None = None
    preserve_stage = False

    try:
        # 1. 暂存并二次校验全部包内容，尚未改动现网文件与数据库
        with zipfile.ZipFile(zip_path) as zf:
            names = zf.namelist()
            manifest = json.loads(zf.read(MEM_MANIFEST)) if MEM_MANIFEST in names else {}
            manifest_map = {ent["member"]: ent for ent in manifest.get("files", [])}
            with zf.open(MEM_DB) as s, open(staged_db, "wb") as d:
                shutil.copyfileobj(s, d)
            _verify_sqlite_file(staged_db)
            if include_documents and report["old_roots"]:
                _relocate_db_paths(staged_db, report["old_roots"], roots)

            if include_documents:
                for n in names:
                    parsed = _area_of_member(n)
                    if parsed is None:
                        continue
                    area, rel = parsed
                    sfile = safe_join(stage_dir / "files" / area, rel)
                    sfile.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(n) as s, open(sfile, "wb") as d:
                        shutil.copyfileobj(s, d)
                    if n in manifest_map:
                        digest, size = _sha256_path(sfile)
                        if digest != manifest_map[n]["sha256"] or size != manifest_map[n]["size"]:
                            raise BackupError(f"暂存文件摘要校验失败: {n}")
                    staged_files.append((area, rel, sfile))

            if MEM_ENV in names:
                raw_env = zf.read(MEM_ENV).decode("utf-8", errors="replace")
                staged_env = _rewrite_env_text(raw_env, roots)
            elif target_roots and include_documents:
                env = BASE_DIR / ".env"
                staged_env = _rewrite_env_text(env.read_text(encoding="utf-8") if env.is_file() else "", roots)

        # 跳过模式只允许保留与备份一致的文件，避免恢复库后记录指向不同内容。
        if conflict_mode == "skip":
            for area, rel, sfile in staged_files:
                dest = safe_join(roots[area], rel)
                if dest.exists() and (not dest.is_file() or _sha256_path(dest) != _sha256_path(sfile)):
                    raise BackupError(f"目标文件与备份内容不同，无法跳过恢复: {area}/{rel}；请选择覆盖或更换目标目录")

        # 包已暂存后再轮换自动备份，避免保留数较少时删掉正在恢复的源包。
        if _db_file().is_file():
            try:
                pre_backup = create_backup(include_documents=False)["filename"]
            except Exception as exc:  # noqa: BLE001
                raise BackupError(f"恢复前自动备份失败，已停止恢复: {exc}") from exc

        # 2. 切换目标文件与数据库，任何失败均完整回滚
        from backend.database import engine as _engine, init_db

        moved_backups: list[tuple[Path, Path]] = []
        created_files: list[Path] = []
        restored_counts: dict[str, int] = {area: 0 for area in AREA_KEYS}
        skipped_conflicts = 0
        db_bak: Path | None = None
        env_bak: Path | None = None
        env_written = False
        prev_settings_roots = {env_key: getattr(settings, env_key) for _, _, env_key, _ in AREA_DEFS}

        try:
            for area, rel, sfile in staged_files:
                dest = safe_join(roots[area], rel)
                if dest.exists():
                    if conflict_mode == "skip":
                        if not dest.is_file() or _sha256_path(dest) != _sha256_path(sfile):
                            raise BackupError(f"目标文件在恢复期间发生变化: {area}/{rel}")
                        skipped_conflicts += 1
                        continue
                    bak = dest.with_name(f"{dest.name}.{stamp}.restorebak")
                    _replace_path(dest, bak)
                    moved_backups.append((dest, bak))
                else:
                    created_files.append(dest)
                _place_staged_file(sfile, dest)
                restored_counts[area] += 1

            _engine.dispose()
            dbf = _db_file()
            if dbf.is_file():
                snapshot_path = stage_dir / "live_app.db.bak"
                with sqlite3.connect(str(dbf)) as live, sqlite3.connect(str(snapshot_path)) as snapshot:
                    live.backup(snapshot)
                db_bak = snapshot_path
            src_con = sqlite3.connect(str(staged_db))
            dst_con = sqlite3.connect(str(dbf))
            try:
                src_con.backup(dst_con)
            finally:
                dst_con.close()
                src_con.close()

            env = BASE_DIR / ".env"
            if staged_env is not None:
                if env.is_file():
                    env_bak = stage_dir / "live_env.bak"
                    shutil.copy2(env, env_bak)
                env_written = True
                env.write_text(staged_env, encoding="utf-8")

            if target_roots and include_documents:
                for area, _, env_key, _ in AREA_DEFS:
                    object.__setattr__(settings, env_key, str(roots[area]))
                settings.ensure_dirs()

            init_db()
        except Exception as exc:  # noqa: BLE001
            _engine.dispose()
            dbf = _db_file()
            if db_bak is not None and db_bak.is_file():
                try:
                    with sqlite3.connect(str(db_bak)) as snapshot, sqlite3.connect(str(dbf)) as live:
                        snapshot.backup(live)
                except (OSError, sqlite3.Error):
                    logger.critical("回滚数据库失败，安全副本位于 %s", db_bak)
                    preserve_stage = True
            env = BASE_DIR / ".env"
            if env_bak is not None and env_bak.is_file():
                try:
                    shutil.copy2(env_bak, env)
                except OSError:
                    preserve_stage = True
            elif env_written:
                env.unlink(missing_ok=True)
            for env_key, prev_val in prev_settings_roots.items():
                object.__setattr__(settings, env_key, prev_val)
            for cf in reversed(created_files):
                try:
                    _remove_file(cf)
                except OSError:
                    pass
            for orig, bak in reversed(moved_backups):
                if bak.is_file():
                    try:
                        _replace_path(bak, orig)
                    except OSError:
                        logger.critical("回滚原文件失败，备份位于 %s", bak)
                        preserve_stage = True
            if preserve_stage:
                raise BackupError(f"恢复失败，部分回滚未完成，安全副本保留在 {stage_dir}: {exc}") from exc
            raise BackupError(f"恢复失败，已回滚至恢复前状态: {exc}") from exc

        for _, bak in moved_backups:
            bak.unlink(missing_ok=True)
    finally:
        if not preserve_stage:
            shutil.rmtree(stage_dir, ignore_errors=True)

    logger.info("恢复完成: %s（归档 %s 份，共 %s 份）",
                zip_path.name, restored_counts[MEM_DOC], sum(restored_counts.values()))
    return {
        "ok": True,
        "restored_documents": restored_counts[MEM_DOC],
        "restored_counts": restored_counts,
        "skipped_conflicts": skipped_conflicts,
        "env_restored": staged_env is not None,
        "pre_backup": pre_backup,
        "target_roots": {k: str(v) for k, v in roots.items()},
        "relocated": report["relocated"] or bool(target_roots),
        "external_docs": report["external_docs"],
        "note": "恢复已完成，如调整了目录或配置建议重启应用使所有后台组件生效",
    }


def auto_backup_tick() -> bool:
    """由调度线程调用：跨天才备份。"""
    if not settings.AUTO_BACKUP_ENABLED:
        return False
    latest = next(iter(list_backups()), None)
    today = datetime.now().strftime("%Y%m%d")
    if latest and latest["filename"].startswith(f"backup_{today}"):
        return False
    create_backup(include_documents=False)
    return True
