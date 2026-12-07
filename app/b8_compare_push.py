"""Đẩy sản lượng ra chuyền theo ngày × MONo sang module "Đối chiếu sản lượng" (general-dept)
để so với Bravo8. Độc lập với QLCL.

Mỗi dòng: MONo + mã hàng + tổ (gán trong app.tPlanMaster) + ngày SX + sản lượng.
Sản lượng = công thức TV-1 (bước cuối cụm 6, mọi bàn QC; fallback StRole=13).
Nếu TV-1 ra 0 mà MES vẫn có SP ra chuyền (IsOutput=1) trong ngày — vd cụm 6 cấu hình trỏ
nhầm bước — thì lấy số SP IsOutput=1. Kiểm chứng trên dữ liệu thật XN2/XN3 T11-2026.
Chỉ lấy MONo có trong tPlanMaster (MONo con/bán thành phẩm không được đẩy).

Mỗi lần đẩy gửi trọn 1 khoảng ngày; bên nhận thay thế toàn bộ dữ liệu của XN trong khoảng đó,
nên số sửa muộn trên MES (trong cửa sổ lookback) cũng được cập nhật.

.env:
    B8_COMPARE_API_URL=https://tonghop.hachibavn.com   (hoặc http://<IP>:8012 trong LAN)
    B8_COMPARE_API_KEY=<trùng HANGING_OUTPUT_API_KEY bên general-dept>
    B8_COMPARE_SYNC_ENABLED=true
    B8_COMPARE_SYNC_INTERVAL_MINUTES=30
    B8_COMPARE_LOOKBACK_DAYS=7
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.request
from datetime import date, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query

from . import auth, db, mes_scope, tv
from .admin import QLCL_USER_AGENT
from .settings import APP_UNIT

logger = logging.getLogger(__name__)

API_URL = os.getenv("B8_COMPARE_API_URL", "").strip().rstrip("/")
API_KEY = os.getenv("B8_COMPARE_API_KEY", "").strip()
SYNC_ENABLED = os.getenv("B8_COMPARE_SYNC_ENABLED", "false").lower() in ("1", "true", "yes")
SYNC_INTERVAL_MINUTES = max(5, int(os.getenv("B8_COMPARE_SYNC_INTERVAL_MINUTES", "30")))
LOOKBACK_DAYS = max(1, int(os.getenv("B8_COMPARE_LOOKBACK_DAYS", "7")))
PUSH_PATH = "/api/hanging-output/push"
CHUNK_DAYS = 7

_state_lock = threading.Lock()
_last_result: dict[str, Any] = {"status": "idle"}
_running = False


def _isoutput_qty(mono: str, the_date: date) -> int:
    """Số SP (ProInfo_guid) có IsOutput=1 trong ngày — dự phòng khi TV-1 ra 0."""
    sc = mes_scope.scope(mono)
    if not sc.qty_covers(the_date):
        return 0
    rows = db.query(
        f"""
        SELECT COUNT(DISTINCT rw.ProInfo_guid) AS Qty
        FROM {{MES_DB}}.dbo.tRecentWork rw
        WHERE {sc.mo()} = ? AND rw.ShtDate = ?
          AND rw.IsOutput = 1 AND rw.ProInfo_guid IS NOT NULL
          AND CAST(rw.BeginTime AS DATE) = rw.ShtDate
        """,
        (sc.key, the_date),
    )
    # Ngày giao nhau (tách nhu cầu mẹ): chia như sản lượng TV-1.
    return sc.alloc(the_date, int(rows[0]["Qty"] or 0) if rows else 0)


def collect_rows(date_from: date, date_to: date) -> list[dict]:
    """Sản lượng ngày × MONo cho các MONo trong tPlanMaster có hoạt động MES trong khoảng."""
    plans = db.query(
        "SELECT MONo, StyleNo, [LineNo] AS LineNoOut FROM app.tPlanMaster "
        "WHERE MONo IS NOT NULL AND LTRIM(RTRIM(MONo)) <> ''"
    )
    plan_map: dict[str, dict] = {}
    for p in plans:
        plan_map.setdefault(str(p["MONo"]).strip(), p)
    if not plan_map:
        return []
    # Kế hoạch tách: scan của MONo MSD gốc thuộc kế hoạch nào tuỳ theo ngày.
    windows = mes_scope.plan_windows()
    overlaps = mes_scope.overlap_index()

    key_col = mes_scope.scan_key_col("rw")
    active = db.query(
        f"""
        SELECT DISTINCT {key_col} AS MesKey, rw.ShtDate
        FROM {{MES_DB}}.dbo.tRecentWork rw
        WHERE rw.ShtDate BETWEEN ? AND ?
        """,
        (date_from, date_to),
    )
    pairs: dict[str, list[date]] = {}
    for r in active:
        d = r["ShtDate"]
        if isinstance(d, datetime):
            d = d.date()
        # Ngày giao nhau: cả kế hoạch mới lẫn cũ đều có dòng (sản lượng chia trong _output_kcs).
        for mono, _qty in mes_scope.split_qty(windows, overlaps, mes_scope.norm_key(r["MesKey"]), d, 0):
            if mono in plan_map:
                pairs.setdefault(mono, []).append(d)

    rows: list[dict] = []
    for mono, days in pairs.items():
        qc_filter = tv._tv1_qc_filter(mono)
        plan = plan_map[mono]
        for d in sorted(set(days)):
            kcs = (tv._output_kcs(mono, d, d, qc_filter) if qc_filter[0] is not None
                   else {"Qty": 0, "Def": 0})
            qty = int(kcs["Qty"]) or _isoutput_qty(mono, d)
            if not qty and not kcs["Def"]:
                continue
            rows.append({
                "mono": mono,
                "style_no": str(plan.get("StyleNo") or "").strip(),
                "line_no": plan.get("LineNoOut"),
                "ngay_sx": d.isoformat(),
                "qty": qty,
                "defective_qty": int(kcs["Def"]),
            })
    return rows


def _post(payload: dict) -> dict:
    if not API_URL:
        raise RuntimeError("Chưa cấu hình B8_COMPARE_API_URL")
    req = urllib.request.Request(
        f"{API_URL}{PUSH_PATH}", data=json.dumps(payload).encode(), method="POST",
    )
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "application/json")
    # Cloudflare chặn User-Agent mặc định "Python-urllib" (lỗi 403/1010) — dùng chung UA trình duyệt với QLCL
    req.add_header("User-Agent", QLCL_USER_AGENT)
    if API_KEY:
        req.add_header("X-API-Key", API_KEY)
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read())


def push_range(date_from: date, date_to: date) -> dict:
    """Đẩy theo từng cửa sổ CHUNK_DAYS ngày. Trả về tổng kết."""
    pushed_rows = 0
    errors: list[str] = []
    chunks = 0
    cur = date_from
    while cur <= date_to:
        end = min(date_to, cur + timedelta(days=CHUNK_DAYS - 1))
        try:
            rows = collect_rows(cur, end)
            _post({"don_vi": APP_UNIT, "date_from": cur.isoformat(), "date_to": end.isoformat(), "rows": rows})
            pushed_rows += len(rows)
            chunks += 1
        except Exception as exc:  # tiếp tục cửa sổ sau, báo lỗi tổng
            errors.append(f"{cur}..{end}: {exc}")
            logger.warning("B8 compare push failed %s..%s: %s", cur, end, exc)
        cur = end + timedelta(days=1)
    return {
        "status": "ok" if not errors else "partial" if chunks else "error",
        "don_vi": APP_UNIT, "date_from": date_from.isoformat(), "date_to": date_to.isoformat(),
        "rows": pushed_rows, "chunks": chunks, "errors": errors,
        "finished_at": datetime.now().isoformat(timespec="seconds"),
    }


def push_recent() -> dict:
    today = date.today()
    return push_range(today - timedelta(days=LOOKBACK_DAYS - 1), today)


def _run_tracked(fn, *args) -> None:
    global _running, _last_result
    try:
        result = fn(*args)
    except Exception as exc:
        logger.exception("B8 compare push crashed")
        result = {"status": "error", "errors": [str(exc)]}
    with _state_lock:
        _last_result = result
        _running = False


def _sync_loop() -> None:
    global _running
    logger.info("B8 compare sync started (every %s min, lookback %s days)", SYNC_INTERVAL_MINUTES, LOOKBACK_DAYS)
    while True:
        with _state_lock:
            busy = _running
            if not busy:
                _running = True
        if not busy:
            _run_tracked(push_recent)
        time.sleep(SYNC_INTERVAL_MINUTES * 60)


_loop_started = False


def start_sync() -> None:
    global _loop_started
    if not SYNC_ENABLED or _loop_started:
        return
    _loop_started = True
    threading.Thread(target=_sync_loop, name="b8-compare-sync", daemon=True).start()


router = APIRouter(
    prefix="/admin/api/b8-compare",
    tags=["b8-compare"],
    dependencies=[Depends(auth.require_admin)],
)


@router.post("/push")
def api_push(
    date_from: date | None = Query(None),
    date_to: date | None = Query(None),
):
    """Đẩy thủ công / backfill. Không truyền ngày = LOOKBACK_DAYS ngày gần nhất. Chạy nền."""
    global _running
    if not API_URL:
        raise HTTPException(status_code=400, detail="Chưa cấu hình B8_COMPARE_API_URL")
    if date_to is None:
        date_to = date.today()
    if date_from is None:
        date_from = date_to - timedelta(days=LOOKBACK_DAYS - 1)
    if date_from > date_to:
        raise HTTPException(status_code=422, detail="date_from phải trước date_to")
    with _state_lock:
        if _running:
            raise HTTPException(status_code=409, detail="Đang có lượt đẩy chạy")
        _running = True
    threading.Thread(target=_run_tracked, args=(push_range, date_from, date_to), daemon=True).start()
    return {"status": "started", "date_from": date_from.isoformat(), "date_to": date_to.isoformat()}


@router.get("/status")
def api_status():
    with _state_lock:
        return {"running": _running, "enabled": SYNC_ENABLED, "api_url": API_URL or None,
                "lookback_days": LOOKBACK_DAYS, "last": _last_result}
