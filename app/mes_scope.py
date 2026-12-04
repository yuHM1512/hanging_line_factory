"""MONo trong app -> MONo dưới MSD + khoảng ngày dữ liệu (tách nhu cầu mẹ, migration 024).

Một MONo MSD có thể được chia thành nhiều kế hoạch nối tiếp trên app
(A-1 -> B-2 -> C-3...). Kế hoạch tách ra mang MONo hiển thị mới, trỏ về MONo
gốc qua ``MesMONo``, và chỉ sở hữu scan trong [DataFromDate, DataToDate].

Mọi query đọc MSD theo 1 kế hoạch phải:
  * lọc ``rw.MONo = scope(mono).mono`` (không phải MONo hiển thị),
  * thêm ``scope(mono).clause()`` để giới hạn ngày.
Kế hoạch thường: mono giữ nguyên, không giới hạn ngày -> hành vi cũ.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Optional

from . import db

# SQL dùng trong query gom nhiều kế hoạch (alias pm = app.tPlanMaster).
MES_MONO_SQL = "ISNULL(NULLIF(LTRIM(RTRIM({a}.MesMONo)), ''), {a}.MONo)"
FROM_SQL = "ISNULL({a}.DataFromDate, CAST('19000101' AS date))"
TO_SQL = "ISNULL({a}.DataToDate, CAST('99991231' AS date))"


def mes_mono_sql(alias: str = "pm") -> str:
    return MES_MONO_SQL.format(a=alias)


def window_sql(alias: str = "pm") -> tuple[str, str]:
    """(from_expr, to_expr) luôn khác NULL để dùng trong BETWEEN."""
    return FROM_SQL.format(a=alias), TO_SQL.format(a=alias)


def _as_date(v: Any) -> Optional[date]:
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    return date.fromisoformat(str(v)[:10])


@dataclass(frozen=True)
class MesScope:
    mono: str                       # MONo dưới MSD
    date_from: Optional[date] = None
    date_to: Optional[date] = None

    def clause(self, col: str = "rw.ShtDate") -> tuple[str, list]:
        """`` AND col >= ? AND col <= ?`` (chỉ phần có giới hạn) + params."""
        sql, params = "", []
        if self.date_from:
            sql += f" AND {col} >= ?"
            params.append(self.date_from)
        if self.date_to:
            sql += f" AND {col} <= ?"
            params.append(self.date_to)
        return sql, params

    def covers(self, d: date) -> bool:
        return ((self.date_from is None or d >= self.date_from)
                and (self.date_to is None or d <= self.date_to))

    @property
    def is_split(self) -> bool:
        return self.date_from is not None or self.date_to is not None


_TTL_SEC = 30
_cache: dict[str, tuple[float, MesScope]] = {}
_lock = threading.Lock()
_missing_warned = False


def scope(mono: str) -> MesScope:
    """MesScope của 1 MONo app. MONo không có trong tPlanMaster -> chính nó, không giới hạn."""
    now = time.monotonic()
    with _lock:
        hit = _cache.get(mono)
        if hit and now - hit[0] < _TTL_SEC:
            return hit[1]
    try:
        rows = db.query(
            f"SELECT {mes_mono_sql('pm')} AS MesMONo, pm.DataFromDate, pm.DataToDate "
            "FROM app.tPlanMaster pm WHERE pm.MONo = ?",
            (mono,),
        )
    except Exception as exc:  # noqa: BLE001 — DB chưa chạy migration 024: hành vi cũ
        global _missing_warned
        if not _missing_warned:
            _missing_warned = True
            print(f"[mes_scope] fallback to raw MONo (run .\\run.ps1 -Migrate): {exc!r}"
                  .encode("ascii", "replace").decode())
        rows = []
    if rows:
        r = rows[0]
        result = MesScope(str(r["MesMONo"] or mono), _as_date(r["DataFromDate"]), _as_date(r["DataToDate"]))
    else:
        result = MesScope(mono)
    with _lock:
        _cache[mono] = (now, result)
        if len(_cache) > 2000:
            _cache.clear()
    return result


def clear_cache() -> None:
    with _lock:
        _cache.clear()


def plan_windows() -> list[dict]:
    """Mọi kế hoạch: MONo app, MesMONo, DataFromDate, DataToDate (date hoặc None)."""
    rows = db.query(
        f"SELECT pm.MONo, {mes_mono_sql('pm')} AS MesMONo, pm.DataFromDate, pm.DataToDate "
        "FROM app.tPlanMaster pm WHERE pm.MONo IS NOT NULL AND LTRIM(RTRIM(pm.MONo)) <> ''"
    )
    for r in rows:
        r["MONo"] = str(r["MONo"]).strip()
        r["MesMONo"] = str(r["MesMONo"]).strip()
        r["DataFromDate"] = _as_date(r["DataFromDate"])
        r["DataToDate"] = _as_date(r["DataToDate"])
    return rows


def owner_of(windows: list[dict], mes_mono: str, d: date) -> Optional[str]:
    """MONo app sở hữu scan (mes_mono, ngày d) theo danh sách plan_windows()."""
    for w in windows:
        if w["MesMONo"] != mes_mono:
            continue
        if (w["DataFromDate"] is None or d >= w["DataFromDate"]) and \
                (w["DataToDate"] is None or d <= w["DataToDate"]):
            return w["MONo"]
    return None
