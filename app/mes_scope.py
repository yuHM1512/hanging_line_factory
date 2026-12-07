"""MONo trong app -> MONo dưới MSD + khoảng ngày dữ liệu (tách nhu cầu mẹ, migration 024).

Một MONo MSD có thể được chia thành nhiều kế hoạch nối tiếp trên app
(A-1 -> B-2 -> C-3...). Kế hoạch tách ra mang MONo hiển thị mới, trỏ về MONo
gốc qua ``MesMONo``, và chỉ sở hữu scan trong [DataFromDate, DataToDate].

Mọi query đọc MSD theo 1 kế hoạch phải:
  * lọc ``rw.MONo = scope(mono).mono`` (không phải MONo hiển thị),
  * thêm ``scope(mono).clause()`` để giới hạn ngày.
Kế hoạch thường: mono giữ nguyên, không giới hạn ngày -> hành vi cũ.

Ngày giao nhau (migration 025): vài ngày đầu của kế hoạch tách B, MONo MSD ra
hàng cho cả A lẫn B. Scan chi tiết ngày đó thuộc B (theo khoảng ngày), riêng
SẢN LƯỢNG ra chuyền được chia: B = min(QtyNew, ALL), A = ALL - phần của B.
Query sản lượng dùng ``qty_clause()`` / ``qty_covers()`` rồi ``alloc()`` /
``alloc_slots()`` theo từng ngày; query gom nhiều kế hoạch dùng ``split_qty()``.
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
    # Ngày giao nhau: ((ngày, QtyNew, True nếu kế hoạch này là kế hoạch mới), ...)
    shares: tuple = ()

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

    def share(self, d: date) -> Optional[tuple[int, bool]]:
        for sd, qty_new, is_new in self.shares:
            if sd == d:
                return int(qty_new), bool(is_new)
        return None

    def _extra_days(self) -> list[date]:
        """Ngày giao nhau nằm ngoài khoảng scan (kế hoạch cũ nhận phần còn lại)."""
        return sorted(sd for sd, _q, _n in self.shares if not self.covers(sd))

    def qty_covers(self, d: date) -> bool:
        """Có phần sản lượng ngày d (khoảng ngày + ngày giao nhau)."""
        return self.covers(d) or self.share(d) is not None

    def qty_clause(self, col: str = "rw.ShtDate") -> tuple[str, list]:
        """Như clause() nhưng thêm ngày giao nhau ngoài khoảng (dùng cho query sản lượng)."""
        extra = self._extra_days()
        sql, params = self.clause(col)
        if not extra:
            return sql, params
        inner = sql[len(" AND "):] if sql else "1=0"
        marks = ",".join("?" * len(extra))
        return f" AND (({inner}) OR {col} IN ({marks}))", [*params, *extra]

    def alloc(self, d: date, all_qty: int) -> int:
        """Phần sản lượng ngày d của kế hoạch này, biết ALL của MONo MSD ngày đó."""
        all_qty = int(all_qty or 0)
        sh = self.share(d)
        if sh is None:
            return all_qty if self.covers(d) else 0
        qty_new, is_new = sh
        new = min(max(qty_new, 0), max(all_qty, 0))
        return new if is_new else all_qty - new

    def alloc_slots(self, d: date, slots: dict[int, int]) -> dict[int, int]:
        """Chia tỉ lệ sản lượng theo mốc giờ để tổng = alloc(d, tổng)."""
        total = sum(int(v or 0) for v in slots.values())
        target = self.alloc(d, total)
        if target == total:
            return dict(slots)
        sh = self.share(d)
        if sh is not None and not sh[1]:
            # Kế hoạch cũ = ALL − phần kế hoạch mới, từng mốc → 2 bên cộng lại đúng ALL.
            new = scale_slots(slots, total - target)
            return {k: int(slots[k] or 0) - new[k] for k in slots}
        return scale_slots(slots, target)


def scale_slots(slots: dict[int, int], target: int) -> dict[int, int]:
    """Chia ``target`` theo tỉ lệ ``slots`` (largest remainder, tổng đúng bằng target)."""
    total = sum(int(v or 0) for v in slots.values())
    if total <= 0 or target <= 0:
        return {k: 0 for k in slots}
    raw = {k: int(v or 0) * target / total for k, v in slots.items()}
    out = {k: int(v) for k, v in raw.items()}
    rest = target - sum(out.values())
    for k in sorted(raw, key=lambda k: (out[k] - raw[k], k))[:rest]:
        out[k] += 1
    return out


_TTL_SEC = 30
_cache: dict[str, tuple[float, MesScope]] = {}
_lock = threading.Lock()
_missing_warned = False
_overlap_warned = False


def _warn_once(flag: str, exc: Exception) -> None:
    g = globals()
    if not g[flag]:
        g[flag] = True
        print(f"[mes_scope] fallback (run .\\run.ps1 -Migrate): {exc!r}"
              .encode("ascii", "replace").decode())


def _shares_for(mono: str) -> tuple:
    try:
        rows = db.query(
            "SELECT o.WorkDate, o.QtyNew, CASE WHEN b.MONo = ? THEN 1 ELSE 0 END AS IsNew "
            "FROM app.tPlanSplitOverlap o "
            "JOIN app.tPlanMaster b ON b.PlanMaster_guid = o.PlanMaster_guid "
            "LEFT JOIN app.tPlanMaster a ON a.PlanMaster_guid = b.SplitFromPlan_guid "
            "WHERE b.MONo = ? OR a.MONo = ?",
            (mono, mono, mono),
        )
    except Exception as exc:  # noqa: BLE001 — DB chưa chạy migration 025
        _warn_once("_overlap_warned", exc)
        return ()
    return tuple(sorted((_as_date(r["WorkDate"]), int(r["QtyNew"] or 0), bool(r["IsNew"]))
                        for r in rows))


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
        _warn_once("_missing_warned", exc)
        rows = []
    if rows:
        r = rows[0]
        result = MesScope(str(r["MesMONo"] or mono), _as_date(r["DataFromDate"]),
                          _as_date(r["DataToDate"]), _shares_for(mono))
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
        _route_cache.clear()


# ---------------------------------------------------------------------------
# Route của 1 MONo MSD (MES cho đổi tên MO: tMOM.MONo đổi, scan cũ giữ tên cũ)
# ---------------------------------------------------------------------------
_ROUTE_TTL_SEC = 300
_route_cache: dict[str, tuple[float, tuple[Optional[str], Optional[str]]]] = {}
_route_multi_warned: set[str] = set()


def route_of(mes_mono: str) -> tuple[Optional[str], Optional[str]]:
    """(MOM_guid, RouteM_guid) của 1 MONo MSD (truyền ``scope(mono).mono``). Cache 5 phút.

    1. ``tMOM.MONo`` = tên, MO có đúng 1 tRouteM -> dùng luôn (MO bình thường, ~1ms).
    2. Tên không còn trong tMOM (MO bị đổi tên) hoặc MO có nhiều tRouteM -> route của
       scan mới nhất mang MONo đó trong tRecentWork. ``ORDER BY ShtDate DESC`` đi theo
       clustered index (ShtDate, nid) nên dừng ở dòng khớp đầu tiên, không quét cả bảng.
    3. Chưa có scan + nhiều route -> route tạo sau cùng. Không có gì -> (None, None).
    """
    key = (mes_mono or "").strip()
    if not key:
        return (None, None)
    now = time.monotonic()
    with _lock:
        hit = _route_cache.get(key)
        if hit and now - hit[0] < _ROUTE_TTL_SEC:
            return hit[1]

    by_name = db.query(
        "SELECT CAST(mm.guid AS varchar(50)) AS MOM_guid, CAST(rm.guid AS varchar(50)) AS RouteM_guid "
        "FROM {MES_DB}.dbo.tMOM mm JOIN {MES_DB}.dbo.tRouteM rm ON rm.MOM_guid = mm.guid "
        "WHERE mm.MONo = ? ORDER BY rm.InsertTime DESC",
        (key,),
    )
    if len(by_name) == 1:
        result = (by_name[0]["MOM_guid"], by_name[0]["RouteM_guid"])
    else:
        scanned = db.query(
            "SELECT TOP 1 CAST(rw.MOM_guid AS varchar(50)) AS MOM_guid, "
            "CAST(rw.RouteM_guid AS varchar(50)) AS RouteM_guid "
            "FROM {MES_DB}.dbo.tRecentWork rw "
            "WHERE rw.MONo = ? AND rw.RouteM_guid IS NOT NULL "
            "ORDER BY rw.ShtDate DESC, rw.nid DESC",
            (key,),
        )
        if scanned:
            result = (scanned[0]["MOM_guid"], scanned[0]["RouteM_guid"])
        elif by_name:
            result = (by_name[0]["MOM_guid"], by_name[0]["RouteM_guid"])
        else:
            result = (None, None)
        if len(by_name) > 1 and key not in _route_multi_warned:
            _route_multi_warned.add(key)
            print(f"[mes_scope] MONo {key!r}: {len(by_name)} tRouteM, dung route {result[1]}"
                  .encode("ascii", "replace").decode())
    with _lock:
        _route_cache[key] = (now, result)
        if len(_route_cache) > 2000:
            _route_cache.clear()
    return result


def route_guid(mono: str) -> Optional[str]:
    """RouteM_guid của 1 MONo app (qua scope -> MONo MSD)."""
    return route_of(scope(mono).mono)[1]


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


def overlap_index() -> dict[tuple[str, date], tuple[str, str, int]]:
    """(MONo MSD, ngày) -> (MONo kế hoạch mới, MONo kế hoạch cũ, QtyNew)."""
    try:
        rows = db.query(
            f"SELECT {mes_mono_sql('b')} AS MesMONo, o.WorkDate, b.MONo AS NewMONo, "
            "a.MONo AS OldMONo, o.QtyNew "
            "FROM app.tPlanSplitOverlap o "
            "JOIN app.tPlanMaster b ON b.PlanMaster_guid = o.PlanMaster_guid "
            "JOIN app.tPlanMaster a ON a.PlanMaster_guid = b.SplitFromPlan_guid"
        )
    except Exception as exc:  # noqa: BLE001 — DB chưa chạy migration 025
        _warn_once("_overlap_warned", exc)
        return {}
    return {
        (str(r["MesMONo"]).strip(), _as_date(r["WorkDate"])):
            (str(r["NewMONo"]).strip(), str(r["OldMONo"]).strip(), int(r["QtyNew"] or 0))
        for r in rows
    }


def split_qty(windows: list[dict], overlaps: dict, mes_mono: str, d: date,
              qty: int) -> list[tuple[str, int]]:
    """Chia sản lượng (mes_mono, ngày d) cho các MONo app: [(MONo, qty), ...]."""
    ov = overlaps.get((mes_mono, d))
    if ov:
        new_mono, old_mono, qty_new = ov
        new = min(max(qty_new, 0), max(int(qty or 0), 0))
        return [(new_mono, new), (old_mono, int(qty or 0) - new)]
    owner = owner_of(windows, mes_mono, d)
    return [(owner, int(qty or 0))] if owner else []


def owner_of(windows: list[dict], mes_mono: str, d: date) -> Optional[str]:
    """MONo app sở hữu scan (mes_mono, ngày d) theo danh sách plan_windows()."""
    for w in windows:
        if w["MesMONo"] != mes_mono:
            continue
        if (w["DataFromDate"] is None or d >= w["DataFromDate"]) and \
                (w["DataToDate"] is None or d <= w["DataToDate"]):
            return w["MONo"]
    return None
