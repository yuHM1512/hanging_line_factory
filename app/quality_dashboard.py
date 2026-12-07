"""Dashboard lỗi chuyền treo (chỉ admin) — /quality.

Nguồn lỗi: ``tRecentFail`` (1 dòng = 1 lần QC loại 1 SP, quy cho 1 công đoạn).
Mẫu số "SP đạt": cùng trạm lấy sản lượng với TV-1 (``tv._tv1_qc_filter``:
trạm cụm 6, fallback trạm QC cuối StRole=13) và ``QcOdr = 0``.

Phạm vi: chỉ MONo khai báo trong ``app.tPlanMaster``. Lỗi và sản lượng đều
khớp đúng MONo (giống TV-1), không gộp ``LIKE MONo-%``.

Định nghĩa (đếm theo SP = ``ProInfo_guid``):
- dat        = SP đạt tại trạm sản lượng trong kỳ
- sp_loi     = SP có ít nhất 1 lần bị loại trong kỳ (theo ngày phát hiện)
- kiem       = dat ∪ sp_loi  (SP vừa lỗi vừa đạt trong kỳ chỉ tính 1 lần)
- ti_le_loi  = sp_loi / kiem
- fpy        = SP đạt mà chưa từng bị loại / kiem
- tai_che    = SP lỗi trong kỳ đã sửa và quét đạt lại tại trạm sản lượng
- chua_tai_che = SP lỗi trong kỳ chưa đạt lại (tính đến hiện tại)
- gio_sua_tb = bình quân theo SP: lần loại đầu tiên → lần đạt lại
"""
from __future__ import annotations

import threading
import time as _time_mod
from concurrent.futures import ThreadPoolExecutor
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.templating import Jinja2Templates

from . import auth, db, mes_scope, tv

BASE_DIR = Path(__file__).resolve().parent.parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

router = APIRouter(
    prefix="/quality",
    tags=["quality"],
    dependencies=[Depends(auth.require_admin)],
)

MAX_RANGE_DAYS = 186
INSIGHT_MIN_SP_LAM = 100   # trạm phải làm ≥ 100 SP công đoạn đó mới đem so
INSIGHT_MIN_SP_LOI = 3     # trạm cao nhất phải có ≥ 3 SP lỗi
INSIGHT_MIN_RATIO = 2.0    # chênh ≥ 2 lần (hoặc trạm thấp nhất 0 lỗi)
DEFECT_TARGET_PCT = 5.0
PENDING_LIMIT = 300        # số SP chưa tái chế tối đa trả về danh sách
SLOT_LABELS = ["07:30–09:30", "09:30–11:30", "12:30–14:30", "14:30–16:30", "Sau 16:30"]
# Mốc giống tv._slot_from_time: trước 09:30 → slot 1, 11:30–12:30 (nghỉ trưa) gom vào slot 3
SLOT_SQL = ("CASE WHEN CAST(rw.BeginTime AS time) < '09:30' THEN 1 "
            "WHEN CAST(rw.BeginTime AS time) < '11:30' THEN 2 "
            "WHEN CAST(rw.BeginTime AS time) < '14:30' THEN 3 "
            "WHEN CAST(rw.BeginTime AS time) < '16:30' THEN 4 ELSE 5 END")
REPAIR_BUCKETS = [(1, "< 1 giờ"), (4, "1–4 giờ"), (8, "4–8 giờ"), (24, "8–24 giờ"),
                  (72, "1–3 ngày"), (None, "> 3 ngày")]  # cùng mức TV-3 (tv.api_tv3 / flat_tv); chưa tách theo loại hàng

_QC_FILTER_CACHE: dict[str, tuple[float, tuple]] = {}
_QC_FILTER_TTL_SEC = 1800   # trạm sản lượng của 1 MONo gần như không đổi trong ngày
# Cache kết quả /api/data: kỳ có hôm nay thì ngắn (dữ liệu đang chạy), kỳ đã qua thì dài.
_DATA_CACHE: dict[tuple, tuple[float, dict]] = {}
_DATA_CACHE_LOCK = threading.Lock()
_DATA_TTL_LIVE_SEC = 60
_DATA_TTL_PAST_SEC = 900
_DATA_CACHE_MAX = 64
_POOL = ThreadPoolExecutor(max_workers=6, thread_name_prefix="quality")


# ============================================================
# Helpers
# ============================================================
def _pct(num: float, den: float) -> Optional[float]:
    return round(100.0 * num / den, 2) if den else None


def _iso(v: Any) -> Optional[str]:
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.isoformat(timespec="seconds")
    if isinstance(v, date):
        return v.isoformat()
    return str(v)


def _norm_name(name: Optional[str]) -> str:
    return " ".join((name or "").split()).upper()


def _seq_sort_key(seq: Any) -> tuple:
    s = str(seq or "").strip()
    try:
        return (0, int(s), s)
    except ValueError:
        return (1, 0, s)


def _check_range(d_from: date, d_to: date) -> None:
    if d_from > d_to:
        raise HTTPException(400, "Ngày bắt đầu phải trước ngày kết thúc")
    if (d_to - d_from).days + 1 > MAX_RANGE_DAYS:
        raise HTTPException(400, f"Khoảng ngày tối đa {MAX_RANGE_DAYS} ngày")


def _qc_filter(mono: str) -> tuple:
    """(SeqNo, StNo) trạm sản lượng của MONo — giống TV-1, cache 5 phút.

    StNo = None khi TV-1 cộng mọi trạm ở bước cuối cụm 6 (bàn QC song song).
    """
    now = _time_mod.monotonic()
    hit = _QC_FILTER_CACHE.get(mono)
    if hit and now - hit[0] < _QC_FILTER_TTL_SEC:
        return hit[1]
    result = tv._tv1_qc_filter(mono)
    _QC_FILTER_CACHE[mono] = (now, result)
    return result


def _active_plans(d_from: date, d_to: date, line_no: Optional[int],
                  mono: Optional[str]) -> list[dict]:
    """MONo khai báo có scan hoặc có lỗi trong kỳ."""
    where = "pm.MONo IS NOT NULL"
    params: list[Any] = []
    if line_no is not None:
        where += " AND pm.[LineNo] = ?"
        params.append(line_no)
    if mono:
        where += " AND pm.MONo = ?"
        params.append(mono)
    params += [d_from, d_to, d_from, d_to]
    # Kế hoạch tách nhu cầu mẹ: đọc MO MSD gốc, chỉ trong khoảng ngày của kế hoạch.
    # Khoá MSD = MesMOMGuid (MO bị đổi tên trên MES) hoặc MONo MSD (chưa migration 026).
    mes_scope.ensure_guids()
    mes = mes_scope.mes_mono_sql("pm")
    key = mes_scope.plan_key_sql("pm")
    rk, fk = mes_scope.scan_key_col("rw"), mes_scope.scan_key_col("f")
    w_from, w_to = mes_scope.window_sql("pm")
    return db.query(
        f"""
        SELECT pm.MONo, MIN(pm.[LineNo]) AS [LineNo],
               MAX(pm.SoDonHang) AS SoDonHang, MAX(pm.StyleNo) AS StyleNo,
               MAX(pm.NhuCauMe) AS NhuCauMe, MAX(dr.PhanLoaiDH) AS LoaiHang,
               MAX({mes}) AS MesMONo, MAX(CAST({key} AS nvarchar(200))) AS MesKey,
               MAX({w_from}) AS DFrom, MAX({w_to}) AS DTo
        FROM app.tPlanMaster pm
        LEFT JOIN app.tDemandRoot dr ON dr.NhuCauMe = pm.NhuCauMe
        WHERE {where}
          AND (EXISTS (SELECT 1 FROM {{MES_DB}}.dbo.tRecentWork rw
                       WHERE {rk} = {key} AND rw.ShtDate BETWEEN ? AND ?
                         AND rw.ShtDate BETWEEN {w_from} AND {w_to})
               OR EXISTS (SELECT 1 FROM {{MES_DB}}.dbo.tRecentFail f
                          WHERE {fk} = {key} AND f.ShtDate BETWEEN ? AND ?
                            AND f.ShtDate BETWEEN {w_from} AND {w_to}))
        GROUP BY pm.MONo
        ORDER BY MIN(pm.[LineNo]), pm.MONo
        """,
        params,
    )


def _mes_key(p: dict) -> Optional[str]:
    """Khoá MSD của kế hoạch (MOM_guid hoặc MONo MSD) — so với ``scan_key_col()``."""
    if "MesKey" in p:
        return p["MesKey"]
    return p.get("MesMONo") or p["MONo"]


def _win_values(plans: list[dict]) -> tuple[str, list[Any]]:
    """VALUES (MONo app, khoá MSD, từ ngày, đến ngày) cho từng kế hoạch."""
    values, params = [], []
    for p in plans:
        values.append("(?, ?, CAST(? AS date), CAST(? AS date))")
        params += [p["MONo"], _mes_key(p),
                   p.get("DFrom") or date(1900, 1, 1), p.get("DTo") or date(9999, 12, 31)]
    return ", ".join(values), params


def _win_cte(plans: list[dict]) -> tuple[str, list[Any]]:
    """CTE ``Win(MONo, MesKey, DFrom, DTo)``."""
    vals, params = _win_values(plans)
    return ("Win(MONo, MesKey, DFrom, DTo) AS (SELECT * FROM (VALUES "
            + vals + ") v(MONo, MesKey, DFrom, DTo))"), params


def _scope_cte(plans: list[dict]) -> tuple[str, list[Any]]:
    """CTE ``Scope(MONo, MesKey, DFrom, DTo, QcSeq, QcSt)`` dựng từ VALUES có tham số.

    MONo = MONo app (khoá kết quả); MesKey (MOM_guid / MONo MSD) + [DFrom, DTo] = phần
    dữ liệu MSD thuộc kế hoạch (kế hoạch tách nhu cầu mẹ dùng chung MO, chia theo ngày).
    """
    values, params = [], []
    monos = [p["MONo"] for p in plans]
    filters = dict(zip(monos, _POOL.map(_qc_filter, monos))) if len(monos) > 1 \
        else {m: _qc_filter(m) for m in monos}
    for p in plans:
        seq, stno = filters[p["MONo"]]
        # QcSt NULL = mọi trạm (TV-1 cụm 6)
        values.append("(?, ?, CAST(? AS date), CAST(? AS date), ?, CAST(? AS int))")
        params += [p["MONo"], _mes_key(p),
                   p.get("DFrom") or date(1900, 1, 1), p.get("DTo") or date(9999, 12, 31),
                   seq, stno]
    sql = ("Scope(MONo, MesKey, DFrom, DTo, QcSeq, QcSt) AS (SELECT * FROM (VALUES "
           + ", ".join(values) + ") v(MONo, MesKey, DFrom, DTo, QcSeq, QcSt))")
    return sql, params


# ============================================================
# Raw data (4 query nền, tổng hợp ở Python)
# ============================================================
def _fetch(plans: list[dict], d_from: date, d_to: date) -> dict:
    scope_sql, scope_params = _scope_cte(plans)
    rk, fk = mes_scope.scan_key_col("rw"), mes_scope.scan_key_col("f")

    q_fails = _POOL.submit(
        db.query,
        f"""
        ;WITH {scope_sql}
        SELECT f.ProInfo_guid, s.MONo, f.ShtDate, f.QcTime,
               f.SeqNo, f.SeqName, f.StNo, f.EmpID, f.EmpName,
               f.StNo_QC, f.StRole_QC, f.SeqName_QC, f.EmpID_QC, f.EmpName_QC,
               f.ColorNo, f.SizeNo
        FROM {{MES_DB}}.dbo.tRecentFail f
        JOIN Scope s ON {fk} = s.MesKey AND f.ShtDate BETWEEN s.DFrom AND s.DTo
        WHERE f.ShtDate BETWEEN ? AND ?
        """,
        scope_params + [d_from, d_to],
    )

    # SP đạt theo MONo × ngày + phần trong đó từng bị loại (bất kỳ ngày nào)
    q_output = _POOL.submit(
        db.query,
        f"""
        ;WITH {scope_sql}
        SELECT s.MONo, rw.ShtDate,
               ISNULL(SUM(rw.Qty), 0) AS dat,
               ISNULL(SUM(CASE WHEN fx.ProInfo_guid IS NOT NULL
                               THEN rw.Qty ELSE 0 END), 0) AS dat_tung_loi
        FROM Scope s
        JOIN {{MES_DB}}.dbo.tRecentWork rw
          ON {rk} = s.MesKey AND rw.SeqNo = s.QcSeq
         AND rw.ShtDate BETWEEN s.DFrom AND s.DTo
        JOIN {{MES_DB}}.dbo.tStation st
          ON rw.Station_guid = st.guid AND (s.QcSt IS NULL OR st.StNo = s.QcSt)
        LEFT JOIN (SELECT DISTINCT f.ProInfo_guid FROM {{MES_DB}}.dbo.tRecentFail f
                   WHERE f.ProInfo_guid IS NOT NULL AND f.ShtDate <= ?
                     AND {fk} IN (SELECT MesKey FROM Scope)) fx
          ON fx.ProInfo_guid = rw.ProInfo_guid
        WHERE rw.QcOdr = 0
          AND rw.ShtDate BETWEEN ? AND ?
          AND CAST(rw.BeginTime AS DATE) = rw.ShtDate
        GROUP BY s.MONo, rw.ShtDate
        """,
        scope_params + [d_to, d_from, d_to],
    )

    # Lần đạt (bất kỳ ngày nào) của các SP bị loại trong kỳ
    q_passes = _POOL.submit(
        db.query,
        f"""
        ;WITH {scope_sql}
        SELECT rw.ProInfo_guid, MIN(rw.BeginTime) AS t1,
               MIN(CASE WHEN CAST(rw.BeginTime AS DATE) = rw.ShtDate
                        THEN rw.ShtDate END) AS d1
        FROM Scope s
        JOIN {{MES_DB}}.dbo.tRecentWork rw
          ON {rk} = s.MesKey AND rw.SeqNo = s.QcSeq
        JOIN {{MES_DB}}.dbo.tStation st
          ON rw.Station_guid = st.guid AND (s.QcSt IS NULL OR st.StNo = s.QcSt)
        WHERE rw.QcOdr = 0
          AND rw.ShtDate >= ?
          AND rw.ProInfo_guid IN (SELECT f.ProInfo_guid FROM {{MES_DB}}.dbo.tRecentFail f
                                  WHERE {fk} = s.MesKey AND f.ShtDate BETWEEN ? AND ?
                                    AND f.ShtDate BETWEEN s.DFrom AND s.DTo)
        GROUP BY rw.ProInfo_guid
        """,
        scope_params + [d_from, d_from, d_to],
    )

    q_slot = _POOL.submit(
        db.query,
        f"""
        ;WITH {scope_sql}
        SELECT {SLOT_SQL} AS slot, ISNULL(SUM(rw.Qty), 0) AS dat
        FROM Scope s
        JOIN {{MES_DB}}.dbo.tRecentWork rw
          ON {rk} = s.MesKey AND rw.SeqNo = s.QcSeq
         AND rw.ShtDate BETWEEN s.DFrom AND s.DTo
        JOIN {{MES_DB}}.dbo.tStation st
          ON rw.Station_guid = st.guid AND (s.QcSt IS NULL OR st.StNo = s.QcSt)
        WHERE rw.QcOdr = 0
          AND rw.ShtDate BETWEEN ? AND ?
          AND CAST(rw.BeginTime AS DATE) = rw.ShtDate
        GROUP BY {SLOT_SQL}
        """,
        scope_params + [d_from, d_to],
    )

    fails = q_fails.result()
    return {"fails": fails, "output": q_output.result(),
            "passes": q_passes.result() if fails else [],
            "slot_output": q_slot.result()}


def _qc_throughput(plans: list[dict], d_from: date, d_to: date,
                   points: list[tuple]) -> dict[tuple, int]:
    """Số SP distinct đi qua từng trạm QC (StRole, StNo) trong kỳ."""
    if not points:
        return {}
    scope_sql, scope_params = _scope_cte(plans)
    rk = mes_scope.scan_key_col("rw")
    pts = ", ".join("(?, ?)" for _ in points)
    pt_params = [v for p in points for v in p]
    rows = db.query(
        f"""
        ;WITH {scope_sql},
        Pt(StRole, StNo) AS (SELECT * FROM (VALUES {pts}) v(StRole, StNo))
        SELECT st.StRole, st.StNo, COUNT(DISTINCT rw.ProInfo_guid) AS sp_qua
        FROM Scope s
        JOIN {{MES_DB}}.dbo.tRecentWork rw
          ON {rk} = s.MesKey AND rw.ShtDate BETWEEN s.DFrom AND s.DTo
        JOIN {{MES_DB}}.dbo.tStation st ON rw.Station_guid = st.guid
        JOIN Pt ON Pt.StRole = st.StRole AND Pt.StNo = st.StNo
        WHERE rw.ProInfo_guid IS NOT NULL
          AND rw.ShtDate BETWEEN ? AND ?
          AND CAST(rw.BeginTime AS DATE) = rw.ShtDate
        GROUP BY st.StRole, st.StNo
        """,
        scope_params + pt_params + [d_from, d_to],
    )
    return {(r["StRole"], r["StNo"]): int(r["sp_qua"] or 0) for r in rows}


def _emp_made(plans: list[dict], d_from: date, d_to: date,
              emp_ids: list[str]) -> dict[str, int]:
    """SP distinct mỗi công nhân đã làm (ReworkOdr=0) trên các kế hoạch trong phạm vi."""
    if not emp_ids:
        return {}
    win_sql, win_params = _win_cte(plans)
    rk = mes_scope.scan_key_col("rw")
    rows = db.query(
        f"""
        ;WITH {win_sql}
        SELECT rw.EmpID, COUNT(DISTINCT rw.ProInfo_guid) AS sp_lam
        FROM Win w
        JOIN {{MES_DB}}.dbo.tRecentWork rw
          ON {rk} = w.MesKey AND rw.ShtDate BETWEEN w.DFrom AND w.DTo
        WHERE rw.EmpID IN ({", ".join("?" for _ in emp_ids)})
          AND rw.ReworkOdr = 0 AND rw.ProInfo_guid IS NOT NULL
          AND rw.ShtDate BETWEEN ? AND ?
        GROUP BY rw.EmpID
        """,
        win_params + list(emp_ids) + [d_from, d_to],
    )
    return {r["EmpID"]: int(r["sp_lam"] or 0) for r in rows}


def _qc_checked(plans: list[dict], d_from: date, d_to: date,
                qc_ids: list[str], roles: list[int]) -> dict[str, int]:
    """SP distinct mỗi QC đã quét tại các trạm QC (StRole trong ``roles``)."""
    if not qc_ids or not roles:
        return {}
    win_sql, win_params = _win_cte(plans)
    rk = mes_scope.scan_key_col("rw")
    rows = db.query(
        f"""
        ;WITH {win_sql}
        SELECT rw.EmpID, COUNT(DISTINCT rw.ProInfo_guid) AS sp_kiem
        FROM Win w
        JOIN {{MES_DB}}.dbo.tRecentWork rw
          ON {rk} = w.MesKey AND rw.ShtDate BETWEEN w.DFrom AND w.DTo
        JOIN {{MES_DB}}.dbo.tStation st ON rw.Station_guid = st.guid
        WHERE rw.EmpID IN ({", ".join("?" for _ in qc_ids)})
          AND st.StRole IN ({", ".join("?" for _ in roles)})
          AND rw.ProInfo_guid IS NOT NULL
          AND rw.ShtDate BETWEEN ? AND ?
        GROUP BY rw.EmpID
        """,
        win_params + list(qc_ids) + list(roles) + [d_from, d_to],
    )
    return {r["EmpID"]: int(r["sp_kiem"] or 0) for r in rows}


def _seq_station_made(plans: list[dict], d_from: date, d_to: date,
                      pairs: list[tuple]) -> dict[tuple, int]:
    """SP distinct đã làm (ReworkOdr=0) theo (MONo, SeqNo, StNo) trong kỳ.

    Lấy MỌI trạm đã làm công đoạn có lỗi (kể cả trạm 0 lỗi) để so sánh công bằng
    giữa các trạm chạy song song cùng công đoạn.
    """
    if not pairs:
        return {}
    win_sql, win_params = _win_cte(plans)
    rk = mes_scope.scan_key_col("rw")
    vals = ", ".join("(?, ?)" for _ in pairs)
    params = win_params + [v for p in pairs for v in p] + [d_from, d_to]
    rows = db.query(
        f"""
        ;WITH {win_sql},
        Pair(MONo, SeqNo) AS (SELECT * FROM (VALUES {vals}) v(MONo, SeqNo))
        SELECT p.MONo, rw.SeqNo, st.StNo, COUNT(DISTINCT rw.ProInfo_guid) AS sp_lam
        FROM Pair p
        JOIN Win w ON w.MONo = p.MONo
        JOIN {{MES_DB}}.dbo.tRecentWork rw
          ON {rk} = w.MesKey AND rw.SeqNo = p.SeqNo
         AND rw.ShtDate BETWEEN w.DFrom AND w.DTo
        JOIN {{MES_DB}}.dbo.tStation st ON rw.Station_guid = st.guid
        WHERE rw.ReworkOdr = 0 AND rw.ProInfo_guid IS NOT NULL
          AND rw.ShtDate BETWEEN ? AND ?
        GROUP BY p.MONo, rw.SeqNo, st.StNo
        """,
        params,
    )
    return {(r["MONo"], r["SeqNo"], r["StNo"]): int(r["sp_lam"] or 0) for r in rows}


def _seq_made(plans: list[dict], d_from: date, d_to: date,
              pairs: list[tuple]) -> dict[tuple, int]:
    """Số SP distinct đã làm (ReworkOdr=0) từng (MONo, SeqNo) trong kỳ."""
    if not pairs:
        return {}
    win_sql, win_params = _win_cte(plans)
    rk = mes_scope.scan_key_col("rw")
    vals = ", ".join("(?, ?)" for _ in pairs)
    params = win_params + [v for p in pairs for v in p] + [d_from, d_to]
    rows = db.query(
        f"""
        ;WITH {win_sql},
        Pair(MONo, SeqNo) AS (SELECT * FROM (VALUES {vals}) v(MONo, SeqNo))
        SELECT p.MONo, rw.SeqNo, COUNT(DISTINCT rw.ProInfo_guid) AS sp_lam
        FROM Pair p
        JOIN Win w ON w.MONo = p.MONo
        JOIN {{MES_DB}}.dbo.tRecentWork rw
          ON {rk} = w.MesKey AND rw.SeqNo = p.SeqNo
         AND rw.ShtDate BETWEEN w.DFrom AND w.DTo
        WHERE rw.ReworkOdr = 0 AND rw.ProInfo_guid IS NOT NULL
          AND rw.ShtDate BETWEEN ? AND ?
        GROUP BY p.MONo, rw.SeqNo
        """,
        params,
    )
    return {(r["MONo"], r["SeqNo"]): int(r["sp_lam"] or 0) for r in rows}


# ============================================================
# Aggregation
# ============================================================
def _to_date(v: Any) -> Optional[date]:
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    return date.fromisoformat(str(v)[:10])


def build_dashboard(plans: list[dict], raw: dict, d_from: date, d_to: date,
                    throughput: dict[tuple, int], made: dict[tuple, int],
                    seq_station_made: Optional[dict[tuple, int]] = None,
                    emp_made: Optional[dict[str, int]] = None,
                    qc_checked: Optional[dict[str, int]] = None,
                    now: Optional[datetime] = None) -> dict:
    seq_station_made = seq_station_made or {}
    emp_made = emp_made or {}
    qc_checked = qc_checked or {}
    now = now or datetime.now()
    fails, output, passes = raw["fails"], raw["output"], raw["passes"]
    line_of = {p["MONo"]: p.get("LineNo") for p in plans}

    pass_of = {r["ProInfo_guid"]: r for r in passes}

    # --- Per SP bị loại ---
    unit: dict[Any, dict] = {}
    for f in fails:
        g = f["ProInfo_guid"]
        if g is None:
            continue
        u = unit.setdefault(g, {"MONo": f["MONo"], "t0": f["QcTime"],
                                "d0": _to_date(f["ShtDate"]), "first": f, "n": 0})
        u["n"] += 1
        if f["QcTime"] and (u["t0"] is None or f["QcTime"] < u["t0"]):
            u["t0"] = f["QcTime"]
            u["d0"] = _to_date(f["ShtDate"])
            u["first"] = f
    for g, u in unit.items():
        p = pass_of.get(g)
        u["t1"] = p["t1"] if p else None
        d1 = _to_date(p["d1"]) if p else None
        u["passed_in_range"] = d1 is not None and d_from <= d1 <= d_to
        u["passed_same_day"] = d1 is not None and d1 == u["d0"]

    # --- KPI tổng ---
    dat = sum(int(r["dat"]) for r in output)
    dat_tung_loi = sum(int(r["dat_tung_loi"]) for r in output)
    sp_loi = len(unit)
    overlap = sum(1 for u in unit.values() if u["passed_in_range"])
    kiem = dat + sp_loi - overlap
    repair_hours = [
        (u["t1"] - u["t0"]).total_seconds() / 3600
        for u in unit.values()
        if u["t1"] and u["t0"] and u["t1"] >= u["t0"]
    ]
    tai_che = sum(1 for u in unit.values() if u["t1"] is not None)
    kpi = {
        "dat": dat,
        "sp_loi": sp_loi,
        "kiem": kiem,
        "ti_le_loi": _pct(sp_loi, kiem),
        "fpy": _pct(dat - dat_tung_loi, kiem),
        "tai_che": tai_che,
        "chua_tai_che": sp_loi - tai_che,
        "ti_le_tai_che": _pct(tai_che, sp_loi),
        "so_sp_sua": len(repair_hours),
        "gio_sua_tb": round(sum(repair_hours) / len(repair_hours), 2) if repair_hours else None,
        "gio_sua_max": round(max(repair_hours), 1) if repair_hours else None,
    }

    # --- Xu hướng theo ngày ---
    day_dat: dict[date, int] = defaultdict(int)
    for r in output:
        day_dat[_to_date(r["ShtDate"])] += int(r["dat"])
    day_units: dict[date, set] = defaultdict(set)
    for f in fails:
        d = _to_date(f["ShtDate"])
        if f["ProInfo_guid"] is not None:
            day_units[d].add(f["ProInfo_guid"])
    trend = []
    d = d_from
    while d <= d_to:
        units = day_units.get(d, set())
        same_day = sum(1 for g in units
                       if unit.get(g, {}).get("passed_same_day"))
        k = day_dat.get(d, 0) + len(units) - same_day
        if k or units:
            trend.append({
                "date": d.isoformat(),
                "dat": day_dat.get(d, 0),
                "sp_loi": len(units),
                "ti_le_loi": _pct(len(units), k),
            })
        d += timedelta(days=1)

    # --- Điểm QC ---
    qc: dict[tuple, dict] = {}
    for f in fails:
        key = (f["StRole_QC"], f["StNo_QC"])
        q = qc.setdefault(key, {"StRole": key[0], "StNo": key[1],
                                "ten": f["SeqName_QC"], "units": set()})
        q["units"].add(f["ProInfo_guid"])
        if not q["ten"] and f["SeqName_QC"]:
            q["ten"] = f["SeqName_QC"]
    qc_points = []
    for key, q in qc.items():
        sp_qua = throughput.get(key, 0)
        qc_points.append({
            "StRole": q["StRole"], "StNo": q["StNo"], "ten": q["ten"],
            "sp_loi": len(q["units"]),
            "sp_qua": sp_qua, "ti_le": _pct(len(q["units"]), sp_qua),
        })
    qc_points.sort(key=lambda x: -x["sp_loi"])

    # --- Pareto công đoạn (MONo + SeqNo) ---
    cd: dict[tuple, dict] = {}
    for f in fails:
        if f["SeqNo"] in (None, ""):
            continue
        key = (f["MONo"], f["SeqNo"])
        c = cd.setdefault(key, {"MONo": key[0], "SeqNo": key[1], "SeqName": f["SeqName"],
                                "so_lan": 0, "units": set(), "per_unit": defaultdict(int)})
        c["so_lan"] += 1
        c["units"].add(f["ProInfo_guid"])
        c["per_unit"][f["ProInfo_guid"]] += 1
    pareto_cd = []
    repeat = []
    for key, c in cd.items():
        sp_lam = made.get(key, 0)
        pareto_cd.append({
            "MONo": c["MONo"], "SeqNo": c["SeqNo"], "SeqName": c["SeqName"],
            "LineNo": line_of.get(c["MONo"]),
            "so_lan": c["so_lan"], "sp_loi": len(c["units"]),
            "sp_lam": sp_lam, "ti_le": _pct(len(c["units"]), sp_lam),
        })
        rep = [n for g, n in c["per_unit"].items() if g is not None and n >= 2]
        if rep:
            repeat.append({"MONo": c["MONo"], "SeqNo": c["SeqNo"], "SeqName": c["SeqName"],
                           "sp_lap": len(rep), "so_lan": sum(rep), "max_lan": max(rep)})
    pareto_cd.sort(key=lambda x: (-x["sp_loi"], -x["so_lan"], x["MONo"], _seq_sort_key(x["SeqNo"])))
    repeat.sort(key=lambda x: (-x["sp_lap"], -x["so_lan"]))

    # Xuyên MO: gộp theo tên công đoạn chuẩn hoá
    by_name: dict[str, dict] = {}
    for c in pareto_cd:
        k = _norm_name(c["SeqName"]) or f"#{c['SeqNo']}"
        b = by_name.setdefault(k, {"SeqName": c["SeqName"] or k, "so_lan": 0,
                                   "sp_loi": 0, "sp_lam": 0, "mo": set()})
        b["so_lan"] += c["so_lan"]
        b["sp_loi"] += c["sp_loi"]
        b["sp_lam"] += c["sp_lam"]
        b["mo"].add(c["MONo"])
    pareto_name = sorted(
        ({"SeqName": b["SeqName"], "so_lan": b["so_lan"], "sp_loi": b["sp_loi"],
          "sp_lam": b["sp_lam"], "ti_le": _pct(b["sp_loi"], b["sp_lam"]),
          "so_mo": len(b["mo"])} for b in by_name.values()),
        key=lambda x: (-x["sp_loi"], -x["so_lan"]),
    )

    # --- Trạm × công đoạn: trạm = vị trí máy (StNo) nơi công nhân làm công đoạn
    # bị quy lỗi. 1 công đoạn có thể chạy song song ở nhiều trạm, 1 trạm có thể
    # làm nhiều công đoạn → mỗi dòng là 1 (kế hoạch, công đoạn, trạm), gồm cả
    # trạm cùng công đoạn nhưng 0 lỗi.
    tc_units: dict[tuple, set] = defaultdict(set)
    seq_name: dict[tuple, str] = {}
    for f in fails:
        if f["SeqNo"] in (None, ""):
            continue
        tc_units[(f["MONo"], f["SeqNo"], f["StNo"])].add(f["ProInfo_guid"])
        seq_name.setdefault((f["MONo"], f["SeqNo"]), f["SeqName"])
    tc_keys = set(tc_units) | {k for k in seq_station_made if (k[0], k[1]) in seq_name}
    seq_rank = {(c["MONo"], c["SeqNo"]): i for i, c in enumerate(pareto_cd)}
    tram_cd = []
    for m, seq, stno in tc_keys:
        sp_loi_tc = len(tc_units.get((m, seq, stno), ()))
        sp_lam = seq_station_made.get((m, seq, stno), 0)
        tram_cd.append({
            "LineNo": line_of.get(m), "StNo": stno, "MONo": m, "SeqNo": seq,
            "SeqName": seq_name.get((m, seq)), "sp_loi": sp_loi_tc, "sp_lam": sp_lam,
            "ti_le": _pct(sp_loi_tc, sp_lam) if sp_lam else None,
        })
    tram_cd.sort(key=lambda x: (seq_rank.get((x["MONo"], x["SeqNo"]), 10**6),
                                -(x["ti_le"] or 0), str(x["StNo"])))

    # Gợi ý: công đoạn chạy ở ≥ 2 trạm (đủ sản lượng) mà tỉ lệ lỗi chênh nhiều.
    insights = []
    groups: dict[tuple, list] = defaultdict(list)
    for t in tram_cd:
        if t["sp_lam"] >= INSIGHT_MIN_SP_LAM and t["ti_le"] is not None:
            groups[(t["MONo"], t["SeqNo"])].append(t)
    for (m, seq), rows in groups.items():
        if len(rows) < 2:
            continue
        cao = max(rows, key=lambda x: x["ti_le"])
        thap = min(rows, key=lambda x: x["ti_le"])
        if cao["sp_loi"] < INSIGHT_MIN_SP_LOI:
            continue
        he_so = round(cao["ti_le"] / thap["ti_le"], 1) if thap["ti_le"] else None
        if he_so is not None and he_so < INSIGHT_MIN_RATIO:
            continue
        insights.append({
            "MONo": m, "SeqNo": seq, "SeqName": seq_name.get((m, seq)), "so_tram": len(rows),
            "cao": {"StNo": cao["StNo"], "ti_le": cao["ti_le"], "sp_loi": cao["sp_loi"]},
            "thap": {"StNo": thap["StNo"], "ti_le": thap["ti_le"], "sp_loi": thap["sp_loi"]},
            "he_so": he_so,
        })
    insights.sort(key=lambda x: -x["cao"]["sp_loi"])

    # --- Theo MO ---
    mo_dat: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for r in output:
        mo_dat[r["MONo"]][0] += int(r["dat"])
        mo_dat[r["MONo"]][1] += int(r["dat_tung_loi"])
    mo_units: dict[str, list] = defaultdict(list)
    for u in unit.values():
        mo_units[u["MONo"]].append(u)
    top_cd: dict[str, dict] = {}
    for c in pareto_cd:  # đã sort theo sp_loi giảm dần
        top_cd.setdefault(c["MONo"], c)
    by_mo = []
    for p in plans:
        m = p["MONo"]
        d_, dtl = mo_dat.get(m, [0, 0])
        units = mo_units.get(m, [])
        ov = sum(1 for u in units if u["passed_in_range"])
        k = d_ + len(units) - ov
        if not k and not units:
            continue
        t = top_cd.get(m)
        by_mo.append({
            "MONo": m, "LineNo": p.get("LineNo"),
            "SoDonHang": p.get("SoDonHang"), "StyleNo": p.get("StyleNo"),
            "NhuCauMe": p.get("NhuCauMe"), "LoaiHang": p.get("LoaiHang"),
            "dat": d_, "sp_loi": len(units), "kiem": k,
            "ti_le_loi": _pct(len(units), k),
            "fpy": _pct(d_ - dtl, k),
            "tai_che": sum(1 for u in units if u["t1"] is not None),
            "chua_tai_che": sum(1 for u in units if u["t1"] is None),
            "ti_le_tai_che": _pct(sum(1 for u in units if u["t1"] is not None), len(units)),
            "top_cd": ({"SeqNo": t["SeqNo"], "SeqName": t["SeqName"], "sp_loi": t["sp_loi"]}
                       if t else None),
        })
    by_mo.sort(key=lambda x: (-(x["ti_le_loi"] or 0), x["MONo"]))

    # --- DB-4: công nhân bị quy lỗi ---
    wk: dict[Any, dict] = {}
    for f in fails:
        if not f.get("EmpID"):
            continue
        w = wk.setdefault(f["EmpID"], {"EmpID": f["EmpID"], "EmpName": f.get("EmpName"),
                                       "lines": set(), "units": set(), "cd": defaultdict(set),
                                       "tram": set()})
        w["lines"].add(line_of.get(f["MONo"]))
        w["units"].add(f["ProInfo_guid"])
        w["cd"][(f["MONo"], f["SeqNo"], f["SeqName"])].add(f["ProInfo_guid"])
        w["tram"].add(f["StNo"])
    workers = []
    for w in wk.values():
        sp_lam = emp_made.get(w["EmpID"], 0)
        cds = sorted(w["cd"].items(), key=lambda kv: -len(kv[1]))
        workers.append({
            "EmpID": w["EmpID"], "EmpName": w["EmpName"],
            "LineNo": sorted(x for x in w["lines"] if x is not None),
            "tram": sorted((x for x in w["tram"] if x is not None), key=str),
            "sp_loi": len(w["units"]), "sp_lam": sp_lam,
            "ti_le": _pct(len(w["units"]), sp_lam) if sp_lam else None,
            "cong_doan": [{"MONo": k[0], "SeqNo": k[1], "SeqName": k[2], "sp_loi": len(v)}
                          for k, v in cds[:3]],
        })
    workers.sort(key=lambda x: (-x["sp_loi"], -(x["ti_le"] or 0)))

    # --- DB-4: QC phát hiện ---
    qk: dict[Any, dict] = {}
    for f in fails:
        if not f.get("EmpID_QC"):
            continue
        q = qk.setdefault(f["EmpID_QC"], {"EmpID": f["EmpID_QC"], "EmpName": f.get("EmpName_QC"),
                                          "tram": set(), "units": set()})
        q["tram"].add((f["StNo_QC"], f["StRole_QC"]))
        q["units"].add(f["ProInfo_guid"])
    qc_staff = []
    for q in qk.values():
        sp_kiem = qc_checked.get(q["EmpID"], 0)
        qc_staff.append({
            "EmpID": q["EmpID"], "EmpName": q["EmpName"],
            "tram": [{"StNo": a, "StRole": b} for a, b in sorted(q["tram"], key=str)],
            "sp_loi": len(q["units"]), "sp_kiem": sp_kiem,
            "ti_le": _pct(len(q["units"]), sp_kiem) if sp_kiem else None,
        })
    qc_staff.sort(key=lambda x: -x["sp_loi"])

    # --- DB-5: lỗi theo slot giờ (giờ QC phát hiện) ---
    slot_units: dict[int, set] = defaultdict(set)
    for f in fails:
        sl = tv._slot_from_time(f["QcTime"])
        if sl:
            slot_units[sl].add(f["ProInfo_guid"])
    slot_dat = {int(r["slot"]): int(r["dat"]) for r in raw.get("slot_output", [])}
    slots = []
    for i, lbl in enumerate(SLOT_LABELS, start=1):
        n = len(slot_units.get(i, ()))
        dat_i = slot_dat.get(i, 0)
        slots.append({"slot": i, "label": lbl, "sp_loi": n, "dat": dat_i,
                      "ti_le": _pct(n, dat_i + n)})

    # --- DB-5: phân bố thời gian sửa ---
    hist = [{"label": lbl, "sp": 0} for _, lbl in REPAIR_BUCKETS]
    for h in repair_hours:
        for i, (lim, _) in enumerate(REPAIR_BUCKETS):
            if lim is None or h < lim:
                hist[i]["sp"] += 1
                break

    # --- DB-5: danh sách chưa tái chế ---
    pending = []
    for g, u in unit.items():
        if u["t1"] is not None:
            continue
        f = u["first"]
        gio = (now - u["t0"]).total_seconds() / 3600 if u["t0"] else None
        pending.append({
            "MONo": u["MONo"], "LineNo": line_of.get(u["MONo"]),
            "ColorNo": f.get("ColorNo"), "SizeNo": f.get("SizeNo"),
            "SeqNo": f["SeqNo"], "SeqName": f["SeqName"], "StNo": f["StNo"],
            "EmpID": f.get("EmpID"), "EmpName": f.get("EmpName"),
            "StNo_QC": f["StNo_QC"], "EmpName_QC": f.get("EmpName_QC"),
            "phat_hien": _iso(u["t0"]), "so_lan": u["n"],
            "gio_ket": round(gio, 1) if gio is not None else None,
        })
    pending.sort(key=lambda x: -(x["gio_ket"] or 0))

    # Mục tiêu tỉ lệ lỗi: giống TV-3 (5%), chỉ áp cho kế hoạch đã gắn Nhu cầu mẹ.
    # Phạm vi có kế hoạch chưa gắn → không vẽ đường mục tiêu.
    target = (DEFECT_TARGET_PCT
              if plans and all(p.get("NhuCauMe") for p in plans) else None)

    return {
        "range": {"from": d_from.isoformat(), "to": d_to.isoformat()},
        "plans": len(plans),
        "target": target,
        "target_default": DEFECT_TARGET_PCT,  # mục tiêu từng kế hoạch đã gắn NC mẹ
        "kpi": kpi,
        "trend": trend,
        "qc_points": qc_points,
        "by_mo": by_mo,
        "pareto_cd": pareto_cd,
        "pareto_name": pareto_name,
        "tram_cd": tram_cd,
        "insights": insights,
        "workers": workers,
        "qc_staff": qc_staff,
        "slots": slots,
        "repair_hist": hist,
        "pending": pending[:PENDING_LIMIT],
        "pending_total": len(pending),
        "repeat": repeat,
    }


# ============================================================
# Routes
# ============================================================
@router.get("")
def page_quality(request: Request):
    return templates.TemplateResponse(
        "quality/index.html",
        {"request": request, "user": request.state.current_user, "active": "quality"},
    )


@router.get("/api/filters")
def api_filters():
    plans = db.query(
        "SELECT pm.MONo, MIN(pm.[LineNo]) AS [LineNo], MAX(pm.SoDonHang) AS SoDonHang, "
        "MAX(pm.StyleNo) AS StyleNo "
        "FROM app.tPlanMaster pm WHERE pm.MONo IS NOT NULL "
        "GROUP BY pm.MONo ORDER BY MIN(pm.[LineNo]), pm.MONo"
    )
    mes_scope.ensure_guids()
    bounds = db.query(
        "SELECT MIN(f.ShtDate) AS dmin, MAX(f.ShtDate) AS dmax "
        "FROM {MES_DB}.dbo.tRecentFail f "
        f"WHERE {mes_scope.scan_key_col('f')} IN (SELECT {mes_scope.plan_key_sql('pm')} "
        "FROM app.tPlanMaster pm WHERE pm.MONo IS NOT NULL)"
    )
    b = bounds[0] if bounds else {}
    lines = sorted({p["LineNo"] for p in plans if p["LineNo"] is not None})
    return {
        "lines": lines,
        "plans": plans,
        "min_date": _iso(b.get("dmin")),
        "max_date": _iso(b.get("dmax")),
    }


@router.get("/api/data")
def api_data(
    d_from: date = Query(..., alias="from"),
    d_to: date = Query(..., alias="to"),
    line_no: Optional[int] = None,
    mono: Optional[str] = None,
):
    _check_range(d_from, d_to)
    key = (d_from, d_to, line_no, mono or None)
    live = d_to >= date.today()
    now = _time_mod.monotonic()
    with _DATA_CACHE_LOCK:
        hit = _DATA_CACHE.get(key)
    if hit and now - hit[0] < (_DATA_TTL_LIVE_SEC if live else _DATA_TTL_PAST_SEC):
        return hit[1]
    result = _compute_data(d_from, d_to, line_no, mono or None)
    with _DATA_CACHE_LOCK:
        if len(_DATA_CACHE) >= _DATA_CACHE_MAX:
            _DATA_CACHE.pop(min(_DATA_CACHE, key=lambda k: _DATA_CACHE[k][0]))
        _DATA_CACHE[key] = (now, result)
    return result


def _compute_data(d_from: date, d_to: date, line_no: Optional[int],
                  mono: Optional[str]) -> dict:
    plans = _active_plans(d_from, d_to, line_no, mono)
    if not plans:
        empty = build_dashboard([], {"fails": [], "output": [], "passes": []},
                                d_from, d_to, {}, {})
        return empty
    raw = _fetch(plans, d_from, d_to)
    points = sorted({(f["StRole_QC"], f["StNo_QC"]) for f in raw["fails"]
                     if f["StNo_QC"] is not None and f["StRole_QC"] is not None})
    pairs = sorted({(f["MONo"], f["SeqNo"]) for f in raw["fails"]
                    if f["SeqNo"] not in (None, "")})
    emp_ids = sorted({f["EmpID"] for f in raw["fails"] if f.get("EmpID")})
    qc_ids = sorted({f["EmpID_QC"] for f in raw["fails"] if f.get("EmpID_QC")})
    roles = sorted({f["StRole_QC"] for f in raw["fails"] if f["StRole_QC"] is not None})
    j_tp = _POOL.submit(_qc_throughput, plans, d_from, d_to, points)
    j_made = _POOL.submit(_seq_made, plans, d_from, d_to, pairs)
    j_ssm = _POOL.submit(_seq_station_made, plans, d_from, d_to, pairs)
    j_emp = _POOL.submit(_emp_made, plans, d_from, d_to, emp_ids)
    j_qc = _POOL.submit(_qc_checked, plans, d_from, d_to, qc_ids, roles)
    throughput, made, seq_station_made = j_tp.result(), j_made.result(), j_ssm.result()
    emp_made, qc_checked = j_emp.result(), j_qc.result()
    return build_dashboard(plans, raw, d_from, d_to, throughput, made, seq_station_made,
                           emp_made, qc_checked)
