"""TV tổng: bức tranh sản xuất cả xưởng trong 1 ngày (mỗi dòng = 1 kế hoạch đang chạy).

Mỗi dòng lấy lại đúng số của TV-1 (cùng cache `_cached_response("tv1", ...)`) để TV tổng và TV-1
không bao giờ lệch nhau. Doanh thu CM (USD, Bravo8) ghép sau ở `cm_revenue.attach`.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date
from typing import Any, Optional

# KPI mục tiêu cấp xí nghiệp (bảng "Theo dõi sx 2H" của XN).
OWE_TARGET_XN = 70.0
ENDLINE_TARGET = 5.0
FINAL_TARGET = 3.0
CM_TARGET_DAY: Optional[float] = None   # USD/ngày/XN — chưa có mục tiêu

_MAX_WORKERS = 8   # mỗi dòng độc lập; phần lớn thời gian là chờ SQL/Sheet


def _plans_on(the_date: date) -> list[dict]:
    """Kế hoạch có dữ liệu bao trùm ngày `the_date`.

    Ưu tiên chuyền treo: tổ nào có kế hoạch chuyền treo trong ngày thì chỉ hiện chuyền treo,
    tổ không có chuyền treo mới lấy chuyền bệt (Sheet 2H).
    """
    from .tv import api_tv_plans
    day = the_date.isoformat()
    running = [p for p in api_tv_plans()
               if p.get("DataFrom") and p.get("DataTo") and p["DataFrom"] <= day <= p["DataTo"]]
    hanging_lines = {p.get("LineNoOut") for p in running if not p.get("IsFlat")}
    out = [p for p in running if not p.get("IsFlat") or p.get("LineNoOut") not in hanging_lines]
    out.sort(key=lambda p: (p.get("LineNoOut") or 0, str(p.get("FirstHangDate") or "")))
    return out


def _defect_pct(mono: str, the_date: date, tv1: dict) -> Optional[float]:
    from .flat_tv import PREFIX
    if mono.startswith(PREFIX):
        return ((tv1.get("stats") or {}).get("DefectRate") or {}).get("Pct")
    from .tv import _cached_response, api_tv1_qc
    try:
        qc = _cached_response("tv1qc", mono, the_date, lambda: api_tv1_qc(mono=mono, the_date=the_date))
        return (qc.get("DefectRate") or {}).get("Pct")
    except Exception:  # Sheet chất lượng lỗi/chưa gán → để trống, không làm hỏng cả bảng
        return None


def quality_issues(the_date: date) -> dict[str, dict]:
    """Vấn đề chất lượng đã nhập trên TV tổng cho ngày `the_date`, theo PlanKey (= MONo TV)."""
    from . import db
    try:
        rows = db.query("SELECT PlanKey, Issue, UpdatedBy, "
                        "CONVERT(varchar(16), UpdatedAt, 120) AS UpdatedAt "
                        "FROM app.tDailyQualityIssue WHERE ShtDate = ?", (the_date,))
    except Exception:   # DB chưa chạy migration 028
        return {}
    return {r["PlanKey"]: r for r in rows}


def _owe_inputs(owe: dict) -> tuple[float, float]:
    """(SAM × SL, phút × LĐ) của 1 dòng — để cộng OWE cấp xưởng có trọng số.

    Dòng không tính được OWE (thiếu SAM/LĐ) bị loại khỏi cả tử và mẫu, không kéo OWE xưởng xuống.
    """
    calc = owe.get("Calc") or owe   # chuyền bệt để trong Calc, chuyền treo để phẳng
    sam = calc.get("SAM", calc.get("Sam")) or 0
    qty = calc.get("Qty") or 0
    minutes = calc.get("Minutes") or 0
    workers = calc.get("Workers") or 0
    if owe.get("Pct") is None or not (sam and minutes and workers):
        return 0.0, 0.0
    return float(sam) * float(qty), float(minutes) * float(workers)


def _row(plan: dict, the_date: date) -> dict:
    from .tv import _api_tv1_impl, _cached_response
    mono = plan["MONo"]
    base = {"MONo": mono, "To": plan.get("LineNoOut"), "IsFlat": bool(plan.get("IsFlat")),
            "MaHang": plan.get("StyleNo"), "NhuCau": (plan.get("SoDonHang") or "").lstrip("#"),
            "FirstHangDate": plan.get("FirstHangDate")}
    try:
        tv1 = _cached_response("tv1", mono, the_date, lambda: _api_tv1_impl(mono, the_date))
    except Exception as exc:
        return {**base, "Error": str(getattr(exc, "detail", exc))}
    h, st = tv1.get("header") or {}, tv1.get("stats") or {}
    owe = st.get("OWE") or {}
    day = st.get("DayQty") or {}
    workers_plan = owe.get("WorkersPlan") or h.get("Workers")
    workers_actual = owe.get("WorkersActual")
    # Cột LĐ = biên chế; LĐ thực tế (nhập trên TV-1) chỉ vào OWE (qua Calc) và cột Vắng.
    workers = workers_plan or (owe.get("Calc") or {}).get("Workers")
    sam_qty, min_workers = _owe_inputs(owe)
    return {
        **base,
        "MaHang": h.get("StyleNo") or base["MaHang"],
        "NhuCau": h.get("LatestDemand") or base["NhuCau"],
        "FirstHangDate": h.get("FirstHangDate") or base["FirstHangDate"],
        "Workers": workers,
        # Vắng = LĐ định biên − LĐ thực tế (chỉ khi đã nhập LĐ thực tế trên TV-1).
        "Absent": (workers_plan - workers_actual) if workers_actual and workers_plan else None,
        "Target": day.get("KH"),
        "Actual": day.get("TH"),
        "NsPct": day.get("Pct"),
        "EndlinePct": _defect_pct(mono, the_date, tv1),
        "OwePct": owe.get("Pct"),
        "OweTarget": owe.get("Target"),
        "ReportDate": tv1.get("report_date"),
        "_sam_qty": sam_qty,
        "_min_workers": min_workers,
    }


def compute(the_date: date) -> dict:
    """Phần số liệu (nặng, được cache). Vấn đề chất lượng ghép sau bằng `attach_issues`."""
    plans = _plans_on(the_date)
    if not plans:
        rows: list[dict] = []
    else:
        with ThreadPoolExecutor(max_workers=min(_MAX_WORKERS, len(plans))) as pool:
            rows = list(pool.map(lambda p: _row(p, the_date), plans))

    ok = [r for r in rows if "Error" not in r]
    sam_qty = sum(r.pop("_sam_qty") for r in ok)
    min_workers = sum(r.pop("_min_workers") for r in ok)
    # Tỉ lệ đạt chỉ trên các dòng có NS mục tiêu (dòng chưa có mục tiêu không làm phồng tử số).
    with_target = [r for r in ok if r["Target"]]
    target = sum(r["Target"] for r in with_target)
    actual = sum(r["Actual"] or 0 for r in with_target)
    endline_rows = [r for r in ok if r["EndlinePct"] is not None and r["Actual"]]
    endline_qty = sum(r["Actual"] for r in endline_rows)

    summary: dict[str, Any] = {
        "Workers": sum(r["Workers"] or 0 for r in ok),
        "Target": target,
        "Actual": actual,
        "ActualAll": sum(r["Actual"] or 0 for r in ok),
        "AchievePct": round(actual / target * 100, 1) if target else None,
        "OwePct": round(sam_qty / min_workers * 100, 1) if min_workers else None,
        "EndlinePct": round(sum(r["EndlinePct"] * r["Actual"] for r in endline_rows) / endline_qty, 1)
                      if endline_qty else None,
        "CmActual": None,
        "Lines": len({r["To"] for r in rows}),
        "Plans": len(rows),
    }
    return {
        "date": the_date.isoformat(),
        "kpi": {"OweTarget": OWE_TARGET_XN, "EndlineTarget": ENDLINE_TARGET,
                "FinalTarget": FINAL_TARGET, "CmTarget": CM_TARGET_DAY},
        "summary": summary,
        "rows": rows,
    }


def attach_issues(data: dict, the_date: date) -> dict:
    """Ghép "Vấn đề cần giải quyết" (đọc mới mỗi request — 1 query nhỏ) vào từng dòng."""
    issues = quality_issues(the_date)
    for r in data["rows"]:
        it = issues.get(r["MONo"]) or {}
        r["Issues"] = it.get("Issue") or ""
        r["IssueBy"] = it.get("UpdatedBy")
        r["IssueAt"] = it.get("UpdatedAt")
    return data


def build(the_date: date) -> dict:
    return attach_issues(compute(the_date), the_date)
