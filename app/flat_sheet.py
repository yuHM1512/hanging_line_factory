"""Read-only Sheets ingestion; atomic last-good snapshots in the app database."""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import unicodedata
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse

from . import db, flat_quality
from .settings import APP_UNIT

ROOT = Path(__file__).resolve().parent.parent
router = APIRouter(prefix="/tv/flat", tags=["flat-sheet-tv"])
log = logging.getLogger(__name__)
LOCK = threading.Lock()
SLOTS = ["09H30", "11H30", "14H30", "16H30", "Sau 16H30"]
MINUTES = [111, 120, 120, 111, 30]


def unit():
    return APP_UNIT


def key(value):
    text = str(value).replace("đ", "d").replace("Đ", "D")
    return re.sub(r"[^a-z0-9]", "", unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower())


def number(value):
    if value in (None, ""):
        return None
    s = str(value).replace(",", "").strip()
    if s.startswith("#"):  # Sheets formula error (#N/A, #VALUE!, #REF!, …)
        return None
    return float(s)


def sheet_date(value):
    s = str(value).strip()
    if not s:
        return None
    for fmt in ("%d/%m/%Y", "%d/%m/%y", "%Y-%m-%d", "%d-%b-%y", "%d-%b-%Y"):
        try:
            return datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            pass
    raise ValueError(f"Ngày không hợp lệ: {value}")


def sheet_id(url):
    match = re.search(r"/spreadsheets/d/([\w-]+)", url)
    if not match:
        raise ValueError("Cần URL Google Sheets đầy đủ trong env")
    return match[1]


def read_sources():
    from google.oauth2.service_account import Credentials
    from google.auth.transport.requests import AuthorizedSession
    path = Path(os.environ["FLAT_LINE_GOOGLE_SERVICE_ACCOUNT_FILE"])
    if not path.is_absolute():
        path = ROOT / path
    creds = Credentials.from_service_account_file(str(path), scopes=["https://www.googleapis.com/auth/spreadsheets.readonly"])
    with AuthorizedSession(creds) as session:
        def read(source, tab, area):
            sid = sheet_id(os.environ[source])
            region = "'" + os.environ[tab].replace("'", "''") + "'!" + os.environ[area]
            response = session.get(f"https://sheets.googleapis.com/v4/spreadsheets/{sid}/values/{quote(region, safe='')}", params={"valueRenderOption": "FORMATTED_VALUE"}, timeout=45)
            if not response.ok:
                raise ValueError(f"Không đọc được tab {os.environ[tab]} (HTTP {response.status_code})")
            return response.json().get("values", [])
        return (
            read("FLAT_LINE_PLAN_SPREADSHEET_URL", "FLAT_LINE_PLAN_WORKSHEET", "FLAT_LINE_PLAN_RANGE"),
            read("FLAT_LINE_PLAN_SPREADSHEET_URL", "FLAT_LINE_FACTORY_WORKSHEET", "FLAT_LINE_FACTORY_RANGE"),
            read("FLAT_LINE_DATA_SPREADSHEET_URL", "FLAT_LINE_DATA_WORKSHEET", "FLAT_LINE_DATA_RANGE"),
        )


def parse_sources(planning, factory, data):
    if not planning or not factory or not data:
        raise ValueError("Nguồn Sheet rỗng; giữ bản đồng bộ trước")
    header = {key(v): i for i, v in enumerate(planning[0])}
    required = ["nhucaubatdau", "mahang", "loaichuyen", "to", "sanluongkh", "dmkt", "phanloaidh", "ldbienche", "ngayraichuyen", "khachhang"]
    if any(k not in header for k in required):
        raise ValueError("Tiêu đề Rải chuyền không đúng cấu hình")
    if len(data[0]) < 74 or key(data[0][12]) != "kcskiemdat6" or key(data[0][73]) != "nhucaume":
        raise ValueError("Data phải có M=KCS KIỂM ĐẠT (6) và BV=Nhu cầu mẹ")
    plans = {}
    warnings = []
    expected_unit = re.search(r"\d+", unit()).group()
    for row in planning[1:]:
        row = row + [""] * 30
        get = lambda name: str(row[header[name]]).strip()
        if key(get("loaichuyen")) != "chuyenbet":
            continue
        demand = get("nhucaubatdau")
        team = get("to")
        if not re.search(rf"(?:U|XN)\s*{expected_unit}\b", team, re.I):
            raise ValueError("Chuyền bệt có đơn vị không khớp env")
        if not demand or demand in plans:
            raise ValueError("Nhu cầu mẹ trống hoặc trùng trong Rải chuyền")
        quantity = number(get("sanluongkh"))
        dmkt = number(get("dmkt"))
        workers = number(get("ldbienche"))
        style = get("mahang")
        category = get("phanloaidh")
        if not style or not quantity or quantity <= 0 or not dmkt or dmkt <= 0 or not workers or workers <= 0:
            raise ValueError(f"Nhu cầu {demand}: thiếu mã hàng, SLKH, ĐMKT hoặc LĐ biên chế hợp lệ")
        plans[demand] = dict(demand=demand, style=style, team=team,
            quantity=quantity, dmkt=dmkt, category=category,
            workers=workers, first=sheet_date(get("ngayraichuyen")), customer=get("khachhang"), pos=[], names=[], reports=[], children=[])
    # Numbered setting headers move between factories (XN2 Z:AE; XN3 X:AC).
    factory_headers = [key(v) for v in factory[0]]
    name_cols = [next((j for j,h in enumerate(factory_headers) if re.fullmatch(rf"{i}(?:ha|ktdm)",h)), None) for i in range(1,7)]
    if any(c is None for c in name_cols):
        raise ValueError("Không tìm được 6 tiêu đề cụm trong tab xí nghiệp")
    if factory_headers[8] != 'thongtinehd' or factory_headers[11] != 'nhucaubatdau':
        raise ValueError("Cột I/L tab xí nghiệp không đúng EHD/nhu cầu mẹ")
    team_col = next((j for j,h in enumerate(factory_headers) if h == 'quydoi'), None)
    # Nhu cầu con: C = mã nhu cầu, E = ngày lên chuyền, L = nhu cầu mẹ.
    # Tiêu đề C khác nhau giữa xí nghiệp: "Mã hàng-PO (Điều độ)" (XN2), "Nhu cầu (Bình)" (XN3).
    child_header = factory_headers[2]
    has_children = (child_header.startswith(('mahangpo', 'nhucau')) and child_header != 'nhucaubatdau'
                    and factory_headers[4].startswith('ngaylenchuyen'))
    if not has_children:
        warnings.append("Cột C/E tab xí nghiệp không đúng nhu cầu con/ngày lên chuyền; TV chỉ hiện nhu cầu mẹ")
    settings = []
    for raw in factory[1:]:
        row = raw + [""] * 31
        if str(row[21]).strip() and any(row[c] for c in name_cols):
            settings.append((str(row[21]).strip(), key(row[team_col]) if team_col is not None else '', [row[c] for c in name_cols]))
        parent = str(row[11]).strip()
        if parent not in plans:
            continue
        child = str(row[2]).strip()
        if has_children and child:
            # Chỉ để hiển thị "Nhu cầu mới nhất": ngày sai định dạng không được làm hỏng sync.
            try:
                start = sheet_date(row[4])
            except ValueError:
                start = None
            if start:
                plans[parent]["children"].append(dict(demand=child, date=start))
            elif child != parent:
                warnings.append(f"{child}: thiếu ngày lên chuyền hợp lệ; chưa hiện ở Nhu cầu mới nhất")
        for line in str(row[8]).splitlines():
            if not line.strip():
                continue
            match = re.fullmatch(r"\s*(.+?)\s*-\s*([\d,]+)\s*:\s*(.+?)\s*", line)
            if not match:
                warnings.append(f"EHD chưa tách được: {line}")
                continue
            po, qty, shipping = match.groups()
            plans[parent]["pos"].append(dict(po=po, quantity=number(qty), date=sheet_date(shipping)))
    for plan in plans.values():
        matches = [names for style, team, names in settings if style == plan['style'] and (not team or team == key(plan['team']))]
        if len(matches) > 1:
            warnings.append(f"{plan['demand']}: nhiều cấu hình cụm; cần kiểm tra Sheet")
        plan["names"] = matches[0] if len(matches) == 1 else [""] * 6
        if not all(plan["names"]):
            warnings.append(f"{plan['demand']}: thiếu tên cụm; đang dùng tên trạm mặc định")
        plan["names"] = [n or f"Trạm {i+1}" for i, n in enumerate(plan["names"])]
        plan["pos"].sort(key=lambda p: (p["date"], p["po"]))
    report_map = {}
    hanging_rows = []
    for i, raw in enumerate(data[1:], 2):
        row = raw + [""] * 74
        parent = str(row[73]).strip()
        if parent not in plans:
            if parent:
                hanging_rows.append(row)
            continue
        if key(row[6]) not in [key(s) for s in SLOTS]:
            raise ValueError(f"Data dòng {i}: mốc chưa hỗ trợ {row[6]}")
        slot = [key(s) for s in SLOTS].index(key(row[6]))
        day = sheet_date(row[1])
        if day is None:
            warnings.append(f"Data dòng {i}: thiếu ngày; bỏ qua")
            continue
        identity = (parent, day, key(row[2]), str(row[3]).strip(), slot)
        if identity in report_map:
            warnings.append(f"Data dòng {i}: báo cáo trùng nhu cầu con/ngày/tổ/mốc; dùng dòng mới nhất")
        report_map[identity] = dict(day=day, team=str(row[2]), child=str(row[3]).strip(), slot=slot,
            direct=number(row[4]), indirect=number(row[5]), quantities=[number(v) for v in row[7:13]],
            action=str(row[15]).strip(), source_row=i, quality=flat_quality.parse_row(row))
    for (parent, *_), report in report_map.items():
        plans[parent]["reports"].append(report)
    return dict(plans=list(plans.values()), warnings=warnings, hanging=hanging_quality(hanging_rows))


HANGING_DAYS = 62  # giữ ~2 tháng gần nhất để snapshot không phình


def hanging_quality(rows):
    """Chất lượng 2H của các nhu cầu KHÔNG phải chuyền bệt (chuyền treo MSD), gom theo nhu cầu mẹ (BV).
    Dòng lỗi định dạng bị bỏ qua: dữ liệu này chỉ phục vụ TV-3 và không được làm hỏng sync chuyền bệt."""
    slot_keys = [key(s) for s in SLOTS]
    parsed = []
    for row in rows:
        try:
            day = sheet_date(row[1])
        except ValueError:
            continue
        if key(row[6]) not in slot_keys:
            continue
        parsed.append((str(row[73]).strip(), day, str(row[2]).strip(), str(row[3]).strip(), slot_keys.index(key(row[6])), row))
    if not parsed:
        return []
    from datetime import date as _date, timedelta
    since = (_date.fromisoformat(max(p[1] for p in parsed)) - timedelta(days=HANGING_DAYS)).isoformat()
    demands, latest = {}, {}
    for demand, day, team, child, slot, row in parsed:
        if day < since:
            continue
        # Cùng nhu cầu/ngày/tổ/con/mốc nhập 2 lần: dòng dưới (mới hơn) thắng, như chuyền bệt.
        latest[(demand, day, key(team), child, slot)] = dict(day=day, team=team, child=child, slot=slot,
                                                            quality=flat_quality.parse_row(row))
    for (demand, *_), report in latest.items():
        item = demands.setdefault(demand, dict(demand=demand, teams=[], first_day=report["day"], last_day=report["day"], reports=[]))
        if report["team"] not in item["teams"]:
            item["teams"].append(report["team"])
        item["first_day"] = min(item["first_day"], report["day"])
        item["last_day"] = max(item["last_day"], report["day"])
        item["reports"].append(report)
    return sorted(demands.values(), key=lambda d: d["last_day"], reverse=True)


def _upsert_demand_roots(plans: list[dict]) -> None:
    active_demands: list[str] = []
    for p in plans:
        match = re.search(r'L\s*(\d+)', p['team'], re.I)
        if not match:
            continue
        line_no = int(match[1])
        demand = p['demand']
        active_demands.append(demand)
        try:
            with db.get_conn() as conn:
                cur = conn.cursor()
                cur.execute(
                    "MERGE app.tDemandRoot WITH (HOLDLOCK) AS t "
                    "USING (SELECT ? AS NhuCauMe) AS s ON t.NhuCauMe = s.NhuCauMe "
                    "WHEN MATCHED AND t.Source = 'flat_sheet' THEN UPDATE SET "
                    "  StyleNo=?, DMKT=?, PhanLoaiDH=?, [LineNo]=?, "
                    "  LDBienChe=?, UpdatedAt=SYSDATETIME() "
                    "WHEN NOT MATCHED THEN INSERT "
                    "  (NhuCauMe, StyleNo, DMKT, PhanLoaiDH, [LineNo], LDBienChe, Source) "
                    "  VALUES (?, ?, ?, ?, ?, ?, 'flat_sheet');",
                    (demand,
                     p['style'], p['dmkt'], p['category'], line_no, int(p['workers']),
                     demand, p['style'], p['dmkt'], p['category'], line_no, int(p['workers'])),
                )
        except Exception:
            log.warning("Cannot upsert flat demand %s: %s", demand, __import__('traceback').format_exc().splitlines()[-1])

    _cleanup_stale_flat_roots(active_demands)


def _cleanup_stale_flat_roots(active_demands: list[str]) -> None:
    """Xóa tDemandRoot Source='flat_sheet' không còn trong sheet bệt
    và không có PlanMaster nào link đến."""
    try:
        with db.get_conn() as conn:
            cur = conn.cursor()
            if active_demands:
                ph = ",".join(["?"] * len(active_demands))
                cur.execute(
                    f"DELETE FROM app.tDemandRoot "
                    f"WHERE Source = 'flat_sheet' "
                    f"AND NhuCauMe NOT IN ({ph}) "
                    f"AND NOT EXISTS ("
                    f"  SELECT 1 FROM app.tPlanMaster pm WHERE pm.NhuCauMe = tDemandRoot.NhuCauMe"
                    f")",
                    active_demands,
                )
            else:
                cur.execute(
                    "DELETE FROM app.tDemandRoot "
                    "WHERE Source = 'flat_sheet' "
                    "AND NOT EXISTS ("
                    "  SELECT 1 FROM app.tPlanMaster pm WHERE pm.NhuCauMe = tDemandRoot.NhuCauMe"
                    ")",
                )
            if cur.rowcount:
                log.info("Cleaned up %d stale flat_sheet DemandRoot(s)", cur.rowcount)
    except Exception:
        log.warning("Cannot cleanup stale flat roots: %s", __import__('traceback').format_exc().splitlines()[-1])


class SyncBusy(Exception):
    """A Sheets refresh is already in progress."""


def sync(wait: bool = True):
    if not LOCK.acquire(blocking=wait):
        raise SyncBusy()
    try:
        try:
            payload = parse_sources(*read_sources())
            text = json.dumps(payload, ensure_ascii=False)
            with db.get_conn() as conn:
                conn.autocommit = False
                cur = conn.cursor()
                cur.execute("UPDATE app.tFlatSheetSnapshot WITH (UPDLOCK, SERIALIZABLE) SET Payload=?, SyncedAt=SYSUTCDATETIME(), LastAttemptAt=SYSUTCDATETIME(), LastError=NULL WHERE Unit=?", (text, unit()))
                if not cur.rowcount:
                    cur.execute("INSERT INTO app.tFlatSheetSnapshot VALUES (?,?,SYSUTCDATETIME(),SYSUTCDATETIME(),NULL)", (unit(), text))
                conn.commit()
            _upsert_demand_roots(payload['plans'])
            from .flat_qlcl import push
            try:
                result = push(payload)
                payload['qlcl_sync'] = dict(ok=True, synced_at=datetime.now(timezone.utc).isoformat(),
                    rows=result['upserted'], missing_plans=result.get('missing_plans',[]))
            except Exception:
                payload['qlcl_sync'] = dict(ok=False, message='Đã lưu Sheet; chưa gửi được sản lượng sang QLCL. Sẽ thử lại ở lượt sync tiếp theo.')
                log.warning('Flat output push failed; local snapshot retained')
            with db.get_conn() as conn:
                conn.cursor().execute('UPDATE app.tFlatSheetSnapshot SET Payload=? WHERE Unit=?',
                    (json.dumps(payload,ensure_ascii=False),unit()))
            return payload
        except Exception as exc:
            # Do not persist credentials, connection strings, or upstream response bodies.
            error = str(exc)[:450] if isinstance(exc, ValueError) else type(exc).__name__
            with db.get_conn() as conn:
                conn.cursor().execute("UPDATE app.tFlatSheetSnapshot SET LastAttemptAt=SYSUTCDATETIME(), LastError=? WHERE Unit=?", (error, unit()))
            raise
    finally:
        LOCK.release()


def start_sync():
    if os.getenv("FLAT_LINE_SYNC_ENABLED", "false").lower() != "true":
        return
    def loop():
        import time
        while True:
            try:
                sync()
            except Exception:
                log.error("Flat Sheets sync failed; retaining last good snapshot", exc_info=False)
            time.sleep(max(60, int(os.getenv("FLAT_LINE_SYNC_INTERVAL_SECONDS", "120"))))
    threading.Thread(target=loop, daemon=True, name="flat-sheet-sync").start()


def snapshot():
    rows = db.query("SELECT Payload,SyncedAt,LastError FROM app.tFlatSheetSnapshot WHERE Unit=?", (unit(),))
    if not rows:
        raise HTTPException(503, "Chưa có dữ liệu chuyền bệt; chờ đồng bộ nguồn Sheet")
    result = json.loads(rows[0]["Payload"])
    result["synced_at"] = rows[0]["SyncedAt"].replace(tzinfo=timezone.utc).isoformat()
    result["sync_error"] = rows[0]["LastError"]
    return result


def sync_status():
    rows = db.query("SELECT Payload,SyncedAt,LastAttemptAt,LastError FROM app.tFlatSheetSnapshot WHERE Unit=?", (unit(),))
    common = dict(unit=unit(), enabled=os.getenv("FLAT_LINE_SYNC_ENABLED", "false").lower() == "true",
                  interval_seconds=max(60, int(os.getenv("FLAT_LINE_SYNC_INTERVAL_SECONDS", "120"))))
    if not rows:
        return dict(**common, synced_at=None, last_attempt_at=None, sync_error=None, syncing=LOCK.locked())
    row = rows[0]
    iso = lambda value: value.replace(tzinfo=timezone.utc).isoformat() if value else None
    try:
        qlcl = json.loads(row['Payload']).get('qlcl_sync') if row['Payload'] else None
    except (json.JSONDecodeError, TypeError):
        qlcl = None
    return dict(**common, synced_at=iso(row["SyncedAt"]), last_attempt_at=iso(row["LastAttemptAt"]),
                sync_error=row["LastError"], qlcl_sync=qlcl, syncing=LOCK.locked())


@router.get("/api/status")
def status_api():
    return sync_status()


@router.post("/api/sync")
def sync_api():
    if LOCK.locked():
        return JSONResponse(status_code=409, content={"detail": "Một lượt đồng bộ Sheet đang chạy"})
    threading.Thread(target=_manual_sync, daemon=True, name="flat-manual-sync").start()
    return {"ok": True, "started": True}


def _manual_sync():
    try:
        sync(wait=False)
    except SyncBusy:
        pass
    except Exception:
        log.exception("Manual flat sheet sync failed")


def daily_totals(reports):
    """Last reported cumulative value per child/team, never sum snapshots or MAX corrections."""
    groups = {}
    for r in reports:
        groups.setdefault((r["child"], key(r["team"])), []).append(r)
    amounts = [0.0] * 6
    known = [False] * 6
    for group in groups.values():
        group.sort(key=lambda r: r["slot"])
        for j in range(6):
            available = [r["quantities"][j] for r in group if r["quantities"][j] is not None]
            if available:
                amounts[j] += available[-1]
                known[j] = True
    return [v if known[i] else None for i, v in enumerate(amounts)]


def headcount(reports, fallback):
    teams = {}
    for r in sorted(reports, key=lambda x: (x["slot"], x["source_row"])):
        teams.setdefault(key(r["team"]), r)
    direct = sum(r["direct"] or 0 for r in teams.values()) if teams else fallback
    total = sum((r["direct"] or 0)+(r["indirect"] or 0) for r in teams.values()) if teams else None
    return direct, total


def quality(demand, day):
    """Read QC through the same authenticated QLCL service as hanging TVs.

    Tạm không dùng — dashboard_api đang lấy chất lượng từ Sheet (flat_quality). Giữ lại để bật QLCL sau.
    """
    import httpx
    try:
        response = httpx.get(
            os.getenv('QLCL_API_URL', 'http://localhost:8008').strip().rstrip('/') + '/api/tv3/flat-qc-data',
            params={'demand': demand, 'don_vi': unit(), 'date': str(day)},
            headers={'X-API-Key': os.getenv('QLCL_API_KEY', '')},
            timeout=5.0,
        )
        response.raise_for_status()
        result = response.json()
        if not isinstance(result, dict) or result.get('status') not in ('ok', 'empty'):
            raise ValueError('Invalid QLCL QC response')
        return result
    except Exception:
        log.warning('Flat-line QC API unavailable')
        return {'status': 'unavailable', 'message': 'Không đọc được QC qua API QLCL; kiểm tra URL, API key và phiên bản QLCL.'}


def first_report_day(plan):
    return min((r['day'] for r in plan['reports']), default=None)


@router.get("/api/plans")
def plans_api():
    state = snapshot()
    return {**{k: v for k, v in state.items() if k != "plans"}, "plans": [{k: v for k, v in p.items() if k != "reports"} for p in state["plans"]]}


@router.get("/api/dashboard")
def dashboard_api(demand: str, day: str = ""):
    from .tv import _ndsx_level, _workday_index
    from .admin import get_holidays
    state = snapshot()
    p = next((p for p in state['plans'] if p['demand'] == demand), None)
    if p is None:
        raise HTTPException(404, "Không tìm thấy nhu cầu Chuyền bệt")
    try:
        requested = date.fromisoformat(day) if day else (datetime.now(timezone(timedelta(hours=7))).date())
    except ValueError:
        raise HTTPException(422, "Ngày không hợp lệ")
    dates = sorted({r['day'] for r in p['reports'] if r['day'] <= requested.isoformat()})
    selected = dates[-1] if dates else requested.isoformat()
    missing_first = not p['first']
    if missing_first:
        # Rải chuyền chưa nhập "Ngày rải chuyền": tạm lấy ngày đầu tiên có báo cáo để TV không lỗi 500.
        p = {**p, 'first': first_report_day(p) or selected}
    reports = [r for r in p['reports'] if r['day'] == selected]
    cutoff = max((r['slot'] for r in reports), default=-1)
    minutes = sum(MINUTES[:cutoff+1])
    direct, total_workers = headcount(reports, p['workers'])
    holidays = get_holidays()
    first = date.fromisoformat(p['first'])
    level = _ndsx_level(p['category'], 29520 / (p['workers'] * p['dmkt'])) if p['workers'] and p['dmkt'] else 0
    curve = db.query("SELECT DayN,Ratio FROM app.tProductionCurve WHERE Category=? AND NDSXLevel=? ORDER BY DayN", (p['category'], level))
    # Mục tiêu tự gán (Hiệu chỉnh lộ trình) thay curve ngay tại gốc: mọi số suy ra từ mục tiêu
    # (KH 5 mốc, nhịp độ, mục tiêu TV-2, ngày kết thúc KH) đều ăn theo số đã gán.
    overrides = db.query("SELECT DayN,TargetQty FROM app.tFlatTargetOverride WHERE NhuCauMe=? ORDER BY DayN", (p['demand'],))
    def target(dt, workers):
        n = _workday_index(first, dt, holidays)
        assigned = [r for r in overrides if r['DayN'] <= n]
        if assigned:
            return int(assigned[-1]['TargetQty'])
        matches = [r for r in curve if r['DayN'] <= n]
        return round(p['dmkt'] * workers * float(matches[-1]['Ratio'])) if matches and workers else None
    aim = target(date.fromisoformat(selected), direct)
    actual = daily_totals(reports)
    byday = {d: [r for r in p['reports'] if r['day'] == d] for d in dates}
    cumulative = [sum(daily_totals(rs)[i] or 0 for rs in byday.values()) for i in range(6)]
    slots = []
    previous = 0
    for i, label in enumerate(SLOTS):
        has_data = i <= cutoff
        value = daily_totals([r for r in reports if r['slot'] <= i])[5]
        if value is None:
            value = previous
        delta = value - previous
        previous = value
        slot_target = round(aim*sum(MINUTES[:i+1])/492)-round(aim*sum(MINUTES[:i])/492) if aim is not None else None
        slots.append(dict(label=label, actual=delta if has_data else None, cumulative=value, target=slot_target))
    sam_rows = db.query("SELECT SAM,OWE_Target FROM app.tSAM WHERE StyleNo=?", (p['style'],))
    sam = float(sam_rows[0]['SAM']) if sam_rows and sam_rows[0]['SAM'] else None
    owe_target = float(sam_rows[0]['OWE_Target'])*100 if sam_rows and sam_rows[0]['OWE_Target'] else None
    owe = round(sam * actual[5] / (minutes * total_workers) * 100, 1) if sam and minutes and total_workers and actual[5] is not None else None
    wip = cumulative[0]-cumulative[5]
    takt = round(minutes*60/actual[5], 1) if actual[5] else None
    schedule = []
    cum_target = cum_actual = 0
    dt = min(first, date.fromisoformat(dates[0])) if dates else first
    end_target = None
    # A bounded forecast, plus every actual date even beyond the original plan.
    while len(schedule) < 180:
        if dt.weekday() != 6 and dt not in holidays or dt.isoformat() in byday:
            rs = byday.get(dt.isoformat(), [])
            workers, _ = headcount(rs, p['workers'])
            goal = target(dt, workers) if dt.weekday() != 6 and dt not in holidays else 0
            qty = daily_totals(rs)[5] if rs else None
            cum_target += goal or 0
            cum_actual += qty or 0
            schedule.append(dict(day=dt.isoformat(), n=len(schedule)+1, workers=workers, target=goal, actual=qty, cum_target=cum_target, cum_actual=cum_actual if dt.isoformat()<=selected else None))
            if end_target is None and cum_target >= p['quantity']:
                end_target = dt.isoformat()
            if end_target and dt.isoformat() >= selected:
                break
        dt += timedelta(days=1)
    # QLCL tạm tắt (module QLCL chưa hoàn thiện, chưa có dữ liệu): TV đọc chất lượng từ Sheet
    # (cột N, Q:AK của Data-U2). Khi QLCL sẵn sàng, bật lại dòng dưới và bỏ dòng flat_quality.
    # qc = quality(demand, selected)
    qc = flat_quality.summarize(reports, cutoff)
    # QC can arrive after a production milestone: compare to the displayed KCS output with a clear source timestamp.
    from .quality import inspection
    qc['rate'] = inspection(actual[5], qc.get('defects') if qc['status']=='ok' else None)['pct']
    warnings = list(state['warnings'])
    if not curve:
        warnings.append("Chưa có đường cong năng suất phù hợp")
    if not sam:
        warnings.append("Chưa có SAM cho mã hàng trong cấu hình app")
    if any((s['actual'] or 0) < 0 for s in slots):
        warnings.append("KCS có điều chỉnh giảm; đang giữ đúng chênh lệch báo cáo")
    reported_slots = {r['slot'] for r in reports}
    if cutoff >= 0 and any(i not in reported_slots for i in range(cutoff + 1)):
        warnings.append("Thiếu mốc báo cáo: sản lượng mốc thiếu gộp vào mốc kế tiếp có dữ liệu")
    if reports and any(r['quantities'][5] is None for r in reports):
        warnings.append("Có báo cáo thiếu KCS kiểm đạt; sản lượng chỉ tổng hợp các giá trị đã có")
    if missing_first:
        warnings.append(f"Thiếu Ngày rải chuyền trên Sheet; tạm tính từ ngày có sản lượng đầu tiên {p['first']}")
    if dates and dates[0] < p['first']:
        warnings.append("Có sản lượng trước ngày rải chuyền; vẫn tính vào lũy kế mẹ")
    return dict(plan={k:v for k,v in p.items() if k!='reports'}, unit=unit(), selected=selected, requested=requested.isoformat(),
        cutoff=SLOTS[cutoff] if cutoff>=0 else None, minutes=minutes, workers=total_workers, direct=direct,
        daily=actual, cumulative=cumulative, target=aim, target_to_slot=round(aim*minutes/492) if aim is not None else None,
        slots=slots, owe=owe, owe_target=owe_target, sam=sam, wip=wip, takt=takt,
        takt_target=round(29520/aim,1) if aim else None, tpt=round((wip+1)*takt/60,1) if takt else None,
        end_target=end_target, schedule=schedule, qc=qc, warnings=warnings,
        actions=[dict(slot=SLOTS[r['slot']], text=r['action']) for r in reports if r['action']],
        synced_at=state['synced_at'], sync_error=state['sync_error'])


@router.get("/api/debug")
def debug_api(request: Request):
    demand = request.query_params.get('demand', '')
    day = request.query_params.get('day')
    if not demand:
        return JSONResponse({"error": "Thêm ?demand=PL-26-... vào URL"})
    state = snapshot()
    p = next((p for p in state['plans'] if p['demand'] == demand), None)
    if not p:
        return JSONResponse({"error": f"Không tìm thấy nhu cầu: {demand}", "available": [x['demand'] for x in state['plans']]})
    requested = date.fromisoformat(day) if day else datetime.now(timezone(timedelta(hours=7))).date()
    dates = sorted({r['day'] for r in p['reports'] if r['day'] <= requested.isoformat()})
    selected = dates[-1] if dates else requested.isoformat()
    reports = [r for r in p['reports'] if r['day'] == selected]
    children = sorted({(r['child'], r['team']) for r in reports})
    slots_debug = []
    previous = 0
    for i, label in enumerate(SLOTS):
        filtered = [r for r in reports if r['slot'] <= i]
        groups = {}
        for r in filtered:
            groups.setdefault((r["child"], key(r["team"])), []).append(r)
        group_details = []
        for gk, grp in sorted(groups.items()):
            grp.sort(key=lambda r: r["slot"])
            avail = [r["quantities"][5] for r in grp if r["quantities"][5] is not None]
            group_details.append({"child": gk[0], "team_key": gk[1], "slots_in_filter": [r["slot"] for r in grp],
                "kcs_values": avail, "last": avail[-1] if avail else None})
        value = daily_totals(filtered)[5]
        if value is None:
            value = previous
        delta = value - previous
        slots_debug.append({"slot": i, "label": label, "cumulative": value, "delta": delta, "previous": previous, "groups": group_details})
        previous = value
    return JSONResponse({
        "demand": demand, "selected_date": selected, "total_reports": len(reports),
        "children": [{"child": c, "team": t} for c, t in children],
        "reports": [{"slot": r["slot"], "slot_label": SLOTS[r["slot"]], "child": r["child"],
            "team": r["team"], "kcs": r["quantities"][5], "all_qty": r["quantities"]} for r in sorted(reports, key=lambda r: r["slot"])],
        "slot_calculations": slots_debug,
        "daily_total_kcs": daily_totals(reports)[5],
        "synced_at": state.get("synced_at")
    })


@router.get("")
@router.get("/{screen}")
def page(request: Request, screen: int = 1):
    if screen not in (1,2,3,4):
        raise HTTPException(404)
    demand = request.query_params.get('demand', '')
    if not demand:
        return RedirectResponse('/tv')
    day = request.query_params.get('day') or datetime.now(timezone(timedelta(hours=7))).date().isoformat()
    return RedirectResponse(f'/tv/{screen}?mono={quote("flat:"+demand)}&date={quote(day)}')
