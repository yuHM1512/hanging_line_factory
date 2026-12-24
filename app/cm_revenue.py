"""Doanh thu CM (USD, Bravo8 `cm_daily.doanh_thu_cm`) cho TV tổng — lấy từ general-dept.

Nguồn: GET {B8_COMPARE_API_URL}/api/hanging-output/cm-daily?don_vi=<APP_UNIT>[&date=YYYY-MM-DD]
(header X-API-Key = B8_COMPARE_API_KEY). Không truyền date → ngày mới nhất Bravo8 đã có số.

- **Tự lấy mỗi sáng** (mặc định 9h, `CM_SYNC_HOUR`): lấy ngày gần nhất + `CM_SYNC_LOOKBACK_DAYS` ngày trước
  đó (bắt số Bravo sửa muộn), lưu `app.tDailyCmRevenue` (migration 029). Bravo chưa có số của hôm qua →
  thử lại mỗi 30 phút tới 17h.
- **TV tổng đọc DB trước**; ngày chưa có trong DB thì gọi API trực tiếp (cache 10 phút) và lưu lại.

Bravo8 ghi CM theo cụm tổ ("2/2,8/2" = tổ 2+8) × mã hàng, thường nhập trễ 1 ngày.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException

from . import auth, db
from .settings import APP_UNIT

logger = logging.getLogger(__name__)

CM_PATH = "/api/hanging-output/cm-daily"
TIMEOUT_SEC = 5                 # TV không chờ lâu
_TTL_OK_SEC = 600               # gọi trực tiếp có số: 10 phút
_TTL_FAIL_SEC = 60              # lỗi/chưa cấu hình: thử lại sau 1 phút

SYNC_HOUR = int(os.getenv("CM_SYNC_HOUR", "9"))
SYNC_LOOKBACK_DAYS = max(0, int(os.getenv("CM_SYNC_LOOKBACK_DAYS", "3")))
SYNC_RETRY_MINUTES = 30
SYNC_GIVE_UP_HOUR = 17

_cache: dict[date, tuple[float, Optional[dict]]] = {}
_lock = threading.Lock()


def _config() -> tuple[str, str]:
    return (os.getenv("B8_COMPARE_API_URL", "").strip().rstrip("/"),
            os.getenv("B8_COMPARE_API_KEY", "").strip())


def configured() -> bool:
    url, key = _config()
    return bool(url and key)


def _fetch(the_date: Optional[date], *, raise_errors: bool = False) -> Optional[dict]:
    url, key = _config()
    if not url or not key:
        return None
    params = {"don_vi": APP_UNIT}
    if the_date is not None:
        params["date"] = the_date.isoformat()
    req = urllib.request.Request(f"{url}{CM_PATH}?{urllib.parse.urlencode(params)}",
                                 headers={"X-API-Key": key, "Accept": "application/json",
                                          "User-Agent": "hanging-line-tv"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_SEC) as res:
            return json.loads(res.read().decode("utf-8"))
    except Exception as exc:   # mạng/API lỗi → TV hiện "chưa kết nối", không làm hỏng trang
        if raise_errors:
            raise
        logger.warning("CM daily %s: %s", the_date, exc)
        return None


# ---------------------------------------------------------------------------
# Lưu / đọc app.tDailyCmRevenue
# ---------------------------------------------------------------------------
def save(payload: dict) -> int:
    """Thay toàn bộ dòng của ngày `payload["date"]` (1 transaction). Ngày không có dòng → không đụng DB."""
    day = payload.get("date")
    rows = payload.get("rows") or []
    if not day or not rows:
        return 0
    values, params = [], []
    for r in rows:
        values.append("(?, ?, ?, ?, ?, ?, ?)")
        params += [day, (r.get("to") or "")[:50],
                   ",".join(str(t) for t in r.get("tokens") or [])[:50],
                   (r.get("ma_hang") or "")[:100] or None, (r.get("ma_hang_rut_gon") or "")[:50] or None,
                   r.get("cm_usd"), r.get("san_luong")]
    db.execute(
        "SET XACT_ABORT ON; BEGIN TRAN; "
        "DELETE FROM app.tDailyCmRevenue WHERE ShtDate = ?; "
        "INSERT INTO app.tDailyCmRevenue (ShtDate, ToRaw, Tokens, MaHang, MaHangRutGon, CmUsd, SanLuong) "
        f"VALUES {', '.join(values)}; COMMIT;",
        [day, *params],
    )
    return len(rows)


def stored(the_date: date) -> Optional[dict]:
    """Số đã lưu của ngày (cùng dạng response API) hoặc None nếu chưa có / DB chưa migration 029."""
    try:
        rows = db.query(
            "SELECT ToRaw, Tokens, MaHang, MaHangRutGon, CmUsd, SanLuong, "
            "(SELECT CONVERT(varchar(10), MAX(ShtDate), 120) FROM app.tDailyCmRevenue) AS Latest "
            "FROM app.tDailyCmRevenue WHERE ShtDate = ?", (the_date,))
    except Exception:
        return None
    if not rows:
        return None
    out = [{"to": r["ToRaw"], "tokens": [t for t in (r["Tokens"] or "").split(",") if t],
            "ma_hang": r["MaHang"], "ma_hang_rut_gon": r["MaHangRutGon"],
            "cm_usd": float(r["CmUsd"]) if r["CmUsd"] is not None else None,
            "san_luong": float(r["SanLuong"]) if r["SanLuong"] is not None else None} for r in rows]
    return {"date": the_date.isoformat(), "latest_date": rows[0]["Latest"], "source": "db",
            "total_cm_usd": round(sum(r["cm_usd"] or 0 for r in out), 3), "rows": out}


def cm_daily(the_date: date) -> Optional[dict]:
    """{"total_cm_usd", "latest_date", "rows": [{tokens, ma_hang_rut_gon, cm_usd, ...}]} hoặc None."""
    hit_db = stored(the_date)
    if hit_db is not None:
        return hit_db
    now = time.monotonic()
    hit = _cache.get(the_date)
    if hit:
        ttl = _TTL_OK_SEC if hit[1] is not None else _TTL_FAIL_SEC
        if now - hit[0] < ttl:
            return hit[1]
    data = _fetch(the_date)
    if data and data.get("rows"):
        try:
            save(data)
        except Exception as exc:   # DB chưa migration 029: vẫn hiện số, chỉ không lưu
            logger.warning("CM save %s: %s", the_date, exc)
    with _lock:
        if len(_cache) > 60:
            _cache.clear()
        _cache[the_date] = (now, data)
    return data


# ---------------------------------------------------------------------------
# Tự lấy mỗi sáng
# ---------------------------------------------------------------------------
_state_lock = threading.Lock()
_last_result: dict[str, Any] = {"status": "idle"}
_running = False


def sync_now() -> dict:
    """Lấy ngày mới nhất Bravo có số + SYNC_LOOKBACK_DAYS ngày trước đó, lưu DB."""
    latest = _fetch(None, raise_errors=True)
    if not latest or not latest.get("date"):
        return {"status": "empty", "latest_date": None, "saved": {}}
    saved = {latest["date"]: save(latest)}
    latest_day = date.fromisoformat(latest["date"])
    for i in range(1, SYNC_LOOKBACK_DAYS + 1):
        d = latest_day - timedelta(days=i)
        data = _fetch(d, raise_errors=True)
        if data and data.get("rows"):
            saved[d.isoformat()] = save(data)
    with _lock:
        _cache.clear()
        _price_cache.clear()
    return {"status": "ok", "latest_date": latest["date"], "saved": saved}


def _run_tracked() -> dict:
    global _last_result, _running
    started = datetime.now()
    try:
        result = sync_now()
    except Exception as exc:
        logger.warning("CM sync lỗi: %s", exc)
        result = {"status": "error", "error": str(exc)}
    result.update(started_at=started.isoformat(timespec="seconds"),
                  finished_at=datetime.now().isoformat(timespec="seconds"))
    with _state_lock:
        _last_result = result
        _running = False
    return result


def _sync_loop() -> None:
    """Mỗi ngày từ SYNC_HOUR: lấy 1 lần; Bravo chưa có số hôm qua → thử lại mỗi 30 phút tới 17h."""
    global _running
    logger.info("CM revenue sync started (daily %02d:00, lookback %s days)", SYNC_HOUR, SYNC_LOOKBACK_DAYS)
    done_day: Optional[date] = None
    next_try = 0.0
    while True:
        now = datetime.now()
        today = now.date()
        if done_day != today and now.hour >= SYNC_HOUR and time.monotonic() >= next_try:
            with _state_lock:
                busy = _running
                if not busy:
                    _running = True
            if not busy:
                res = _run_tracked()
                fresh = res.get("latest_date") and res["latest_date"] >= (today - timedelta(days=1)).isoformat()
                if fresh or now.hour >= SYNC_GIVE_UP_HOUR:
                    done_day = today
                else:
                    next_try = time.monotonic() + SYNC_RETRY_MINUTES * 60
        time.sleep(60)


_loop_started = False


def start_sync() -> None:
    global _loop_started
    if _loop_started or not configured() or os.getenv("CM_SYNC_ENABLED", "true").lower() in ("0", "false", "no"):
        return
    _loop_started = True
    threading.Thread(target=_sync_loop, name="cm-revenue-sync", daemon=True).start()


router = APIRouter(prefix="/admin/api/cm-revenue", tags=["cm-revenue"],
                   dependencies=[Depends(auth.require_admin)])


@router.post("/sync")
def api_sync():
    """Lấy doanh thu CM ngay (không chờ 9h). Chạy đồng bộ — vài request nhỏ."""
    global _running
    if not configured():
        raise HTTPException(status_code=400, detail="Chưa cấu hình B8_COMPARE_API_URL / B8_COMPARE_API_KEY")
    with _state_lock:
        if _running:
            raise HTTPException(status_code=409, detail="Đang có lượt lấy doanh thu chạy")
        _running = True
    return _run_tracked()


@router.get("/status")
def api_status():
    with _state_lock:
        return {"configured": configured(), "loop": _loop_started, "sync_hour": SYNC_HOUR,
                "lookback_days": SYNC_LOOKBACK_DAYS, "running": _running, "last": _last_result}


# ---------------------------------------------------------------------------
# Ghép vào TV tổng
# ---------------------------------------------------------------------------
def _style_key(*values: Any) -> str:
    return " ".join(re.sub(r"\s+", "", str(v or "")).upper() for v in values)


PRICE_LOOKBACK_DAYS = 14
_price_cache: dict[date, tuple[float, list[dict]]] = {}


def prior_prices(the_date: date) -> list[dict]:
    """Đơn giá CM (USD/SP = CmUsd / SanLuong) các ngày trước `the_date` (≤ PRICE_LOOKBACK_DAYS), mới nhất trước."""
    now = time.monotonic()
    hit = _price_cache.get(the_date)
    if hit and now - hit[0] < _TTL_OK_SEC:
        return hit[1]
    try:
        rows = db.query(
            "SELECT CONVERT(varchar(10), ShtDate, 120) AS D, Tokens, MaHangRutGon, "
            "SUM(CmUsd) AS Cm, SUM(SanLuong) AS Sl FROM app.tDailyCmRevenue "
            "WHERE ShtDate < ? AND ShtDate >= ? AND SanLuong > 0 "
            "GROUP BY ShtDate, Tokens, MaHangRutGon ORDER BY ShtDate DESC",
            (the_date, the_date - timedelta(days=PRICE_LOOKBACK_DAYS)))
    except Exception:
        rows = []
    out = [{"date": r["D"], "tokens": [t for t in (r["Tokens"] or "").split(",") if t],
            "style": str(r["MaHangRutGon"] or "").strip().upper(),
            "price": float(r["Cm"] or 0) / float(r["Sl"])} for r in rows if r["Sl"]]
    with _lock:
        if len(_price_cache) > 60:
            _price_cache.clear()
        _price_cache[the_date] = (now, out)
    return out


def _estimate(rows: list[dict], summary: dict, the_date: date) -> bool:
    """Bravo chưa có số ngày này → CM ước tính = SL ra chuyền × đơn giá ngày gần nhất cùng tổ + mã hàng.

    Tổ đổi sang mã mới (chưa có giá trước đó) → để trống (CmNewStyle). Mỗi cụm × mã chỉ gán 1 dòng TV
    (tổ nhỏ nhất) như khi ghép số thật. Trả False nếu không có đơn giá nào để ước tính.
    """
    prices = prior_prices(the_date)
    if not prices:
        return False
    used: set[tuple] = set()
    total, dates = 0.0, set()
    for r in sorted(rows, key=lambda r: (r.get("To") is None, r.get("To") or 0)):
        if r.get("Error") or r.get("To") is None:
            continue
        key = _style_key(r.get("MaHang"), r.get("NhuCau"), r.get("MONo"))
        p = next((p for p in prices if str(r["To"]) in p["tokens"] and p["style"] and p["style"] in key), None)
        if p is None:
            r["CmNewStyle"] = True
            continue
        ident = (tuple(p["tokens"]), p["style"])
        if ident in used:
            continue
        used.add(ident)
        r["CmEstimated"] = True
        r["CmPriceDate"] = p["date"]
        r["CmPrice"] = round(p["price"], 3)
        if len(p["tokens"]) > 1:
            r["CmGroup"] = "+".join(p["tokens"])
        if r.get("Actual"):
            r["CmUsd"] = round(p["price"] * r["Actual"], 2)
            total += r["CmUsd"]
        dates.add(p["date"])
    summary["CmActual"] = round(total, 2)
    summary["CmStatus"] = "estimate"
    summary["CmPriceDate"] = max(dates) if dates else None
    return True


def attach(data: dict, the_date: date) -> dict:
    """Ghép CM vào từng dòng TV tổng (theo tổ ∈ cụm + mã hàng) và tổng xưởng.

    1 dòng Bravo (cụm × mã hàng) chỉ gán cho 1 dòng TV (tổ nhỏ nhất khớp) để không cộng trùng;
    cụm nhiều tổ ghi chú "Cụm 2+8". Tổng xưởng = tổng Bravo (kể cả dòng không ghép được).
    Bravo chưa nhập ngày này → ước tính theo đơn giá ngày trước (`_estimate`).
    """
    cm = cm_daily(the_date)
    rows = data["rows"]
    for r in rows:
        r["CmUsd"] = None
        r["CmGroup"] = None
        r["CmEstimated"] = False
        r["CmNewStyle"] = False
        r["CmPriceDate"] = None
        r["CmPrice"] = None
    summary = data["summary"]
    summary["CmActual"] = None
    summary["CmLatest"] = cm.get("latest_date") if cm else None
    summary["CmUnmatched"] = 0
    summary["CmPriceDate"] = None
    if not (cm and cm.get("rows")):
        if not _estimate(rows, summary, the_date):
            summary["CmStatus"] = "unavailable" if cm is None else "empty"   # empty: Bravo chưa nhập ngày này
        return data
    summary["CmActual"] = cm.get("total_cm_usd")
    summary["CmStatus"] = "ok"

    ordered = sorted(rows, key=lambda r: (r.get("To") is None, r.get("To") or 0))
    for b in cm.get("rows") or []:
        tokens = [str(t) for t in b.get("tokens") or []]
        style = str(b.get("ma_hang_rut_gon") or "").strip().upper()
        target = None
        for r in ordered:
            if str(r.get("To")) not in tokens or r.get("Error"):
                continue
            if style and style not in _style_key(r.get("MaHang"), r.get("NhuCau"), r.get("MONo")):
                continue
            target = r
            break
        if target is None:
            summary["CmUnmatched"] += 1
            continue
        target["CmUsd"] = round((target["CmUsd"] or 0) + float(b.get("cm_usd") or 0), 2)
        if len(tokens) > 1:
            target["CmGroup"] = "+".join(tokens)
    return data
