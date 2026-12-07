"""API cho QLCL đọc sản lượng ra chuyền (chuyền treo) theo MONo + ngày.

QLCL gọi khi QC mở trang nhập liệu (kéo số trực tiếp, không phụ thuộc vòng push nền).
Số = cùng công thức TV-1: bước cuối cụm 6 theo cấu hình, cộng MỌI bàn QC
(fallback StRole=13 khi plan chưa cấu hình cụm 6), QcOdr=0, ShtDate = ngày yêu cầu.

`slots`: cùng bộ lọc, chia theo mốc BeginTime (1: <9:30, 2: 9:30–11:30, 3: 11:30–14:30,
4: 14:30–16:30, 5: sau 16:30) — QLCL dùng làm "Kiểm" của từng mốc trong thống kê lỗi.

Auth: header X-API-Key phải trùng QLCL_API_KEY (dùng chung key với chiều push sang QLCL).
"""
from __future__ import annotations

import hmac
from datetime import date

from fastapi import APIRouter, HTTPException, Query, Request

from . import mes_scope, tv
from .admin import QLCL_API_KEY

router = APIRouter(prefix="/api/qlcl", tags=["qlcl"])


def _require_key(request: Request) -> None:
    sent = request.headers.get("X-API-Key") or ""
    if not QLCL_API_KEY or not hmac.compare_digest(sent, QLCL_API_KEY):
        raise HTTPException(status_code=403, detail="API key không hợp lệ")


def slot_output(mono: str, the_date: date, qc_filter: tuple) -> list[dict]:
    """Sản lượng theo 5 mốc giờ, cùng điều kiện với tv._output_kcs (1 ngày)."""
    qc_seq, qc_stno = qc_filter
    counts = {i: 0 for i in range(1, 6)}
    # Kế hoạch tách nhu cầu mẹ: MONo MSD gốc + khoảng ngày của kế hoạch.
    sc = mes_scope.scope(mono) if qc_seq is not None else None
    if sc is not None and sc.qty_covers(the_date):
        st_sql, st_params = tv._station_clause(qc_stno)
        rows = tv.db.query(
            f"""
            SELECT rw.BeginTime, SUM(rw.Qty) AS Qty
            FROM {{MES_DB}}.dbo.tRecentWork rw
            INNER JOIN {{MES_DB}}.dbo.tStation st ON rw.Station_guid = st.guid
            WHERE {sc.mo()} = ? AND rw.SeqNo = ?{st_sql}
              AND rw.QcOdr = 0
              AND CAST(rw.BeginTime AS DATE) = rw.ShtDate
              AND rw.ShtDate = ?
            GROUP BY rw.BeginTime
            """,
            [sc.key, qc_seq, *st_params, the_date],
        )
        for r in rows:
            slot = tv._slot_from_time(r["BeginTime"])
            if slot:
                counts[slot] += int(r["Qty"] or 0)
        # Ngày giao nhau (tách nhu cầu mẹ): chia tỉ lệ theo phần sản lượng của kế hoạch.
        counts = sc.alloc_slots(the_date, counts)
    return [{"slot": i, "qty": counts[i]} for i in range(1, 6)]


def daily_output(mono: str, the_date: date) -> dict:
    """Sản lượng ra chuyền 1 ngày của MONo (giống TV-1 / cụm 6)."""
    qc_seq, qc_stno = tv._tv1_qc_filter(mono)
    kcs = tv._output_kcs(mono, the_date, the_date, (qc_seq, qc_stno)) if qc_seq is not None else {"Qty": 0, "Def": 0}
    return {
        "mono": mono,
        "date": the_date.isoformat(),
        "qty": int(kcs["Qty"]),
        "defective_qty": int(kcs["Def"]),
        "seq_no": qc_seq,
        "st_no": qc_stno,
        "slots": slot_output(mono, the_date, (qc_seq, qc_stno)),
    }


@router.get("/hanging-output")
def api_hanging_output(
    request: Request,
    mono: str = Query(..., min_length=1),
    the_date: date = Query(..., alias="date"),
):
    _require_key(request)
    return daily_output(mono.strip(), the_date)
