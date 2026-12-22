"""FastAPI app: Hanging Conveyor Dashboard."""
from __future__ import annotations

import logging
import os
import threading
import time
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import admin, auth, db, entry, tv, flat_line, flat_sheet, hanging_sheet, qlcl_output_api, b8_compare_push, cm_revenue, quality_dashboard

logger = logging.getLogger(__name__)

# Auto-sync sang QLCL — bật bằng QLCL_AUTO_SYNC_ENABLED=true trong .env
_AUTO_SYNC_ENABLED  = os.getenv("QLCL_AUTO_SYNC_ENABLED", "false").lower() in ("1", "true", "yes")
_AUTO_SYNC_INTERVAL = max(1, int(os.getenv("QLCL_AUTO_SYNC_INTERVAL_MINUTES", "60")))
_auto_sync_started  = False
_auto_sync_lock     = threading.Lock()

# Output sync riêng — chu kỳ ngắn hơn, chỉ push dữ liệu thay đổi
_OUTPUT_SYNC_ENABLED_RAW = os.getenv("QLCL_OUTPUT_SYNC_ENABLED", "").lower()
_OUTPUT_SYNC_ENABLED = (
    _OUTPUT_SYNC_ENABLED_RAW in ("1", "true", "yes")
    if _OUTPUT_SYNC_ENABLED_RAW
    else _AUTO_SYNC_ENABLED
)
_OUTPUT_SYNC_INTERVAL = max(30, int(os.getenv("QLCL_OUTPUT_SYNC_INTERVAL_SECONDS", "120")))
_output_sync_started = False

# SAM auto-sync từ Google Sheet
_SAM_SYNC_ENABLED = os.getenv("SAM_AUTO_SYNC_ENABLED", "false").lower() in ("1", "true", "yes")
_SAM_SYNC_INTERVAL = max(5, int(os.getenv("SAM_AUTO_SYNC_INTERVAL_MINUTES", "120")))
_sam_sync_started = False


def _auto_sync_loop() -> None:
    logger.info("QLCL auto-sync started, interval=%s minutes", _AUTO_SYNC_INTERVAL)
    while True:
        time.sleep(_AUTO_SYNC_INTERVAL * 60)
        try:
            result = admin._do_sync_to_qlcl()
            logger.info(
                "QLCL auto-sync ok — inserted=%s updated=%s skipped=%s",
                result.get("inserted", 0),
                result.get("updated", 0),
                result.get("skipped", 0),
            )
        except Exception:
            logger.exception("QLCL auto-sync failed")
        try:
            result = admin._do_sync_qc_employees_to_qlcl()
            logger.info(
                "QLCL QC employee sync ok — employees=%s plan_station_rows=%s",
                result.get("employees", 0),
                result.get("plan_station_rows", 0),
            )
        except Exception:
            logger.exception("QLCL QC employee sync failed")


def _output_sync_loop() -> None:
    logger.info("QLCL output sync started, interval=%s seconds", _OUTPUT_SYNC_INTERVAL)
    while True:
        time.sleep(_OUTPUT_SYNC_INTERVAL)
        try:
            result = admin._push_output_incremental(lookback_days=1)
            pushed = result.get("dates_pushed", 0)
            if pushed:
                logger.info(
                    "QLCL output sync — dates_checked=%s dates_pushed=%s",
                    result.get("dates_checked", 0), pushed,
                )
        except Exception:
            logger.exception("QLCL output sync failed")


def _sam_sync_loop() -> None:
    logger.info("SAM auto-sync started, interval=%s minutes", _SAM_SYNC_INTERVAL)
    while True:
        try:
            result = admin._do_sam_sync(actor="auto-sync")
            logger.info(
                "SAM auto-sync ok — inserted=%s updated=%s skipped=%s",
                result.get("inserted", 0),
                result.get("updated", 0),
                result.get("skipped", 0),
            )
        except Exception:
            logger.exception("SAM auto-sync failed")
        time.sleep(_SAM_SYNC_INTERVAL * 60)

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"
TEMPLATES_DIR = BASE_DIR / "templates"

app = FastAPI(title="Hanging Conveyor Dashboard", version="0.1.0")
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
app.include_router(auth.router)
app.include_router(admin.router)
app.include_router(tv.router)
app.include_router(entry.router)
app.include_router(flat_line.router)
app.include_router(flat_sheet.router)
app.include_router(hanging_sheet.router)
app.include_router(qlcl_output_api.router)
app.include_router(b8_compare_push.router)
app.include_router(cm_revenue.router)
app.include_router(quality_dashboard.router)


@app.on_event("startup")
def startup_auto_sync() -> None:
    global _auto_sync_started, _output_sync_started, _sam_sync_started
    flat_sheet.start_sync()
    b8_compare_push.start_sync()
    cm_revenue.start_sync()   # doanh thu CM Bravo8 mỗi sáng (TV tổng)
    if _AUTO_SYNC_ENABLED:
        with _auto_sync_lock:
            if not _auto_sync_started:
                t = threading.Thread(target=_auto_sync_loop, name="qlcl-auto-sync", daemon=True)
                t.start()
                _auto_sync_started = True
                logger.info("QLCL auto-sync thread started")
    if _OUTPUT_SYNC_ENABLED:
        with _auto_sync_lock:
            if not _output_sync_started:
                t = threading.Thread(target=_output_sync_loop, name="qlcl-output-sync", daemon=True)
                t.start()
                _output_sync_started = True
                logger.info("QLCL output sync thread started (interval=%ss)", _OUTPUT_SYNC_INTERVAL)
    if _SAM_SYNC_ENABLED:
        with _auto_sync_lock:
            if not _sam_sync_started:
                t = threading.Thread(target=_sam_sync_loop, name="sam-auto-sync", daemon=True)
                t.start()
                _sam_sync_started = True
                logger.info("SAM auto-sync thread started (interval=%sm)", _SAM_SYNC_INTERVAL)


_SLOW_TV_MS = 2000
# Ghi không ảnh hưởng số liệu đã cache (dữ liệu ghép vào response lúc đọc) → không xoá cache.
_KEEP_CACHE_PATHS = {"/tv/api/overview/issue"}


@app.middleware("http")
async def tv_timing_and_cache(request: Request, call_next):  # noqa: ANN001
    """Log request /tv/api/* > 2 s; thao tác ghi thành công -> xoá cache response TV."""
    t0 = time.perf_counter()
    response = await call_next(request)
    ms = (time.perf_counter() - t0) * 1000
    path = request.url.path
    if path.startswith("/tv/api/") and ms > _SLOW_TV_MS:
        print(f"[slow] {path}?{request.url.query} {ms:.0f}ms"
              .encode("ascii", "replace").decode(), flush=True)
    if (request.method not in ("GET", "HEAD", "OPTIONS") and response.status_code < 400
            and path not in _KEEP_CACHE_PATHS):
        tv.clear_response_cache()
    return response


@app.get("/")
def index(request: Request):
    user = auth.get_session_user(request)
    if user:
        return RedirectResponse(auth.role_home(user), status_code=303)
    return RedirectResponse("/login", status_code=303)


@app.get("/api/health")
def health():
    return db.ping()


@app.exception_handler(Exception)
async def unhandled_exc(_request, exc):  # noqa: ANN001
    return JSONResponse(status_code=500, content={"detail": str(exc)})


@app.exception_handler(HTTPException)
async def http_exc(request: Request, exc: HTTPException):
    """Redirect browser page requests to login while keeping API errors JSON."""
    accepts_html = "text/html" in request.headers.get("accept", "")
    if exc.status_code == 401 and accepts_html:
        destination = request.url.path
        if request.url.query:
            destination += "?" + request.url.query
        return RedirectResponse(
            "/login?next=" + quote(destination, safe=""), status_code=303
        )
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail},
        headers=exc.headers,
    )
