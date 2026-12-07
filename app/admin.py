"""Admin router for setup and master-data CRUD."""
from __future__ import annotations

import csv
import io
import json
import logging
import math
import os
import re
import threading
import time
import urllib.request
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, ConfigDict, Field

from . import auth, db, mes_scope
from .settings import APP_UNIT

# URL base app QLCL — dùng để lấy danh mục loại hàng và đồng bộ kế hoạch
QLCL_API_URL = os.environ.get("QLCL_API_URL", "http://localhost:8008")
# API key để xác thực với QLCL server (phải trùng với QLCL_API_KEY bên QLCL)
QLCL_API_KEY = os.environ.get("QLCL_API_KEY", "")
QLCL_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/126.0.0.0 Safari/537.36"
)

_qlcl_sync_state: dict = {"status": "idle"}


def _background_sync_plan_to_qlcl(plan_master_guid: str | None = None) -> None:
    """Fire-and-forget: push plan to QLCL + refresh QC employee assignments.

    Runs in a daemon thread so the user request returns immediately.
    Errors are logged, never raised back to the caller.
    """
    def _run() -> None:
        try:
            _do_sync_to_qlcl()
        except Exception:
            logger.warning("Background plan→QLCL sync failed", exc_info=True)
        try:
            _do_sync_qc_employees_to_qlcl(plan_master_guid)
        except Exception:
            logger.warning("Background QC employee sync failed", exc_info=True)
    threading.Thread(target=_run, name="bg-plan-sync", daemon=True).start()


def _background_backfill_output(monos: list[str]) -> None:
    """Đẩy lại toàn bộ sản lượng ngày của các MONo (sau tách / sửa ngày giao nhau)."""
    def _run() -> None:
        try:
            _backfill_output_to_qlcl(monos)
        except Exception:
            logger.warning("Background output backfill failed for %s", monos, exc_info=True)
    threading.Thread(target=_run, name="bg-output-backfill", daemon=True).start()


BASE_DIR = Path(__file__).resolve().parent.parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

router = APIRouter(
    prefix="/admin",
    tags=["admin"],
    dependencies=[Depends(auth.require_admin)],
)

# Tạm: dùng admin cho audit cols. Sau này thay bằng session/JWT.


class AdminModel(BaseModel):
    model_config = ConfigDict(populate_by_name=True)


def _actor_id(user: dict) -> str:
    return str(user.get("UserID") or "admin")


def _qlcl_base_url() -> str:
    base = (QLCL_API_URL or "").strip()
    if base and not base.startswith(("http://", "https://")):
        base = f"https://{base}"
    return base.rstrip("/")


def _qlcl_request(path: str, *, method: str = "GET", data: bytes | None = None) -> urllib.request.Request:
    req = urllib.request.Request(f"{_qlcl_base_url()}{path}", data=data, method=method)
    req.add_header("Accept", "application/json")
    req.add_header("Accept-Language", "vi-VN,vi;q=0.9,en-US;q=0.8,en;q=0.7")
    req.add_header("User-Agent", QLCL_USER_AGENT)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    if QLCL_API_KEY:
        req.add_header("X-API-Key", QLCL_API_KEY)
    return req

# Chỉ hiện MONo có scan đầu tiên (MIN ShtDate) từ ngày này trở đi.
PLAN_CANDIDATE_START_DATE = date(2026, 4, 18)
PLAN_CANDIDATE_CACHE_TTL_SECONDS = 60
_plan_candidate_cache: dict[str, Any] = {"expires_at": 0.0, "rows": None}

# Regex parse Tổ từ MONo prefix (handle 'LINE 1 #', 'LINE; 1- #', 'LINE; 6-#')
_RE_LINE_NUM = re.compile(r"LINE\W*?(\d+)", re.IGNORECASE)
_RE_LEAD_DIGITS = re.compile(r"(\d+)")
# Số tổ tối đa — dùng để phân biệt số tổ với mã hàng trong format StyleNo-LineNo
_MAX_LINE_NO = 99


def parse_mono(mono: str) -> dict[str, Any]:
    """Tách MONo -> {LineNo, SoDonHang, StyleNo}.

    Hỗ trợ 2 format:

    Format 1 — có từ "LINE" (cũ):
        'LINE 3 #324230-4'  -> LineNo=3, SoDonHang='#324230-4', StyleNo='324230'
        'LINE; 6-#D093-6'   -> LineNo=6, SoDonHang='#D093-6',   StyleNo='D093'

    Format 2 — không có "LINE" (mới): [#]StyleNo-LineNo[-Repeat]
        '376556-5'    -> LineNo=5, SoDonHang='376556-5',   StyleNo='376556'
        '#D093-6'     -> LineNo=6, SoDonHang='#D093-6',    StyleNo='D093'
        '376556-5-2'  -> LineNo=5, SoDonHang='376556-5-2', StyleNo='376556'  (lần 2)
        'HWP100-1'    -> LineNo=1, SoDonHang='HWP100-1',   StyleNo='HWP100'
        '324212'      -> LineNo=None  (không đủ thông tin, bỏ qua)
    """
    if not mono:
        return {"LineNo": None, "SoDonHang": None, "StyleNo": None}

    # --- Format 1: có "LINE" ---
    m_line = _RE_LINE_NUM.search(mono)
    if m_line:
        line_no = int(m_line.group(1))
        so_dh = mono[mono.index("#"):] if "#" in mono else None
        style = None
        if so_dh:
            m_st = _RE_LEAD_DIGITS.match(so_dh.lstrip("#"))
            style = m_st.group(1) if m_st else None
        return {"LineNo": line_no, "SoDonHang": so_dh, "StyleNo": style}

    # --- Format 2: [#]StyleNo-LineNo[-Repeat] ---
    so_dh   = mono                      # SoDonHang = MONo chính nó
    stripped = mono.lstrip("#").strip()
    parts    = stripped.split("-")

    line_no = None
    style   = None

    if len(parts) >= 2:
        last        = parts[-1]
        second_last = parts[-2]

        if (last.isdigit() and second_last.isdigit()
                and 1 <= int(second_last) <= _MAX_LINE_NO):
            # Dạng StyleNo-LineNo-Repeat (vd 376556-5-2)
            line_no = int(second_last)
            style   = "-".join(parts[:-2]) or None
        elif last.isdigit() and 1 <= int(last) <= _MAX_LINE_NO:
            # Dạng StyleNo-LineNo (vd 376556-5)
            line_no = int(last)
            style   = "-".join(parts[:-1]) or None
        # else: không nhận ra được tổ → line_no=None, bỏ qua ở bước lọc

    return {"LineNo": line_no, "SoDonHang": so_dh, "StyleNo": style or stripped or None}


def _clear_plan_candidate_cache() -> None:
    _plan_candidate_cache["expires_at"] = 0.0
    _plan_candidate_cache["rows"] = None


def get_holidays() -> set[date]:
    rows = db.query("SELECT HolidayDate FROM app.tHoliday")
    return {r["HolidayDate"] for r in rows}


def compute_end_date(
    first_hang: Optional[date],
    slkh: Optional[int],
    daily_aim: Optional[int],
    holidays: set[date],
) -> Optional[date]:
    """Ngày kết thúc dự kiến = FirstHangDate + ceil(SLKH/DailyAim), skip CN + lễ."""
    if not first_hang or not slkh or not daily_aim or daily_aim <= 0:
        return None
    days_needed = math.ceil(slkh / daily_aim)
    d = first_hang
    remaining = days_needed
    # Sun = weekday() == 6
    while remaining > 0:
        if d.weekday() != 6 and d not in holidays:
            remaining -= 1
            if remaining == 0:
                return d
        d += timedelta(days=1)
    return d


# ============================================================
# Pages
# ============================================================
@router.get("")
@router.get("/")
def admin_home(request: Request):
    return templates.TemplateResponse(
        "admin/home.html", {"request": request, "user": request.state.current_user}
    )


@router.get("/holiday")
def page_holiday(request: Request):
    return templates.TemplateResponse(
        "admin/holiday.html", {"request": request, "user": request.state.current_user}
    )


@router.get("/demand")
def page_demand(request: Request):
    return templates.TemplateResponse(
        "admin/plan.html", {"request": request, "user": request.state.current_user}
    )


@router.get("/sam")
def page_sam(request: Request):
    return templates.TemplateResponse(
        "admin/sam.html", {"request": request, "user": request.state.current_user}
    )


@router.get("/user")
def page_user(request: Request):
    return templates.TemplateResponse(
        "admin/user.html", {"request": request, "user": request.state.current_user}
    )


@router.get("/plan")
def page_plan(request: Request):
    return RedirectResponse(url="/admin/demand", status_code=307)


# ============================================================
# Checklist API — tổng quan trạng thái setup
# ============================================================
@router.get("/api/checklist")
def api_checklist():
    """Trả về số lượng record mỗi bảng master data để hiển thị checklist."""
    counts = {}
    tables = {
        "holiday": "SELECT COUNT(*) AS c FROM app.tHoliday",
        "demand":  "SELECT COUNT(*) AS c FROM app.tDemandRoot",
        "plan":    "SELECT COUNT(*) AS c FROM app.tPlanMaster",
        "cluster": "SELECT COUNT(*) AS c FROM app.tClusterStationConfig",
        "sam":     "SELECT COUNT(*) AS c FROM app.tSAM",
        "user":    "SELECT COUNT(*) AS c FROM app.tUser",
    }
    for key, sql in tables.items():
        try:
            rows = db.query(sql)
            counts[key] = rows[0]["c"] if rows else 0
        except Exception:
            counts[key] = -1  # error
    return counts


# ============================================================
# M1 — Holiday
# ============================================================
class HolidayIn(AdminModel):
    holiday_date: date = Field(..., alias="HolidayDate")
    description: Optional[str] = Field(None, alias="Description")

@router.get("/api/holiday")
def api_holiday_list():
    return db.query(
        "SELECT CONVERT(varchar(10), HolidayDate, 120) AS HolidayDate, "
        "Description, CreatedBy, "
        "CONVERT(varchar(19), CreatedAt, 120) AS CreatedAt "
        "FROM app.tHoliday ORDER BY HolidayDate"
    )


@router.post("/api/holiday")
def api_holiday_create(body: HolidayIn, user: dict = Depends(auth.require_admin)):
    try:
        with db.get_conn() as conn:
            cur = conn.cursor()
            cur.execute(
                "INSERT INTO app.tHoliday (HolidayDate, Description, CreatedBy) "
                "VALUES (?, ?, ?)",
                (body.holiday_date, body.description, _actor_id(user)),
            )
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"Lưu thất bại: {exc}") from exc
    return {"ok": True}


@router.delete("/api/holiday/{holiday_date}")
def api_holiday_delete(holiday_date: date):
    with db.get_conn() as conn:
        cur = conn.cursor()
        cur.execute("DELETE FROM app.tHoliday WHERE HolidayDate = ?", (holiday_date,))
        n = cur.rowcount
    if n == 0:
        raise HTTPException(404, "Không tìm thấy ngày")
    return {"ok": True, "deleted": n}


# ============================================================
# M2 — DemandRoot (Nhu cầu mẹ)
# ============================================================
@router.get("/api/demand/candidates")
def api_demand_candidates():
    """Trả về các NhuCauCon (tPlanMaster) chưa được gán làm NhuCauMe.

    User pick từ list này → tự lấy StyleNo + LineNo + lấy NhuCauMe = SoDonHang.
    """
    sql = """
        SELECT pm.SoDonHang, pm.StyleNo, pm.[LineNo] AS LineNoOut,
               pm.MONo,
               CASE WHEN pm.SLKH + ISNULL(adj.AdjustmentQty, 0) < 0 THEN 0
                    ELSE pm.SLKH + ISNULL(adj.AdjustmentQty, 0) END AS SLKH,
               pm.DailyAim, pm.Customer,
               CONVERT(varchar(10), pm.FirstHangDate, 120) AS FirstHangDate
        FROM app.tPlanMaster pm
        OUTER APPLY (
            SELECT SUM(pa.DeltaQty) AS AdjustmentQty
            FROM app.tPlanAdjustment pa
            WHERE pa.PlanMaster_guid = pm.PlanMaster_guid
        ) adj
        WHERE NOT EXISTS (
            SELECT 1 FROM app.tDemandRoot dr WHERE dr.NhuCauMe = pm.SoDonHang
        )
        ORDER BY pm.FirstHangDate, pm.[LineNo], pm.SoDonHang
    """
    return db.query(sql)


@router.get("/api/demand")
def api_demand_list():
    return db.query(
        "SELECT NhuCauMe, StyleNo, SLKH, ChildCount, DMKT, PhanLoaiDH, "
        "[LineNo] AS LineNoOut, LDBienChe, LuyKeChuyenTiep, Notes, CreatedBy, "
        "ISNULL([Status], 'active') AS Status, "
        "CONVERT(varchar(10), EarliestFirstHangDate, 120) AS EarliestFirstHangDate, "
        "CONVERT(varchar(19), CreatedAt, 120) AS CreatedAt, "
        "CONVERT(varchar(19), UpdatedAt, 120) AS UpdatedAt "
        "FROM app.vDemandRoot ORDER BY StyleNo, NhuCauMe"
    )


class DemandIn(AdminModel):
    """Form NhuCauMe: chỉ cần pick 1 NhuCauCon + 3 trường nghiệp vụ.

    StyleNo + LineNo sẽ auto-derive từ NhuCauCon được pick (cùng tổ).
    """
    nhu_cau_me: str = Field(..., alias="NhuCauMe")  # = SoDonHang của con đầu
    dmkt: float = Field(..., alias="DMKT", gt=0)
    phan_loai: str = Field(..., alias="PhanLoaiDH")
    ld_bien_che: int = Field(..., alias="LDBienChe", gt=0)
    luy_ke_chuyen_tiep: int = Field(0, alias="LuyKeChuyenTiep", ge=0)
    notes: Optional[str] = Field(None, alias="Notes")

@router.post("/api/demand")
def api_demand_create(body: DemandIn, user: dict = Depends(auth.require_admin)):
    if body.phan_loai not in ("Đặc biệt", "Mới", "Lặp lại", "Vest"):
        raise HTTPException(400, "Phân loại không hợp lệ")

    # Auto-derive StyleNo + LineNo từ NhuCauCon
    child = db.query(
        "SELECT TOP 1 PlanMaster_guid, StyleNo, [LineNo] AS LineNoOut "
        "FROM app.tPlanMaster WHERE SoDonHang = ?",
        (body.nhu_cau_me,),
    )
    if not child:
        raise HTTPException(
            400, f"Không tìm thấy NhuCauCon `{body.nhu_cau_me}`. Tạo NhuCauCon trước."
        )
    c = child[0]

    try:
        with db.get_conn() as conn:
            cur = conn.cursor()
            cur.execute(
                "INSERT INTO app.tDemandRoot "
                "(NhuCauMe, StyleNo, DMKT, PhanLoaiDH, [LineNo], "
                "LDBienChe, LuyKeChuyenTiep, Notes, CreatedBy) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (body.nhu_cau_me, c["StyleNo"], body.dmkt, body.phan_loai,
                 c["LineNoOut"], body.ld_bien_che, body.luy_ke_chuyen_tiep,
                 body.notes, _actor_id(user)),
            )
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"Lưu thất bại: {exc}") from exc
    # KHÔNG auto-link — user sẽ vào /admin/plan → Sửa → chọn NhuCauMe từ dropdown
    return {"ok": True}


class DemandUpdate(AdminModel):
    dmkt: float = Field(..., alias="DMKT", gt=0)
    phan_loai: str = Field(..., alias="PhanLoaiDH")
    ld_bien_che: int = Field(..., alias="LDBienChe", gt=0)
    luy_ke_chuyen_tiep: Optional[int] = Field(None, alias="LuyKeChuyenTiep", ge=0)
    notes: Optional[str] = Field(None, alias="Notes")

@router.put("/api/demand/{nhu_cau_me}")
def api_demand_update(nhu_cau_me: str, body: DemandUpdate, user: dict = Depends(auth.require_admin)):
    with db.get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            "UPDATE app.tDemandRoot SET "
            "DMKT = ?, PhanLoaiDH = ?, LDBienChe = ?, "
            "LuyKeChuyenTiep = COALESCE(?, LuyKeChuyenTiep), Notes = ?, "
            "UpdatedAt = SYSDATETIME(), UpdatedBy = ? "
            "WHERE NhuCauMe = ?",
            (body.dmkt, body.phan_loai, body.ld_bien_che,
             body.luy_ke_chuyen_tiep, body.notes,
             _actor_id(user), nhu_cau_me),
        )
        if cur.rowcount == 0:
            raise HTTPException(404, "Không tìm thấy Nhu cầu mẹ")
    return {"ok": True}


@router.delete("/api/demand/{nhu_cau_me}")
def api_demand_delete(nhu_cau_me: str, user: dict = Depends(auth.require_admin)):
    with db.get_conn() as conn:
        cur = conn.cursor()
        # Bỏ link FK trên con trước khi xoá mẹ
        cur.execute(
            "UPDATE app.tPlanMaster SET NhuCauMe = NULL, "
            "UpdatedAt = SYSDATETIME(), UpdatedBy = ? "
            "WHERE NhuCauMe = ?",
            (_actor_id(user), nhu_cau_me),
        )
        cur.execute("DELETE FROM app.tDemandRoot WHERE NhuCauMe = ?", (nhu_cau_me,))
        if cur.rowcount == 0:
            raise HTTPException(404, "Không tìm thấy Nhu cầu mẹ")
    return {"ok": True}


class DemandStatusIn(AdminModel):
    status: str = Field(..., pattern=r"^(active|finished)$")

@router.put("/api/demand/{nhu_cau_me}/status")
def api_demand_status(nhu_cau_me: str, body: DemandStatusIn, user: dict = Depends(auth.require_admin)):
    with db.get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            "UPDATE app.tDemandRoot SET [Status] = ?, "
            "UpdatedAt = SYSDATETIME(), UpdatedBy = ? WHERE NhuCauMe = ?",
            (body.status, _actor_id(user), nhu_cau_me),
        )
        if cur.rowcount == 0:
            raise HTTPException(404, "Không tìm thấy Nhu cầu mẹ")
    _background_sync_plan_to_qlcl()
    return {"ok": True, "status": body.status}


# ============================================================
# M5 — Plan (Nhu cầu con) — tPlanMaster + tPlanPO
# ============================================================
@router.get("/api/plan/candidates")
def api_plan_candidates(request: Request):
    """List MONo từ MES `tMOM` chưa có trong app.tPlanMaster, có lọc và phân trang.

    1. MIN(ShtDate) trong tRecentWork >= PLAN_CANDIDATE_START_DATE
    2. Đã có hoạt động sản xuất (SUM(Qty) > 0 ở bất kỳ trạm nào)

    Không yêu cầu sản lượng tại trạm 13 vì kế hoạch có thể đã bắt đầu chạy
    nhưng chưa ra đến công đoạn chốt sản lượng. Khi đó vẫn cần cho phép setup
    MONo trước; API daily-output sẽ trả tổng trạm 13 bằng 0.
    `style_no` lọc theo Mã hàng, `mono` lọc theo tên MONo,
    còn `page`/`page_size` phân trang kết quả.
    """
    force_refresh = request.query_params.get("refresh") == "1"
    style_filter = request.query_params.get("style_no", "").strip().casefold()
    mono_filter = request.query_params.get("mono", "").strip().casefold()
    try:
        page = max(1, int(request.query_params.get("page", "1")))
    except ValueError:
        page = 1
    try:
        page_size = int(request.query_params.get("page_size", "25"))
    except ValueError:
        page_size = 25
    page_size = min(100, max(10, page_size))
    now = time.monotonic()
    if not force_refresh and _plan_candidate_cache["expires_at"] > now:
        candidates = _plan_candidate_cache["rows"]
    else:
        rows = db.query(
            """
            WITH ProductionActivity AS (
                SELECT rw.MONo, SUM(rw.Qty) AS QtyOut
                FROM {MES_DB}.dbo.tRecentWork rw
                WHERE rw.ShtDate >= ?
                  AND rw.MONo IS NOT NULL
                  AND rw.MONo <> ''
                GROUP BY rw.MONo
                HAVING SUM(rw.Qty) > 0
            )
            SELECT pa.MONo
            FROM ProductionActivity pa
            WHERE EXISTS (
                SELECT 1
                FROM {MES_DB}.dbo.tMOM mm
                WHERE mm.MONo = pa.MONo
            )
              AND NOT EXISTS (
                SELECT 1
                FROM app.tPlanMaster pm
                WHERE pm.MONo = pa.MONo OR pm.MesMONo = pa.MONo
              )
              AND NOT EXISTS (
                SELECT 1
                FROM {MES_DB}.dbo.tRecentWork rw_before
                WHERE rw_before.MONo = pa.MONo
                  AND rw_before.ShtDate < ?
              )
            ORDER BY pa.MONo
            """,
            (PLAN_CANDIDATE_START_DATE, PLAN_CANDIDATE_START_DATE),
        )
        candidates = []
        for r in rows:
            mono = r["MONo"]
            parts = parse_mono(mono)
            if parts["SoDonHang"] and parts["StyleNo"]:
                candidates.append({"MONo": mono, **parts})
        _plan_candidate_cache["rows"] = candidates
        _plan_candidate_cache["expires_at"] = now + PLAN_CANDIDATE_CACHE_TTL_SECONDS

    if style_filter:
        candidates = [
            row for row in candidates
            if style_filter in str(row.get("StyleNo") or "").casefold()
        ]
    if mono_filter:
        candidates = [
            row for row in candidates
            if mono_filter in str(row.get("MONo") or "").casefold()
        ]
    total = len(candidates)
    page_count = max(1, (total + page_size - 1) // page_size)
    page = min(page, page_count)
    start = (page - 1) * page_size
    return {
        "items": candidates[start:start + page_size],
        "total": total,
        "page": page,
        "page_size": page_size,
        "page_count": page_count,
    }


@router.get("/api/plan/candidates/{mono}/daily-output")
def api_plan_candidate_daily_output(mono: str):
    """Sản lượng KCS (StRole=13) theo từng ngày cho 1 MONo — đọc MES.

    MONo của kế hoạch tách nhu cầu mẹ → MONo MSD gốc, chỉ các ngày thuộc kế hoạch.
    """
    sc = mes_scope.scope(mono)
    win_sql, win_params = sc.qty_clause()
    qc_filter = db.query(
        f"""SELECT TOP 1 rw.SeqNo, st.StNo
           FROM {{MES_DB}}.dbo.tRecentWork rw
           JOIN {{MES_DB}}.dbo.tStation st ON rw.Station_guid = st.guid
           WHERE st.StRole = 13 AND {sc.mo()} = ?
           ORDER BY rw.SeqNo DESC, st.StNo DESC""",
        (sc.key,),
    )
    if not qc_filter:
        return {"mono": mono, "rows": [], "total": 0}
    qc_seq, qc_stno = qc_filter[0]["SeqNo"], qc_filter[0]["StNo"]
    rows = db.query(
        f"""
        SELECT
            CONVERT(varchar(10), rw.ShtDate, 120) AS ShtDate,
            SUM(rw.Qty) AS Qty
        FROM {{MES_DB}}.dbo.tRecentWork rw
        INNER JOIN {{MES_DB}}.dbo.tStation st ON rw.Station_guid = st.guid
        WHERE {sc.mo()} = ? AND rw.SeqNo = ? AND st.StNo = ?
          AND rw.QcOdr = 0
          AND CAST(rw.BeginTime AS DATE) = rw.ShtDate{{win_sql}}
        GROUP BY rw.ShtDate
        ORDER BY rw.ShtDate
        """.replace("{win_sql}", win_sql),
        (sc.key, qc_seq, qc_stno, *win_params),
    )
    # Ngày giao nhau (tách nhu cầu mẹ): chia sản lượng ngày giữa kế hoạch mới/cũ.
    for r in rows:
        r["Qty"] = sc.alloc(date.fromisoformat(str(r["ShtDate"])), int(r["Qty"] or 0))
    total = sum(r["Qty"] for r in rows)
    return {"mono": mono, "rows": rows, "total": total}


class POIn(AdminModel):
    po_no: str = Field(..., alias="PONo")
    qty: int = Field(..., alias="Qty", gt=0)
    ship_date: date = Field(..., alias="ShipDate")
    notes: Optional[str] = Field(None, alias="Notes")

class PlanIn(AdminModel):
    mono: str = Field(..., alias="MONo")
    so_don_hang: str = Field(..., alias="SoDonHang")
    style_no: str = Field(..., alias="StyleNo")
    line_no: int = Field(..., alias="LineNo", ge=1, le=99)
    first_hang_date: date = Field(..., alias="FirstHangDate")
    slkh: int = Field(..., alias="SLKH", gt=0)
    daily_aim: Optional[int] = Field(None, alias="DailyAim", gt=0)
    customer: Optional[str] = Field(None, alias="Customer")
    nhu_cau_me: Optional[str] = Field(None, alias="NhuCauMe")
    loai_hang: Optional[str] = Field(None, alias="LoaiHang")
    notes: Optional[str] = Field(None, alias="Notes")
    pos: list[POIn] = Field(default_factory=list, alias="POs")


from .flat_line import ConfigIn, apply_config


class DemandPlanIn(PlanIn):
    flat_line: Optional[ConfigIn] = Field(None, alias="FlatLine")
    nhu_cau_me: str = Field(..., alias="NhuCauMe")
    demand_notes: Optional[str] = Field(None, alias="DemandNotes")
    dmkt: float = Field(..., alias="DMKT", gt=0)
    phan_loai_dh: str = Field(..., alias="PhanLoaiDH")
    ld_bien_che: int = Field(..., alias="LDBienChe", gt=0)
    luy_ke_chuyen_tiep: int = Field(0, alias="LuyKeChuyenTiep", ge=0)


class AdjustmentIn(AdminModel):
    delta_qty: int = Field(..., alias="DeltaQty")
    reason: str = Field(..., alias="Reason", min_length=1, max_length=100)
    notes: Optional[str] = Field(None, alias="Notes", max_length=500)
    # Chỉ có ở dòng "nhu cầu con" (xem migration 022); tăng/giảm thường để None.
    demand_no: Optional[str] = Field(None, alias="DemandNo", max_length=100)
    prod_date: Optional[date] = Field(None, alias="ProdDate")


class ChildDemandIn(AdminModel):
    demand_no: str = Field(..., alias="DemandNo", min_length=1, max_length=100)
    qty: int = Field(..., alias="Qty", gt=0)
    prod_date: date = Field(..., alias="ProdDate")
    notes: Optional[str] = Field(None, alias="Notes", max_length=500)


CHILD_DEMAND_REASON = "Nhu cầu con"


def _validate_child_fields(demand_no: Optional[str], prod_date: Optional[date],
                           delta_qty: int) -> tuple[Optional[str], Optional[date]]:
    """Nhu cầu con cần đủ tên + ngày SX và SL > 0; tăng/giảm thường thì cả hai trống."""
    demand_no = (demand_no or "").strip() or None
    if demand_no is None and prod_date is None:
        return None, None
    if demand_no is None or prod_date is None:
        raise HTTPException(422, "Nhu cầu con cần nhập cả tên nhu cầu và ngày sản xuất.")
    if delta_qty <= 0:
        raise HTTPException(422, "Sản lượng nhu cầu con phải lớn hơn 0.")
    return demand_no, prod_date

def _enrich_plan_rows(rows: list[dict]) -> list[dict]:
    """Thêm EndDateExpected (computed) + PO count cho mỗi plan."""
    if not rows:
        return rows
    holidays = get_holidays()
    guids = [r["PlanMaster_guid"] for r in rows]
    # Đếm PO + sum Qty per plan (1 query)
    placeholders = ",".join(["?"] * len(guids))
    po_rows = db.query(
        f"SELECT PlanMaster_guid, COUNT(*) AS POCount, SUM(Qty) AS POQtySum "
        f"FROM app.tPlanPO WHERE PlanMaster_guid IN ({placeholders}) "
        f"GROUP BY PlanMaster_guid",
        guids,
    )
    po_map = {r["PlanMaster_guid"]: r for r in po_rows}
    adj_rows = db.query(
        f"SELECT PlanMaster_guid, SUM(DeltaQty) AS AdjustmentQty, COUNT(*) AS AdjustmentCount "
        f"FROM app.tPlanAdjustment WHERE PlanMaster_guid IN ({placeholders}) "
        f"GROUP BY PlanMaster_guid",
        guids,
    )
    adj_map = {r["PlanMaster_guid"]: r for r in adj_rows}
    for r in rows:
        po = po_map.get(r["PlanMaster_guid"], {})
        adj = adj_map.get(r["PlanMaster_guid"], {})
        base_slkh = int(r.get("SLKH") or 0)
        adjustment_qty = int(adj.get("AdjustmentQty") or 0)
        effective_slkh = max(0, base_slkh + adjustment_qty)
        r["POCount"] = po.get("POCount", 0)
        r["POQtySum"] = int(po.get("POQtySum") or 0)
        r["BaseSLKH"] = base_slkh
        r["AdjustmentQty"] = adjustment_qty
        r["AdjustmentCount"] = int(adj.get("AdjustmentCount") or 0)
        r["EffectiveSLKH"] = effective_slkh
        end = compute_end_date(r["FirstHangDate"], effective_slkh, r["DailyAim"], holidays)
        r["EndDateExpected"] = end.isoformat() if end else None
        # Stringify date for JSON
        r["FirstHangDate"] = r["FirstHangDate"].isoformat() if r["FirstHangDate"] else None
        # Stringify guid
        r["PlanMaster_guid"] = str(r["PlanMaster_guid"])
    return rows


# Thông tin tách nhu cầu mẹ (migration 024) cho danh sách kế hoạch.
_SPLIT_COLS = (
    "pm.MesMONo, "
    "CONVERT(varchar(10), pm.DataFromDate, 120) AS DataFromDate, "
    "CONVERT(varchar(10), pm.DataToDate, 120) AS DataToDate, "
    "(SELECT TOP 1 p0.MONo FROM app.tPlanMaster p0 "
    " WHERE p0.PlanMaster_guid = pm.SplitFromPlan_guid) AS SplitFromMONo, "
    "(SELECT TOP 1 p1.MONo FROM app.tPlanMaster p1 "
    " WHERE p1.SplitFromPlan_guid = pm.PlanMaster_guid) AS SplitToMONo"
)
# Ngày giao nhau (migration 025) — chỉ thêm khi bảng đã có.
_OVERLAP_COLS = (
    ", (SELECT COUNT(*) FROM app.tPlanSplitOverlap o "
    "   WHERE o.PlanMaster_guid = pm.PlanMaster_guid) AS OverlapDays"
)


@router.get("/api/plan")
def api_plan_list():
    sql = (
        "SELECT pm.PlanMaster_guid, pm.MONo, pm.SoDonHang, pm.StyleNo, "
        "pm.[LineNo] AS LineNoOut, pm.FirstHangDate, pm.SLKH, pm.DailyAim, "
        "pm.Customer, pm.NhuCauMe, pm.LoaiHang, pm.Notes, "
        "dr.DMKT, dr.PhanLoaiDH, dr.LDBienChe, dr.LuyKeChuyenTiep, dr.Notes AS DemandNotes, "
        "ISNULL(dr.[Status], 'active') AS DemandStatus, "
        "pm.CreatedBy, "
        "CONVERT(varchar(19), pm.CreatedAt, 120) AS CreatedAt, "
        f"{_SPLIT_COLS}{{overlap}} "
        "FROM app.tPlanMaster pm "
        "LEFT JOIN app.tDemandRoot dr ON dr.NhuCauMe = pm.NhuCauMe "
        "ORDER BY pm.FirstHangDate DESC, pm.[LineNo], pm.SoDonHang"
    )
    try:
        rows = db.query(sql.replace("{overlap}", _OVERLAP_COLS))
    except Exception:  # noqa: BLE001 — DB chưa chạy migration 025
        rows = db.query(sql.replace("{overlap}", ""))
    return _enrich_plan_rows(rows)


@router.get("/api/plan/{guid}")
def api_plan_detail(guid: str):
    rows = db.query(
        "SELECT pm.PlanMaster_guid, pm.MONo, pm.SoDonHang, pm.StyleNo, "
        "pm.[LineNo] AS LineNoOut, pm.FirstHangDate, pm.SLKH, pm.DailyAim, "
        "pm.Customer, pm.NhuCauMe, pm.LoaiHang, pm.Notes, "
        "dr.DMKT, dr.PhanLoaiDH, dr.LDBienChe, dr.LuyKeChuyenTiep, dr.Notes AS DemandNotes "
        "FROM app.tPlanMaster pm "
        "LEFT JOIN app.tDemandRoot dr ON dr.NhuCauMe = pm.NhuCauMe "
        "WHERE pm.PlanMaster_guid = ?",
        (guid,),
    )
    if not rows:
        raise HTTPException(404, "Plan không tồn tại")
    plan = _enrich_plan_rows(rows)[0]
    plan["POs"] = db.query(
        "SELECT PlanPO_guid, PONo, Qty, "
        "CONVERT(varchar(10), ShipDate, 120) AS ShipDate, Notes "
        "FROM app.tPlanPO WHERE PlanMaster_guid = ? ORDER BY ShipDate, PONo",
        (guid,),
    )
    return plan


@router.post("/api/plan")
def api_plan_create(body: PlanIn, user: dict = Depends(auth.require_admin)):
    new_guid = uuid.uuid4()
    try:
        with db.get_conn() as conn:
            cur = conn.cursor()
            cur.execute(
                "INSERT INTO app.tPlanMaster "
                "(PlanMaster_guid, MONo, SoDonHang, StyleNo, [LineNo], "
                "FirstHangDate, SLKH, DailyAim, Customer, NhuCauMe, LoaiHang, Notes, CreatedBy) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (new_guid, body.mono, body.so_don_hang, body.style_no, body.line_no,
                 body.first_hang_date, body.slkh, body.daily_aim, body.customer,
                 body.nhu_cau_me, body.loai_hang, body.notes, _actor_id(user)),
            )
            for po in body.pos:
                cur.execute(
                    "INSERT INTO app.tPlanPO (PlanMaster_guid, PONo, Qty, ShipDate, "
                    "Notes, CreatedBy) VALUES (?,?,?,?,?,?)",
                    (new_guid, po.po_no, po.qty, po.ship_date, po.notes, _actor_id(user)),
                )
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"Lưu thất bại: {exc}") from exc
    _clear_plan_candidate_cache()
    _background_sync_plan_to_qlcl(str(new_guid))
    return {"ok": True, "guid": str(new_guid)}


@router.post("/api/plan/setup-root")
def api_plan_setup_root(body: DemandPlanIn, user: dict = Depends(auth.require_admin)):
    """Create one DemandRoot and its first PlanMaster from a selected MONo."""
    new_guid = uuid.uuid4()
    cur = None
    try:
        with db.get_conn() as conn:
            cur = conn.cursor()
            cur.execute("BEGIN TRAN")
            cur.execute(
                "SELECT Source FROM app.tDemandRoot WHERE NhuCauMe = ?",
                (body.nhu_cau_me,),
            )
            existing = cur.fetchone()
            if existing:
                has_children = cur.execute(
                    "SELECT 1 FROM app.tPlanMaster WHERE NhuCauMe = ?",
                    (body.nhu_cau_me,),
                ).fetchone()
                if has_children:
                    cur.execute("ROLLBACK TRAN")
                    raise HTTPException(400, f"NhuCauMe `{body.nhu_cau_me}` da ton tai.")
                cur.execute(
                    "UPDATE app.tDemandRoot SET "
                    "StyleNo=?, DMKT=?, PhanLoaiDH=?, [LineNo]=?, "
                    "LDBienChe=?, LuyKeChuyenTiep=?, Notes=?, "
                    "Source=NULL, CreatedBy=?, UpdatedAt=SYSDATETIME() "
                    "WHERE NhuCauMe=?",
                    (body.style_no, body.dmkt, body.phan_loai_dh,
                     body.line_no, body.ld_bien_che, body.luy_ke_chuyen_tiep,
                     body.demand_notes, _actor_id(user), body.nhu_cau_me),
                )
            else:
                cur.execute(
                    "INSERT INTO app.tDemandRoot "
                    "(NhuCauMe, StyleNo, DMKT, PhanLoaiDH, [LineNo], "
                    "LDBienChe, LuyKeChuyenTiep, Notes, CreatedBy) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    (body.nhu_cau_me, body.style_no, body.dmkt, body.phan_loai_dh,
                     body.line_no, body.ld_bien_che, body.luy_ke_chuyen_tiep,
                     body.demand_notes, _actor_id(user)),
                )
            cur.execute(
                "INSERT INTO app.tPlanMaster "
                "(PlanMaster_guid, MONo, SoDonHang, StyleNo, [LineNo], "
                "FirstHangDate, SLKH, DailyAim, Customer, NhuCauMe, LoaiHang, Notes, CreatedBy) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (new_guid, body.mono, body.so_don_hang, body.style_no, body.line_no,
                 body.first_hang_date, body.slkh, body.daily_aim, body.customer,
                 body.nhu_cau_me, body.loai_hang, body.notes, _actor_id(user)),
            )
            for po in body.pos:
                cur.execute(
                    "INSERT INTO app.tPlanPO (PlanMaster_guid, PONo, Qty, ShipDate, "
                    "Notes, CreatedBy) VALUES (?,?,?,?,?,?)",
                    (new_guid, po.po_no, po.qty, po.ship_date, po.notes, _actor_id(user)),
                )
            if body.flat_line is not None:
                apply_config(cur, body.nhu_cau_me, body.flat_line)
            cur.execute("COMMIT TRAN")
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        try:
            if cur is not None:
                cur.execute("IF @@TRANCOUNT > 0 ROLLBACK TRAN")
        except Exception:
            pass
        raise HTTPException(400, f"Luu that bai: {exc}") from exc
    _clear_plan_candidate_cache()
    _background_sync_plan_to_qlcl(str(new_guid))
    return {"ok": True, "guid": str(new_guid), "NhuCauMe": body.nhu_cau_me}


class PlanUpdate(AdminModel):
    flat_line: Optional[ConfigIn] = Field(None, alias="FlatLine")
    style_no: str = Field(..., alias="StyleNo")
    line_no: int = Field(..., alias="LineNo", ge=1, le=99)
    first_hang_date: date = Field(..., alias="FirstHangDate")
    slkh: int = Field(..., alias="SLKH", gt=0)
    daily_aim: Optional[int] = Field(None, alias="DailyAim", gt=0)
    customer: Optional[str] = Field(None, alias="Customer")
    nhu_cau_me: Optional[str] = Field(None, alias="NhuCauMe")
    dmkt: float = Field(..., alias="DMKT", gt=0)
    phan_loai_dh: str = Field(..., alias="PhanLoaiDH")
    ld_bien_che: int = Field(..., alias="LDBienChe", gt=0)
    luy_ke_chuyen_tiep: Optional[int] = Field(None, alias="LuyKeChuyenTiep", ge=0)
    demand_notes: Optional[str] = Field(None, alias="DemandNotes")
    loai_hang: Optional[str] = Field(None, alias="LoaiHang")
    notes: Optional[str] = Field(None, alias="Notes")

@router.put("/api/plan/{guid}")
def api_plan_update(guid: str, body: PlanUpdate, user: dict = Depends(auth.require_admin)):
    with db.get_conn() as conn:
        conn.autocommit = False
        cur = conn.cursor()
        cur.execute(
            "SELECT NhuCauMe FROM app.tPlanMaster WHERE PlanMaster_guid = ?",
            (guid,),
        )
        row = cur.fetchone()
        if not row:
            raise HTTPException(404, "Plan khong ton tai")
        current_nhu_cau_me = row[0]
        cur.execute(
            "UPDATE app.tDemandRoot SET "
            "StyleNo = ?, DMKT = ?, PhanLoaiDH = ?, [LineNo] = ?, "
            "LDBienChe = ?, LuyKeChuyenTiep = COALESCE(?, LuyKeChuyenTiep), Notes = ?, "
            "UpdatedAt = SYSDATETIME(), UpdatedBy = ? "
            "WHERE NhuCauMe = ?",
            (
                body.style_no,
                body.dmkt,
                body.phan_loai_dh,
                body.line_no,
                body.ld_bien_che,
                body.luy_ke_chuyen_tiep,
                body.demand_notes,
                _actor_id(user),
                current_nhu_cau_me,
            ),
        )
        cur.execute(
            "UPDATE app.tPlanMaster SET "
            "StyleNo = ?, [LineNo] = ?, FirstHangDate = ?, SLKH = ?, DailyAim = ?, "
            "Customer = ?, NhuCauMe = ?, LoaiHang = ?, Notes = ?, "
            "UpdatedAt = SYSDATETIME(), UpdatedBy = ? "
            "WHERE PlanMaster_guid = ?",
            (body.style_no, body.line_no, body.first_hang_date, body.slkh, body.daily_aim,
             body.customer, body.nhu_cau_me, body.loai_hang, body.notes, _actor_id(user), guid),
        )
        if cur.rowcount == 0:
            raise HTTPException(404, "Plan không tồn tại")
        if body.flat_line is not None:
            apply_config(cur, current_nhu_cau_me, body.flat_line)
        conn.commit()
    _clear_plan_candidate_cache()
    _background_sync_plan_to_qlcl(guid)
    return {"ok": True}


@router.delete("/api/plan/{guid}")
def api_plan_delete(guid: str):
    split_parent = None
    with db.get_conn() as conn:
        cur = conn.cursor()
        child = cur.execute(
            "SELECT TOP 1 MONo FROM app.tPlanMaster WHERE SplitFromPlan_guid = ?", (guid,)
        ).fetchone()
        if child:
            raise HTTPException(
                400, f"Kế hoạch này đã tách sang `{child[0]}`. Xoá kế hoạch `{child[0]}` trước.")
        row = cur.execute(
            "SELECT SplitFromPlan_guid, DataToDate, NhuCauMe FROM app.tPlanMaster "
            "WHERE PlanMaster_guid = ?", (guid,)
        ).fetchone()
        if not row:
            raise HTTPException(404, "Plan không tồn tại")
        split_parent, data_to, nhu_cau_me = row[0], row[1], row[2]
        repush = [r[0] for r in cur.execute(
            "SELECT MONo FROM app.tPlanMaster WHERE PlanMaster_guid IN (?, ?)",
            (guid, split_parent or guid)).fetchall()] if split_parent else []
        cur.execute("BEGIN TRAN")
        # tPlanPO có ON DELETE CASCADE → tự xoá theo
        cur.execute("DELETE FROM app.tPlanMaster WHERE PlanMaster_guid = ?", (guid,))
        if split_parent:
            # Huỷ tách: kế hoạch trước nhận lại khoảng ngày + mở lại nhu cầu mẹ.
            cur.execute(
                "UPDATE app.tPlanMaster SET DataToDate = ?, UpdatedAt = SYSDATETIME() "
                "WHERE PlanMaster_guid = ?", (data_to, split_parent))
            cur.execute(
                "UPDATE dr SET [Status] = 'active', UpdatedAt = SYSDATETIME() "
                "FROM app.tDemandRoot dr JOIN app.tPlanMaster pm ON pm.NhuCauMe = dr.NhuCauMe "
                "WHERE pm.PlanMaster_guid = ?", (split_parent,))
        cur.execute("COMMIT TRAN")
    if split_parent and nhu_cau_me:
        _drop_orphan_split_demand(nhu_cau_me)
    mes_scope.clear_cache()
    _clear_plan_candidate_cache()
    _background_sync_plan_to_qlcl()
    if repush:
        _background_backfill_output(repush)
    return {"ok": True}


def _drop_orphan_split_demand(nhu_cau_me: str) -> None:
    """Xoá nhu cầu mẹ do tách tạo ra khi không còn kế hoạch nào (giữ lại nếu đã có báo cáo bệt)."""
    try:
        with db.get_conn() as conn:
            cur = conn.cursor()
            cur.execute(
                "IF NOT EXISTS (SELECT 1 FROM app.tPlanMaster WHERE NhuCauMe = ?) "
                "AND NOT EXISTS (SELECT 1 FROM app.tFlatReport r JOIN app.tFlatOperation o "
                "                ON o.ID = r.OperationID WHERE o.NhuCauMe = ?) "
                "BEGIN "
                "  DELETE FROM app.tClusterStationConfig WHERE NhuCauMe = ?; "
                "  DELETE FROM app.tFlatOperation WHERE NhuCauMe = ?; "
                "  DELETE FROM app.tDemandRoot WHERE NhuCauMe = ?; "
                "END",
                (nhu_cau_me,) * 5,
            )
    except Exception:  # noqa: BLE001 — còn dữ liệu tham chiếu thì giữ nhu cầu mẹ
        logger.warning("Không xoá được nhu cầu mẹ tách %s", nhu_cau_me, exc_info=True)


class OverlapDayIn(AdminModel):
    work_date: date = Field(..., alias="WorkDate")
    qty_new: int = Field(..., alias="QtyNew", ge=0)


class OverlapIn(AdminModel):
    days: list[OverlapDayIn] = Field(default_factory=list, alias="OverlapDays", max_length=31)


_OVERLAP_MAX_SPAN_DAYS = 45


def _check_overlap_days(days: list[OverlapDayIn], start: date,
                        end: Optional[date] = None) -> list[OverlapDayIn]:
    """Ngày giao nhau: không trùng, từ ngày rải chuyền B, trước ngày tách tiếp (nếu có)."""
    seen: set[date] = set()
    for d in days:
        if d.work_date in seen:
            raise HTTPException(422, f"Ngày giao nhau {d.work_date.strftime('%d/%m/%Y')} bị trùng.")
        seen.add(d.work_date)
        if d.work_date < start:
            raise HTTPException(
                422, f"Ngày giao nhau phải từ ngày rải chuyền {start.strftime('%d/%m/%Y')}.")
        if (d.work_date - start).days > _OVERLAP_MAX_SPAN_DAYS:
            raise HTTPException(
                422, f"Ngày giao nhau quá xa ngày rải chuyền (tối đa {_OVERLAP_MAX_SPAN_DAYS} ngày).")
        if end is not None and d.work_date > end:
            raise HTTPException(
                422, f"Ngày giao nhau phải trước ngày tách tiếp ({end.strftime('%d/%m/%Y')} là ngày cuối).")
    return sorted(days, key=lambda d: d.work_date)


def _last_overlap_day(plan_guid: str) -> Optional[date]:
    try:
        rows = db.query(
            "SELECT MAX(WorkDate) AS D FROM app.tPlanSplitOverlap WHERE PlanMaster_guid = ?",
            (plan_guid,),
        )
    except Exception:  # noqa: BLE001 — DB chưa chạy migration 025
        return None
    return mes_scope._as_date(rows[0]["D"]) if rows else None


class PlanSplitIn(AdminModel):
    split_date: date = Field(..., alias="SplitDate")
    new_mono: str = Field(..., alias="NewMONo", min_length=1, max_length=100)
    # MONo hiển thị = tên nhu cầu mẹ mới; bỏ trống -> dùng NewMONo.
    new_nhu_cau_me: Optional[str] = Field(None, alias="NewNhuCauMe", max_length=100)
    new_style_no: str = Field(..., alias="NewStyleNo", min_length=1, max_length=50)
    slkh: int = Field(..., alias="SLKH", gt=0)
    daily_aim: Optional[int] = Field(None, alias="DailyAim", gt=0)
    customer: Optional[str] = Field(None, alias="Customer", max_length=200)
    notes: Optional[str] = Field(None, alias="Notes", max_length=500)
    # Ngày giao nhau: SL ngày đó cho kế hoạch mới, phần còn lại thuộc kế hoạch cũ.
    overlap_days: list[OverlapDayIn] = Field(default_factory=list, alias="OverlapDays", max_length=31)


@router.post("/api/plan/{guid}/split")
def api_plan_split(guid: str, body: PlanSplitIn, user: dict = Depends(auth.require_admin)):
    """Tách nhu cầu mẹ: kế hoạch A (MONo MSD X) → kế hoạch B nối tiếp trên cùng X.

    B dùng lại định mức / phân loại / LĐ / tổ / 6 cụm (+ công đoạn bệt) của A,
    mang mã hàng + MONo hiển thị + nhu cầu mẹ mới, sở hữu scan từ ngày tách.
    A giữ scan tới ngày tách − 1 và được đánh dấu kết thúc. Tách tiếp B → C được.
    """
    new_mono = body.new_mono.strip()
    new_demand = (body.new_nhu_cau_me or "").strip() or new_mono
    new_style = body.new_style_no.strip()
    if not new_mono or not new_demand or not new_style:
        raise HTTPException(422, "Cần nhập MONo hiển thị, nhu cầu mẹ và mã hàng mới.")
    if new_mono.startswith("FLAT:"):
        raise HTTPException(422, "MONo hiển thị không được bắt đầu bằng FLAT:")

    rows = db.query(
        f"SELECT pm.PlanMaster_guid, pm.MONo, pm.[LineNo] AS LineNoOut, pm.FirstHangDate, "
        f"pm.DailyAim, pm.Customer, pm.NhuCauMe, pm.LoaiHang, pm.DataFromDate, pm.DataToDate, "
        f"{mes_scope.mes_mono_sql('pm')} AS MesMONo, "
        f"dr.DMKT, dr.PhanLoaiDH, dr.LDBienChe, dr.Notes AS DemandNotes, "
        f"ISNULL(dr.TrackFlatLine, 0) AS TrackFlatLine "
        f"FROM app.tPlanMaster pm LEFT JOIN app.tDemandRoot dr ON dr.NhuCauMe = pm.NhuCauMe "
        f"WHERE pm.PlanMaster_guid = ?",
        (guid,),
    )
    if not rows:
        raise HTTPException(404, "Plan không tồn tại")
    a = rows[0]
    if not a["NhuCauMe"] or a["DMKT"] is None:
        raise HTTPException(400, "Kế hoạch chưa gắn nhu cầu mẹ, không tách được.")
    if a["DataToDate"] is not None:
        nxt = db.query("SELECT TOP 1 MONo FROM app.tPlanMaster WHERE SplitFromPlan_guid = ?", (guid,))
        raise HTTPException(
            400, f"Kế hoạch này đã tách sang `{nxt[0]['MONo'] if nxt else '?'}`. "
                 "Muốn tách tiếp thì tách từ kế hoạch sau cùng.")
    floor = max(d for d in (mes_scope._as_date(a["FirstHangDate"]),
                            mes_scope._as_date(a["DataFromDate"]),
                            _last_overlap_day(guid)) if d is not None)
    if body.split_date <= floor:
        raise HTTPException(
            422, f"Ngày rải chuyền mới phải sau ngày {floor.strftime('%d/%m/%Y')} của kế hoạch hiện tại"
                 " (ngày rải chuyền / ngày giao nhau cuối).")
    overlap_days = _check_overlap_days(body.overlap_days, body.split_date)
    if db.query("SELECT 1 FROM app.tPlanMaster WHERE MONo = ? OR SoDonHang = ?", (new_mono, new_demand)):
        raise HTTPException(400, f"MONo `{new_mono}` hoặc nhu cầu `{new_demand}` đã có kế hoạch.")
    if db.query("SELECT TOP 1 1 AS X FROM {MES_DB}.dbo.tMOM WHERE MONo = ?", (new_mono,)):
        raise HTTPException(400, f"`{new_mono}` là một MONo thật dưới MSD — hãy đặt tên hiển thị khác.")

    new_guid = uuid.uuid4()
    actor = _actor_id(user)
    cur = None
    try:
        with db.get_conn() as conn:
            cur = conn.cursor()
            cur.execute("BEGIN TRAN")
            existing = cur.execute(
                "SELECT 1 FROM app.tDemandRoot WHERE NhuCauMe = ?", (new_demand,)
            ).fetchone()
            if existing:
                if cur.execute("SELECT 1 FROM app.tPlanMaster WHERE NhuCauMe = ?",
                               (new_demand,)).fetchone():
                    cur.execute("ROLLBACK TRAN")
                    raise HTTPException(400, f"Nhu cầu mẹ `{new_demand}` đã tồn tại.")
                # Nhu cầu mẹ rỗng (vd lần tách trước đã huỷ): làm mới lại.
                cur.execute("DELETE FROM app.tClusterStationConfig WHERE NhuCauMe = ?", (new_demand,))
                cur.execute(
                    "UPDATE app.tDemandRoot SET StyleNo=?, DMKT=?, PhanLoaiDH=?, [LineNo]=?, "
                    "LDBienChe=?, LuyKeChuyenTiep=0, Notes=?, [Status]='active', Source=NULL, "
                    "TrackFlatLine=?, UpdatedAt=SYSDATETIME(), UpdatedBy=? WHERE NhuCauMe=?",
                    (new_style, a["DMKT"], a["PhanLoaiDH"], a["LineNoOut"], a["LDBienChe"],
                     a["DemandNotes"], a["TrackFlatLine"], actor, new_demand),
                )
            else:
                cur.execute(
                    "INSERT INTO app.tDemandRoot (NhuCauMe, StyleNo, DMKT, PhanLoaiDH, [LineNo], "
                    "LDBienChe, LuyKeChuyenTiep, Notes, TrackFlatLine, CreatedBy) "
                    "VALUES (?,?,?,?,?,?,0,?,?,?)",
                    (new_demand, new_style, a["DMKT"], a["PhanLoaiDH"], a["LineNoOut"],
                     a["LDBienChe"], a["DemandNotes"], a["TrackFlatLine"], actor),
                )

            # Công đoạn chuyền bệt: copy sang nhu cầu mới, cụm trỏ -ID cũ → -ID mới.
            flat_map: dict[int, int] = {}
            existing_ops = {
                (r[0], r[1]): r[2] for r in cur.execute(
                    "SELECT Name, SortOrder, ID FROM app.tFlatOperation WHERE NhuCauMe = ?",
                    (new_demand,)).fetchall()
            }
            for op_id, name, sort_order, is_active in cur.execute(
                "SELECT ID, Name, SortOrder, IsActive FROM app.tFlatOperation "
                "WHERE NhuCauMe = ? ORDER BY SortOrder, ID", (a["NhuCauMe"],)
            ).fetchall():
                reuse = existing_ops.get((name, sort_order))
                if reuse:
                    flat_map[int(op_id)] = int(reuse)
                    continue
                cur.execute(
                    "INSERT INTO app.tFlatOperation (NhuCauMe, Name, SortOrder, IsActive) "
                    "OUTPUT INSERTED.ID VALUES (?,?,?,?)",
                    (new_demand, name, sort_order, is_active),
                )
                flat_map[int(op_id)] = int(cur.fetchone()[0])

            for order, odr, label, role in cur.execute(
                "SELECT ClusterOrder, RouteStepOdr, GroupLabel, Role "
                "FROM app.tClusterStationConfig WHERE NhuCauMe = ? ORDER BY ClusterOrder",
                (a["NhuCauMe"],),
            ).fetchall():
                odr = int(odr)
                if odr < 0:
                    if -odr not in flat_map:
                        continue
                    odr = -flat_map[-odr]
                cur.execute(
                    "INSERT INTO app.tClusterStationConfig "
                    "(NhuCauMe, ClusterOrder, RouteStepOdr, GroupLabel, Role, CreatedBy) "
                    "VALUES (?,?,?,?,?,?)",
                    (new_demand, order, odr, label, role, actor),
                )

            cur.execute(
                "INSERT INTO app.tPlanMaster "
                "(PlanMaster_guid, MONo, SoDonHang, StyleNo, [LineNo], FirstHangDate, SLKH, "
                "DailyAim, Customer, NhuCauMe, LoaiHang, Notes, CreatedBy, "
                "MesMONo, DataFromDate, SplitFromPlan_guid) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (new_guid, new_mono, new_demand, new_style, a["LineNoOut"], body.split_date,
                 body.slkh, body.daily_aim or a["DailyAim"],
                 (body.customer or "").strip() or a["Customer"], new_demand, a["LoaiHang"],
                 body.notes, actor, a["MesMONo"], body.split_date, guid),
            )
            for d in overlap_days:
                cur.execute(
                    "INSERT INTO app.tPlanSplitOverlap (PlanMaster_guid, WorkDate, QtyNew, UpdatedBy) "
                    "VALUES (?,?,?,?)",
                    (new_guid, d.work_date, d.qty_new, actor),
                )
            cur.execute(
                "UPDATE app.tPlanMaster SET DataToDate = ?, UpdatedAt = SYSDATETIME(), UpdatedBy = ? "
                "WHERE PlanMaster_guid = ?",
                (body.split_date - timedelta(days=1), actor, guid),
            )
            cur.execute(
                "UPDATE app.tDemandRoot SET [Status] = 'finished', UpdatedAt = SYSDATETIME(), "
                "UpdatedBy = ? WHERE NhuCauMe = ?",
                (actor, a["NhuCauMe"]),
            )
            cur.execute("COMMIT TRAN")
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        try:
            if cur is not None:
                cur.execute("IF @@TRANCOUNT > 0 ROLLBACK TRAN")
        except Exception:
            pass
        raise HTTPException(400, f"Tách thất bại: {exc}") from exc
    mes_scope.clear_cache()
    _clear_plan_candidate_cache()
    # Đồng bộ toàn bộ: A kết thúc + B mới, phân công QC của cả A và B đổi theo khoảng ngày.
    _background_sync_plan_to_qlcl()
    _background_backfill_output([str(a["MONo"]).strip(), new_mono])
    return {"ok": True, "guid": str(new_guid), "MONo": new_mono, "NhuCauMe": new_demand}


def _split_plan_row(guid: str) -> dict:
    rows = db.query(
        "SELECT b.PlanMaster_guid, b.MONo, b.DataFromDate, b.DataToDate, a.MONo AS OldMONo "
        "FROM app.tPlanMaster b JOIN app.tPlanMaster a ON a.PlanMaster_guid = b.SplitFromPlan_guid "
        "WHERE b.PlanMaster_guid = ?",
        (guid,),
    )
    if not rows or rows[0]["DataFromDate"] is None:
        raise HTTPException(404, "Không phải kế hoạch tách nhu cầu mẹ.")
    return rows[0]


@router.get("/api/plan/{guid}/overlap")
def api_plan_overlap_get(guid: str):
    """Ngày giao nhau của kế hoạch tách B (với kế hoạch cũ A)."""
    b = _split_plan_row(guid)
    days = db.query(
        "SELECT CONVERT(varchar(10), WorkDate, 120) AS WorkDate, QtyNew "
        "FROM app.tPlanSplitOverlap WHERE PlanMaster_guid = ? ORDER BY WorkDate",
        (guid,),
    )
    to = mes_scope._as_date(b["DataToDate"])
    return {
        "MONo": b["MONo"], "OldMONo": b["OldMONo"],
        "StartDate": mes_scope._as_date(b["DataFromDate"]).isoformat(),
        "EndDate": to.isoformat() if to else None,
        "OverlapDays": days,
    }


@router.put("/api/plan/{guid}/overlap")
def api_plan_overlap_put(guid: str, body: OverlapIn, user: dict = Depends(auth.require_admin)):
    """Thay toàn bộ ngày giao nhau của kế hoạch tách B."""
    b = _split_plan_row(guid)
    days = _check_overlap_days(body.days, mes_scope._as_date(b["DataFromDate"]),
                               mes_scope._as_date(b["DataToDate"]))
    actor = _actor_id(user)
    with db.get_conn() as conn:
        cur = conn.cursor()
        try:
            cur.execute("BEGIN TRAN")
            cur.execute("DELETE FROM app.tPlanSplitOverlap WHERE PlanMaster_guid = ?", (guid,))
            for d in days:
                cur.execute(
                    "INSERT INTO app.tPlanSplitOverlap (PlanMaster_guid, WorkDate, QtyNew, UpdatedBy) "
                    "VALUES (?,?,?,?)",
                    (guid, d.work_date, d.qty_new, actor),
                )
            cur.execute("COMMIT TRAN")
        except Exception as exc:  # noqa: BLE001
            cur.execute("IF @@TRANCOUNT > 0 ROLLBACK TRAN")
            raise HTTPException(400, f"Lưu ngày giao nhau thất bại: {exc}") from exc
    mes_scope.clear_cache()
    _clear_plan_candidate_cache()
    _background_backfill_output([str(b["OldMONo"]).strip(), str(b["MONo"]).strip()])
    return {"ok": True, "count": len(days)}


@router.get("/api/plan/{guid}/mes-daily")
def api_plan_mes_daily(guid: str, dates: str = Query("", max_length=1000)):
    """Sản lượng ALL (chưa chia) của MONo MSD theo ngày — cùng công thức TV-1."""
    from . import tv  # tv import admin → import muộn tránh vòng lặp

    wanted = sorted({date.fromisoformat(x.strip()) for x in dates.split(",") if x.strip()})[:31]
    rows = db.query("SELECT MONo FROM app.tPlanMaster WHERE PlanMaster_guid = ?", (guid,))
    if not rows or not wanted:
        return {"days": {}}
    mono = str(rows[0]["MONo"]).strip()
    qc_seq, qc_stno = tv._tv1_qc_filter(mono)
    if qc_seq is None:
        return {"days": {}}
    st_sql, st_params = tv._station_clause(qc_stno)
    sc = mes_scope.scope(mono)
    marks = ",".join("?" * len(wanted))
    data = db.query(
        f"""
        SELECT CONVERT(varchar(10), rw.ShtDate, 120) AS D, ISNULL(SUM(rw.Qty), 0) AS Q
        FROM {{MES_DB}}.dbo.tRecentWork rw
        INNER JOIN {{MES_DB}}.dbo.tStation st ON rw.Station_guid = st.guid
        WHERE {sc.mo()} = ? AND rw.SeqNo = ?{st_sql}
          AND rw.QcOdr = 0
          AND CAST(rw.BeginTime AS DATE) = rw.ShtDate
          AND rw.ShtDate IN ({marks})
        GROUP BY rw.ShtDate
        """,
        [sc.key, qc_seq, *st_params, *wanted],
    )
    return {"days": {r["D"]: int(r["Q"] or 0) for r in data}}


# --- Proxy API: lấy danh mục loại hàng từ QLCL ---

@router.get("/api/plan/{guid}/adjustments")
def api_plan_adjustment_list(guid: str):
    try:
        return db.query(
            "SELECT Adjustment_guid, DeltaQty, Reason, Notes, CreatedBy, DemandNo, "
            "CONVERT(varchar(10), ProdDate, 120) AS ProdDate, "
            "CONVERT(varchar(19), CreatedAt, 120) AS CreatedAt "
            "FROM app.tPlanAdjustment "
            "WHERE PlanMaster_guid = ? "
            "ORDER BY CreatedAt DESC, Adjustment_guid DESC",
            (guid,),
        )
    except Exception as exc:  # noqa: BLE001
        # Máy chưa chạy migration 022 (thiếu DemandNo/ProdDate): vẫn trả lịch sử cũ.
        if "DemandNo" not in str(exc) and "ProdDate" not in str(exc):
            raise
        return db.query(
            "SELECT Adjustment_guid, DeltaQty, Reason, Notes, CreatedBy, "
            "NULL AS DemandNo, NULL AS ProdDate, "
            "CONVERT(varchar(19), CreatedAt, 120) AS CreatedAt "
            "FROM app.tPlanAdjustment "
            "WHERE PlanMaster_guid = ? "
            "ORDER BY CreatedAt DESC, Adjustment_guid DESC",
            (guid,),
        )


@router.post("/api/plan/{guid}/adjustments")
def api_plan_adjustment_create(guid: str, body: AdjustmentIn, user: dict = Depends(auth.require_admin)):
    if body.delta_qty == 0:
        raise HTTPException(400, "So luong dieu chinh phai khac 0.")
    with db.get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT 1 FROM app.tPlanMaster WHERE PlanMaster_guid = ?", (guid,))
        if not cur.fetchone():
            raise HTTPException(404, "Plan khong ton tai")
        cur.execute(
            "INSERT INTO app.tPlanAdjustment "
            "(PlanMaster_guid, DeltaQty, Reason, Notes, CreatedBy) "
            "VALUES (?,?,?,?,?)",
            (guid, body.delta_qty, body.reason, body.notes, _actor_id(user)),
        )
    return {"ok": True}


@router.post("/api/plan/{guid}/child-demands")
def api_plan_child_demand_create(guid: str, body: ChildDemandIn,
                                 user: dict = Depends(auth.require_admin)):
    """Thêm nhu cầu con: cộng Qty vào SLKH, TV-1 đổi "Nhu cầu mới nhất" từ ProdDate."""
    demand_no = body.demand_no.strip()
    if not demand_no:
        raise HTTPException(422, "Cần nhập tên nhu cầu con.")
    with db.get_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT 1 FROM app.tPlanMaster WHERE PlanMaster_guid = ?", (guid,))
        if not cur.fetchone():
            raise HTTPException(404, "Plan không tồn tại")
        cur.execute(
            "SELECT 1 FROM app.tPlanAdjustment WHERE PlanMaster_guid = ? AND DemandNo = ?",
            (guid, demand_no),
        )
        if cur.fetchone():
            raise HTTPException(400, f"Nhu cầu con `{demand_no}` đã có trong kế hoạch này.")
        cur.execute(
            "INSERT INTO app.tPlanAdjustment "
            "(PlanMaster_guid, DeltaQty, Reason, Notes, DemandNo, ProdDate, CreatedBy) "
            "VALUES (?,?,?,?,?,?,?)",
            (guid, body.qty, CHILD_DEMAND_REASON, body.notes, demand_no,
             body.prod_date, _actor_id(user)),
        )
    return {"ok": True}


@router.delete("/api/plan-adjustments/{adjustment_guid}")
def api_plan_adjustment_delete(adjustment_guid: str, user: dict = Depends(auth.require_admin)):
    with db.get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            "DELETE FROM app.tPlanAdjustment WHERE Adjustment_guid = ?",
            (adjustment_guid,),
        )
        if cur.rowcount == 0:
            raise HTTPException(404, "Dieu chinh khong ton tai")
    return {"ok": True}


@router.put("/api/plan-adjustments/{adjustment_guid}")
def api_plan_adjustment_update(adjustment_guid: str, body: AdjustmentIn,
                               user: dict = Depends(auth.require_admin)):
    if body.delta_qty == 0 or not body.reason.strip():
        raise HTTPException(422, "Số lượng phải khác 0 và cần nhập lý do.")
    demand_no, prod_date = _validate_child_fields(body.demand_no, body.prod_date, body.delta_qty)
    with db.get_conn() as conn:
        cur = conn.cursor()
        cur.execute("UPDATE app.tPlanAdjustment SET DeltaQty=?, Reason=?, Notes=?, "
                    "DemandNo=?, ProdDate=? WHERE Adjustment_guid=?",
                    (body.delta_qty, body.reason.strip(), body.notes,
                     demand_no, prod_date, adjustment_guid))
        if cur.rowcount == 0:
            raise HTTPException(404, "Không tìm thấy lần điều chỉnh.")
    return {"ok": True}


@router.get("/api/dm-loai-hang")
def api_dm_loai_hang_proxy():
    """Proxy lấy danh sách loại hàng từ app QLCL (dm_loai_hang.ten_loai)."""
    try:
        req = _qlcl_request("/api/dm/loai-hang")
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read())
        # Return only ten_loai list for dropdown
        rows = data.get("rows", [])
        return {"rows": [{"ten_loai": r["ten_loai"]} for r in rows]}
    except Exception as exc:  # noqa: BLE001
        return {"rows": [], "error": f"Không kết nối được QLCL: {exc}"}


def _upsert_output_sync_log(entries: list[tuple[str, str, int]]) -> None:
    """Record successfully-pushed output quantities in tOutputSyncLog."""
    if not entries:
        return
    with db.get_conn() as conn:
        cur = conn.cursor()
        for mono, work_date, qty in entries:
            cur.execute(
                """
                MERGE app.tOutputSyncLog AS tgt
                USING (SELECT ? AS MONo, ? AS WorkDate, ? AS LastQty) AS src
                    ON tgt.MONo = src.MONo AND tgt.WorkDate = src.WorkDate
                WHEN MATCHED THEN
                    UPDATE SET LastQty = src.LastQty, SyncedAt = SYSDATETIME()
                WHEN NOT MATCHED THEN
                    INSERT (MONo, WorkDate, LastQty)
                    VALUES (src.MONo, src.WorkDate, src.LastQty);
                """,
                (mono, work_date, qty),
            )


def _query_mes_output(monos: list[str], *, since_date: str | None = None) -> list[dict]:
    """Query MES output grouped by khoá MSD + date (cột ``MONo`` = MOM_guid khi đã có
    migration 026, ngược lại MONo MSD). Optional date filter for incremental."""
    # Tách list MONo bằng XML thay vì STRING_SPLIT — STRING_SPLIT cần SQL 2016+
    # và compatibility level >= 130 (máy XN1 không đáp ứng → lỗi 208).
    mono_csv = ",".join(
        m.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        for m in monos
    )
    date_filter = ""
    params: tuple[Any, ...] = (mono_csv,)
    if since_date:
        date_filter = "AND rw.ShtDate >= ?"
        params = (mono_csv, since_date)
    rw_key, rw0_key = mes_scope.scan_key_col("rw"), mes_scope.scan_key_col("rw0")
    return db.query(
        f"""
        SELECT m.MONo,
               CONVERT(VARCHAR(10), rw.ShtDate, 120) AS work_date,
               COALESCE(SUM(rw.Qty), 0) AS Qty
        FROM (
            SELECT DISTINCT x.n.value('.', 'nvarchar(200)') AS MONo
            FROM (SELECT CAST(N'<m>' + REPLACE(CAST(? AS nvarchar(max)), N',', N'</m><m>') + N'</m>' AS XML) AS doc) d
            CROSS APPLY d.doc.nodes('/m') x(n)
        ) m
        CROSS APPLY (
            SELECT TOP 1 rw0.SeqNo, st0.StNo
            FROM {{MES_DB}}.dbo.tRecentWork rw0
            JOIN {{MES_DB}}.dbo.tStation st0 ON rw0.Station_guid = st0.guid
            WHERE st0.StRole = 13 AND {rw0_key} = m.MONo
            ORDER BY rw0.SeqNo DESC, st0.StNo DESC
        ) lq
        JOIN {{MES_DB}}.dbo.tRecentWork rw
          ON {rw_key} = m.MONo AND rw.SeqNo = lq.SeqNo
        JOIN {{MES_DB}}.dbo.tStation st
          ON rw.Station_guid = st.guid AND st.StNo = lq.StNo
        WHERE CAST(rw.BeginTime AS DATE) = rw.ShtDate
          AND rw.QcOdr = 0
          {date_filter}
        GROUP BY m.MONo, CONVERT(VARCHAR(10), rw.ShtDate, 120)
        """,
        params,
    )


def _push_one_date_to_qlcl(work_date: str, mono_qty: dict[str, int]) -> dict:
    """Push output for a single date to QLCL. Returns response dict."""
    outputs = [{"mono": m, "qty": q} for m, q in mono_qty.items()]
    body = json.dumps({
        "don_vi": APP_UNIT,
        "date": work_date,
        "outputs": outputs,
    }).encode()
    req = _qlcl_request("/api/qc/hanging-output/push", data=body, method="POST")
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read())


def _mes_output_by_plan(since_date: str | None = None) -> dict[tuple[str, str], int]:
    """Sản lượng (MONo app, ngày) — MONo MSD của kế hoạch tách chia theo khoảng ngày."""
    windows = mes_scope.plan_windows()
    if not windows:
        return {}
    overlaps = mes_scope.overlap_index()
    keys = sorted({k for w in windows if (k := w.get("MesKey", w.get("MesMONo")))})
    if not keys:
        return {}
    mes_rows = _query_mes_output(keys, since_date=since_date)
    out: dict[tuple[str, str], int] = {}
    for r in mes_rows:
        work_date = str(r["work_date"])
        for owner, qty in mes_scope.split_qty(windows, overlaps, mes_scope.norm_key(r["MONo"]),
                                              date.fromisoformat(work_date), int(r["Qty"])):
            key = (owner, work_date)
            out[key] = out.get(key, 0) + qty
    return out


def _with_stale_zeros(mes_data: dict[tuple[str, str], int],
                      synced_data: dict[tuple[str, str], int]) -> dict[tuple[str, str], int]:
    """Ngày đã đẩy số > 0 nhưng nay không còn thuộc MONo đó (vd sau khi tách) → đẩy 0."""
    merged = dict(mes_data)
    for key, qty in synced_data.items():
        if key not in merged and qty:
            merged[key] = 0
    return merged


def _push_output_incremental(lookback_days: int = 1) -> dict:
    """Push only changed output data for recent dates to QLCL."""
    since = (date.today() - timedelta(days=lookback_days)).strftime("%Y-%m-%d")

    mes_data = _mes_output_by_plan(since_date=since)

    synced_rows = db.query(
        "SELECT MONo, CONVERT(VARCHAR(10), WorkDate, 120) AS WorkDate, LastQty "
        "FROM app.tOutputSyncLog WHERE WorkDate >= ?",
        (since,),
    )
    synced_data: dict[tuple[str, str], int] = {}
    for r in synced_rows:
        synced_data[(str(r["MONo"]), str(r["WorkDate"])) ] = int(r["LastQty"])
    mes_data = _with_stale_zeros(mes_data, synced_data)
    if not mes_data:
        return {"dates_checked": 0, "dates_pushed": 0, "errors": []}

    changed_by_date: dict[str, dict[str, int]] = {}
    for (mono, work_date), qty in mes_data.items():
        if synced_data.get((mono, work_date)) != qty:
            if work_date not in changed_by_date:
                changed_by_date[work_date] = {}
            changed_by_date[work_date][mono] = qty

    errors: list[str] = []
    dates_pushed = 0
    for work_date, mono_qty in changed_by_date.items():
        try:
            _push_one_date_to_qlcl(work_date, mono_qty)
            _upsert_output_sync_log(
                [(m, work_date, q) for m, q in mono_qty.items()]
            )
            dates_pushed += 1
        except Exception as exc:
            errors.append(f"{work_date}: {exc}")
            logger.warning("Output sync failed for %s: %s", work_date, exc)

    return {
        "dates_checked": len({d for _, d in mes_data}),
        "dates_pushed": dates_pushed,
        "errors": errors,
    }


def _backfill_output_to_qlcl(monos: list[str] | None = None) -> dict:
    """One-time push of ALL historical output data to QLCL. Idempotent.

    ``monos`` (MONo app) giới hạn danh sách đẩy; None = mọi kế hoạch.
    """
    wanted = {str(m).strip() for m in monos} if monos is not None else None
    synced_rows = db.query(
        "SELECT MONo, CONVERT(VARCHAR(10), WorkDate, 120) AS WorkDate, LastQty "
        "FROM app.tOutputSyncLog"
    )
    synced_data: dict[tuple[str, str], int] = {}
    for r in synced_rows:
        synced_data[(str(r["MONo"]), str(r["WorkDate"]))] = int(r["LastQty"])

    mes_data = _with_stale_zeros(_mes_output_by_plan(), synced_data)
    mes_by_date: dict[str, dict[str, int]] = {}
    for (mono, d), qty in mes_data.items():
        if wanted is not None and mono not in wanted:
            continue
        mes_by_date.setdefault(d, {})[mono] = qty
    if not mes_by_date:
        return {"total_dates": 0, "pushed_ok": 0, "pushed_fail": 0, "already_synced": 0}

    total_dates = len(mes_by_date)
    pushed_ok = 0
    pushed_fail = 0
    already_synced = 0

    for i, (work_date, mono_qty) in enumerate(sorted(mes_by_date.items()), 1):
        needs_push = any(
            synced_data.get((m, work_date)) != q for m, q in mono_qty.items()
        )
        if not needs_push:
            already_synced += 1
            continue

        logger.info("Backfill: pushing date %d/%d %s (%d monos)", i, total_dates, work_date, len(mono_qty))
        try:
            _push_one_date_to_qlcl(work_date, mono_qty)
            _upsert_output_sync_log(
                [(m, work_date, q) for m, q in mono_qty.items()]
            )
            pushed_ok += 1
        except Exception as exc:
            pushed_fail += 1
            logger.warning("Backfill failed for %s: %s", work_date, exc)
        time.sleep(0.5)

    return {
        "total_dates": total_dates,
        "pushed_ok": pushed_ok,
        "pushed_fail": pushed_fail,
        "already_synced": already_synced,
    }


def _push_daily_output_to_qlcl(monos: list[str]) -> list[dict] | None:
    """Push daily MES output to QLCL — delegates to incremental sync."""
    if not monos:
        return None
    result = _push_output_incremental(lookback_days=1)
    return [result]


def _do_sync_to_qlcl() -> dict:
    """Core logic: đọc tPlanMaster → push sang QLCL. Gọi được từ cả endpoint lẫn background thread."""
    plan_rows = db.query(
        """
        SELECT CAST(pm.PlanMaster_guid AS NVARCHAR(36)) AS guid,
               pm.MONo,
               pm.SoDonHang,
               pm.StyleNo,
               pm.[LineNo],
               pm.LoaiHang,
               CONVERT(VARCHAR(10), pm.FirstHangDate, 120) AS FirstHangDate,
               pm.SLKH,
               CASE WHEN pm.SLKH + ISNULL(adj.AdjustmentQty, 0) < 0 THEN 0
                    ELSE pm.SLKH + ISNULL(adj.AdjustmentQty, 0) END AS EffectiveSLKH,
               pm.Customer,
               ISNULL((SELECT SUM(Qty) FROM app.tPlanPO po
                        WHERE po.PlanMaster_guid = pm.PlanMaster_guid), 0) AS TotalPOQty,
               ISNULL(dr.[Status], 'active') AS DemandStatus
        FROM app.tPlanMaster pm
        LEFT JOIN app.tDemandRoot dr ON dr.NhuCauMe = pm.NhuCauMe
        OUTER APPLY (
            SELECT SUM(DeltaQty) AS AdjustmentQty
            FROM app.tPlanAdjustment pa
            WHERE pa.PlanMaster_guid = pm.PlanMaster_guid
        ) adj
        ORDER BY pm.FirstHangDate DESC, pm.CreatedAt DESC
        """
    )

    plans = []
    for r in plan_rows:
        mono = str(r.get("MONo") or "").strip()
        if not mono:
            continue
        plans.append({
            "guid":        str(r["guid"]),
            "mono":        mono,
            "ke_hoach":    f"HL-{mono}",
            "line_no":     r.get("LineNo") or 0,
            "style_no":    str(r.get("StyleNo") or "").strip(),
            "customer":    str(r.get("Customer") or "").strip(),
            "loai_hang":   str(r.get("LoaiHang") or "").strip() or None,
            "first_hang":  r.get("FirstHangDate"),
            "san_luong":   int(r.get("EffectiveSLKH") or 0),
            "is_finished": r.get("DemandStatus") == "finished",
        })

    if not plans:
        return {"status": "ok", "message": "Không có kế hoạch nào", "inserted": 0, "updated": 0}

    body = json.dumps({"don_vi": APP_UNIT, "plans": plans}).encode()
    req = _qlcl_request("/api/prod-plan/push-from-hl", data=body, method="POST")
    with urllib.request.urlopen(req, timeout=15) as resp:
        result = json.loads(resp.read())

    return result


def _refresh_plan_employee_assignments(plan_master_guid: str | None = None) -> dict:
    """Rebuild local assignment cache from MES output history for declared plans."""
    where_clause = "WHERE PlanMaster_guid = ?" if plan_master_guid else ""
    params = (plan_master_guid,) if plan_master_guid else ()
    plan_rows = db.query(
        f"""
        SELECT PlanMaster_guid, MONo, NhuCauMe, [LineNo] AS LineNoOut,
               {mes_scope.mes_mono_sql("pm")} AS MesMONo,
               {mes_scope.window_sql("pm")[0]} AS DataFrom,
               {mes_scope.window_sql("pm")[1]} AS DataTo
        FROM app.tPlanMaster pm
        {where_clause}
        ORDER BY FirstHangDate DESC, CreatedAt DESC
        """,
        params,
    )
    refreshed = 0
    assignment_rows: list[dict] = []

    with db.get_conn() as conn:
        cur = conn.cursor()
        for plan in plan_rows:
            plan_guid = plan["PlanMaster_guid"]
            root_mono = str(plan.get("MONo") or "").strip()
            if not root_mono:
                continue
            # Kế hoạch tách: đọc MO MSD gốc, chỉ lấy ngày thuộc kế hoạch này.
            sc = mes_scope.scope(root_mono)
            # View lấy MONo = tên HIỆN TẠI trong tMOM theo MOM_guid -> lọc theo tên hiện tại của guid.
            mo_sql = ("w.MONo IN (SELECT mm.MONo FROM {MES_DB}.dbo.tMOM mm WHERE mm.guid = ?)"
                      if sc.mom_guid else "w.MONo = ?")

            rows = db.query(
                """
                ;WITH RouteSeq AS (
                    SELECT ds.Odr, ds.SeqNo, COALESCE(sd.SeqName, ds.SeqNo) AS SeqName
                    FROM {MES_DB}.dbo.tRouteDS ds
                    JOIN {MES_DB}.dbo.tRouteM rm ON rm.guid = ds.RouteM_guid
                    LEFT JOIN {MES_DB}.dbo.tMOSeqM sm ON sm.MOM_guid = rm.MOM_guid
                    LEFT JOIN {MES_DB}.dbo.tMOSeqD sd
                      ON sd.MOSeqM_guid = sm.guid AND sd.SeqNo = ds.SeqNo
                    WHERE ds.RouteM_guid = ?
                      AND ds.IsUsing = 1
                )
                SELECT
                    w.MONo AS SourceMONo,
                    w.WorkLine,
                    w.StNo,
                    rs.Odr,
                    rs.SeqNo,
                    rs.SeqName,
                    w.EmpID,
                    w.EmpName,
                    SUM(w.Qty) AS Qty,
                    MIN(w.ShtDate) AS FirstWorkDate,
                    MAX(w.ShtDate) AS LastWorkDate
                FROM {MES_DB}.dbo.vHangerRecentWorkSum
                w
                JOIN RouteSeq rs ON rs.SeqNo = w.SeqNo
                WHERE <MO>
                  AND w.ShtDate BETWEEN ? AND ?
                  AND EXISTS (
                      SELECT 1
                      FROM {MES_DB}.dbo.tStation st
                      WHERE st.StNo = w.StNo
                        AND st.StRole = 13
                  )
                  AND w.EmpID IS NOT NULL AND LTRIM(RTRIM(w.EmpID)) <> ''
                  AND UPPER(LTRIM(RTRIM(w.EmpID))) <> 'TEST'
                  AND w.EmpName IS NOT NULL AND LTRIM(RTRIM(w.EmpName)) <> ''
                GROUP BY w.MONo, w.WorkLine, w.StNo, rs.Odr, rs.SeqNo, rs.SeqName, w.EmpID, w.EmpName
                """.replace("<MO>", mo_sql),
                (mes_scope.route_for(sc), sc.key, plan["DataFrom"], plan["DataTo"]),
            )

            cur.execute(
                "DELETE FROM app.tPlanEmployeeAssignment WHERE PlanMaster_guid = ?",
                (plan_guid,),
            )
            bo_phan = str(plan.get("LineNoOut")).strip() if plan.get("LineNoOut") is not None else None
            for r in rows:
                cur.execute(
                    """
                    INSERT INTO app.tPlanEmployeeAssignment
                        (PlanMaster_guid, NhuCauMe, RootMONo, SourceMONo, DonVi,
                         [LineNo], BoPhan, WorkLine, StNo, Odr, SeqNo, SeqName,
                         EmpID, EmpName, Qty, FirstWorkDate, LastWorkDate)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        plan_guid,
                        plan.get("NhuCauMe"),
                        root_mono,
                        r.get("SourceMONo"),
                        APP_UNIT,
                        plan.get("LineNoOut"),
                        bo_phan,
                        r.get("WorkLine"),
                        r.get("StNo"),
                        r.get("Odr"),
                        r.get("SeqNo"),
                        r.get("SeqName"),
                        str(r.get("EmpID") or "").strip(),
                        str(r.get("EmpName") or "").strip(),
                        int(r.get("Qty") or 0),
                        r.get("FirstWorkDate"),
                        r.get("LastWorkDate"),
                    ),
                )
            refreshed += len(rows)

    # Toàn bộ cache (mọi kế hoạch) để danh sách trạm gộp / tổ của NV không bị
    # ghi đè chỉ bằng dữ liệu của kế hoạch vừa đồng bộ.
    assignment_rows = db.query(
        """
        SELECT DonVi, BoPhan, RootMONo, EmpID, EmpName, Odr, SeqName,
               SUM(Qty) AS Qty, MAX(LastWorkDate) AS LastWorkDate
        FROM app.tPlanEmployeeAssignment
        WHERE DonVi = ?
        GROUP BY DonVi, BoPhan, RootMONo, EmpID, EmpName, Odr, SeqName
        """,
        (APP_UNIT,),
    )
    plan_monos = sorted({
        str(p.get("MONo") or "").strip() for p in plan_rows if str(p.get("MONo") or "").strip()
    })
    return {
        "plans": len(plan_rows),
        "assignments": refreshed,
        "plan_monos": plan_monos,
        "employee_rows": assignment_rows,
    }


def _build_qc_employee_payload(employee_rows: list[dict], scope_monos: set[str] | None = None) -> list[dict]:
    """Gom theo NV. scope_monos=None → mọi NV/MONo; ngược lại chỉ NV có mặt ở các MONo đó."""
    employees: dict[str, dict] = {}
    for row in employee_rows:
        emp_id = str(row.get("EmpID") or "").strip()
        emp_name = str(row.get("EmpName") or "").strip()
        if not emp_id or not emp_name:
            continue
        target = employees.setdefault(
            emp_id,
            {"ma_nv": emp_id, "ho_ten": emp_name, "bo_phan": "", "_last": None,
             "station": set(), "plans": {}},
        )
        last = row.get("LastWorkDate")
        if row.get("BoPhan") and (target["_last"] is None or (last is not None and last > target["_last"])):
            target["bo_phan"] = row.get("BoPhan")
            target["_last"] = last
        odr = row.get("Odr")
        seq_name = str(row.get("SeqName") or "").strip()
        if not (odr and seq_name):
            continue
        station = f"Odr {odr} - {seq_name}"
        target["station"].add(station)
        mono = str(row.get("RootMONo") or "").strip()
        if mono:
            target["plans"].setdefault(mono, set()).add(station)

    out = []
    for item in employees.values():
        plans = item.pop("plans")
        item.pop("_last")
        if scope_monos is not None:
            plans = {m: s for m, s in plans.items() if m in scope_monos}
            if not plans:
                continue
        item["station"] = sorted(item["station"])
        item["plans"] = [{"mono": m, "station": sorted(s)} for m, s in sorted(plans.items())]
        out.append(item)
    out.sort(key=lambda x: x["ma_nv"])
    return out


def _do_sync_qc_employees_to_qlcl(plan_master_guid: str | None = None) -> dict:
    refreshed = _refresh_plan_employee_assignments(plan_master_guid)
    full = plan_master_guid is None
    plan_monos = refreshed["plan_monos"]
    employees = _build_qc_employee_payload(
        refreshed["employee_rows"], None if full else set(plan_monos)
    )
    # Vẫn gửi khi không còn NV để QLCL xoá phân công cũ của các MONo này.
    if not employees and not plan_monos:
        return {
            "status": "ok",
            "message": "Không có nhân viên/công đoạn để đồng bộ",
            "plans": refreshed["plans"],
            "assignments": refreshed["assignments"],
            "employees": 0,
            "inserted": 0,
            "updated": 0,
        }

    body = json.dumps({
        "don_vi": APP_UNIT,
        "replace_station_scope": full,
        "plan_monos": plan_monos,
        "employees": employees,
    }, default=str).encode()
    req = _qlcl_request("/api/qc/employees/push-from-hl", data=body, method="POST")
    with urllib.request.urlopen(req, timeout=30) as resp:
        result = json.loads(resp.read())

    with db.get_conn() as conn:
        cur = conn.cursor()
        if plan_master_guid:
            cur.execute(
                "UPDATE app.tPlanEmployeeAssignment SET SyncedAt = SYSDATETIME() "
                "WHERE DonVi = ? AND PlanMaster_guid = ?",
                (APP_UNIT, plan_master_guid),
            )
        else:
            cur.execute(
                "UPDATE app.tPlanEmployeeAssignment SET SyncedAt = SYSDATETIME() "
                "WHERE DonVi = ?",
                (APP_UNIT,),
            )

    result["plans"] = refreshed["plans"]
    result["assignments"] = refreshed["assignments"]
    result["employees"] = len(employees)
    return result


def _run_sync_in_background() -> None:
    global _qlcl_sync_state
    started = datetime.now()
    _qlcl_sync_state = {"status": "running", "step": "Khởi động...", "started_at": started.isoformat()}
    try:
        _qlcl_sync_state["step"] = "Đang push kế hoạch sang QLCL..."
        result = _do_sync_to_qlcl()
        elapsed = round((datetime.now() - started).total_seconds(), 1)
        _qlcl_sync_state = {"status": "done", "result": result, "elapsed_s": elapsed}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        elapsed = round((datetime.now() - started).total_seconds(), 1)
        _qlcl_sync_state = {
            "status": "error",
            "detail": f"QLCL trả lỗi {exc.code}: {detail}",
            "step": _qlcl_sync_state.get("step", ""),
            "elapsed_s": elapsed,
        }
    except Exception as exc:
        elapsed = round((datetime.now() - started).total_seconds(), 1)
        _qlcl_sync_state = {
            "status": "error",
            "detail": f"{type(exc).__name__}: {exc}",
            "step": _qlcl_sync_state.get("step", ""),
            "elapsed_s": elapsed,
        }


@router.post("/api/sync-to-qlcl")
def api_sync_to_qlcl(background_tasks: BackgroundTasks):
    global _qlcl_sync_state
    if _qlcl_sync_state.get("status") == "running":
        return JSONResponse({"status": "running", "message": "Đang đồng bộ, vui lòng chờ..."})
    background_tasks.add_task(_run_sync_in_background)
    _qlcl_sync_state = {"status": "running", "started_at": datetime.now().isoformat()}
    return JSONResponse({"status": "running", "message": "Đang đồng bộ..."}, status_code=202)


@router.get("/api/sync-to-qlcl/status")
def api_sync_to_qlcl_status():
    state = dict(_qlcl_sync_state)
    if state.get("status") == "running" and state.get("started_at"):
        try:
            started = datetime.fromisoformat(state["started_at"])
            state["elapsed_s"] = round((datetime.now() - started).total_seconds(), 1)
        except Exception:
            pass
    if state.get("status") == "done":
        result = state.get("result", {})
        return {**result, "sync_status": "done", "elapsed_s": state.get("elapsed_s")}
    return state


@router.post("/api/backfill-output-to-qlcl")
def api_backfill_output_to_qlcl(request: Request):
    """One-time push of ALL historical output data to QLCL. Idempotent."""
    auth.require_admin(request)
    try:
        return _backfill_output_to_qlcl()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        raise HTTPException(status_code=502, detail=f"QLCL trả lỗi {exc.code}: {detail}")
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Backfill thất bại: {exc}")


@router.post("/api/sync-qc-employees-to-qlcl")
async def api_sync_qc_employees_to_qlcl(request: Request):
    """Push EmpID/Seq assignments from hanging app to QLCL quality_employees."""
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    plan_master_guid = str(payload.get("PlanMaster_guid") or "").strip() or None
    try:
        return _do_sync_qc_employees_to_qlcl(plan_master_guid)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        raise HTTPException(status_code=502, detail=f"QLCL trả lỗi {exc.code}: {detail}")
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Không đồng bộ được nhân sự sang QLCL: {exc}")


@router.get("/qc-assignment")
def page_qc_assignment(request: Request):
    return templates.TemplateResponse(
        "admin/qc-assignment.html",
        {"request": request, "user": request.state.current_user},
    )


@router.get("/api/plan-employee-assignments")
def api_plan_employee_assignments(
    line_no: Optional[int] = None,
    mono: Optional[str] = None,
):
    where = "1=1"
    params: list[Any] = []
    if line_no is not None:
        where += " AND a.[LineNo] = ?"
        params.append(line_no)
    if mono:
        where += " AND a.RootMONo = ?"
        params.append(mono)
    return db.query(
        f"""
        SELECT a.RootMONo, a.SourceMONo, a.DonVi, a.BoPhan,
            a.WorkLine, a.StNo, a.Odr, a.SeqNo, a.SeqName,
            a.EmpID, a.EmpName, a.Qty,
            CONVERT(varchar(10), a.FirstWorkDate, 120) AS FirstWorkDate,
            CONVERT(varchar(10), a.LastWorkDate, 120) AS LastWorkDate,
            CONVERT(varchar(19), a.SyncedAt, 120) AS SyncedAt
        FROM app.tPlanEmployeeAssignment a
        WHERE {where}
        ORDER BY a.Odr, a.SeqName, a.EmpName
        """,
        params if params else None,
    )


@router.get("/api/plan-employee-assignments/lines")
def api_assignment_lines():
    rows = db.query(
        "SELECT DISTINCT a.[LineNo] "
        "FROM app.tPlanEmployeeAssignment a "
        "WHERE a.[LineNo] IS NOT NULL "
        "ORDER BY a.[LineNo]"
    )
    return [{"line_no": r["LineNo"]} for r in rows]


@router.get("/api/plan-employee-assignments/monos")
def api_assignment_monos(line_no: Optional[int] = None):
    where = "1=1"
    params: list[Any] = []
    if line_no is not None:
        where += " AND a.[LineNo] = ?"
        params.append(line_no)
    return db.query(
        f"""
        SELECT DISTINCT a.RootMONo,
            pm.SoDonHang, pm.StyleNo, pm.Customer, pm.[LineNo] AS LineNoOut
        FROM app.tPlanEmployeeAssignment a
        INNER JOIN app.tPlanMaster pm ON pm.PlanMaster_guid = a.PlanMaster_guid
        WHERE {where}
        ORDER BY a.RootMONo
        """,
        params if params else None,
    )


@router.post("/api/plan/{guid}/po")
def api_po_add(guid: str, body: POIn, user: dict = Depends(auth.require_admin)):
    with db.get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO app.tPlanPO (PlanMaster_guid, PONo, Qty, ShipDate, "
            "Notes, CreatedBy) VALUES (?,?,?,?,?,?)",
            (guid, body.po_no, body.qty, body.ship_date, body.notes, _actor_id(user)),
        )
    return {"ok": True}


@router.delete("/api/po/{po_guid}")
def api_po_delete(po_guid: str):
    with db.get_conn() as conn:
        cur = conn.cursor()
        cur.execute("DELETE FROM app.tPlanPO WHERE PlanPO_guid = ?", (po_guid,))
        if cur.rowcount == 0:
            raise HTTPException(404, "PO không tồn tại")
    return {"ok": True}


# ============================================================
# M6 — Cluster station config (6 trạm cho TV-2 + WIP)
# ============================================================
@router.get("/cluster")
def page_cluster(request: Request):
    return templates.TemplateResponse(
        "admin/cluster.html", {"request": request, "user": request.state.current_user}
    )


_CLUSTER_GROUP_SQL = """
    ;WITH Steps AS (
      SELECT ds.Odr, ds.SeqNo, ds.IsCombine, sd.SeqName,
             MAX(CASE WHEN ds.IsCombine = 0 THEN ds.Odr END)
               OVER (ORDER BY ds.Odr ROWS UNBOUNDED PRECEDING) AS HeadOdr,
             rm.guid AS RouteM_guid
      FROM {MES_DB}.dbo.tRouteDS ds
      JOIN {MES_DB}.dbo.tRouteM rm ON ds.RouteM_guid = rm.guid
      LEFT JOIN {MES_DB}.dbo.tMOSeqM sm ON sm.MOM_guid = rm.MOM_guid
      LEFT JOIN {MES_DB}.dbo.tMOSeqD sd ON sd.MOSeqM_guid = sm.guid AND sd.SeqNo = ds.SeqNo
      WHERE ds.RouteM_guid = ?
    ),
    Groups AS (
      SELECT HeadOdr,
             COUNT(*) AS StepCount,
             MIN(RouteM_guid) AS RouteM_guid
      FROM Steps
      GROUP BY HeadOdr
    )
    SELECT g.HeadOdr AS RouteStepOdr,
           STUFF((
             SELECT ' + ' + ISNULL(s2.SeqName, '')
             FROM Steps s2
             WHERE s2.HeadOdr = g.HeadOdr
             ORDER BY s2.Odr
             FOR XML PATH(''), TYPE
           ).value('.', 'nvarchar(max)'), 1, 3, '') AS GroupLabel,
           STUFF((
             SELECT '+' + CAST(s2.SeqNo AS varchar(10))
             FROM Steps s2
             WHERE s2.HeadOdr = g.HeadOdr
             ORDER BY s2.Odr
             FOR XML PATH(''), TYPE
           ).value('.', 'nvarchar(max)'), 1, 1, '') AS SeqNoList,
           g.StepCount,
           ISNULL(STUFF((
             SELECT ',' + CAST(st.StNo AS varchar(10))
             FROM {MES_DB}.dbo.tRouteDT dt
             JOIN {MES_DB}.dbo.tStation st ON dt.Station_guid = st.guid
             WHERE dt.RouteM_guid = g.RouteM_guid
               AND dt.SeqNo IN (SELECT SeqNo FROM Steps WHERE HeadOdr = g.HeadOdr)
             ORDER BY st.StNo
             FOR XML PATH(''), TYPE
           ).value('.', 'nvarchar(max)'), 1, 1, ''), '') AS StationNos
    FROM Groups g
    ORDER BY g.HeadOdr;
"""


def _resolve_canonical_mono(nhu_cau_me: str) -> Optional[str]:
    """NhuCauMe = SoDonHang con đầu → MONo MSD của con đó (kế hoạch tách: MONo gốc)."""
    rows = db.query(
        f"SELECT TOP 1 {mes_scope.mes_mono_sql('pm')} AS MONo FROM app.tPlanMaster pm "
        "WHERE pm.SoDonHang = ? OR pm.NhuCauMe = ? "
        "ORDER BY CASE WHEN pm.SoDonHang = ? THEN 0 ELSE 1 END",
        (nhu_cau_me, nhu_cau_me, nhu_cau_me),
    )
    return rows[0]["MONo"] if rows else None


@router.get("/api/cluster/list")
def api_cluster_list():
    """List NhuCauMe + trạng thái cluster config."""
    return db.query(
        """
        SELECT dr.NhuCauMe, dr.StyleNo, dr.[LineNo] AS LineNoOut,
               (SELECT COUNT(*) FROM app.tClusterStationConfig c
                WHERE c.NhuCauMe = dr.NhuCauMe) AS ClusterCount
        FROM app.tDemandRoot dr
        ORDER BY dr.[LineNo], dr.NhuCauMe
        """
    )


@router.get("/api/cluster/groups/{nhu_cau_me:path}")
def api_cluster_groups(nhu_cau_me: str):
    mono = _resolve_canonical_mono(nhu_cau_me)
    if not mono:
        raise HTTPException(404, f"Không tìm thấy NhuCauCon '{nhu_cau_me}'")
    return {
        "MONo": mono,
        "Groups": db.query(_CLUSTER_GROUP_SQL, (mes_scope.route_of(mono)[1],)) + db.query(
            "SELECT -o.ID AS RouteStepOdr, o.Name AS GroupLabel, "
            "'flat' AS Source, N'Chuyền bệt' AS StationNos "
            "FROM app.tFlatOperation o JOIN app.tDemandRoot d ON d.NhuCauMe=o.NhuCauMe "
            "WHERE o.NhuCauMe=? AND o.IsActive=1 AND d.TrackFlatLine=1 "
            "ORDER BY o.SortOrder,o.ID", (nhu_cau_me,)),
    }


@router.get("/api/cluster/{nhu_cau_me:path}")
def api_cluster_get(nhu_cau_me: str):
    return db.query(
        "SELECT Cluster_guid, ClusterOrder, RouteStepOdr, GroupLabel, Role, CarryoverQty "
        "FROM app.tClusterStationConfig WHERE NhuCauMe = ? "
        "ORDER BY ClusterOrder",
        (nhu_cau_me,),
    )


class ClusterPick(AdminModel):
    cluster_order: int = Field(..., alias="ClusterOrder", ge=1, le=6)
    route_step_odr: int = Field(..., alias="RouteStepOdr")
    group_label: str = Field(..., alias="GroupLabel")
    role: Optional[str] = Field(None, alias="Role")

class ClusterIn(AdminModel):
    picks: list[ClusterPick] = Field(..., alias="Picks")

@router.put("/api/cluster/{nhu_cau_me:path}")
def api_cluster_save(nhu_cau_me: str, body: ClusterIn, user: dict = Depends(auth.require_admin)):
    """Replace mode: xoá hết config cũ → insert 6 picks mới."""
    if len(body.picks) != 6:
        raise HTTPException(400, "Cần đúng 6 cụm (1 first + 4 middle + 1 last)")
    orders = sorted(p.cluster_order for p in body.picks)
    if orders != [1, 2, 3, 4, 5, 6]:
        raise HTTPException(400, "ClusterOrder phải đầy đủ 1..6, mỗi số 1 lần")
    # First = order 1 phải role='first'; Last = order 6 phải role='last'
    by_order = {p.cluster_order: p for p in body.picks}
    if by_order[1].role != "first":
        raise HTTPException(400, "Cụm order 1 phải có Role='first'")
    if by_order[6].role != "last":
        raise HTTPException(400, "Cụm order 6 phải có Role='last'")
    # Production-order check: RouteStepOdr strictly increasing
    # Negative keys identify manual operations; MSD Odr values stay positive.
    all_keys = [by_order[i].route_step_odr for i in range(1, 7)]
    rs_seq = [key for key in all_keys if key >= 0]
    if rs_seq != sorted(set(rs_seq)) or len(set(all_keys)) != 6:
        raise HTTPException(400, "RouteStepOdr phải tăng dần theo thứ tự sản xuất, không trùng")
    available = {g['RouteStepOdr']: g for g in api_cluster_groups(nhu_cau_me)['Groups']}
    for pick in body.picks:
        if pick.route_step_odr not in available:
            raise HTTPException(400, "Công đoạn không còn khả dụng cho nhu cầu này")
        pick.group_label = available[pick.route_step_odr]['GroupLabel']

    # Verify mẹ tồn tại
    if not db.query(
        "SELECT 1 FROM app.tDemandRoot WHERE NhuCauMe = ?", (nhu_cau_me,)
    ):
        raise HTTPException(404, "NhuCauMe không tồn tại")

    with db.get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            "DELETE FROM app.tClusterStationConfig WHERE NhuCauMe = ?",
            (nhu_cau_me,),
        )
        for p in body.picks:
            cur.execute(
                "INSERT INTO app.tClusterStationConfig "
                "(NhuCauMe, ClusterOrder, RouteStepOdr, GroupLabel, Role, CreatedBy) "
                "VALUES (?,?,?,?,?,?)",
                (nhu_cau_me, p.cluster_order, p.route_step_odr,
                 p.group_label, p.role, _actor_id(user)),
            )
    return {"ok": True}


class ClusterCarryoverIn(AdminModel):
    carryover_qty: Optional[int] = Field(None, alias="CarryoverQty", ge=0)


@router.put("/api/cluster-carryover/{nhu_cau_me:path}")
def api_cluster_carryover(
    nhu_cau_me: str,
    cluster_order: int = Query(..., ge=1, le=6),
    body: ClusterCarryoverIn = ...,
    user: dict = Depends(auth.require_admin),
):
    with db.get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            "UPDATE app.tClusterStationConfig SET CarryoverQty = ? "
            "WHERE NhuCauMe = ? AND ClusterOrder = ?",
            (body.carryover_qty, nhu_cau_me, cluster_order),
        )
        if cur.rowcount == 0:
            raise HTTPException(404, "Cụm chưa được cấu hình")
    return {"ok": True}


# ============================================================
# M4 — SAM (Google Sheet sync + CRUD)
# ============================================================
GS_SHEET_ID = "1fWprYtICgdRqKKt0w0szroCFMJ4C_e6QqtQ6o2SOjuc"
GS_GID = "2070629306"
GS_URL = (
    f"https://docs.google.com/spreadsheets/d/{GS_SHEET_ID}"
    f"/export?format=csv&gid={GS_GID}"
)
SAM_FACTORY_KEYWORD = "MARCH 29"
SAM_COL_STYLE = "CC - CONCEPTION"
SAM_COL_VALUE = "SAM_OWE"
SAM_COL_SOT = "SOT"
SAM_COL_TARGET = "TARGET_OWE"
SAM_COL_FACTORY = "Factory"


@router.get("/api/sam")
def api_sam_list():
    return db.query(
        "SELECT StyleNo, SAM, OWE_Target, Source, "
        "CONVERT(varchar(19), UpdatedAt, 120) AS UpdatedAt, UpdatedBy "
        "FROM app.tSAM ORDER BY StyleNo"
    )


class SamIn(AdminModel):
    style_no: str = Field(..., alias="StyleNo")
    sam: float = Field(..., alias="SAM", gt=0)
    source: Optional[str] = Field(None, alias="Source")

@router.put("/api/sam/{style_no}")
def api_sam_upsert(style_no: str, body: SamIn, user: dict = Depends(auth.require_admin)):
    """Manual upsert (override). Source ghi rõ là manual."""
    actor = _actor_id(user)
    src = body.source or f"Manual override by {actor}"
    with db.get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            """
            MERGE app.tSAM AS tgt
            USING (SELECT ? AS StyleNo, ? AS SAM, ? AS Source) AS src
                  ON tgt.StyleNo = src.StyleNo
            WHEN MATCHED THEN UPDATE SET SAM = src.SAM, Source = src.Source,
                                         UpdatedAt = SYSDATETIME(),
                                         UpdatedBy = ?
            WHEN NOT MATCHED THEN INSERT (StyleNo, SAM, Source, UpdatedBy)
                                  VALUES (src.StyleNo, src.SAM, src.Source, ?);
            """,
            (style_no, body.sam, src, actor, actor),
        )
    return {"ok": True}


@router.delete("/api/sam/{style_no}")
def api_sam_delete(style_no: str):
    with db.get_conn() as conn:
        cur = conn.cursor()
        cur.execute("DELETE FROM app.tSAM WHERE StyleNo = ?", (style_no,))
        if cur.rowcount == 0:
            raise HTTPException(404, "Không tìm thấy mã hàng")
    return {"ok": True}


def _do_sam_sync(actor: str = "auto-sync") -> dict:
    """Fetch CSV từ Google Sheet → UPSERT app.tSAM theo StyleNo. Dùng cho cả API và auto-sync."""
    with urllib.request.urlopen(GS_URL, timeout=30) as resp:
        raw = resp.read().decode("utf-8")

    reader = csv.reader(io.StringIO(raw))
    rows = list(reader)
    if len(rows) < 3:
        raise ValueError("Sheet rỗng hoặc cấu trúc lạ")

    header = rows[1]
    idx_factory = header.index(SAM_COL_FACTORY)
    idx_style = header.index(SAM_COL_STYLE)
    idx_sam = header.index(SAM_COL_VALUE)
    idx_sot = header.index(SAM_COL_SOT)
    idx_target = header.index(SAM_COL_TARGET)

    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    src_label = f"Google Sheet · synced {timestamp}"
    src_label_sot = f"Google Sheet (SOT fallback) · synced {timestamp}"

    inserted = updated = skipped = 0
    sot_fallback = 0
    invalid: list[dict] = []

    with db.get_conn() as conn:
        cur = conn.cursor()
        for r in rows[2:]:
            if len(r) <= max(idx_sam, idx_sot, idx_target):
                continue
            factory = (r[idx_factory] or "").strip()
            style = (r[idx_style] or "").strip()
            sam_raw = (r[idx_sam] or "").strip()
            sot_raw = (r[idx_sot] or "").strip()
            target_raw = (r[idx_target] or "").strip()
            if SAM_FACTORY_KEYWORD not in factory or not style:
                continue
            # Mã chưa có SAM_OWE → fallback dùng cột SOT làm SAM.
            from_sot = not sam_raw and bool(sot_raw)
            value_raw = sam_raw or sot_raw
            if not value_raw:
                continue
            row_src = src_label_sot if from_sot else src_label
            if from_sot:
                sot_fallback += 1
            try:
                sam_val = float(value_raw.replace(",", "."))
                if sam_val <= 0:
                    raise ValueError("SAM <= 0")
            except ValueError:
                invalid.append({"StyleNo": style, "raw_sam": value_raw})
                continue
            target_val: Optional[float] = None
            if target_raw:
                try:
                    target_val = float(target_raw.replace(",", "."))
                    if not (0 < target_val <= 1.5):
                        target_val = None
                except ValueError:
                    target_val = None

            cur.execute(
                "SELECT SAM, OWE_Target FROM app.tSAM WHERE StyleNo = ?", (style,)
            )
            row = cur.fetchone()
            if row is None:
                cur.execute(
                    "INSERT INTO app.tSAM (StyleNo, SAM, OWE_Target, Source, UpdatedBy) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (style, sam_val, target_val, row_src, actor),
                )
                inserted += 1
            else:
                cur_sam = float(row[0])
                cur_target = float(row[1]) if row[1] is not None else None
                if cur_sam != sam_val or cur_target != target_val:
                    cur.execute(
                        "UPDATE app.tSAM SET SAM = ?, OWE_Target = ?, Source = ?, "
                        "UpdatedAt = SYSDATETIME(), UpdatedBy = ? WHERE StyleNo = ?",
                        (sam_val, target_val, row_src, actor, style),
                    )
                    updated += 1
                else:
                    skipped += 1

    return {
        "ok": True,
        "inserted": inserted,
        "updated": updated,
        "skipped": skipped,
        "sot_fallback": sot_fallback,
        "invalid_count": len(invalid),
        "invalid_samples": invalid[:10],
        "synced_at": timestamp,
    }


@router.post("/api/sam/sync")
def api_sam_sync(user: dict = Depends(auth.require_admin)):
    """Fetch CSV từ Google Sheet → UPSERT app.tSAM theo StyleNo."""
    try:
        return _do_sam_sync(actor=_actor_id(user))
    except (urllib.error.URLError, OSError) as exc:
        raise HTTPException(
            502,
            f"Không fetch được Google Sheet (kiểm tra share setting): {exc}",
        ) from exc
    except ValueError as exc:
        raise HTTPException(502, str(exc)) from exc


# ============================================================
# M6 — User (tổ trưởng / admin)
# ============================================================
class UserIn(AdminModel):
    user_id: str = Field(..., alias="UserID", min_length=1, max_length=50)
    display_name: Optional[str] = Field(None, alias="DisplayName")
    unit: Optional[str] = Field(None, alias="Unit")
    dept: Optional[int] = Field(None, alias="Dept", ge=1, le=10)
    role: str = Field("to_truong", alias="Role")


@router.get("/api/user")
def api_user_list():
    return db.query(
        "SELECT UserID, DisplayName, Unit, Dept, Role, "
        "CONVERT(varchar(19), CreatedAt, 120) AS CreatedAt "
        "FROM app.tUser ORDER BY Dept, UserID"
    )


@router.post("/api/user")
def api_user_create(body: UserIn):
    try:
        with db.get_conn() as conn:
            cur = conn.cursor()
            # IsActive bỏ trống → DB DEFAULT 1 (DF_tUser_IsActive)
            cur.execute(
                "INSERT INTO app.tUser "
                "(UserID, DisplayName, Unit, Dept, Role) "
                "VALUES (?, ?, ?, ?, ?)",
                (body.user_id, body.display_name, body.unit,
                 body.dept, body.role),
            )
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"Lưu thất bại: {exc}") from exc
    return {"ok": True}


class UserUpdate(AdminModel):
    display_name: Optional[str] = Field(None, alias="DisplayName")
    unit: Optional[str] = Field(None, alias="Unit")
    dept: Optional[int] = Field(None, alias="Dept", ge=1, le=10)
    role: str = Field(..., alias="Role")


@router.put("/api/user/{user_id}")
def api_user_update(user_id: str, body: UserUpdate):
    # IsActive không cập nhật qua UI — dùng sqlcmd nếu cần deactivate
    with db.get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            "UPDATE app.tUser SET "
            "DisplayName = ?, Unit = ?, Dept = ?, Role = ? "
            "WHERE UserID = ?",
            (body.display_name, body.unit, body.dept, body.role, user_id),
        )
        if cur.rowcount == 0:
            raise HTTPException(404, "User không tồn tại")
    return {"ok": True}


@router.delete("/api/user/{user_id}")
def api_user_delete(user_id: str):
    if user_id == "admin":
        raise HTTPException(400, "Không thể xoá tài khoản admin")
    with db.get_conn() as conn:
        cur = conn.cursor()
        cur.execute("DELETE FROM app.tUser WHERE UserID = ?", (user_id,))
        if cur.rowcount == 0:
            raise HTTPException(404, "User không tồn tại")
    return {"ok": True}


# ============================================================
# M8 — Hiệu chỉnh lộ trình (Target Override)
# ============================================================
@router.get("/target-override")
def page_target_override(request: Request):
    return templates.TemplateResponse(
        "admin/target-override.html",
        {"request": request, "user": request.state.current_user},
    )


@router.get("/api/target-override/lines")
def api_target_override_lines():
    rows = db.query(
        "SELECT DISTINCT [LineNo] FROM app.tPlanMaster "
        "WHERE [LineNo] IS NOT NULL ORDER BY [LineNo]"
    )
    return [{"line_no": r["LineNo"]} for r in rows]


@router.get("/api/target-override/plans")
def api_target_override_plans(line_no: int):
    rows = db.query(
        "SELECT pm.PlanMaster_guid, pm.MONo, pm.StyleNo, pm.Customer, "
        "pm.FirstHangDate, "
        "CASE WHEN pm.SLKH + ISNULL(adj.AdjustmentQty, 0) < 0 THEN 0 "
        "     ELSE pm.SLKH + ISNULL(adj.AdjustmentQty, 0) END AS SLKH "
        "FROM app.tPlanMaster pm "
        "OUTER APPLY (SELECT SUM(pa.DeltaQty) AS AdjustmentQty "
        "             FROM app.tPlanAdjustment pa "
        "             WHERE pa.PlanMaster_guid = pm.PlanMaster_guid) adj "
        "WHERE pm.[LineNo] = ? AND pm.FirstHangDate IS NOT NULL "
        "ORDER BY pm.FirstHangDate DESC",
        (line_no,),
    )
    for r in rows:
        if r["FirstHangDate"]:
            r["FirstHangDate"] = r["FirstHangDate"].strftime("%Y-%m-%d")
    return rows


@router.get("/api/target-override")
def api_target_override_list(plan_guid: str):
    rows = db.query(
        "SELECT o.Override_guid, o.DayN, o.TargetQty, o.Notes, "
        "o.CreatedBy, CONVERT(varchar(19), o.CreatedAt, 120) AS CreatedAt "
        "FROM app.tTargetOverride o "
        "WHERE o.PlanMaster_guid = ? "
        "ORDER BY o.DayN",
        (plan_guid,),
    )
    return rows


class TargetOverrideIn(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    plan_guid: str = Field(..., alias="PlanMasterGuid")
    day_n: int = Field(..., alias="DayN", ge=1)
    target_qty: int = Field(..., alias="TargetQty", gt=0)
    notes: Optional[str] = Field(None, alias="Notes")


@router.post("/api/target-override")
def api_target_override_create(
    body: TargetOverrideIn, user: dict = Depends(auth.require_admin),
):
    actor = _actor_id(user)
    existing = db.query(
        "SELECT 1 FROM app.tTargetOverride "
        "WHERE PlanMaster_guid = ? AND DayN = ?",
        (body.plan_guid, body.day_n),
    )
    if existing:
        with db.get_conn() as conn:
            cur = conn.cursor()
            cur.execute(
                "UPDATE app.tTargetOverride SET TargetQty = ?, Notes = ?, "
                "CreatedBy = ?, CreatedAt = SYSDATETIME() "
                "WHERE PlanMaster_guid = ? AND DayN = ?",
                (body.target_qty, body.notes, actor, body.plan_guid, body.day_n),
            )
        return {"ok": True, "action": "updated"}
    with db.get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO app.tTargetOverride "
            "(PlanMaster_guid, DayN, TargetQty, Notes, CreatedBy) "
            "VALUES (?, ?, ?, ?, ?)",
            (body.plan_guid, body.day_n, body.target_qty, body.notes, actor),
        )
    return {"ok": True, "action": "created"}


@router.delete("/api/target-override/{override_guid}")
def api_target_override_delete(
    override_guid: str, user: dict = Depends(auth.require_admin),
):
    with db.get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            "DELETE FROM app.tTargetOverride WHERE Override_guid = ?",
            (override_guid,),
        )
        if cur.rowcount == 0:
            raise HTTPException(404, "Override không tồn tại")
    return {"ok": True}


# ============================================================
# M9 — Phân bổ sản lượng ngày cũ (Historical Output Allocation)
# ============================================================
@router.get("/historical-output-allocation")
def page_historical_output_allocation(request: Request):
    return templates.TemplateResponse(
        "admin/historical-output-allocation.html",
        {"request": request, "user": request.state.current_user},
    )


@router.get("/api/historical-output-allocation/lines")
def api_historical_output_allocation_lines(source: str = ""):
    where = "WHERE [LineNo] IS NOT NULL"
    params: tuple = ()
    if source == "flat_sheet":
        where += " AND Source = 'flat_sheet'"
    elif source == "hanging":
        where += " AND (Source IS NULL OR Source <> 'flat_sheet')"
    rows = db.query(
        f"SELECT DISTINCT [LineNo] FROM app.tDemandRoot {where} ORDER BY [LineNo]",
        params,
    )
    return [{"line_no": r["LineNo"]} for r in rows]


@router.get("/api/historical-output-allocation/demands")
def api_historical_output_allocation_demands(line_no: int, source: str = ""):
    where = "WHERE dr.[LineNo] = ?"
    params: list = [line_no]
    if source == "flat_sheet":
        where += " AND dr.Source = 'flat_sheet'"
    elif source == "hanging":
        where += " AND (dr.Source IS NULL OR dr.Source <> 'flat_sheet')"
    rows = db.query(
        "SELECT dr.NhuCauMe, dr.StyleNo, dr.[LineNo] AS LineNoOut, "
        "ISNULL(v.SLKH, 0) AS SLKH "
        "FROM app.tDemandRoot dr "
        "LEFT JOIN app.vDemandRoot v ON v.NhuCauMe = dr.NhuCauMe "
        f"{where} ORDER BY dr.NhuCauMe",
        tuple(params),
    )
    if source == "flat_sheet":
        qty_map = _flat_snapshot_qty()
        for r in rows:
            r["SLKH"] = qty_map.get(r["NhuCauMe"], r["SLKH"])
    return rows


@router.get("/api/historical-output-allocation")
def api_historical_output_allocation_detail(
    nhu_cau_me: str, allocation_date: str | None = None,
):
    if allocation_date:
        rows = db.query(
            "SELECT a.NhuCauMe, CONVERT(varchar(10), a.AllocationDate, 23) AS AllocationDate, "
            "a.OvertimePercent, a.Notes, a.UpdatedBy, "
            "CONVERT(varchar(19), a.UpdatedAt, 120) AS UpdatedAt "
            "FROM app.tHistoricalOutputAllocation a "
            "WHERE a.NhuCauMe = ? AND a.AllocationDate = ?",
            (nhu_cau_me, allocation_date),
        )
        return rows[0] if rows else None
    rows = db.query(
        "SELECT a.NhuCauMe, CONVERT(varchar(10), a.AllocationDate, 23) AS AllocationDate, "
        "a.OvertimePercent, a.Notes, a.UpdatedBy, "
        "CONVERT(varchar(19), a.UpdatedAt, 120) AS UpdatedAt "
        "FROM app.tHistoricalOutputAllocation a "
        "WHERE a.NhuCauMe = ? ORDER BY a.AllocationDate",
        (nhu_cau_me,),
    )
    return rows


HISTORICAL_ALLOCATION_SENTINEL = "1900-01-01"


class HistoricalOutputAllocationIn(AdminModel):
    nhu_cau_me: str = Field(..., alias="NhuCauMe")
    allocation_date: str = Field(HISTORICAL_ALLOCATION_SENTINEL, alias="AllocationDate")
    allocation_date_to: Optional[str] = Field(None, alias="AllocationDateTo")
    overtime_percent: float = Field(..., alias="OvertimePercent", ge=0, le=100)
    notes: Optional[str] = Field(None, alias="Notes", max_length=200)


def _historical_allocation_dates(body: HistoricalOutputAllocationIn) -> list[str]:
    """Danh sách ngày áp dụng: dòng Mặc định (sentinel) hoặc từng ngày trong giai đoạn."""
    start_raw = body.allocation_date or HISTORICAL_ALLOCATION_SENTINEL
    if start_raw == HISTORICAL_ALLOCATION_SENTINEL:
        return [HISTORICAL_ALLOCATION_SENTINEL]
    try:
        start = date.fromisoformat(start_raw)
    except ValueError as exc:
        raise HTTPException(400, "Ngày bắt đầu không hợp lệ") from exc
    end_raw = body.allocation_date_to or start_raw
    try:
        end = date.fromisoformat(end_raw)
    except ValueError as exc:
        raise HTTPException(400, "Ngày kết thúc không hợp lệ") from exc
    if end < start:
        raise HTTPException(400, "Ngày kết thúc phải sau hoặc bằng ngày bắt đầu")
    return [
        (start + timedelta(days=offset)).isoformat()
        for offset in range((end - start).days + 1)
    ]


@router.post("/api/historical-output-allocation")
def api_historical_output_allocation_save(
    body: HistoricalOutputAllocationIn,
    user: dict = Depends(auth.require_admin),
):
    actor = _actor_id(user)
    dates = _historical_allocation_dates(body)
    created = 0
    updated = 0
    with db.get_conn() as conn:
        cur = conn.cursor()
        for alloc_date in dates:
            cur.execute(
                "UPDATE app.tHistoricalOutputAllocation SET "
                "OvertimePercent = ?, Notes = ?, UpdatedAt = SYSDATETIME(), UpdatedBy = ? "
                "WHERE NhuCauMe = ? AND AllocationDate = ?",
                (body.overtime_percent, body.notes, actor, body.nhu_cau_me, alloc_date),
            )
            if cur.rowcount == 0:
                try:
                    cur.execute(
                        "INSERT INTO app.tHistoricalOutputAllocation "
                        "(NhuCauMe, AllocationDate, OvertimePercent, Notes, UpdatedBy) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (body.nhu_cau_me, alloc_date, body.overtime_percent, body.notes, actor),
                    )
                    created += 1
                except Exception as exc:  # noqa: BLE001
                    raise HTTPException(400, f"Lưu tỷ lệ thất bại: {exc}") from exc
            else:
                updated += 1
    action = "created" if created and not updated else "updated"
    return {"ok": True, "action": action, "created": created, "updated": updated, "days": len(dates)}


@router.delete("/api/historical-output-allocation/{nhu_cau_me}")
def api_historical_output_allocation_delete(
    nhu_cau_me: str,
    allocation_date: str = "1900-01-01",
    user: dict = Depends(auth.require_admin),
):
    with db.get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            "DELETE FROM app.tHistoricalOutputAllocation "
            "WHERE NhuCauMe = ? AND AllocationDate = ?",
            (nhu_cau_me, allocation_date),
        )
        if cur.rowcount == 0:
            raise HTTPException(404, "Nhu cầu mẹ chưa có cấu hình phân bổ")
    return {"ok": True}


def _flat_snapshot_qty() -> dict[str, int]:
    """Build {NhuCauMe: quantity} from the latest flat sheet snapshot."""
    try:
        from .flat_sheet import snapshot
        plans = snapshot().get("plans", [])
        return {p["demand"]: int(p.get("quantity") or 0) for p in plans}
    except Exception:
        return {}


# ============================================================
# M10 — Hiệu chỉnh lộ trình — Chuyền bệt (Flat Target Override)
# ============================================================
@router.get("/api/flat-target-override/lines")
def api_flat_target_override_lines():
    rows = db.query(
        "SELECT DISTINCT [LineNo] FROM app.tDemandRoot "
        "WHERE Source = 'flat_sheet' AND [LineNo] IS NOT NULL "
        "ORDER BY [LineNo]"
    )
    return [{"line_no": r["LineNo"]} for r in rows]


@router.get("/api/flat-target-override/demands")
def api_flat_target_override_demands(line_no: int):
    rows = db.query(
        "SELECT dr.NhuCauMe, dr.StyleNo, dr.[LineNo] AS LineNoOut, "
        "dr.LDBienChe "
        "FROM app.tDemandRoot dr "
        "WHERE dr.Source = 'flat_sheet' AND dr.[LineNo] = ? "
        "ORDER BY dr.NhuCauMe",
        (line_no,),
    )
    qty_map = _flat_snapshot_qty()
    for r in rows:
        r["SLKH"] = qty_map.get(r["NhuCauMe"], 0)
    return rows


@router.get("/api/flat-target-override")
def api_flat_target_override_list(nhu_cau_me: str):
    return db.query(
        "SELECT o.Override_guid, o.DayN, o.TargetQty, o.Notes, "
        "o.CreatedBy, CONVERT(varchar(19), o.CreatedAt, 120) AS CreatedAt "
        "FROM app.tFlatTargetOverride o "
        "WHERE o.NhuCauMe = ? ORDER BY o.DayN",
        (nhu_cau_me,),
    )


class FlatTargetOverrideIn(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    nhu_cau_me: str = Field(..., alias="NhuCauMe")
    day_n: int = Field(..., alias="DayN", ge=1)
    target_qty: int = Field(..., alias="TargetQty", gt=0)
    notes: Optional[str] = Field(None, alias="Notes")


@router.post("/api/flat-target-override")
def api_flat_target_override_create(
    body: FlatTargetOverrideIn, user: dict = Depends(auth.require_admin),
):
    actor = _actor_id(user)
    existing = db.query(
        "SELECT 1 FROM app.tFlatTargetOverride "
        "WHERE NhuCauMe = ? AND DayN = ?",
        (body.nhu_cau_me, body.day_n),
    )
    if existing:
        with db.get_conn() as conn:
            conn.cursor().execute(
                "UPDATE app.tFlatTargetOverride SET TargetQty = ?, Notes = ?, "
                "CreatedBy = ?, CreatedAt = SYSDATETIME() "
                "WHERE NhuCauMe = ? AND DayN = ?",
                (body.target_qty, body.notes, actor, body.nhu_cau_me, body.day_n),
            )
        return {"ok": True, "action": "updated"}
    with db.get_conn() as conn:
        conn.cursor().execute(
            "INSERT INTO app.tFlatTargetOverride "
            "(NhuCauMe, DayN, TargetQty, Notes, CreatedBy) "
            "VALUES (?, ?, ?, ?, ?)",
            (body.nhu_cau_me, body.day_n, body.target_qty, body.notes, actor),
        )
    return {"ok": True, "action": "created"}


@router.delete("/api/flat-target-override/{override_guid}")
def api_flat_target_override_delete(
    override_guid: str, user: dict = Depends(auth.require_admin),
):
    with db.get_conn() as conn:
        cur = conn.cursor()
        cur.execute(
            "DELETE FROM app.tFlatTargetOverride WHERE Override_guid = ?",
            (override_guid,),
        )
        if cur.rowcount == 0:
            raise HTTPException(404, "Override không tồn tại")
    return {"ok": True}
