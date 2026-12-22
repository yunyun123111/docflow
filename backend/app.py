"""FastAPI 应用组装。

安全要点（相对旧版的三处修复）：
1. 前端用 StaticFiles(html=True) 托管，删除自拼路径的 SPA 兜底 → 无目录穿越；
2. 鉴权依赖挂到全部 /api 路由（auth 除外），非 /api 路径返回正确 404；
3. zip 恢复成员路径守卫（见 backup 服务）。
"""
from __future__ import annotations

import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from backend.config import VERSION, settings
from backend.database import init_db
from backend.services import brand, brand_guard, maintenance
from backend.security import require_access
from backend.utils.logger import get_logger, setup_logging

logger = get_logger("app")

from backend.config import frontend_dist as _frontend_dist

FRONTEND_DIST = _frontend_dist()


def _maintenance_loop() -> None:
    """每日维护：过期回收项清理 + 自动备份。"""
    from backend.database import SessionLocal

    stop = threading.Event()
    _maintenance_loop.stop = stop  # type: ignore[attr-defined]
    last_day = None
    while not stop.is_set():
        try:
            day = time.strftime("%Y-%m-%d")
            if day != last_day:
                with maintenance.access(), SessionLocal() as db:
                    from backend.services import backup, recycle
                    from backend.services.database_maintenance import prune_operation_logs

                    recycle.purge_expired(db)
                    removed_logs = prune_operation_logs(db)
                    if removed_logs:
                        logger.info("按 180 天保留策略清理 %s 条非撤销/非质量流水", removed_logs)
                    backup.auto_backup_tick()
                    last_day = day
        except maintenance.Busy:
            stop.wait(10)
            continue
        except Exception:  # noqa: BLE001
            logger.exception("维护任务异常")
        stop.wait(3600)


@asynccontextmanager
async def lifespan(app: FastAPI):
    setup_logging(settings.log_dir, settings.LOG_LEVEL)
    logger.info("=== %s 启动 (host=%s) ===", settings.APP_NAME, settings.HOST)
    init_db()
    from backend.services import email_ingest, reconciliation, watcher
    from backend.services.pipeline import pipeline

    pipeline.start_workers()
    watcher.sync_from_settings()
    email_ingest.sync_from_settings()
    reconciliation.sync_scheduler()
    maint = threading.Thread(target=_maintenance_loop, name="maintenance", daemon=True)
    maint.start()
    yield
    stop = getattr(_maintenance_loop, "stop", None)
    if stop:
        stop.set()
    watcher.stop()
    email_ingest.stop()
    pipeline.stop_workers(timeout=20)
    logger.info("=== %s 退出 ===", settings.APP_NAME)


app = FastAPI(
    title="DocFlow API",
    # Swagger /docs 也带署名与许可：直接 clone 仓库跑起来也删不掉版权信息
    description=(
        f"{brand.APP_SUBTITLE} · {brand.COPYRIGHT_LINE} · "
        f"{brand.LICENSE_NAME}（禁止商用，转卖须取得作者授权）"
    ),
    version=VERSION,
    lifespan=lifespan,
    contact={"name": brand.AUTHOR, "url": brand.REPO_URL},
    license_info={"name": brand.LICENSE_NAME, "url": brand.LICENSE_URL},
)

_auth = [Depends(require_access)]

# 启动即校验署名封印。被改名换皮的包不会静默崩溃（随机 traceback 只会让正版
# 用户以为程序坏了），而是在每个入口上给出「这份包被动过，官方是免费的」说明。
brand_guard.ensure_enforced()
# 校验失败时唯一还放行的接口：界面要靠它渲染自检详情
_INTEGRITY_PATH = "/api/system/integrity"

_BLOCK_HTML = """<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title}</title><style>
body{{margin:0;padding:40px 20px;background:#0f172a;color:#e2e8f0;
font:15px/1.9 "Microsoft YaHei",system-ui,sans-serif}}
.wrap{{max-width:680px;margin:0 auto;background:#111827;border:1px solid #334155;
border-radius:14px;padding:28px 30px}}
h1{{font-size:20px;margin:0 0 6px;color:#f87171}}
.det{{color:#94a3b8;font-size:13px;margin:0 0 18px;word-break:break-all}}
p{{margin:0 0 14px}}a{{color:#22d3ee;word-break:break-all}}
ul{{margin:0;padding-left:20px}}li{{margin:4px 0}}
.tip{{font-size:13px;color:#94a3b8;border-top:1px solid #1f2937;padding-top:14px}}
</style></head><body><div class="wrap"><h1>{title}</h1>
<p class="det">{detail}</p><p>{message}</p><ul>{links}</ul>
<p class="tip">{hint}</p></div></body></html>"""


def _block_page(msg: dict) -> str:
    import html

    lines = msg.get("official_lines") or []
    links = "".join(
        f'<li>{html.escape(x["label"])}：<a href="{html.escape(x["url"])}" '
        f'target="_blank" rel="noreferrer">{html.escape(x["url"])}</a></li>'
        for x in lines
    ) or "<li>项目地址见安装包内《使用说明.txt》</li>"
    return _BLOCK_HTML.format(
        title=html.escape(msg.get("title", "")),
        detail=html.escape(msg.get("detail", "")),
        message=html.escape(msg.get("message", "")),
        links=links,
        hint=html.escape(msg.get("hint", "")),
    )


@app.middleware("http")
async def _brand_guard_middleware(request, call_next):
    """署名封印校验失败：API 返回 403 说明，页面直接返回自包含的提示页。

    提示页不依赖前端产物——换皮者删掉 dist 也拦不住这段说明被看到。
    """
    is_blocked, _ = brand_guard.blocked()
    if not is_blocked or request.url.path.startswith(_INTEGRITY_PATH):
        return await call_next(request)
    msg = brand_guard.block_message()
    headers = {"Cache-Control": "no-store"}
    if request.url.path.startswith("/api/"):
        return JSONResponse(status_code=403, content=msg, headers=headers)
    return HTMLResponse(_block_page(msg), status_code=403, headers=headers)


@app.middleware("http")
async def _coordinate_data(request, call_next):
    path = request.url.path
    if not path.startswith("/api/"):
        return await call_next(request)
    exclusive = (
        path.startswith(("/api/backup/restore", "/api/backup/create", "/api/organize/confirm",
                         "/api/duplicates/primary", "/api/organize/undo",
                         "/api/duplicates/undo/",
                         "/api/processing/dry-run/confirm"))
        or (path.startswith("/api/processing/jobs/") and path.endswith("/undo"))
        or (path.startswith("/api/logs/") and path.endswith("/undo"))
        or path == "/api/system/repair/vacuum"
    )
    # 获取许可可能等待（默认最多 8 秒），放到线程池里做，避免阻塞事件循环
    from starlette.concurrency import run_in_threadpool

    try:
        token = await run_in_threadpool(maintenance.acquire, exclusive, None)
    except maintenance.Busy as exc:
        return JSONResponse({"detail": str(exc)}, status_code=409)
    try:
        if exclusive:
            from backend.services.pipeline import pipeline
            if path != "/api/system/repair/vacuum" and pipeline.has_running():
                raise maintenance.Busy("请等待整理任务完成后再操作")
        return await call_next(request)
    except maintenance.Busy as exc:
        return JSONResponse({"detail": str(exc)}, status_code=409)
    finally:
        maintenance.release(token, exclusive)


def _include(router):
    if router.prefix == "/api/auth":
        app.include_router(router)
    else:
        app.include_router(router, dependencies=_auth)


from backend.api import (  # noqa: E402
    auth, backup, bundles, catalog, dashboard, documents, duplicates, logs, memory, preview, processing,
    reconciliation, recycle, review, rules, settings as settings_api, smart_search, system, workspace,
)

for mod in (auth, system, documents, duplicates, preview, processing, review, catalog, rules, memory,
            recycle, backup, bundles, reconciliation, smart_search, settings_api, dashboard, logs, workspace):
    _include(mod.router)


@app.exception_handler(404)
async def _not_found(request, exc):
    if request.url.path.startswith("/api/"):
        return JSONResponse(status_code=404, content={"detail": f"接口不存在: {request.url.path}"})
    return JSONResponse(status_code=404, content={"detail": "页面不存在"})


@app.get("/{full_path:path}", include_in_schema=False)
def _serve_spa(full_path: str):
    """安全托管前端：路径必须解析到 dist 内（safe_join），否则只回 index.html。

    旧版在这里手写拼接路径导致 %2F 编码目录穿越；新版以守卫为默认。
    """
    from fastapi import HTTPException

    from backend.utils.fs import safe_join

    if full_path.startswith("api/"):
        raise HTTPException(404, "接口不存在")
    if not FRONTEND_DIST.exists():
        from fastapi.responses import JSONResponse as _J

        return _J({"detail": "前端未构建：cd frontend && npm install && npm run build，或开发模式访问 5173"},
                  status_code=404)
    if full_path:
        try:
            candidate = safe_join(FRONTEND_DIST, full_path)
        except ValueError:
            raise HTTPException(400, "非法路径") from None
        if candidate.is_file():
            from fastapi.responses import FileResponse

            headers = {"Cache-Control": "no-cache"}
            return FileResponse(str(candidate), headers=headers)
    from fastapi.responses import FileResponse

    return FileResponse(str(FRONTEND_DIST / "index.html"), headers={"Cache-Control": "no-cache"})
