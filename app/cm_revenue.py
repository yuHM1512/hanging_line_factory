"""Doanh thu CM (USD, Bravo8 `cm_daily.doanh_thu_cm`) cho TV tổng — đọc qua API general-dept.

Dùng lại đường nối "Đối chiếu sản lượng" (`B8_COMPARE_API_URL` + `B8_COMPARE_API_KEY`), không kết nối
thẳng Postgres. API: GET {URL}/api/hanging-output/cm-daily?don_vi=<APP_UNIT>&date=YYYY-MM-DD.

Bravo8 ghi CM theo cụm tổ ("2/2,8/2" = tổ 2+8) × mã hàng, thường nhập trễ 1 ngày → hôm nay hay chưa có số.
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
from datetime import date
from typing import Any, Optional

from .settings import APP_UNIT

logger = logging.getLogger(__name__)

CM_PATH = "/api/hanging-output/cm-daily"
TIMEOUT_SEC = 5                 # TV không chờ lâu
_TTL_OK_SEC = 600               # có số: 10 phút
_TTL_FAIL_SEC = 60              # lỗi/chưa cấu hình: thử lại sau 1 phút

_cache: dict[date, tuple[float, Optional[dict]]] = {}
_lock = threading.Lock()


def _config() -> tuple[str, str]:
    return (os.getenv("B8_COMPARE_API_URL", "").strip().rstrip("/"),
            os.getenv("B8_COMPARE_API_KEY", "").strip())


def _fetch(the_date: date) -> Optional[dict]:
    url, key = _config()
    if not url or not key:
        return None
    qs = urllib.parse.urlencode({"don_vi": APP_UNIT, "date": the_date.isoformat()})
    req = urllib.request.Request(f"{url}{CM_PATH}?{qs}",
                                 headers={"X-API-Key": key, "Accept": "application/json",
                                          "User-Agent": "hanging-line-tv"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_SEC) as res:
            return json.loads(res.read().decode("utf-8"))
    except Exception as exc:   # mạng/API lỗi → TV hiện "chờ dữ liệu", không làm hỏng trang
        logger.warning("CM daily %s: %s", the_date, exc)
        return None


def cm_daily(the_date: date) -> Optional[dict]:
    """{"total_cm_usd", "latest_date", "rows": [{tokens, ma_hang_rut_gon, cm_usd, ...}]} hoặc None."""
    now = time.monotonic()
    hit = _cache.get(the_date)
    if hit:
        ttl = _TTL_OK_SEC if hit[1] is not None else _TTL_FAIL_SEC
        if now - hit[0] < ttl:
            return hit[1]
    data = _fetch(the_date)
    with _lock:
        if len(_cache) > 60:
            _cache.clear()
        _cache[the_date] = (now, data)
    return data


def _style_key(*values: Any) -> str:
    return " ".join(re.sub(r"\s+", "", str(v or "")).upper() for v in values)


def attach(data: dict, the_date: date) -> dict:
    """Ghép CM vào từng dòng TV tổng (theo tổ ∈ cụm + mã hàng) và tổng xưởng.

    1 dòng Bravo (cụm × mã hàng) chỉ gán cho 1 dòng TV (tổ nhỏ nhất khớp) để không cộng trùng;
    cụm nhiều tổ ghi chú "Cụm 2+8". Tổng xưởng = tổng Bravo (kể cả dòng không ghép được).
    """
    cm = cm_daily(the_date)
    rows = data["rows"]
    for r in rows:
        r["CmUsd"] = None
        r["CmGroup"] = None
    summary = data["summary"]
    summary["CmActual"] = None
    summary["CmLatest"] = None
    summary["CmUnmatched"] = 0
    if cm is None:
        summary["CmStatus"] = "unavailable"   # chưa cấu hình / API lỗi
        return data
    summary["CmLatest"] = cm.get("latest_date")
    summary["CmActual"] = cm.get("total_cm_usd")
    summary["CmStatus"] = "ok" if cm.get("rows") else "empty"   # empty: Bravo chưa nhập ngày này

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
