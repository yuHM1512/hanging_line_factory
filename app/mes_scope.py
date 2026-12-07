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

Lọc scan theo MOM_guid (migration 026): MES cho đổi tên MO, scan mới mang tên mới
nhưng cùng ``MOM_guid``. Kế hoạch ghim guid ở ``tPlanMaster.MesMOMGuid`` (tự điền lần
đầu qua ``route_of``) và mọi query scan lọc ``rw.MOM_guid = ?`` (``mo()`` / ``mo_clause()``;
gom nhiều kế hoạch: ``scan_key_col()`` = ``plan_key_sql()``). DB chưa có cột -> lọc theo tên.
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
    # MOM_guid MSD của kế hoạch (migration 026). None -> lọc scan theo tên ``mono``.
    mom_guid: Optional[str] = None

    @property
    def key(self) -> str:
        """Giá trị lọc scan: MOM_guid nếu có, không thì MONo MSD."""
        return self.mom_guid or self.mono

    def mo(self, alias: str = "rw") -> str:
        """Cột lọc scan: ``rw.MOM_guid`` (có guid) hoặc ``rw.MONo`` (hành vi cũ)."""
        return f"{alias}.MOM_guid" if self.mom_guid else f"{alias}.MONo"

    def mo_clause(self, alias: str = "rw") -> tuple[str, list]:
        """``rw.MOM_guid = ?`` khi có guid, ngược lại ``rw.MONo = ?`` + params."""
        return f"{self.mo(alias)} = ?", [self.key]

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


_guid_warned = False
_GUID_COL_TTL_SEC = 300
_guid_col: Optional[tuple[float, bool]] = None


def guid_mode() -> bool:
    """True khi app.tPlanMaster có cột MesMOMGuid (migration 026) -> lọc scan theo guid."""
    global _guid_col
    now = time.monotonic()
    hit = _guid_col
    if hit and (hit[1] or now - hit[0] < _GUID_COL_TTL_SEC):
        return hit[1]
    try:
        rows = db.query("SELECT COL_LENGTH('app.tPlanMaster', 'MesMOMGuid') AS L")
        ok = bool(rows and rows[0]["L"])
    except Exception:  # noqa: BLE001
        ok = False
    if not ok:
        _warn_once("_guid_warned", RuntimeError("app.tPlanMaster.MesMOMGuid missing (migration 026)"))
    _guid_col = (now, ok)
    return ok


def norm_guid(v: Any) -> Optional[str]:
    s = str(v).strip().upper() if v is not None else ""
    return s or None


def norm_key(v: Any) -> Optional[str]:
    """Chuẩn hoá giá trị ``scan_key_col()`` / ``plan_key_sql()`` đọc từ DB."""
    if v is None:
        return None
    return norm_guid(v) if guid_mode() else (str(v).strip() or None)


def scan_key_col(alias: str = "rw") -> str:
    """Cột khoá scan trong query gom nhiều kế hoạch (so với ``plan_key_sql()``)."""
    return f"{alias}.MOM_guid" if guid_mode() else f"{alias}.MONo"


def plan_key_sql(alias: str = "pm") -> str:
    """Khoá MSD của kế hoạch: ``pm.MesMOMGuid`` hoặc MONo MSD (chưa migration 026)."""
    return f"{alias}.MesMOMGuid" if guid_mode() else mes_mono_sql(alias)


def _persist_guid(mono: str, guid: str) -> None:
    try:
        with db.get_conn() as conn:
            conn.cursor().execute(
                "UPDATE app.tPlanMaster SET MesMOMGuid = ? WHERE MONo = ? AND MesMOMGuid IS NULL",
                (guid, mono),
            )
    except Exception as exc:  # noqa: BLE001 — chỉ là tối ưu, lần sau resolve lại
        _warn_once("_guid_warned", exc)


def _plan_guid(mono: str, mes_mono: str, stored: Any) -> Optional[str]:
    """Guid đã ghim; NULL -> guid của MO theo tên MSD (route_of) rồi ghim lại."""
    guid = norm_guid(stored)
    if guid:
        return guid
    guid = norm_guid(route_of(mes_mono)[0])
    if guid:
        _persist_guid(mono, guid)
    return guid


def scope(mono: str) -> MesScope:
    """MesScope của 1 MONo app. MONo không có trong tPlanMaster -> chính nó, không giới hạn."""
    now = time.monotonic()
    with _lock:
        hit = _cache.get(mono)
        if hit and now - hit[0] < _TTL_SEC:
            return hit[1]
    gm = guid_mode()
    try:
        rows = db.query(
            f"SELECT {mes_mono_sql('pm')} AS MesMONo, pm.DataFromDate, pm.DataToDate"
            + (", pm.MesMOMGuid" if gm else "")
            + " FROM app.tPlanMaster pm WHERE pm.MONo = ?",
            (mono,),
        )
    except Exception as exc:  # noqa: BLE001 — DB chưa chạy migration 024: hành vi cũ
        _warn_once("_missing_warned", exc)
        rows = []
    if rows:
        r = rows[0]
        mes = str(r["MesMONo"] or mono).strip()
        result = MesScope(mes, _as_date(r["DataFromDate"]), _as_date(r["DataToDate"]),
                          _shares_for(mono),
                          _plan_guid(mono, mes, r.get("MesMOMGuid")) if gm else None)
    else:
        result = MesScope(mono)
    with _lock:
        _cache[mono] = (now, result)
        if len(_cache) > 2000:
            _cache.clear()
    return result


_clear_hooks: list = []


def on_clear(fn) -> None:
    """Đăng ký hàm xoá cache phụ thuộc (vd cache scan / response của TV)."""
    if fn not in _clear_hooks:
        _clear_hooks.append(fn)


def clear_cache() -> None:
    global _guid_col, _ensure_at
    with _lock:
        _cache.clear()
        _route_cache.clear()
        _guid_col = None
        _ensure_at = 0.0
    for fn in list(_clear_hooks):
        fn()


_ENSURE_EVERY_SEC = 600
_ensure_at = 0.0


def ensure_guids() -> None:
    """Điền MesMOMGuid còn NULL cho mọi kế hoạch (trước query gom). Tối đa 10 phút/lần."""
    global _ensure_at
    if not guid_mode():
        return
    now = time.monotonic()
    if _ensure_at and now - _ensure_at < _ENSURE_EVERY_SEC:
        return
    _ensure_at = now
    try:
        rows = db.query(
            "SELECT MONo FROM app.tPlanMaster WHERE MesMOMGuid IS NULL "
            "AND MONo IS NOT NULL AND LTRIM(RTRIM(MONo)) <> ''"
        )
    except Exception as exc:  # noqa: BLE001
        _warn_once("_guid_warned", exc)
        return
    for r in rows:
        mono = str(r["MONo"]).strip()
        with _lock:
            _cache.pop(mono, None)
        scope(mono)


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


def route_of_mom(mom_guid: str) -> Optional[str]:
    """RouteM_guid của 1 MOM_guid: 1 tRouteM -> dùng luôn; nhiều -> route scan mới nhất."""
    key = "G:" + (norm_guid(mom_guid) or "")
    now = time.monotonic()
    with _lock:
        hit = _route_cache.get(key)
        if hit and now - hit[0] < _ROUTE_TTL_SEC:
            return hit[1][1]
    routes = db.query(
        "SELECT CAST(rm.guid AS varchar(50)) AS RouteM_guid FROM {MES_DB}.dbo.tRouteM rm "
        "WHERE rm.MOM_guid = ? ORDER BY rm.InsertTime DESC",
        (mom_guid,),
    )
    route = routes[0]["RouteM_guid"] if routes else None
    if len(routes) > 1:
        scanned = db.query(
            "SELECT TOP 1 CAST(rw.RouteM_guid AS varchar(50)) AS RouteM_guid "
            "FROM {MES_DB}.dbo.tRecentWork rw "
            "WHERE rw.MOM_guid = ? AND rw.RouteM_guid IS NOT NULL "
            "ORDER BY rw.ShtDate DESC, rw.nid DESC",
            (mom_guid,),
        )
        if scanned:
            route = scanned[0]["RouteM_guid"]
    with _lock:
        _route_cache[key] = (now, (mom_guid, route))
    return route


def route_for(sc: MesScope) -> Optional[str]:
    """RouteM_guid của 1 MesScope: theo guid đã ghim, không có thì theo tên MSD."""
    return route_of_mom(sc.mom_guid) if sc.mom_guid else route_of(sc.mono)[1]


def route_guid(mono: str) -> Optional[str]:
    """RouteM_guid của 1 MONo app (qua scope)."""
    return route_for(scope(mono))


def plan_windows() -> list[dict]:
    """Mọi kế hoạch: MONo app, MesMONo, MesKey (guid / tên MSD), DataFromDate, DataToDate."""
    ensure_guids()
    rows = db.query(
        f"SELECT pm.MONo, {mes_mono_sql('pm')} AS MesMONo, {plan_key_sql('pm')} AS MesKey, "
        "pm.DataFromDate, pm.DataToDate "
        "FROM app.tPlanMaster pm WHERE pm.MONo IS NOT NULL AND LTRIM(RTRIM(pm.MONo)) <> ''"
    )
    for r in rows:
        r["MONo"] = str(r["MONo"]).strip()
        r["MesMONo"] = str(r["MesMONo"]).strip()
        r["MesKey"] = norm_key(r.get("MesKey", r["MesMONo"]))
        r["DataFromDate"] = _as_date(r["DataFromDate"])
        r["DataToDate"] = _as_date(r["DataToDate"])
    return rows


def overlap_index() -> dict[tuple[str, date], tuple[str, str, int]]:
    """(MesKey, ngày) -> (MONo kế hoạch mới, MONo kế hoạch cũ, QtyNew)."""
    ensure_guids()
    try:
        rows = db.query(
            f"SELECT {plan_key_sql('b')} AS MesKey, o.WorkDate, b.MONo AS NewMONo, "
            "a.MONo AS OldMONo, o.QtyNew "
            "FROM app.tPlanSplitOverlap o "
            "JOIN app.tPlanMaster b ON b.PlanMaster_guid = o.PlanMaster_guid "
            "JOIN app.tPlanMaster a ON a.PlanMaster_guid = b.SplitFromPlan_guid"
        )
    except Exception as exc:  # noqa: BLE001 — DB chưa chạy migration 025
        _warn_once("_overlap_warned", exc)
        return {}
    return {
        (norm_key(r["MesKey"]), _as_date(r["WorkDate"])):
            (str(r["NewMONo"]).strip(), str(r["OldMONo"]).strip(), int(r["QtyNew"] or 0))
        for r in rows
    }


def split_qty(windows: list[dict], overlaps: dict, mes_mono: str, d: date,
              qty: int) -> list[tuple[str, int]]:
    """Chia sản lượng (MesKey, ngày d) cho các MONo app: [(MONo, qty), ...].

    ``mes_mono`` = khoá scan (``scan_key_col()``: MOM_guid hoặc MONo MSD) đã ``norm_key``.
    """
    ov = overlaps.get((mes_mono, d))
    if ov:
        new_mono, old_mono, qty_new = ov
        new = min(max(qty_new, 0), max(int(qty or 0), 0))
        return [(new_mono, new), (old_mono, int(qty or 0) - new)]
    owner = owner_of(windows, mes_mono, d)
    return [(owner, int(qty or 0))] if owner else []


def owner_of(windows: list[dict], mes_mono: str, d: date) -> Optional[str]:
    """MONo app sở hữu scan (MesKey, ngày d) theo danh sách plan_windows()."""
    for w in windows:
        if w.get("MesKey", w.get("MesMONo")) != mes_mono:
            continue
        if (w["DataFromDate"] is None or d >= w["DataFromDate"]) and \
                (w["DataToDate"] is None or d <= w["DataToDate"]):
            return w["MONo"]
    return None
