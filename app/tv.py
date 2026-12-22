"""TV router — TV-1/2/4 dashboards + setup page.

URL scheme:
    /tv               → setup gallery + rotation config (localStorage)
    /tv/1?mono=...&date=YYYY-MM-DD     → TV-1 page
    /tv/2?mono=...&date=YYYY-MM-DD     → TV-2 page
    /tv/4?mono=...&date=YYYY-MM-DD     → TV-4 page

Data endpoints under /api/tv/*.
"""
from __future__ import annotations

import copy
import math
import os
import threading
import time as _time_mod
from datetime import date, datetime, time, timedelta
from decimal import Decimal, ROUND_HALF_UP
from functools import lru_cache
from pathlib import Path
from typing import Any, Optional

import httpx
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.templating import Jinja2Templates

from pydantic import BaseModel, Field

from . import auth, db, mes_scope
from .admin import compute_end_date, get_holidays, parse_mono

# --------------- QLCL response cache (TTL-based) ---------------
_QLCL_CACHE_TTL = int(os.getenv("QLCL_CACHE_TTL_SECONDS", "60"))
_qlcl_cache: dict[str, tuple[float, dict]] = {}
_qlcl_lock = threading.Lock()

# URL của QLCL app (cùng máy, port 8008)
QLCL_API_URL = os.getenv("QLCL_API_URL", "http://localhost:8008")
QLCL_TIMEOUT = 5.0  # seconds — TV không được chờ lâu


def _fetch_qlcl_tv3(mono: str, the_date: date, odrs: Optional[list[int]] = None) -> dict:
    """Gọi QLCL /api/tv3/qc-data with TTL cache. odrs → chỉ các trạm "Odr N - ...".

    Không gọi được QLCL → {"found": False, "error": True}.
    """
    odrs_param = ",".join(str(n) for n in odrs) if odrs else None
    cache_key = f"{mono}|{the_date}|{odrs_param or ''}"
    now = datetime.now().timestamp()
    with _qlcl_lock:
        cached = _qlcl_cache.get(cache_key)
        if cached and (now - cached[0]) < _QLCL_CACHE_TTL:
            return cached[1]
    params = {"mono": mono, "date": str(the_date)}
    if odrs_param:
        params["odrs"] = odrs_param
    try:
        resp = httpx.get(
            f"{QLCL_API_URL}/api/tv3/qc-data",
            params=params,
            headers={"X-API-Key": os.getenv("QLCL_API_KEY", "")},
            timeout=QLCL_TIMEOUT,
        )
        resp.raise_for_status()
        result = resp.json()
    except Exception:
        result = {"found": False, "error": True}
    with _qlcl_lock:
        _qlcl_cache[cache_key] = (now, result)
        if len(_qlcl_cache) > 100:
            oldest = min(_qlcl_cache, key=lambda k: _qlcl_cache[k][0])
            del _qlcl_cache[oldest]
    return result

BASE_DIR = Path(__file__).resolve().parent.parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

router = APIRouter(prefix="/tv", tags=["tv"])


# ============================================================
# Hằng số ngày làm việc
# ============================================================
WORK_SECONDS_PER_DAY = 29520           # 8h12m hữu ích (đã trừ break)
WORK_MINUTES_PER_DAY = WORK_SECONDS_PER_DAY / 60   # = 492 phút

# Các khung giờ làm việc thực (đã trừ break), dùng để tính elapsed working seconds.
# 7:30-9:00 (90m), 9:09-11:30 (141m), 12:30-15:00 (150m), 15:09-17:00 (111m) = 492m
_WORK_PERIODS = [
    (time(7, 30), time(9, 0)),
    (time(9, 9), time(11, 30)),
    (time(12, 30), time(15, 0)),
    (time(15, 9), time(17, 0)),
]


def _elapsed_work_seconds(now: Optional[datetime] = None) -> int:
    """Số giây làm việc đã trôi qua tính đến thời điểm hiện tại, trừ break."""
    if now is None:
        now = datetime.now()
    t = now.time()
    elapsed = 0
    for start, end in _WORK_PERIODS:
        if t <= start:
            break
        if t >= end:
            elapsed += (datetime.combine(date.min, end) - datetime.combine(date.min, start)).seconds
        else:
            elapsed += (datetime.combine(date.min, t) - datetime.combine(date.min, start)).seconds
            break
    return min(elapsed, WORK_SECONDS_PER_DAY)
TAKT_WEIGHTS = [1.85, 2.0, 2.0, 1.85]  # 4 slot đầu /8.2 — slot 5 = phần dư
IN_HOURS_TOTAL = Decimal("7.70")
SLOT_LABELS = [
    ("7:30 - 9:30", "7:30 → 9:30"),
    ("9:30 - 11:30", "9:30 → 11:30"),
    ("12:30 - 14:30", "12:30 → 14:30"),
    ("14:30 - 16:30", "14:30 → 16:30"),
    ("Sau 16:30", "Sau 16:30"),
]
SLOT_RANGES = [
    ("07:30", "09:30"),
    ("09:30", "11:30"),
    ("12:30", "14:30"),
    ("14:30", "16:30"),
    ("16:30", "23:59"),
]


# ============================================================
# Pages
# ============================================================
@router.get("")
@router.get("/")
def page_setup(request: Request):
    return templates.TemplateResponse(
        "tv/setup.html", {"request": request}
    )


@router.get("/1")
def page_tv1(
    request: Request,
    mono: Optional[str] = None,
    date: Optional[date] = None,
):
    return templates.TemplateResponse(
        "tv/tv1.html",
        {"request": request, "init_mono": mono or "", "init_date": str(date) if date else ""},
    )


@router.get("/2")
def page_tv2(
    request: Request,
    mono: Optional[str] = None,
    date: Optional[date] = None,
):
    return templates.TemplateResponse(
        "tv/tv2.html",
        {"request": request, "init_mono": mono or "", "init_date": str(date) if date else ""},
    )


@router.get("/3")
def page_tv3(
    request: Request,
    mono: Optional[str] = None,
    date: Optional[date] = None,
    src: Optional[str] = None,
):
    from .flat_tv import PREFIX
    # Mặc định đọc Sheet. Chuyền treo có thể xem thử dữ liệu QLCL (trạm cụm 6) bằng ?src=qlcl —
    # nút icon nhỏ trên TV-3 dùng để chuyển qua lại.
    hanging = not (mono or "").startswith(PREFIX)
    use_qlcl = hanging and src == "qlcl"
    return templates.TemplateResponse(
        "tv/tv3.html" if use_qlcl else "tv/tv3_sheet.html",
        {
            "request": request,
            "init_mono": mono or "",
            "init_date": str(date) if date else "",
            "qlcl_toggle": hanging,
        },
    )


@router.get("/4")
def page_tv4(
    request: Request,
    mono: Optional[str] = None,
    date: Optional[date] = None,
):
    return templates.TemplateResponse(
        "tv/tv4.html",
        {"request": request, "init_mono": mono or "", "init_date": str(date) if date else ""},
    )


@router.get("/overview")
def page_overview(request: Request, date: Optional[date] = None):
    """TV tổng: bức tranh sản xuất cả xưởng theo ngày."""
    return templates.TemplateResponse(
        "tv/overview.html",
        {"request": request, "init_date": str(date) if date else ""},
    )


@router.get("/api/overview")
def api_overview(the_date: date = Query(..., alias="date")):
    """Số liệu (nặng) cache + stale-while-revalidate; vấn đề chất lượng (nhẹ) đọc mới mỗi lần;
    doanh thu CM Bravo8 qua API general-dept (cache riêng 10 phút, `cm_revenue`)."""
    from . import cm_revenue, tv_overview
    data = _stale_response("overview", "*", the_date, lambda: tv_overview.compute(the_date))
    tv_overview.attach_issues(data, the_date)
    return cm_revenue.attach(data, the_date)


class QualityIssueIn(BaseModel):
    mono: str = Field(..., min_length=1, max_length=150)
    date: date
    issue: str = Field("", max_length=1000)   # rỗng = xoá


@router.put("/api/overview/issue")
def api_overview_issue(body: QualityIssueIn, request: Request):
    """Lưu "Vấn đề cần giải quyết" (chất lượng) của 1 dòng TV tổng cho 1 ngày.

    TV không đăng nhập; có cookie thì ghi tên người sửa. Không xoá cache số liệu (middleware bỏ qua
    đường dẫn này): vấn đề được ghép vào response lúc đọc nên hiện ngay mà TV tổng không phải tính lại.
    """
    if body.date > date.today():
        raise HTTPException(422, "Không nhập vấn đề cho ngày tương lai")
    text = body.issue.strip()
    if not text:
        db.execute("DELETE FROM app.tDailyQualityIssue WHERE PlanKey = ? AND ShtDate = ?",
                 (body.mono, body.date))
    else:
        user = auth.get_session_user(request)
        by = (user or {}).get("UserID") or "tv"
        db.execute(
            "UPDATE app.tDailyQualityIssue SET Issue = ?, UpdatedAt = SYSDATETIME(), UpdatedBy = ? "
            "WHERE PlanKey = ? AND ShtDate = ?; "
            "IF @@ROWCOUNT = 0 INSERT INTO app.tDailyQualityIssue (PlanKey, ShtDate, Issue, UpdatedBy) "
            "VALUES (?, ?, ?, ?);",
            (text, by, body.mono, body.date, body.mono, body.date, text, by),
        )
    return {"ok": True, "mono": body.mono, "date": body.date.isoformat(), "issue": text}


@router.get("/gallery")
def page_gallery(
    request: Request,
    mono: Optional[str] = None,
):
    return templates.TemplateResponse(
        "tv/gallery.html",
        {"request": request, "init_mono": mono or ""},
    )


# ============================================================
# Common API
# ============================================================
@router.get("/api/plans")
def api_tv_plans(line_no: Optional[int] = None):
    """List NhuCauCon (tPlanMaster) đã có cluster config + có data trong MES.

    Trả về Plan + range ngày có data + IsActive (có data trong 7 ngày gần nhất).
    """
    where = "pm.NhuCauMe IS NOT NULL"
    params: list[Any] = []
    if line_no is not None:
        where += " AND pm.[LineNo] = ?"
        params.append(line_no)
    mes_scope.ensure_guids()
    mes_key = mes_scope.plan_key_sql("pm")
    rw_key = mes_scope.scan_key_col("rw")
    win_from, win_to = mes_scope.window_sql("pm")
    sql = f"""
        SELECT pm.MONo, pm.SoDonHang, pm.StyleNo, pm.[LineNo] AS LineNoOut,
               pm.NhuCauMe, pm.Customer,
               CASE WHEN pm.SLKH + ISNULL(adj.AdjustmentQty, 0) < 0 THEN 0
                    ELSE pm.SLKH + ISNULL(adj.AdjustmentQty, 0) END AS SLKH,
               CONVERT(varchar(10), pm.FirstHangDate, 120) AS FirstHangDate,
               (SELECT COUNT(*) FROM app.tClusterStationConfig c
                WHERE c.NhuCauMe = pm.NhuCauMe) AS ClusterCount,
               CONVERT(varchar(10), (SELECT MIN(rw.ShtDate) FROM {{MES_DB}}.dbo.tRecentWork rw
                                     WHERE {rw_key} = {mes_key}
                                       AND rw.ShtDate BETWEEN {win_from} AND {win_to}), 120) AS DataFrom,
               CONVERT(varchar(10), (SELECT MAX(rw.ShtDate) FROM {{MES_DB}}.dbo.tRecentWork rw
                                     WHERE {rw_key} = {mes_key}
                                       AND rw.ShtDate BETWEEN {win_from} AND {win_to}), 120) AS DataTo
        FROM app.tPlanMaster pm
        OUTER APPLY (
            SELECT SUM(pa.DeltaQty) AS AdjustmentQty
            FROM app.tPlanAdjustment pa
            WHERE pa.PlanMaster_guid = pm.PlanMaster_guid
        ) adj
        WHERE {where}
        ORDER BY pm.[LineNo], pm.SoDonHang
    """
    rows = db.query(sql, params if params else None)
    today = date.today()
    cutoff = today - timedelta(days=7)
    for r in rows:
        data_to = r.get("DataTo")
        if data_to:
            last = date.fromisoformat(data_to)
            r["IsActive"] = last >= cutoff
        else:
            r["IsActive"] = False
    from .flat_tv import plans
    return rows + plans(line_no)


@router.get("/api/plans/lines")
def api_tv_plan_lines():
    rows = db.query(
        "SELECT DISTINCT [LineNo] FROM app.tPlanMaster "
        "WHERE NhuCauMe IS NOT NULL AND [LineNo] IS NOT NULL "
        "ORDER BY [LineNo]"
    )
    from .flat_tv import plans
    lines = {r['LineNo'] for r in rows} | {p['LineNoOut'] for p in plans()}
    return [{"line_no": n} for n in sorted(lines)]


def _child_demand_for_date(nhu_cau_me: Optional[str], the_date: date) -> Optional[dict]:
    """Nhu cầu con đang áp dụng ở ngày `the_date`.

    Lấy dòng tPlanAdjustment có DemandNo, ProdDate <= the_date, ProdDate lớn nhất
    (trùng ngày → nhập sau thắng). Nhu cầu con có ngày SX ở tương lai chưa được hiện,
    TV vẫn giữ nhu cầu con cũ cho tới đúng ngày đó. None nếu chưa có nhu cầu con nào
    tới ngày (hoặc DB chưa chạy migration 022).
    """
    if not nhu_cau_me:
        return None
    try:
        rows = db.query(
            "SELECT TOP 1 pa.DemandNo, pa.ProdDate "
            "FROM app.tPlanAdjustment pa "
            "INNER JOIN app.tPlanMaster pm ON pm.PlanMaster_guid = pa.PlanMaster_guid "
            "WHERE pm.NhuCauMe = ? AND pa.DemandNo IS NOT NULL AND pa.ProdDate <= ? "
            "ORDER BY pa.ProdDate DESC, pa.CreatedAt DESC",
            (nhu_cau_me, the_date),
        )
    except Exception as exc:  # noqa: BLE001 — thiếu cột thì TV vẫn chạy
        global _child_demand_missing_warned
        if "DemandNo" in str(exc) or "ProdDate" in str(exc):
            # DB chưa chạy migration 022: TV vẫn hiện nhu cầu cũ. Chỉ báo 1 lần,
            # không in lại mỗi lần TV tự refresh. Migrate xong là tự chạy, không cần restart.
            if not _child_demand_missing_warned:
                _child_demand_missing_warned = True
                # ASCII only: console Windows (cp1252) không in được tiếng Việt có dấu.
                print("[tv] Missing columns DemandNo/ProdDate (migration 022_child_demand). "
                      "TV still works but child demands are not shown. Fix: .\\run.ps1 -Migrate")
        else:
            print(f"[tv] child demand lookup failed: {exc!r}".encode("ascii", "replace").decode())
        return None
    return rows[0] if rows else None


_child_demand_missing_warned = False


def _resolve_plan_full(mono: str) -> dict:
    """Trả về full info cho 1 plan (con + mẹ + 6 cụm).

    Merged plan+mother+SAM into 1 query, then cluster+POs = 2 more.
    Total: 3 queries instead of 5.
    """
    plan = db.query(
        "SELECT pm.PlanMaster_guid, pm.MONo, pm.SoDonHang, pm.StyleNo, "
        "pm.[LineNo] AS LineNoOut, pm.FirstHangDate, pm.SLKH AS BaseSLKH, "
        "CASE WHEN pm.SLKH + ISNULL(adj.AdjustmentQty, 0) < 0 THEN 0 "
        "     ELSE pm.SLKH + ISNULL(adj.AdjustmentQty, 0) END AS SLKH, pm.DailyAim, "
        "pm.Customer, pm.NhuCauMe, "
        "(SELECT TOP 1 pm2.SoDonHang FROM app.tPlanMaster pm2 "
        " WHERE pm2.NhuCauMe = pm.NhuCauMe "
        " ORDER BY pm2.CreatedAt DESC, pm2.FirstHangDate DESC, pm2.MONo DESC) AS LatestDemand, "
        "dr.DMKT, dr.PhanLoaiDH, dr.LDBienChe, dr.LuyKeChuyenTiep, "
        "sam.SAM, sam.OWE_Target, "
        "(SELECT MIN(pm2.FirstHangDate) FROM app.tPlanMaster pm2 "
        " WHERE pm2.NhuCauMe = pm.NhuCauMe) AS MeFirstHangDate "
        "FROM app.tPlanMaster pm "
        "OUTER APPLY (SELECT SUM(pa.DeltaQty) AS AdjustmentQty "
        "             FROM app.tPlanAdjustment pa "
        "             WHERE pa.PlanMaster_guid = pm.PlanMaster_guid) adj "
        "LEFT JOIN app.tDemandRoot dr ON pm.NhuCauMe = dr.NhuCauMe "
        "LEFT JOIN app.tSAM sam ON pm.StyleNo = sam.StyleNo "
        "WHERE pm.MONo = ?",
        (mono,),
    )
    if not plan:
        raise HTTPException(404, f"Plan {mono!r} không tồn tại")
    p = plan[0]
    if not p["NhuCauMe"]:
        raise HTTPException(400, "Plan này chưa gắn NhuCauMe")

    if p["DMKT"] is not None:
        p["DMKT"] = float(p["DMKT"])
        p["LDBienChe"] = p["LDBienChe"]
        p["LuyKeChuyenTiep"] = int(p["LuyKeChuyenTiep"] or 0)
    else:
        p["PhanLoaiDH"] = p["LDBienChe"] = None
        p["LuyKeChuyenTiep"] = 0

    if p["SAM"] is not None:
        p["SAM"] = float(p["SAM"])
        p["OWE_Target"] = float(p["OWE_Target"]) if p["OWE_Target"] is not None else None
    else:
        p["SAM"] = None
        p["OWE_Target"] = None

    p["MeFirstHangDate"] = p.get("MeFirstHangDate")

    cluster = db.query(
        "SELECT ClusterOrder, RouteStepOdr, GroupLabel, Role, CarryoverQty "
        "FROM app.tClusterStationConfig WHERE NhuCauMe = ? ORDER BY ClusterOrder",
        (p["NhuCauMe"],),
    )
    p["Cluster"] = cluster

    p["POs"] = db.query(
        "SELECT PONo, Qty, CONVERT(varchar(10), ShipDate, 120) AS ShipDate "
        "FROM app.tPlanPO WHERE PlanMaster_guid = ? ORDER BY ShipDate, PONo",
        (p["PlanMaster_guid"],),
    )
    p["PlanMaster_guid"] = str(p["PlanMaster_guid"])
    return p


def _resolve_route_step_to_station_guids(
    mono: str, route_step_odr: int
) -> list[str]:
    """Tìm các Station_guid mà 1 cluster (RouteStepOdr) lấy số.

    Bao gồm tất cả SeqNo trong group (head + IsCombine=1 con).
    """
    rows = db.query(
        """
        ;WITH Steps AS (
          SELECT ds.Odr, ds.SeqNo,
                 MAX(CASE WHEN ds.IsCombine = 0 THEN ds.Odr END)
                   OVER (ORDER BY ds.Odr ROWS UNBOUNDED PRECEDING) AS HeadOdr,
                 ds.RouteM_guid
          FROM {MES_DB}.dbo.tRouteDS ds
          WHERE ds.RouteM_guid = ?
        )
        SELECT DISTINCT CAST(dt.Station_guid AS varchar(50)) AS Station_guid
        FROM Steps s
        JOIN {MES_DB}.dbo.tRouteDT dt ON dt.RouteM_guid = s.RouteM_guid AND dt.SeqNo = s.SeqNo
        WHERE s.HeadOdr = ?
        """,
        (mes_scope.route_guid(mono), route_step_odr),
    )
    return [r["Station_guid"] for r in rows]


# ---------------------------------------------------------------------------
# Đếm scan theo cụm: 1 query (SeqNo, ngày) cho cả route, tính cụm trong Python.
# Scan MSD không bao giờ chèn lùi ngày (ShtDate = ngày InsertTime) -> phần các ngày
# trước hôm nay là bất biến, cache 6 giờ; mỗi request chỉ query thêm hôm nay.
# ---------------------------------------------------------------------------
_ROUTE_STEPS_CACHE: dict[str, tuple[float, list]] = {}
_ROUTE_STEPS_TTL_SEC = 300
_SEQ_DAILY_CACHE: dict[tuple, tuple[float, dict]] = {}
_SEQ_DAILY_TTL_SEC = 6 * 3600
_SEQ_DAILY_MAX = 500
_seq_cache_lock = threading.Lock()


def _norm_seq(v: Any) -> str:
    """SeqNo so khớp như SQL Server (collation CI, bỏ khoảng trắng cuối)."""
    return str(v).rstrip().upper()


def _route_steps(route_guid: Optional[str]) -> list[tuple[str, Any, bool]]:
    """[(SeqNo chuẩn hoá, HeadOdr, IsCombine), ...] của route — cache 5 phút."""
    if not route_guid:
        return []
    now = _time_mod.monotonic()
    hit = _ROUTE_STEPS_CACHE.get(route_guid)
    if hit and now - hit[0] < _ROUTE_STEPS_TTL_SEC:
        return hit[1]
    rows = db.query(
        """
        ;WITH Steps AS (
          SELECT ds.Odr, ds.SeqNo, ds.IsCombine,
                 MAX(CASE WHEN ds.IsCombine = 0 THEN ds.Odr END)
                   OVER (ORDER BY ds.Odr ROWS UNBOUNDED PRECEDING) AS HeadOdr
          FROM {MES_DB}.dbo.tRouteDS ds
          WHERE ds.RouteM_guid = ?
        )
        SELECT SeqNo, HeadOdr, IsCombine FROM Steps
        """,
        (route_guid,),
    )
    steps = [(_norm_seq(r["SeqNo"]), r["HeadOdr"], bool(r["IsCombine"])) for r in rows]
    _ROUTE_STEPS_CACHE[route_guid] = (now, steps)
    return steps


def _cluster_seqs(steps: list, route_step_odr: Any, head_only: bool = False) -> set[str]:
    return {seq for seq, head, comb in steps
            if head == route_step_odr and not (head_only and comb)}


def _query_seq_daily(sc: mes_scope.MesScope, lo: Optional[date], hi: date) -> dict:
    """{(SeqNo chuẩn hoá, ShtDate): số scan QcOdr=0} của MO trong [lo, hi] (+ qty_clause)."""
    win_sql, win_params = sc.qty_clause()
    where, params = f"{sc.mo()} = ? AND rw.QcOdr = 0", [sc.key]
    if lo is not None:
        where += " AND rw.ShtDate BETWEEN ? AND ?"
        params += [lo, hi]
    else:
        where += " AND rw.ShtDate <= ?"
        params.append(hi)
    rows = db.query(
        f"""
        SELECT rw.SeqNo, rw.ShtDate, COUNT(*) AS Qty
        FROM {{MES_DB}}.dbo.tRecentWork rw
        WHERE {where}{win_sql}
        GROUP BY rw.SeqNo, rw.ShtDate
        """,
        params + win_params,
    )
    out: dict[tuple[str, date], int] = {}
    for r in rows:
        k = (_norm_seq(r["SeqNo"]), _as_date(r["ShtDate"]))
        out[k] = out.get(k, 0) + int(r["Qty"] or 0)
    return out


def _seq_daily(sc: mes_scope.MesScope, lo: Optional[date], hi: Optional[date]) -> dict:
    """Như _query_seq_daily; phần các ngày < hôm nay lấy từ cache (bất biến)."""
    hi = hi or date.max
    frozen_hi = min(hi, date.today() - timedelta(days=1))
    out: dict[tuple[str, date], int] = {}
    if lo is None or lo <= frozen_hi:
        win_sql, win_params = sc.qty_clause()
        key = (sc.mo(), sc.key, win_sql, tuple(win_params), lo, frozen_hi)
        now = _time_mod.monotonic()
        hit = _SEQ_DAILY_CACHE.get(key)
        if hit and now - hit[0] < _SEQ_DAILY_TTL_SEC:
            frozen = hit[1]
        else:
            frozen = _query_seq_daily(sc, lo, frozen_hi)
            with _seq_cache_lock:
                if len(_SEQ_DAILY_CACHE) >= _SEQ_DAILY_MAX:
                    _SEQ_DAILY_CACHE.clear()
                _SEQ_DAILY_CACHE[key] = (now, frozen)
        out.update(frozen)
    live_lo = frozen_hi + timedelta(days=1) if lo is None or lo <= frozen_hi else lo
    if live_lo <= hi:
        out.update(_query_seq_daily(sc, live_lo, hi))
    return out


def _cluster_count(daily: dict, seqs: set[str], sc: mes_scope.MesScope,
                   lo: Optional[date], hi: Optional[date], *, alloc: bool = False) -> int:
    """Số scan của cụm = min qua các SeqNo của cụm có scan trong [lo, hi].

    ``alloc``: cụm ra sản lượng — chia ngày giao nhau (tách nhu cầu mẹ) như TV-1;
    cụm khác chỉ lấy ngày trong khoảng dữ liệu của kế hoạch.
    """
    per_seq: dict[str, int] = {}
    for (seq, d), qty in daily.items():
        if seq not in seqs or (lo is not None and d < lo) or (hi is not None and d > hi):
            continue
        if alloc:
            if not sc.qty_covers(d):
                continue
            qty = sc.alloc(d, qty)
        elif not sc.covers(d):
            continue
        per_seq[seq] = per_seq.get(seq, 0) + qty
    return min(per_seq.values()) if per_seq else 0


def clear_response_cache() -> None:
    """Xoá cache response TV (gọi sau mọi thao tác ghi: admin/entry sửa kế hoạch, mục tiêu...)."""
    with _resp_guard:
        _RESP_CACHE.clear()


def clear_scan_caches() -> None:
    with _seq_cache_lock:
        _SEQ_DAILY_CACHE.clear()
    _ROUTE_STEPS_CACHE.clear()
    clear_response_cache()


mes_scope.on_clear(clear_scan_caches)   # tách nhu cầu / ngày giao nhau / guid đổi


# ---------------------------------------------------------------------------
# Cache response TV ngắn hạn + single-flight: nhiều màn hình cùng mono/ngày refresh
# 60 s -> chỉ 1 request tính, các request cùng lúc chờ kết quả đó. Không cache lỗi.
# ---------------------------------------------------------------------------
_RESP_TTL_TODAY_SEC = 30
_RESP_TTL_PAST_SEC = 600
_RESP_MAX = 500
_RESP_CACHE: dict[tuple, tuple[float, Any]] = {}
_RESP_LOCKS: dict[tuple, threading.Lock] = {}
_resp_guard = threading.Lock()


def _cached_response(kind: str, mono: str, the_date: date, compute) -> Any:
    key = (kind, mono, the_date)
    ttl = _RESP_TTL_PAST_SEC if the_date < date.today() else _RESP_TTL_TODAY_SEC
    hit = _RESP_CACHE.get(key)
    if hit and _time_mod.monotonic() - hit[0] < ttl:
        return copy.deepcopy(hit[1])
    with _resp_guard:
        lock = _RESP_LOCKS.setdefault(key, threading.Lock())
    with lock:
        hit = _RESP_CACHE.get(key)          # request khác vừa tính xong
        if hit and _time_mod.monotonic() - hit[0] < ttl:
            return copy.deepcopy(hit[1])
        value = compute()
        with _resp_guard:
            if len(_RESP_CACHE) >= _RESP_MAX:
                _RESP_CACHE.clear()
                _RESP_LOCKS.clear()
            _RESP_CACHE[key] = (_time_mod.monotonic(), value)
    return copy.deepcopy(value)


_STALE_MAX_SEC = 1800
_refreshing: set[tuple] = set()


def _stale_response(kind: str, mono: str, the_date: date, compute) -> Any:
    """Như `_cached_response` nhưng hết hạn TTL vẫn trả bản cũ (≤ 30 phút) ngay lập tức và
    tính lại ở luồng nền — màn hình tổng hợp không bao giờ phải chờ tính lại cả xưởng."""
    key = (kind, mono, the_date)
    ttl = _RESP_TTL_PAST_SEC if the_date < date.today() else _RESP_TTL_TODAY_SEC
    hit = _RESP_CACHE.get(key)
    if hit:
        age = _time_mod.monotonic() - hit[0]
        if age < ttl:
            return copy.deepcopy(hit[1])
        if age < _STALE_MAX_SEC:
            with _resp_guard:
                start = key not in _refreshing
                _refreshing.add(key)
            if start:
                def _bg() -> None:
                    try:
                        _cached_response(kind, mono, the_date, compute)
                    except Exception:   # lỗi nền: giữ bản cũ, lần sau thử lại
                        pass
                    finally:
                        with _resp_guard:
                            _refreshing.discard(key)
                threading.Thread(target=_bg, daemon=True).start()
            return copy.deepcopy(hit[1])
    return _cached_response(kind, mono, the_date, compute)


def _scan_count_for_cluster(
    mono: str, route_step_odr: int,
    from_date: Optional[date] = None,
    to_date: Optional[date] = None,
    *,
    head_only: bool = False,
    alloc: bool = False,
) -> int:
    """Số scan (cumulative qty) cho cluster.

    ``head_only`` is used for the first configured cluster when calculating
    WIP.  Combined route steps can have a different scan-to-piece ratio, so
    they must not be used as the input quantity for comparison with KCS.
    ``alloc``: cụm ra sản lượng (cụm cuối) — chia ngày giao nhau giữa kế hoạch
    tách mới/cũ; cụm khác giữ scan theo khoảng ngày.
    """
    sc = mes_scope.scope(mono)
    seqs = _cluster_seqs(_route_steps(mes_scope.route_for(sc)), route_step_odr, head_only)
    if not seqs:
        return 0
    lo = from_date if (from_date and to_date) else None
    return _cluster_count(_seq_daily(sc, lo, to_date), seqs, sc, lo, to_date, alloc=alloc)


def _configured_last_cluster(plan: dict) -> Optional[dict]:
    clusters = sorted(plan.get("Cluster") or [], key=lambda x: x["ClusterOrder"])
    return (
        next((c for c in clusters if c["ClusterOrder"] == 6), None)
        or next((c for c in clusters if c["Role"] == "last"), None)
        or (clusters[-1] if clusters else None)
    )


def _last_cluster_route_odrs(plan: dict, mono: str) -> list[int]:
    """Các Odr route thuộc cụm cuối (cụm 6) — dùng lọc trạm QC "Odr N - ..." bên QLCL.

    Cụm cấu hình theo RouteStepOdr = Odr bước đầu nhóm; các bước gộp (IsCombine=1)
    phía sau cùng thuộc cụm. Cụm Role=last không có RouteStepOdr → lấy Odr của
    bước QC cuối (StRole=13) giống công thức KCS.
    """
    last_cluster = _configured_last_cluster(plan)
    route_step_odr = int(last_cluster["RouteStepOdr"] or 0) if last_cluster else 0
    if route_step_odr > 0:
        rows = db.query(
            """
            ;WITH Steps AS (
              SELECT ds.Odr,
                     MAX(CASE WHEN ds.IsCombine = 0 THEN ds.Odr END)
                       OVER (ORDER BY ds.Odr ROWS UNBOUNDED PRECEDING) AS HeadOdr
              FROM {MES_DB}.dbo.tRouteDS ds
              WHERE ds.RouteM_guid = ?
            )
            SELECT DISTINCT Odr FROM Steps WHERE HeadOdr = ?
            """,
            (mes_scope.route_guid(mono), route_step_odr),
        )
        return sorted(int(r["Odr"]) for r in rows) or [route_step_odr]
    if route_step_odr < 0:
        return []  # cụm cuối là công đoạn chuyền bệt, không có trạm QC chuyền treo
    qc_seq, _ = _last_qc_filter(mono)
    if qc_seq is None:
        return []
    rows = db.query(
        """
        SELECT DISTINCT ds.Odr
        FROM {MES_DB}.dbo.tRouteDS ds
        WHERE ds.RouteM_guid = ? AND ds.SeqNo = ?
        """,
        (mes_scope.route_guid(mono), qc_seq),
    )
    return sorted(int(r["Odr"]) for r in rows)


def _daily_output_for_configured_last_cluster(plan: dict, mono: str, the_date: date) -> int:
    """Output ngày của cụm cuối được khai báo cho plan.

    TV display lấy số qua cụm cuối từ MES/MSD. Với cụm có Role=last, giữ công
    thức KCS đang dùng ở TV-1/TV-2; nếu cấu hình không đánh dấu last thì đọc
    theo RouteStepOdr của ClusterOrder=6/cụm cuối.
    """
    last_cluster = _configured_last_cluster(plan)
    if not last_cluster:
        return _output_kcs(mono, the_date, the_date)["Qty"]
    if last_cluster["Role"] == "last":
        return _output_kcs(mono, the_date, the_date)["Qty"]
    return _scan_count_for_cluster(mono, last_cluster["RouteStepOdr"], the_date, the_date, alloc=True)


def _hourly_output_for_configured_last_cluster(plan: dict, mono: str, the_date: date) -> dict[int, int]:
    """Output theo slot của cụm cuối cấu hình, dùng làm mẫu số tỉ lệ lỗi TV-3."""
    last_cluster = _configured_last_cluster(plan)
    if not last_cluster or last_cluster["Role"] == "last":
        return _hourly_actual(mono, the_date)

    route_step_odr = last_cluster["RouteStepOdr"]
    sc = mes_scope.scope(mono)
    if not sc.qty_covers(the_date):
        return {i: 0 for i in range(1, 6)}
    seq_nos = db.query(
        """
        ;WITH Steps AS (
          SELECT ds.Odr, ds.SeqNo,
                 MAX(CASE WHEN ds.IsCombine = 0 THEN ds.Odr END)
                   OVER (ORDER BY ds.Odr ROWS UNBOUNDED PRECEDING) AS HeadOdr
          FROM {MES_DB}.dbo.tRouteDS ds
          WHERE ds.RouteM_guid = ?
        )
        SELECT TOP 1 SeqNo
        FROM Steps
        WHERE HeadOdr = ?
        ORDER BY Odr DESC, SeqNo DESC
        """,
        (mes_scope.route_for(sc), route_step_odr),
    )
    if not seq_nos:
        return {i: 0 for i in range(1, 6)}

    tail_seq_no = seq_nos[0]["SeqNo"]
    rows = db.query(
        f"""
        SELECT rw.BeginTime, COUNT(*) AS Qty
        FROM {{MES_DB}}.dbo.tRecentWork rw
        WHERE {sc.mo()} = ? AND rw.SeqNo = ?
          AND rw.ShtDate = ?
          AND rw.QcOdr = 0
          AND CAST(rw.BeginTime AS DATE) = rw.ShtDate
        GROUP BY rw.BeginTime
        """,
        (sc.key, tail_seq_no, the_date),
    )

    # Bucket by the tail SeqNo so the slot represents when output leaves this cluster.
    counts = {i: 0 for i in range(1, 6)}
    for r in rows:
        slot = _slot_from_time(r["BeginTime"])
        if not slot:
            continue
        counts[slot] += int(r["Qty"] or 0)
    return sc.alloc_slots(the_date, counts)


@lru_cache(maxsize=128)
def _last_qc_filter(mono: str) -> tuple:
    """(SeqNo, StNo) of the last QC station for this MONo. Cached across requests.

    Returns raw DB types (SeqNo=nvarchar, StNo=int) so pyodbc binds correctly.
    Returns (None, None) when no QC station exists.
    """
    sc = mes_scope.scope(mono)
    rows = db.query(
        f"""SELECT TOP 1 rw.SeqNo, st.StNo
           FROM {{MES_DB}}.dbo.tRecentWork rw
           JOIN {{MES_DB}}.dbo.tStation st ON rw.Station_guid = st.guid
           WHERE st.StRole = 13 AND {sc.mo()} = ?
           ORDER BY rw.SeqNo DESC, st.StNo DESC""",
        (sc.key,),
    )
    if not rows:
        return (None, None)
    return (rows[0]["SeqNo"], rows[0]["StNo"])


_CLUSTER6_QC_CACHE: dict[tuple, tuple] = {}
_CLUSTER6_QC_TTL_SEC = 300


def _cluster6_qc_filter(mono: str, route_step_odr: int) -> tuple:
    """(SeqNo, None) — bước lấy sản lượng cho cụm 6 (QC) theo cấu hình.

    - SeqNo: bước cuối cùng (Odr lớn nhất theo route) trong nhóm RouteStepOdr
      của cụm 6 mà MONo đã có scan.
    - StNo = None: cộng MỌI trạm đã scan SeqNo đó. Cụm QC có thể có nhiều bàn
      kiểm song song cùng SeqNo (vd Tổ 6: StNo 31 + 32), mỗi SP chỉ qua 1 bàn
      → lấy 1 trạm sẽ thiếu ~1/2 sản lượng.
    Không xét StRole / IsLastSeq. Cache 5 phút (cấu hình có thể đổi).
    """
    sc = mes_scope.scope(mono)
    key = (sc.key, route_step_odr)
    hit = _CLUSTER6_QC_CACHE.get(key)
    now = _time_mod.monotonic()
    if hit and now - hit[0] < _CLUSTER6_QC_TTL_SEC:
        return hit[1]
    rows = db.query(
        f"""
        ;WITH Steps AS (
          SELECT ds.Odr, ds.SeqNo,
                 MAX(CASE WHEN ds.IsCombine = 0 THEN ds.Odr END)
                   OVER (ORDER BY ds.Odr ROWS UNBOUNDED PRECEDING) AS HeadOdr
          FROM {{MES_DB}}.dbo.tRouteDS ds
          WHERE ds.RouteM_guid = ?
        ),
        ClusterSeqs AS (
          SELECT SeqNo, MAX(Odr) AS Odr FROM Steps
          WHERE HeadOdr = ? GROUP BY SeqNo
        )
        SELECT TOP 1 rw.SeqNo
        FROM ClusterSeqs cs
        JOIN {{MES_DB}}.dbo.tRecentWork rw ON rw.SeqNo = cs.SeqNo AND {sc.mo()} = ?
        GROUP BY rw.SeqNo, cs.Odr
        ORDER BY cs.Odr DESC
        """,
        (mes_scope.route_for(sc), route_step_odr, sc.key),
    )
    result = (rows[0]["SeqNo"], None) if rows else (None, None)
    _CLUSTER6_QC_CACHE[key] = (now, result)
    return result


def _station_clause(qc_stno) -> tuple[str, list]:
    """SQL + params lọc trạm. qc_stno=None → không lọc (cộng mọi trạm của SeqNo)."""
    if qc_stno is None:
        return "", []
    return " AND st.StNo = ?", [qc_stno]


def _tv1_qc_filter(mono: str, plan: Optional[dict] = None) -> tuple:
    """Bước lấy sản lượng TV-1 = bước cuối cụm 6 trong cấu hình (mọi trạm).

    Fallback về _last_qc_filter (StRole=13) khi plan chưa cấu hình cụm 6
    hoặc cụm 6 không trỏ tới bước route MES (RouteStepOdr <= 0).
    """
    if plan is None:
        try:
            plan = _resolve_plan_full(mono)
        except HTTPException:
            plan = {}
    c6 = _configured_last_cluster(plan)
    odr = int(c6["RouteStepOdr"] or 0) if c6 else 0
    if odr > 0:
        return _cluster6_qc_filter(mono, odr)
    return _last_qc_filter(mono)


def _hourly_actual(mono: str, the_date: date) -> dict[int, int]:
    """KCS scan theo slot 1-5 cho ngày the_date.

    Filter giống công thức vàng: StRole=13.
    Với ngày hôm nay: loại bỏ scan có BeginTime trong tương lai (đồng hồ lệch
    hoặc dữ liệu không hợp lệ), tránh hiển thị sản lượng ở slot chưa đến giờ.
    """
    qc_seq, qc_stno = _last_qc_filter(mono)
    sc = mes_scope.scope(mono)
    if qc_seq is None or not sc.qty_covers(the_date):
        return {i: 0 for i in range(1, 6)}
    rows = db.query(
        f"""
        SELECT rw.BeginTime, rw.Qty
        FROM {{MES_DB}}.dbo.tRecentWork rw
        INNER JOIN {{MES_DB}}.dbo.tStation st ON rw.Station_guid = st.guid
        WHERE rw.SeqNo = ? AND st.StNo = ?
          AND {sc.mo()} = ? AND rw.ShtDate = ?
          AND rw.QcOdr = 0
          AND CAST(rw.BeginTime AS DATE) = rw.ShtDate
        """,
        (qc_seq, qc_stno, sc.key, the_date),
    )
    # Slot ranges:
    #   1: 07:30 → 09:30
    #   2: 09:30 → 11:30
    #   3: 11:30 → 14:30   ← bao gồm 11:30-12:30 (lunch scans dồn vào slot này)
    #   4: 14:30 → 16:30
    #   5: 16:30 → ...
    counts = {i: 0 for i in range(1, 6)}
    for r in rows:
        bt = r["BeginTime"]
        if not bt:
            continue
        t = bt.time() if hasattr(bt, "time") else bt
        hm = t.strftime("%H:%M")
        slot = None
        if hm < "09:30":
            slot = 1
        elif "09:30" <= hm < "11:30":
            slot = 2
        elif "11:30" <= hm < "14:30":
            slot = 3
        elif "14:30" <= hm < "16:30":
            slot = 4
        elif hm >= "16:30":
            slot = 5
        if slot:
            counts[slot] += int(r["Qty"] or 0)
    return sc.alloc_slots(the_date, counts)


def _historical_overtime_percent(
    nhu_cau_me: str, the_date: date | None = None,
) -> Optional[Decimal]:
    """Tỷ lệ sản lượng sau 16:30; ưu tiên cấu hình theo ngày, fallback cấu hình chung."""
    if the_date is not None:
        rows = db.query(
            "SELECT OvertimePercent FROM app.tHistoricalOutputAllocation "
            "WHERE NhuCauMe = ? AND AllocationDate = ?",
            (nhu_cau_me, the_date),
        )
        if rows:
            return Decimal(str(rows[0]["OvertimePercent"]))
    rows = db.query(
        "SELECT OvertimePercent FROM app.tHistoricalOutputAllocation "
        "WHERE NhuCauMe = ? AND AllocationDate = '1900-01-01'",
        (nhu_cau_me,),
    )
    if not rows:
        return None
    return Decimal(str(rows[0]["OvertimePercent"]))


def _round_qty(value: Decimal) -> int:
    """Làm tròn sản lượng dương đến đơn vị theo quy tắc 0.5 làm tròn lên."""
    return int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _allocate_historical_output(
    total_qty: int,
    overtime_percent: Decimal,
) -> dict[int, int]:
    """Phân bổ tổng ngày vào 4 mốc trong giờ và 1 mốc ngoài giờ.

    Mốc 1-3 được làm tròn theo tỷ trọng thời gian. Mốc 4 nhận phần còn lại
    của sản lượng trong giờ để tổng 5 mốc luôn bằng chính xác total_qty.
    """
    total_qty = max(int(total_qty or 0), 0)
    overtime_percent = min(max(overtime_percent, Decimal("0")), Decimal("100"))
    overtime_qty = _round_qty(
        Decimal(total_qty) * overtime_percent / Decimal("100")
    )
    in_hours_qty = total_qty - overtime_qty
    first_three = [
        _round_qty(Decimal(in_hours_qty) * Decimal(str(weight)) / IN_HOURS_TOTAL)
        for weight in TAKT_WEIGHTS[:3]
    ]
    slot_4 = in_hours_qty - sum(first_three)
    return {
        1: first_three[0],
        2: first_three[1],
        3: first_three[2],
        4: slot_4,
        5: overtime_qty,
    }


def _slot_from_time(t) -> Optional[int]:
    """Map 1 thời điểm (time/datetime) → slot 1..5. Trước 09:30 gom vào slot 1."""
    if t is None:
        return None
    if hasattr(t, "time"):
        t = t.time()
    hm = t.strftime("%H:%M")
    if hm < "09:30":
        return 1
    if "09:30" <= hm < "11:30":
        return 2
    if "11:30" <= hm < "14:30":
        return 3
    if "14:30" <= hm < "16:30":
        return 4
    if hm >= "16:30":
        return 5
    return None


def _kcs_defective_hourly(mono: str, the_date: date) -> dict[int, int]:
    """Số SP lỗi KCS bucket theo slot 1-5 (từ chuyền treo, không phải nhập tay).

    Filter golden: StRole=13; aggregate SUM(DefectiveQty)
    theo khung giờ BeginTime.
    """
    qc_seq, qc_stno = _last_qc_filter(mono)
    sc = mes_scope.scope(mono)
    if qc_seq is None or not sc.covers(the_date):
        return {i: 0 for i in range(1, 6)}
    rows = db.query(
        f"""
        SELECT rw.BeginTime, rw.DefectiveQty
        FROM {{MES_DB}}.dbo.tRecentWork rw
        INNER JOIN {{MES_DB}}.dbo.tStation st ON rw.Station_guid = st.guid
        WHERE rw.SeqNo = ? AND st.StNo = ?
          AND {sc.mo()} = ? AND rw.ShtDate = ?
          AND CAST(rw.BeginTime AS DATE) = rw.ShtDate
          AND rw.DefectiveQty > 0
        """,
        (qc_seq, qc_stno, sc.key, the_date),
    )
    counts = {i: 0 for i in range(1, 6)}
    for r in rows:
        bt = r["BeginTime"]
        if not bt:
            continue
        t = bt.time() if hasattr(bt, "time") else bt
        hm = t.strftime("%H:%M")
        slot = None
        if hm < "09:30":
            slot = 1
        elif "09:30" <= hm < "11:30":
            slot = 2
        elif "11:30" <= hm < "14:30":
            slot = 3
        elif "14:30" <= hm < "16:30":
            slot = 4
        elif hm >= "16:30":
            slot = 5
        if slot:
            counts[slot] += int(r["DefectiveQty"] or 0)
    return counts


def _hourly_target(daily_aim: int) -> list[int]:
    """Phân bổ DailyAim ra 5 slot theo công thức user §9.

    1.85 / 2 / 2 / 1.85 / dư  ÷ 8.2 × DailyAim
    """
    if not daily_aim:
        return [0, 0, 0, 0, 0]
    base_4 = [round(daily_aim * w / 8.2) for w in TAKT_WEIGHTS]
    slot_5 = daily_aim - sum(base_4)
    return base_4 + [max(slot_5, 0)]


def _target_cutoff_slot(the_date: date, now: Optional[datetime] = None) -> tuple[int, str]:
    """Return the reporting cutoff slot for TV-2 target.

    Today follows the next reporting milestone. Other dates use full-day target
    so historical/future views do not depend on the current clock.
    """
    now = now or datetime.now()
    if the_date != now.date():
        return 5, "FULL DAY"

    slot = _slot_from_time(now) or 1
    return slot, SLOT_RANGES[slot - 1][1] if slot < 5 else "SAU 16:30"


def _target_until_cutoff(daily_aim: int, cutoff_slot: int) -> int:
    slots = _hourly_target(daily_aim)
    cutoff_slot = max(1, min(cutoff_slot, len(slots)))
    return sum(slots[:cutoff_slot])


def _output_kcs(mono: str, from_date: Optional[date], to_date: date,
                qc_filter: Optional[tuple] = None) -> dict:
    """SUM(Qty), SUM(DefectiveQty) qua KCS — MAX(SeqNo) of StRole=13, then MAX(StNo).

    ``qc_filter`` = (SeqNo, StNo) override (TV-1 truyền bước cụm 6;
    StNo=None → cộng mọi trạm).
    """
    qc_seq, qc_stno = qc_filter or _last_qc_filter(mono)
    if qc_seq is None:
        return {"Qty": 0, "Def": 0}
    st_sql, st_params = _station_clause(qc_stno)
    sc = mes_scope.scope(mono)
    win_sql, win_params = sc.qty_clause()
    where = (f"{sc.mo()} = ? AND rw.SeqNo = ?" + st_sql +
             " AND rw.QcOdr = 0"
             " AND CAST(rw.BeginTime AS DATE) = rw.ShtDate" + win_sql)
    params: list[Any] = [sc.key, qc_seq, *st_params, *win_params]
    if from_date:
        where += " AND rw.ShtDate BETWEEN ? AND ?"
        params.extend([from_date, to_date])
    else:
        where += " AND rw.ShtDate <= ?"
        params.append(to_date)
    rows = db.query(
        f"""
        SELECT rw.ShtDate, ISNULL(SUM(rw.Qty), 0) AS Qty,
               ISNULL(SUM(rw.DefectiveQty), 0) AS DefQty
        FROM {{MES_DB}}.dbo.tRecentWork rw
        INNER JOIN {{MES_DB}}.dbo.tStation st ON rw.Station_guid = st.guid
        WHERE {where}
        GROUP BY rw.ShtDate
        """,
        params,
    )
    # Ngày giao nhau: sản lượng chia theo QtyNew; lỗi giữ theo khoảng scan.
    qty = sum(sc.alloc(_as_date(r["ShtDate"]), int(r["Qty"] or 0)) for r in rows)
    defq = sum(int(r["DefQty"] or 0) for r in rows if sc.covers(_as_date(r["ShtDate"])))
    return {"Qty": qty, "Def": defq}


def _kcs_bulk(mono: str, the_date: date, qc_filter: Optional[tuple] = None) -> dict:
    """Fetch all KCS data in ONE query, return cumulative/today/last_day/hourly.

    Replaces 4 separate queries: _output_kcs(cum), _output_kcs(today),
    last_day inline query, and _hourly_actual.
    ``qc_filter`` = (SeqNo, StNo) override (TV-1 truyền bước cụm 6;
    StNo=None → cộng mọi trạm).
    """
    qc_seq, qc_stno = qc_filter or _last_qc_filter(mono)
    if qc_seq is None:
        return {"cum": {"Qty": 0, "Def": 0}, "today": {"Qty": 0, "Def": 0},
                "last_day_output": 0, "hourly": {i: 0 for i in range(1, 6)}}
    st_sql, st_params = _station_clause(qc_stno)
    sc = mes_scope.scope(mono)
    win_sql, win_params = sc.qty_clause()

    def fetch(lo: Optional[date], hi: date, by_time: bool) -> list[dict]:
        if by_time:
            cols, grp = "rw.ShtDate, rw.BeginTime", "rw.ShtDate, rw.BeginTime"
        else:
            cols, grp = "rw.ShtDate, CAST(NULL AS datetime) AS BeginTime", "rw.ShtDate"
        lo_sql, lo_params = (" AND rw.ShtDate >= ?", [lo]) if lo is not None else ("", [])
        return db.query(
            f"""
            SELECT {cols},
                   SUM(rw.Qty) AS Qty, SUM(rw.DefectiveQty) AS DefQty
            FROM {{MES_DB}}.dbo.tRecentWork rw
            INNER JOIN {{MES_DB}}.dbo.tStation st ON rw.Station_guid = st.guid
            WHERE rw.SeqNo = ?{st_sql}
              AND {sc.mo()} = ? AND rw.ShtDate <= ?{lo_sql}{win_sql}
              AND rw.QcOdr = 0
              AND CAST(rw.BeginTime AS DATE) = rw.ShtDate
            GROUP BY {grp}
            """,
            (qc_seq, *st_params, sc.key, hi, *lo_params, *win_params),
        )

    # Ngày trước ngày xem (và trước hôm nay) bất biến -> gom theo ngày, cache;
    # chỉ ngày xem (hoặc từ hôm nay) đọc theo BeginTime để chia mốc giờ.
    frozen_hi = min(the_date, date.today()) - timedelta(days=1)
    key = ("kcs", qc_seq, qc_stno, sc.mo(), sc.key, win_sql, tuple(win_params), frozen_hi)
    now = _time_mod.monotonic()
    hit = _SEQ_DAILY_CACHE.get(key)
    if hit and now - hit[0] < _SEQ_DAILY_TTL_SEC:
        frozen_rows = hit[1]
    else:
        frozen_rows = fetch(None, frozen_hi, by_time=False)
        with _seq_cache_lock:
            if len(_SEQ_DAILY_CACHE) >= _SEQ_DAILY_MAX:
                _SEQ_DAILY_CACHE.clear()
            _SEQ_DAILY_CACHE[key] = (now, frozen_rows)
    rows = list(frozen_rows) + fetch(frozen_hi + timedelta(days=1), the_date, by_time=True)
    cum_def = 0
    today_def = 0
    hourly: dict[int, int] = {i: 0 for i in range(1, 6)}
    raw_daily: dict[date, int] = {}

    for r in rows:
        qty = int(r["Qty"] or 0)
        defq = int(r["DefQty"] or 0)
        sht = _as_date(r["ShtDate"])
        raw_daily[sht] = raw_daily.get(sht, 0) + qty
        if sc.covers(sht):  # lỗi giữ theo khoảng scan
            cum_def += defq
            if sht == the_date:
                today_def += defq
        if sht == the_date:
            bt = r["BeginTime"]
            if bt:
                slot = _slot_from_time(bt)
                if slot:
                    hourly[slot] += qty

    # Ngày giao nhau (tách nhu cầu mẹ): sản lượng ngày chia theo QtyNew.
    daily_totals = {d: sc.alloc(d, q) for d, q in raw_daily.items()}
    cum_qty = sum(daily_totals.values())
    today_qty = daily_totals.get(the_date, 0)
    hourly = sc.alloc_slots(the_date, hourly)

    last_day_output = 0
    prev_dates = [d for d in daily_totals if d < the_date]
    if prev_dates:
        last_day_output = daily_totals[max(prev_dates)]

    return {
        "cum": {"Qty": cum_qty, "Def": cum_def},
        "today": {"Qty": today_qty, "Def": today_def},
        "last_day_output": last_day_output,
        "hourly": hourly,
    }


def _workers_count(
    mono: str, the_date: date, ld_bien_che: Optional[int] = None
) -> int:
    """Fallback chain:
       1. tDailyHeadcount override per (date, line) — khi có endpoint nhập
       2. LDBienChe từ NhuCauMe (mặc định cho mọi ngày của plan)
       3. Last resort: COUNT(DISTINCT EmpID) từ tRecentWork
    """
    sc = mes_scope.scope(mono)
    line_no = parse_mono(sc.mono)["LineNo"]
    if line_no:
        override = db.query(
            "SELECT Headcount FROM app.tDailyHeadcount WHERE ShtDate = ? AND [LineNo] = ?",
            (the_date, line_no),
        )
        if override:
            return int(override[0]["Headcount"])
    if ld_bien_che:
        return int(ld_bien_che)
    if not sc.covers(the_date):
        return 0
    rows = db.query(
        "SELECT COUNT(DISTINCT rw.EmpID) AS N FROM {MES_DB}.dbo.tRecentWork rw "
        f"WHERE {sc.mo()} = ? AND rw.ShtDate = ?",
        (sc.key, the_date),
    )
    return int(rows[0]["N"]) if rows else 0


def _workday_index(first_hang: date, the_date: date, holidays: set) -> int:
    """Day N = số ngày làm việc (1-based, skip CN + lễ) từ first_hang đến the_date."""
    if the_date < first_hang:
        return 0
    d = first_hang
    n = 0
    while d <= the_date:
        if d.weekday() != 6 and d not in holidays:
            n += 1
        d += timedelta(days=1)
    return n


def _ndsx_level(phan_loai: str, ndsx_sec: float) -> int:
    """Map NDSX seconds → cấp độ.

    Vest → 0 (sentinel, không phân cấp)
    Còn lại: CĐ1 (>120), CĐ2 (45..120), CĐ3 (<45)
    """
    if phan_loai == "Vest":
        return 0
    if ndsx_sec > 120:
        return 1
    if ndsx_sec >= 45:
        return 2
    return 3


def _curve_ratio(phan_loai: str, ndsx_level: int, day_n: int) -> float:
    """Lookup ratio cho ngày N. Nếu vượt curve → dùng ratio cuối cùng."""
    if day_n < 1:
        return 0.0
    rows = db.query(
        "SELECT TOP 1 Ratio FROM app.tProductionCurve "
        "WHERE Category = ? AND NDSXLevel = ? AND DayN <= ? "
        "ORDER BY DayN DESC",
        (phan_loai, ndsx_level, day_n),
    )
    return float(rows[0]["Ratio"]) if rows else 1.0


def _target_override(plan_guid: Optional[str], day_n: int) -> Optional[int]:
    """Tìm override mục tiêu gần nhất có DayN <= day_n cho plan."""
    if not plan_guid or day_n < 1:
        return None
    rows = db.query(
        "SELECT TOP 1 TargetQty FROM app.tTargetOverride "
        "WHERE PlanMaster_guid = ? AND DayN <= ? "
        "ORDER BY DayN DESC",
        (plan_guid, day_n),
    )
    return int(rows[0]["TargetQty"]) if rows else None


def compute_day_target(
    first_hang_me: date,
    the_date: date,
    dmkt: float,
    phan_loai: str,
    workers: int,
    holidays: set,
    plan_guid: Optional[str] = None,
) -> dict:
    """Tính mục tiêu năng suất ngày cho 1 plan/mẹ tại ngày `the_date`.

    Năng suất giao = ĐMKT × LĐ × ratio[day_n]
    Nếu có override trong tTargetOverride → dùng override thay vì curve.
    """
    if not dmkt or not workers or not first_hang_me:
        return {"target": 0, "day_n": 0, "ndsx_sec": 0,
                "ndsx_level": 0, "ratio": 0.0, "overridden": False}
    ndsx_sec = WORK_SECONDS_PER_DAY / (workers * dmkt)
    ndsx_level = _ndsx_level(phan_loai, ndsx_sec)
    day_n = _workday_index(first_hang_me, the_date, holidays)
    ratio = _curve_ratio(phan_loai, ndsx_level, day_n)
    target = round(dmkt * workers * ratio)
    overridden = False
    override_val = _target_override(plan_guid, day_n)
    if override_val is not None:
        target = override_val
        overridden = True
    return {
        "target": target,
        "day_n": day_n,
        "ndsx_sec": round(ndsx_sec, 1),
        "ndsx_level": ndsx_level,
        "ratio": ratio,
        "overridden": overridden,
    }


def _me_first_hang(nhu_cau_me_id: str) -> Optional[date]:
    rows = db.query(
        "SELECT MIN(FirstHangDate) AS D FROM app.tPlanMaster WHERE NhuCauMe = ?",
        (nhu_cau_me_id,),
    )
    return rows[0]["D"] if rows and rows[0]["D"] else None


def _forecast_end_date(
    first_hang: date, slkh: int, last_day_output: int, cumulative_done: int,
    today: date, holidays: set,
) -> Optional[date]:
    """Ngày kết thúc thực tế = hôm nay + (remain / last_day_output), skip CN+lễ.

    Nếu plan đã xong → trả None.
    """
    remain = slkh - cumulative_done
    if remain <= 0:
        return today
    if last_day_output <= 0:
        return None  # chưa biết
    days_needed = math.ceil(remain / last_day_output)
    d = today + timedelta(days=1)
    remaining = days_needed
    while remaining > 0:
        if d.weekday() != 6 and d not in holidays:
            remaining -= 1
            if remaining == 0:
                return d
        d += timedelta(days=1)
    return d


# ============================================================
# TV-1 endpoint
# ============================================================
def _owe_pct(sam: float, qty: int, minutes: float, workers: int) -> float:
    """OWE (%) = SAM × SL đạt ÷ (phút làm việc × số CN) — cùng công thức với ước tính ở TV-1."""
    if not (sam and qty and minutes and workers):
        return 0.0
    return round(float(sam) * qty / (minutes * workers) * 100, 1)


def _plan_headcount_actual(plan_guid: Any, the_date: date) -> Optional[int]:
    """LĐ thực tế đã nhập cho (kế hoạch, ngày); None nếu chưa nhập hoặc DB chưa migration 027."""
    try:
        rows = db.query(
            "SELECT Headcount FROM app.tPlanDailyHeadcount WHERE PlanMaster_guid = ? AND ShtDate = ?",
            (plan_guid, the_date),
        )
    except Exception:  # noqa: BLE001 — bảng chưa tạo thì giữ hành vi cũ
        return None
    return int(rows[0]["Headcount"]) if rows else None


class HeadcountIn(BaseModel):
    mono: str = Field(..., min_length=1, max_length=100)
    date: date
    headcount: Optional[int] = Field(None, ge=1, le=500)   # None = xoá, về LĐ định biên


@router.put("/api/tv1/headcount")
def api_tv1_headcount(body: HeadcountIn, request: Request):
    """Lưu LĐ thực tế (CN trực tiếp + gián tiếp) của kế hoạch đang mở trên TV-1 cho 1 ngày.

    TV không đăng nhập; nếu trình duyệt có cookie đăng nhập thì ghi tên người sửa.
    Ghi thành công -> middleware xoá cache response TV, lần tải sau OWE tính theo số mới.
    """
    from .flat_tv import PREFIX
    if body.mono.startswith(PREFIX):
        raise HTTPException(400, "Chuyền bệt lấy lao động từ báo cáo 2H, không nhập ở đây")
    plan = _resolve_plan_full(body.mono)
    guid = plan["PlanMaster_guid"]
    if body.headcount is None:
        db.execute("DELETE FROM app.tPlanDailyHeadcount WHERE PlanMaster_guid = ? AND ShtDate = ?",
                 (guid, body.date))
    else:
        user = auth.get_session_user(request)
        by = (user or {}).get("UserID") or "tv"
        db.execute(
            "UPDATE app.tPlanDailyHeadcount SET Headcount = ?, MONo = ?, UpdatedAt = SYSDATETIME(), "
            "UpdatedBy = ? WHERE PlanMaster_guid = ? AND ShtDate = ?; "
            "IF @@ROWCOUNT = 0 INSERT INTO app.tPlanDailyHeadcount "
            "(PlanMaster_guid, ShtDate, MONo, Headcount, UpdatedBy) VALUES (?, ?, ?, ?, ?);",
            (body.headcount, body.mono, by, guid, body.date,
             guid, body.date, body.mono, body.headcount, by),
        )
    return {"ok": True, "mono": body.mono, "date": body.date.isoformat(), "headcount": body.headcount}


class HourlyActionIn(BaseModel):
    mono: str = Field(..., min_length=1, max_length=100)
    date: date
    slot: int = Field(..., ge=1, le=5)
    root_cause: str = Field("", max_length=500)
    cap_action: str = Field("", max_length=500)


@router.put("/api/tv1/hourly-action")
def api_tv1_hourly_action(body: HourlyActionIn, request: Request):
    """Nguyên nhân / HĐKP của 1 mốc giờ, nhập từ nút trên TV-1 (cùng bảng với trang /entry).

    Cả hai ô trống = xoá mốc đó. Ghi thành công -> middleware xoá cache, TV-1 hiện ngay.
    """
    from .entry import save_hourly_actions
    from .flat_tv import PREFIX
    if body.mono.startswith(PREFIX):
        raise HTTPException(400, "Chuyền bệt lấy HĐKP từ báo cáo 2H, không nhập ở đây")
    plan = _resolve_plan_full(body.mono)
    user = auth.get_session_user(request)
    save_hourly_actions(
        plan["PlanMaster_guid"], plan["LineNoOut"], body.date,
        [(body.slot, body.root_cause, body.cap_action)],
        (user or {}).get("UserID") or "tv",
    )
    return {"ok": True, "slot": body.slot}


@router.get("/api/tv1")
def api_tv1(
    mono: str = Query(..., description="MONo full string"),
    the_date: date = Query(..., alias="date"),
):
    return _cached_response("tv1", mono, the_date, lambda: _api_tv1_impl(mono, the_date))


def _api_tv1_impl(mono: str, the_date: date):
    from .flat_tv import PREFIX, dashboard
    if mono.startswith(PREFIX):
        return dashboard(1, mono, the_date)

    plan = _resolve_plan_full(mono)
    holidays = get_holidays()
    first_hang = plan["FirstHangDate"]
    first_hang_me = plan.get("MeFirstHangDate") or first_hang
    slkh = int(plan["SLKH"] or 0)
    dmkt = plan["DMKT"] or 0
    ld = plan["LDBienChe"] or 0
    sam = plan["SAM"] or 0
    owe_target_pct = (plan["OWE_Target"] * 100) if plan["OWE_Target"] else 85.0

    # Sản lượng TV-1 = bước cuối cụm 6 trong cấu hình, cộng mọi trạm (bàn QC song song),
    # không phụ thuộc StRole=13 / IsLastSeq. Bulk: 1 query thay vì 4.
    qc_filter = _tv1_qc_filter(mono, plan)
    kcs = _kcs_bulk(mono, the_date, qc_filter)
    cum_qty = kcs["cum"]["Qty"]
    today_qty = kcs["today"]["Qty"]
    last_day_output = kcs["last_day_output"]
    actual_slots = kcs["hourly"]

    workers = _workers_count(mono, the_date, ld_bien_che=ld)
    tgt = compute_day_target(first_hang_me, the_date, dmkt,
                             plan["PhanLoaiDH"], workers, holidays,
                             plan_guid=plan["PlanMaster_guid"])
    daily_aim = tgt["target"]

    last_cluster = _configured_last_cluster(plan)
    kcs_carryover = int((last_cluster or {}).get("CarryoverQty") or 0)
    cumulative_display = cum_qty + kcs_carryover

    # WIP = luỹ kế cụm đầu − luỹ kế cụm 6 (= cum_qty của TV-1)
    wip = 0
    first_cluster = next((c for c in plan["Cluster"] if c["Role"] == "first"), None)
    if first_cluster:
        # Cụm đầu vào phải cùng đơn vị đếm với C6/KCS: chỉ lấy SeqNo đầu
        # (IsCombine=0). Nếu lấy cả các bước combine, min() có thể thấp giả
        # tạo và làm WIP bị clamp về 0 dù C1 thực tế lớn hơn C6.
        in_qty = _scan_count_for_cluster(
            mono,
            first_cluster["RouteStepOdr"],
            first_hang,
            the_date,
            head_only=True,
        )
        wip = max(in_qty - cum_qty, 0)

    # Takt
    takt_kh = round(WORK_SECONDS_PER_DAY / daily_aim) if daily_aim else 0
    elapsed = _elapsed_work_seconds() if the_date == date.today() else WORK_SECONDS_PER_DAY
    takt_real = round(elapsed / today_qty) if today_qty else 0

    # TPT (phút)
    tpt_min = round((wip + 1) * takt_real / 60) if takt_real else 0

    # OWE = SAM × SL đạt ÷ (phút làm việc × số CN). Phút làm việc: hôm nay = tính đến hiện tại
    # (7:30–17:00, trừ nghỉ), ngày cũ = 492. Số CN: LĐ thực tế nhập trên TV-1 nếu có, không thì
    # LĐ dùng cho mục tiêu (định biên).
    headcount_actual = _plan_headcount_actual(plan["PlanMaster_guid"], the_date)
    owe_workers = headcount_actual or workers
    owe_minutes = elapsed / 60 if the_date == date.today() else WORK_MINUTES_PER_DAY
    owe_pct = _owe_pct(sam, today_qty, owe_minutes, owe_workers)

    # End dates
    plan_daily_aim = int(plan["DailyAim"] or 0)
    end_target = compute_end_date(first_hang, slkh, plan_daily_aim, holidays)
    end_actual = _forecast_end_date(first_hang, slkh, last_day_output,
                                    cumulative_display, the_date, holidays)

    # Hourly target + actual
    target_slots = _hourly_target(daily_aim)
    if the_date < date.today():
        overtime_percent = _historical_overtime_percent(plan["NhuCauMe"], the_date)
        if overtime_percent is not None:
            actual_slots = _allocate_historical_output(today_qty, overtime_percent)

    hdkp = db.query(
        "SELECT Slot, RootCause, CAPAction FROM app.tHourlyAction "
        "WHERE PlanMaster_guid = ? AND ShtDate = ? ORDER BY Slot",
        (plan["PlanMaster_guid"], the_date),
    )

    ma_don_kh = plan["SoDonHang"].lstrip("#")
    latest_demand = (plan.get("LatestDemand") or plan["SoDonHang"] or "").lstrip("#")
    latest_demand_from = None
    child = _child_demand_for_date(plan.get("NhuCauMe"), the_date)
    if child:
        latest_demand = (child["DemandNo"] or "").lstrip("#") or latest_demand
        prod = child.get("ProdDate")
        latest_demand_from = prod.isoformat() if hasattr(prod, "isoformat") else prod

    return {
        "header": {
            "Tổ": plan["LineNoOut"],
            "MaDonKH": ma_don_kh,
            "LatestDemand": latest_demand,
            "LatestDemandFrom": latest_demand_from,
            "MONo": mono,
            "StyleNo": plan["StyleNo"],
            "Customer": plan["Customer"],
            "FirstHangDate": first_hang.isoformat(),
            "Workers": workers,
            "WIP": wip,
            "TPT": tpt_min,
            "PhanLoaiDH": plan["PhanLoaiDH"],
            "DailyAim": daily_aim,
        },
        "hero": {
            "SLKH": slkh,
            "TH": cumulative_display,
            "Remain": max(slkh - cumulative_display, 0),
            "Pct": round(cumulative_display / slkh * 100, 1) if slkh else 0,
        },
        "stats": {
            "DayQty": {"KH": daily_aim, "TH": today_qty,
                       "Pct": round(today_qty / daily_aim * 100, 1) if daily_aim else 0},
            "Takt": {"KH": takt_kh, "TT": takt_real,
                     "Pct": round(takt_kh / takt_real * 100, 1) if takt_real else 0},
            "OWE": {"Pct": owe_pct, "Target": round(owe_target_pct, 1),
                    # Đầu vào để TV-1 ước tính OWE khi đang nhập LĐ thực tế (chưa lưu).
                    "SAM": sam, "Qty": today_qty, "Minutes": round(owe_minutes, 2),
                    "Workers": owe_workers, "WorkersPlan": workers,
                    "WorkersActual": headcount_actual},
            "DefectRate": None,
            "EndDay": {
                "Target": end_target.strftime("%d-%m") if end_target else None,
                "Actual": end_actual.strftime("%d-%m") if end_actual else None,
                "DiffDays": (end_actual - end_target).days if end_target and end_actual else None,
            },
        },
        "hours": [
            {"label": SLOT_LABELS[i][0], "kh": target_slots[i], "th": actual_slots[i + 1]}
            for i in range(5)
        ],
        "hdkp": [dict(r) for r in hdkp],
        "pos": plan["POs"],
        "total_po_qty": sum(int(r["Qty"]) for r in plan["POs"]),
    }


@router.get("/api/tv1/qc")
def api_tv1_qc(
    mono: str = Query(...),
    the_date: date = Query(..., alias="date"),
):
    """Lazy-loaded defect rate from QLCL — called separately so TV-1 renders instantly."""
    from .flat_tv import PREFIX
    if mono.startswith(PREFIX):
        # Chuyền bệt: tỉ lệ lỗi đã tính từ Sheet trong /api/tv1; trả rỗng để TV-1 giữ nguyên giá trị đó.
        return {}
    kcs_today = _output_kcs(mono, the_date, the_date, _tv1_qc_filter(mono))
    # QLCL tạm tắt: số lỗi lấy từ Sheet theo Nhu cầu mẹ gán tay (giống TV-3). Bật lại khi QLCL sẵn sàng:
    # qc = _fetch_qlcl_tv3(mono, the_date)
    # total_loi = qc.get("total_loi", 0) if qc.get("found") else 0
    from .hanging_sheet import tv3_quality
    q, _ = tv3_quality(mono, the_date, parse_mono(mes_scope.scope(mono).mono)["LineNo"])
    total_loi = q["defects_day"]
    if total_loi is None:
        return {}  # chưa gán / chưa có báo cáo: giữ ô tỉ lệ lỗi trống thay vì báo 0%
    defect_rate = round(total_loi / kcs_today["Qty"] * 100, 1) if kcs_today["Qty"] else 0
    return {"DefectRate": {"Pct": defect_rate, "Threshold": 5}}


# ============================================================
# TV-2 endpoint — 6 cluster cards + bar chart
# ============================================================
@router.get("/api/tv2")
def api_tv2(
    mono: str = Query(..., description="MONo full string"),
    the_date: date = Query(..., alias="date"),
):
    return _cached_response("tv2", mono, the_date, lambda: _api_tv2_impl(mono, the_date))


def _api_tv2_impl(mono: str, the_date: date):
    from .flat_tv import PREFIX, dashboard
    if mono.startswith(PREFIX):
        return dashboard(2, mono, the_date)
    plan = _resolve_plan_full(mono)
    holidays = get_holidays()
    first_hang = plan["FirstHangDate"]
    first_hang_me = _me_first_hang(plan["NhuCauMe"]) or first_hang
    dmkt = plan["DMKT"] or 0
    ld = plan["LDBienChe"] or 0
    workers = _workers_count(mono, the_date, ld_bien_che=ld)
    # Full-day target comes from the production curve; TV-2 target line shows
    # cumulative target up to the current reporting milestone.
    tgt = compute_day_target(first_hang_me, the_date, dmkt,
                             plan["PhanLoaiDH"], workers, holidays,
                             plan_guid=plan["PlanMaster_guid"])
    target_full_day = tgt["target"]
    target_cutoff_slot, target_cutoff_label = _target_cutoff_slot(the_date)
    target_current = _target_until_cutoff(target_full_day, target_cutoff_slot)

    # Tính qty/ngày + lũy kế cho từng cụm 1..6 — scan (SeqNo, ngày) lấy 1 lần cho cả route.
    clusters_data = []
    out_cluster = _configured_last_cluster(plan)
    sc = mes_scope.scope(mono)
    steps = _route_steps(mes_scope.route_for(sc))
    cum_lo = first_hang
    daily = (_seq_daily(sc, min(cum_lo, the_date) if cum_lo else None, the_date)
             if any((c["RouteStepOdr"] or 0) > 0 for c in plan["Cluster"]) else {})
    for c in sorted(plan["Cluster"], key=lambda x: x["ClusterOrder"]):
        odr = c["RouteStepOdr"]
        role = c["Role"]
        # Cụm ra sản lượng: chia ngày giao nhau (tách nhu cầu mẹ) như TV-1.
        is_out = out_cluster is not None and c["ClusterOrder"] == out_cluster["ClusterOrder"]
        if odr < 0:
            quantities = db.query(
                "SELECT ISNULL(SUM(CASE WHEN r.ReportDate=? THEN r.Qty ELSE 0 END),0) AS DayQty, "
                "ISNULL(SUM(r.Qty),0) AS CumQty FROM app.tFlatReport r "
                "JOIN app.tFlatOperation o ON o.ID=r.OperationID "
                "WHERE o.ID=? AND o.NhuCauMe=? AND r.ReportDate<=?",
                (the_date, -odr, plan['NhuCauMe'], the_date),
            )[0]
            today_qty, cum_qty = quantities['DayQty'], quantities['CumQty']
        elif role == "last" and not odr:
            today_qty = _output_kcs(mono, the_date, the_date)["Qty"]
            cum_qty = _output_kcs(mono, first_hang, the_date)["Qty"]
        else:
            seqs = _cluster_seqs(steps, odr)
            today_qty = _cluster_count(daily, seqs, sc, the_date, the_date, alloc=is_out)
            cum_qty = _cluster_count(daily, seqs, sc, cum_lo, the_date, alloc=is_out)
        cluster_carryover = int(c.get("CarryoverQty") or 0)
        clusters_data.append({
            "Order": c["ClusterOrder"],
            "Role": role,
            "Label": (c["GroupLabel"] or f"Cụm {c['ClusterOrder']}") + (" · Chuyền bệt" if odr < 0 else ""),
            "RouteStepOdr": odr,
            "QtyToday": today_qty,
            "Cumulative": cum_qty + cluster_carryover,
            "Pass": today_qty >= target_current,
        })

    # Y-axis max cho chart = max(values + target) × 1.15, làm tròn lên 50
    all_qtys = [c["QtyToday"] for c in clusters_data] + [target_current]
    max_val = max(all_qtys) if all_qtys else 100
    y_max = ((int(max_val * 1.15) // 50) + 1) * 50

    # Mã đơn KH
    ma_don_kh = plan["SoDonHang"].lstrip("#")

    return {
        "header": {
            "Tổ": plan["LineNoOut"],
            "MaDonKH": ma_don_kh,
            "MONo": mono,
            "StyleNo": plan["StyleNo"],
            "Customer": plan["Customer"],
            "FirstHangDate": first_hang.isoformat(),
            "Workers": workers,
            "Target": target_current,
            "TargetFullDay": target_full_day,
            "TargetCutoffSlot": target_cutoff_slot,
            "TargetCutoffLabel": target_cutoff_label,
        },
        "clusters": clusters_data,
        "target": target_current,
        "target_full_day": target_full_day,
        "target_cutoff_slot": target_cutoff_slot,
        "target_cutoff_label": target_cutoff_label,
        "y_max": y_max,
    }



# ============================================================
# TV-3 endpoint — QC chất lượng cuối chuyền
# ============================================================
@router.get("/api/tv3")
def api_tv3(
    mono: str = Query(..., description="MONo full string"),
    the_date: date = Query(..., alias="date"),
    source: Optional[str] = Query(None, description="qlcl = dữ liệu QC từ QLCL (trạm cụm 6)"),
):
    from .flat_tv import PREFIX, dashboard, _tv3_sheet
    if mono.startswith(PREFIX):
        return dashboard(3, mono, the_date)
    if source == "qlcl":
        return _api_tv3_qlcl(mono, the_date)
    # Mặc định: chất lượng từ Sheet báo cáo 2H theo Nhu cầu mẹ gán tay ở /admin/sheet-demand-map.
    from .hanging_sheet import tv3_quality
    plan = _resolve_plan_full(mono)
    first_hang = plan["FirstHangDate"]
    if hasattr(first_hang, "date"):
        first_hang = first_hang.date()
    # Số đạt vẫn lấy real-time từ MSD (cụm cuối cấu hình), chỉ phần lỗi lấy từ Sheet.
    final_cluster_qty = _daily_output_for_configured_last_cluster(plan, mono, the_date)
    q, meta = tv3_quality(mono, the_date, plan["LineNoOut"])
    out = {
        "header": {
            "To":            plan["LineNoOut"] or "—",
            "MaDonKH":       meta["sheet_demand"] or (plan["SoDonHang"] or "").lstrip("#"),
            "MONo":          mono,
            "StyleNo":       plan["StyleNo"] or "",
            "Customer":      plan["Customer"] or "",
            "LoaiHang":      plan.get("PhanLoaiDH") or "",
            "FirstHangDate": first_hang.isoformat() if first_hang else None,
            "Workers":       _workers_count(mono, the_date, ld_bien_che=plan["LDBienChe"] or 0),
            "ReportDate":    the_date.isoformat(),
        },
        "source": "hanging_sheet",
        "qc_status": q["status"],
        **meta,
    }
    _tv3_sheet(out, q, final_cluster_qty)
    return out


def _api_tv3_qlcl(mono: str, the_date: date):
    """TV-3 chuyền treo theo QLCL (?source=qlcl): chỉ lỗi do QC trạm cụm 6 (cuối chuyền) báo."""
    plan = _resolve_plan_full(mono)
    # FirstHangDate có thể là datetime.date, datetime.datetime, hoặc None
    first_hang_raw = plan["FirstHangDate"]
    if hasattr(first_hang_raw, "date"):          # datetime.datetime → date
        first_hang = first_hang_raw.date()
    else:
        first_hang = first_hang_raw              # datetime.date hoặc None
    ld = plan["LDBienChe"] or 0
    workers = _workers_count(mono, the_date, ld_bien_che=ld)

    # ── MES/MSD: Số đạt theo cụm cuối cấu hình ──────────────────────
    today_kcs = _output_kcs(mono, the_date, the_date)
    kcs_qty   = today_kcs["Qty"]   # số SP qua KCS của ngày chọn để cross-check
    final_cluster_qty = _daily_output_for_configured_last_cluster(plan, mono, the_date)
    final_cluster_slots = _hourly_output_for_configured_last_cluster(plan, mono, the_date)

    # Xác định slot hiện tại từ scan KCS gần nhất
    qc_seq_tv3, qc_stno_tv3 = _last_qc_filter(mono)
    sc = mes_scope.scope(mono)
    recent_scan_row = [] if not sc.covers(the_date) else db.query(
        f"""
        SELECT MAX(rw.BeginTime) AS BT
        FROM {{MES_DB}}.dbo.tRecentWork rw
        INNER JOIN {{MES_DB}}.dbo.tStation st ON rw.Station_guid = st.guid
        WHERE rw.SeqNo = ? AND st.StNo = ?
          AND {sc.mo()} = ? AND rw.ShtDate = ?
          AND CAST(rw.BeginTime AS DATE) = rw.ShtDate
        """,
        (qc_seq_tv3, qc_stno_tv3, sc.key, the_date),
    )
    last_scan_bt = recent_scan_row[0]["BT"] if recent_scan_row else None
    current_slot = _slot_from_time(last_scan_bt)

    # ── QLCL: lỗi do QC trạm cụm 6 báo (trạm "Odr N - ..." với N thuộc cụm 6) ──
    station_odrs = _last_cluster_route_odrs(plan, mono)
    qc_message = None
    if not station_odrs:
        qc = {"found": False}
        qc_message = "Chưa xác định được công đoạn cụm 6 trên route MES"
    else:
        qc = _fetch_qlcl_tv3(mono, the_date, station_odrs)
        if qc.get("error"):
            raise HTTPException(status_code=502, detail="Không kết nối được QLCL /api/tv3/qc-data")
        if not qc.get("found"):
            qc_message = "QLCL chưa có kế hoạch của MONo này"
    qc_found = qc.get("found", False)

    from .quality import inspection
    counts = inspection(final_cluster_qty, qc.get("total_loi") if qc_found else None)
    total_kiem, total_loi, ty_le_loi = counts['kiem'], counts['loi'], counts['pct']

    # Determine defect KPI status
    defect_target = 5.0  # %
    defect_status = ("pass" if ty_le_loi <= defect_target else "fail") if ty_le_loi is not None else None

    # Số cảnh báo hàng loạt
    canh_bao_list = qc.get("canh_bao", []) if qc_found else []

    qc_slot_errors = {
        int(s.get("slot")): int(s.get("loi") or 0)
        for s in qc.get("slots", [])
        if s.get("slot") is not None
    }

    slots = []
    for i, (label, _) in enumerate(SLOT_LABELS, start=1):
        dat = int(final_cluster_slots.get(i, 0) or 0)
        loi = int(qc_slot_errors.get(i, 0) or 0) if qc_found else None
        slots.append({
            "slot": i,
            "label": label,
            **inspection(dat, loi),
        })

    # Null-safe: SoDonHang và FirstHangDate có thể NULL trên một số plan
    ma_don_kh = (plan["SoDonHang"] or "").lstrip("#")

    return {
        "header": {
            "To":             plan["LineNoOut"] or "—",
            "MaDonKH":        ma_don_kh,
            "MONo":           mono,
            "StyleNo":        plan["StyleNo"] or "",
            "Customer":       plan["Customer"] or "",
            "LoaiHang":       plan.get("PhanLoaiDH") or "",
            "FirstHangDate":  first_hang.isoformat() if first_hang else None,
            "Workers":        workers,
        },
        "kpi": {
            # Tổng kiểm = số đạt MSD/MES + số sản phẩm lỗi QLCL.
            "TongDat":       final_cluster_qty,
            "TongKiem":      total_kiem,
            "TongLoi":       total_loi,
            "TyLeLoi":       ty_le_loi,
            "DefectTarget":  defect_target,
            "DefectStatus":  defect_status,
            "CanhBaoCount":  len(canh_bao_list),
            "CurrentSlot":   current_slot,
            # MES KCS để crosscheck
            "MES_KCS_Qty":   kcs_qty,
            "FinalClusterQty": final_cluster_qty,
        },
        # Biểu đồ theo giờ dùng cùng công thức đạt + lỗi như KPI ngày.
        "slots": slots,
        # Phân bổ bộ phận (donut)
        "bo_phan": qc.get("bo_phan", []),
        # Top 3 mã lỗi (column chart)
        "top3": qc.get("top3", []),
        # Combo table
        "combo": qc.get("combo", []),
        # Cảnh báo hàng loạt
        "canh_bao": canh_bao_list,
        # Meta
        "qc_source": "qlcl",
        "qc_stations": [f"Odr {n}" for n in station_odrs],
        "qc_message": qc_message,
    }


# ============================================================
# TV-4 endpoint — Lộ trình ra chuyền theo Nhu cầu mẹ
# ============================================================
def _as_date(v) -> Optional[date]:
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    return date.fromisoformat(str(v)[:10])


def _kcs_daily_for_me(nhu_cau_me_id: str, mono_list: list[str],
                      route_step_odr: int, from_date: date) -> dict[date, int]:
    """Sản lượng theo ngày (>= from_date) của TẤT CẢ con thuộc 1 NhuCauMe.

    Mỗi MONo lấy theo bước cuối cụm 6 giống TV-1 (_cluster6_qc_filter, cộng
    mọi trạm); fallback StRole=13 nếu cụm 6 không trỏ route MES.
    1 query / MONo cho cả khoảng ngày thay vì 1 query nặng / ngày.
    """
    daily: dict[date, int] = {}
    for mono in mono_list:
        if route_step_odr > 0:
            qc_seq, qc_stno = _cluster6_qc_filter(mono, route_step_odr)
        else:
            qc_seq, qc_stno = _last_qc_filter(mono)
        if qc_seq is None:
            continue
        st_sql, st_params = _station_clause(qc_stno)
        sc = mes_scope.scope(mono)
        win_sql, win_params = sc.qty_clause()
        rows = db.query(
            f"""
            SELECT rw.ShtDate, ISNULL(SUM(rw.Qty), 0) AS Q
            FROM {{MES_DB}}.dbo.tRecentWork rw
            INNER JOIN {{MES_DB}}.dbo.tStation st ON rw.Station_guid = st.guid
            WHERE {sc.mo()} = ? AND rw.SeqNo = ?{st_sql}
              AND rw.ShtDate >= ?{win_sql}
              AND rw.QcOdr = 0
              AND CAST(rw.BeginTime AS DATE) = rw.ShtDate
            GROUP BY rw.ShtDate
            """,
            (sc.key, qc_seq, *st_params, from_date, *win_params),
        )
        for r in rows:
            d = _as_date(r["ShtDate"])
            daily[d] = daily.get(d, 0) + sc.alloc(d, int(r["Q"] or 0))
    return daily


def _workers_for_me_day(
    nhu_cau_me_id: str, the_date: date, ld_default: int
) -> int:
    """LĐ ngày: dùng fallback chain giống TV-1 nhưng gom cho cả mẹ.

    1. tDailyHeadcount(date, line) override — nếu có
    2. LDBienChe (default từ NhuCauMe)
    3. COUNT DISTINCT EmpID từ tRecentWork (mọi MONo của mẹ)
    """
    # Override: lấy LineNo của 1 con bất kỳ làm key
    line_no_rows = db.query(
        "SELECT TOP 1 [LineNo] AS L FROM app.tPlanMaster WHERE NhuCauMe = ?",
        (nhu_cau_me_id,),
    )
    if line_no_rows:
        override = db.query(
            "SELECT Headcount FROM app.tDailyHeadcount WHERE ShtDate = ? AND [LineNo] = ?",
            (the_date, line_no_rows[0]["L"]),
        )
        if override:
            return int(override[0]["Headcount"])
    if ld_default:
        return int(ld_default)
    monos = db.query(
        "SELECT MONo FROM app.tPlanMaster WHERE NhuCauMe = ?",
        (nhu_cau_me_id,),
    )
    if not monos:
        return 0
    # Kế hoạch tách: MONo MSD gốc, chỉ tính ngày nằm trong khoảng dữ liệu của kế hoạch.
    scopes = [mes_scope.scope(r["MONo"]) for r in monos]
    live = [sc for sc in scopes if sc.covers(the_date)]
    by_col: dict[str, list[str]] = {}
    for sc in live:
        keys = by_col.setdefault(sc.mo(), [])
        if sc.key not in keys:
            keys.append(sc.key)
    if not by_col:
        return 0
    conds = " OR ".join(f"{col} IN ({','.join('?' * len(keys))})" for col, keys in by_col.items())
    rows = db.query(
        f"SELECT COUNT(DISTINCT rw.EmpID) AS N FROM {{MES_DB}}.dbo.tRecentWork rw "
        f"WHERE ({conds}) AND rw.ShtDate = ?",
        [k for keys in by_col.values() for k in keys] + [the_date],
    )
    return int(rows[0]["N"]) if rows else 0


@router.get("/api/tv4")
def api_tv4(
    mono: str = Query(..., description="MONo full string"),
    the_date: date = Query(..., alias="date"),
):
    return _cached_response("tv4", mono, the_date, lambda: _api_tv4_impl(mono, the_date))


def _api_tv4_impl(mono: str, the_date: date):
    from .flat_tv import PREFIX, dashboard
    if mono.startswith(PREFIX):
        return dashboard(4, mono, the_date)
    plan = _resolve_plan_full(mono)
    nhu_cau_me_id = plan["NhuCauMe"]
    holidays = get_holidays()

    # Mẹ aggregate
    me_rows = db.query(
        "SELECT SUM(CASE WHEN pm.SLKH + ISNULL(adj.AdjustmentQty, 0) < 0 THEN 0 "
        "                ELSE pm.SLKH + ISNULL(adj.AdjustmentQty, 0) END) AS Total, "
        "MIN(pm.FirstHangDate) AS FirstDate "
        "FROM app.tPlanMaster pm "
        "OUTER APPLY (SELECT SUM(pa.DeltaQty) AS AdjustmentQty "
        "             FROM app.tPlanAdjustment pa "
        "             WHERE pa.PlanMaster_guid = pm.PlanMaster_guid) adj "
        "WHERE pm.NhuCauMe = ?",
        (nhu_cau_me_id,),
    )
    total_slkh = int(me_rows[0]["Total"] or 0)
    first_hang_me = me_rows[0]["FirstDate"]

    dmkt = plan["DMKT"] or 0
    ld_default = plan["LDBienChe"] or 0
    phan_loai = plan["PhanLoaiDH"]

    # NĐSX cố định cho mẹ (tính theo LĐ biên chế)
    ndsx_sec = round(WORK_SECONDS_PER_DAY / (ld_default * dmkt), 1) if (ld_default and dmkt) else 0
    ndsx_level = _ndsx_level(phan_loai, ndsx_sec)

    first_hang_me = _as_date(first_hang_me)

    # Sản lượng theo ngày của mọi con — trạm cụm 6 (giống TV-1), 1 query / MONo
    monos = db.query(
        "SELECT MONo FROM app.tPlanMaster WHERE NhuCauMe = ?",
        (nhu_cau_me_id,),
    )
    mono_list = [r["MONo"] for r in monos]
    c6 = _configured_last_cluster(plan)
    c6_odr = int(c6["RouteStepOdr"] or 0) if c6 else 0
    daily_actual = _kcs_daily_for_me(nhu_cau_me_id, mono_list, c6_odr, first_hang_me)
    last_actual_date = max(daily_actual) if daily_actual else first_hang_me
    last_actual_date = max(last_actual_date, first_hang_me)

    # Preload lookups dùng trong vòng lặp ngày (tránh N query / ngày)
    curve = db.query(
        "SELECT DayN, Ratio FROM app.tProductionCurve "
        "WHERE Category = ? AND NDSXLevel = ? ORDER BY DayN",
        (phan_loai, ndsx_level),
    )
    overrides = db.query(
        "SELECT DayN, TargetQty FROM app.tTargetOverride "
        "WHERE PlanMaster_guid = ? ORDER BY DayN",
        (plan["PlanMaster_guid"],),
    )
    headcount: dict[date, int] = {}
    line_rows = db.query(
        "SELECT TOP 1 [LineNo] AS L FROM app.tPlanMaster WHERE NhuCauMe = ?",
        (nhu_cau_me_id,),
    )
    if line_rows:
        for r in db.query(
            "SELECT ShtDate, Headcount FROM app.tDailyHeadcount "
            "WHERE [LineNo] = ? AND ShtDate BETWEEN ? AND ?",
            (line_rows[0]["L"], first_hang_me, the_date),
        ):
            headcount[_as_date(r["ShtDate"])] = int(r["Headcount"])

    def _step_lookup(rows: list[dict], key: str, day_n: int):
        """Giá trị của dòng có DayN lớn nhất <= day_n (giống TOP 1 ... ORDER BY DayN DESC)."""
        val = None
        for r in rows:
            if r["DayN"] <= day_n:
                val = r[key]
            else:
                break
        return val

    def _ratio_for(day_n: int) -> float:
        if day_n < 1:
            return 0.0
        v = _step_lookup(curve, "Ratio", day_n)
        return float(v) if v is not None else 1.0

    def _workers_for(d: date) -> int:
        if d in headcount:
            return headcount[d]
        if ld_default:
            return int(ld_default)
        return _workers_for_me_day(nhu_cau_me_id, d, ld_default)

    # Show until: max(SoCaKH, last_actual_date, the_date) + tiny buffer
    stop_date = max(last_actual_date, the_date)

    days = []
    cum_target = 0
    cum_actual = 0
    day_n = 1
    cur_date = first_hang_me
    day_100_pct = None
    day_ratio_1 = None

    while day_n <= 80:  # safety cap
        # Skip CN + lễ
        while cur_date.weekday() == 6 or cur_date in holidays:
            cur_date += timedelta(days=1)

        is_past = cur_date <= the_date
        workers = _workers_for(cur_date) if is_past else ld_default
        ratio = _ratio_for(day_n)
        target = round(dmkt * workers * ratio) if workers else 0
        override_val = _step_lookup(overrides, "TargetQty", day_n)
        if override_val is not None:
            target = int(override_val)
        actual = daily_actual.get(cur_date, 0) if is_past else None

        cum_target += target
        if actual is not None:
            cum_actual += actual

        pct = round(actual / target * 100, 1) if (actual is not None and target) else None

        if day_ratio_1 is None and ratio >= 1.0:
            day_ratio_1 = day_n
        if day_100_pct is None and cum_target >= total_slkh:
            day_100_pct = day_n

        days.append({
            "DayN": day_n,
            "Date": cur_date.isoformat(),
            "Workers": workers,
            "TargetNS": target,
            "Actual": actual,
            "CumTarget": cum_target,
            "CumActual": cum_actual,
            "Ratio": round(ratio, 4),
            "Pct": pct,
            "IsPast": is_past,
            "IsCurrent": cur_date == the_date,
        })

        # Stop condition: đã qua SoCaKH VÀ qua ngày actual cuối VÀ qua ngày đang xem
        if (day_100_pct is not None and cur_date >= stop_date):
            break

        day_n += 1
        cur_date += timedelta(days=1)

    return {
        "header": {
            "Tổ": plan["LineNoOut"],
            "MaDonKH": plan["SoDonHang"].lstrip("#"),
            "StyleNo": plan["StyleNo"],
            "Customer": plan["Customer"],
            "SLKH": total_slkh,
            "DMKT": dmkt,
            "PhanLoaiDH": phan_loai,
            "NDSXSec": ndsx_sec,
            "NDSXLevel": ndsx_level,
            "LDBienChe": ld_default,
            "FirstHangDate": first_hang_me.isoformat(),
            "SoCaKH": day_100_pct or len(days),
            "DayRatio1": day_ratio_1,
        },
        "days": days,
        "current_day_n": next(
            (d["DayN"] for d in days if d["IsCurrent"]), None
        ),
    }
