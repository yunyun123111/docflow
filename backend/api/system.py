"""系统状态：健康检查、运行形态信息、配置自检、一键修复、后台组件状态。

桌面版（DocFlow.exe）与源码版共用同一套接口，前端顶栏据此显示
「运行形态 / 自检徽标 / 后台组件」，设置页据此做配置状态自检面板。
"""
from __future__ import annotations

import os
import platform
import shutil
import time
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from backend.config import runtime_info, settings
from backend.database import get_db
from backend.schemas import UpdateIgnoreRequest
from backend.services import brand, brand_guard, email_ingest, selfcheck, updater, watcher
from backend.services.pipeline import pipeline

router = APIRouter(prefix="/api/system", tags=["system"])
_STARTED = time.time()


@router.get("/health")
def health():
    return {"ok": True, "app": settings.APP_NAME, "host": settings.HOST,
            "password_required": bool(settings.ACCESS_PASSWORD),
            "ai_enabled": settings.AI_ENABLED, "ocr_enabled": settings.OCR_ENABLED,
            "watching": pipeline.has_running()}


@router.get("/info")
def info(request: Request):
    """运行形态与位置：桌面版 exe / 源码、数据目录、资源目录、监听地址。"""
    ri = runtime_info()
    ri.update({
        "started_at": datetime.fromtimestamp(_STARTED).isoformat(timespec="seconds"),
        "uptime_seconds": int(time.time() - _STARTED),
        "base_url": str(request.base_url).rstrip("/"),
        "host": settings.HOST,
        "desktop_shell": os.environ.get("DOCFLOW_DESKTOP") == "1",
        "os": f"{platform.system()} {platform.release()}",
        "data_free_mb": int(shutil.disk_usage(str(settings.document_root)).free / 2**20),
    })
    return ri


@router.get("/brand")
def brand_info():
    """品牌与授权信息：产品名、作者、许可证、安装指纹（供「关于与授权」页使用）。

    只返回授权相关的公开信息，不含配置密钥、路径与任何文档数据。
    """
    return brand.brand_info()


@router.get("/integrity")
def integrity():
    """授权自校验报告：署名封印是否完好、随包文件署名是否一致、版本是否过时。

    这些检查只在授权层面动，不读任何文档内容与密钥；被改名换皮后本接口是唯一放行入口。
    """
    rep = brand_guard.report()
    return {**rep, "block_message": brand_guard.block_message() if rep["blocked"] else {}}


@router.get("/license")
def license_text():
    """许可证原文：直接回读随包的 LICENSE / LICENSE.zh.txt。

    前端不另存副本，避免界面文本与真实许可证文件不同步。
    """
    return brand.license_texts()


@router.get("/selfcheck")
def selfcheck_all(quick: bool = False):
    """配置状态自检：运行形态/目录/磁盘/数据库/FTS/缓存/队列/OCR/AI/监控/邮箱/安全/备份。"""
    return selfcheck.run_checks(quick=quick)


@router.get("/status")
def status():
    """轻量自检（结果缓存 60 秒），供顶栏徽标高频轮询。"""
    return selfcheck.quick_status()


@router.post("/repair/{action}")
def repair(action: str):
    if action not in selfcheck.FIXES:
        raise HTTPException(400, f"仅支持: {', '.join(selfcheck.FIXES)}")
    return selfcheck.repair(action)


@router.get("/components")
def components(db: Session = Depends(get_db)):
    from backend.services.reconciliation import _status as recon_status

    from backend.models import ProcessingJob

    job = (db.query(ProcessingJob).filter(ProcessingJob.status.in_(("queued", "running", "paused")))
           .order_by(ProcessingJob.id.desc()).first())
    return {
        "watcher": watcher.get_status(),
        "email": email_ingest.get_status(),
        "recon": recon_status,
        "pipeline_running": pipeline.has_running(),
        "keep_original_files": settings.KEEP_ORIGINAL_FILES,
        "active_job": ({"id": job.id, "kind": job.kind, "processed": job.processed,
                        "total": job.total, "failed": job.failed, "message": (job.message or "")[:120]}
                       if job else None),
    }


@router.get("/update")
def update_status():
    """读取最近一次版本更新检测状态（不主动联网）。"""
    return updater.get_status()


@router.post("/update/check")
def update_check(force: bool = True):
    """检查新版本；force=false 时遵循自动检测开关与 6 小时缓存。"""
    return updater.check_for_updates(force=force)


@router.post("/update/ignore")
def update_ignore(req: UpdateIgnoreRequest):
    """忽略或取消忽略指定版本的更新提醒。"""
    return updater.set_ignored_version(req.version)


@router.post("/update/start")
def update_start():
    """开始应用内更新（仅 Windows 打包桌面版；源码模式返回 supported=false）。"""
    return updater.start_update()


@router.get("/update/progress")
def update_progress():
    """读取应用内更新进度状态机（不发起网络请求）。"""
    return updater.update_progress()
