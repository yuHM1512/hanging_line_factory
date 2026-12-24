# CLAUDE.md — Hanging Conveyor Dashboard (XN2)

Web app trực quan hoá dữ liệu sản xuất hệ chuyền treo MES, triển khai tại xưởng may XN2.

---

## Kiến trúc tổng quan

| Layer | Công nghệ |
|---|---|
| Backend | FastAPI + pyodbc (Python 3.x) |
| Frontend | Jinja2 templates + vanilla JS + Chart.js |
| Database nguồn | SQL Server `MSD` — read-only, Windows Auth |
| Database app | SQL Server `hanging_app` — schema `app.*` |
| Giao thức | HTTP (internal LAN), port **8016** cố định |
| Tích hợp ngoài | App QLCL trung tâm tại `QLCL_API_URL` (mặc định port 8008) |

**Cấu trúc thư mục:**

```
app/
  main.py        — FastAPI instance, routers, auto-sync thread
  db.py          — pyodbc connection helper, query(), _expand()
  auth.py        — cookie auth, require_user / require_admin
  quality_dashboard.py — /quality: dashboard lỗi QC (admin)
  admin.py       — Admin router: kế hoạch, user, QLCL sync (~60KB)
  tv.py          — TV router: TV-1/2/4 dashboards (~42KB)
  entry.py       — Entry router: nhập liệu tổ trưởng
  migrations/    — SQL migration files (001→010)
templates/
  base.html      — base layout
  login.html
  admin/         — Admin pages
  entry/         — Entry pages
  quality/       — trang /quality
  tv/            — TV-1, TV-2, TV-4, setup pages
static/          — CSS, JS, assets
scripts/         — apply_migrations.py, create_app_db.py, seed_curve.py
```

---

## Quy tắc vàng — "Hàng ra chuyền"

**Mọi query tính sản lượng đều phải lọc theo trạm QC cuối cùng:**

```sql
WHERE st.StRole = 13
  AND rw.SeqNo = (SELECT MAX(rw2.SeqNo) FROM {MES_DB}.dbo.tRecentWork rw2
      JOIN {MES_DB}.dbo.tStation st2 ON rw2.Station_guid = st2.guid
      WHERE st2.StRole = 13 AND rw2.MONo = rw.MONo)
  AND st.StNo = (SELECT TOP 1 st2.StNo FROM {MES_DB}.dbo.tRecentWork rw2
      JOIN {MES_DB}.dbo.tStation st2 ON rw2.Station_guid = st2.guid
      WHERE st2.StRole = 13 AND rw2.MONo = rw.MONo
      ORDER BY rw2.SeqNo DESC, st2.StNo DESC)
  AND rw.QcOdr = 0
```

- `StRole = 13` → trạm QC kiểm đạt
- `QcOdr = 0` → chỉ đếm lần quét ĐẠT. `QcOdr > 0` là bản ghi QC loại (lần loại thứ N, khớp 1-1 với `tRecentFail.FailOdr` cùng `ProInfo_guid`); sản phẩm bị loại → đi sửa → quay lại QC sẽ sinh thêm dòng ở trạm chốt, **không được đếm** vào sản lượng (nếu đếm sẽ double-count). Mỗi `ProInfo_guid` chỉ có tối đa 1 dòng `QcOdr = 0` tại trạm chốt. Không dùng `IsOutput = 1` thay thế (bị trống ở một số MO cụm-6 như `#352847-14/15`).
- `MAX(SeqNo)` → lấy bước QC cuối cùng trong route (không dùng IsLastSeq vì route có thể có trạm phụ sau QC như "Đính nhãn")
- `TOP 1 StNo ORDER BY SeqNo DESC, StNo DESC` → nếu cùng SeqNo có nhiều StNo thì chọn MAX(StNo)

**Ngoại lệ TV-2 cluster loop**: khi cụm KCS có `RouteStepOdr` rõ ràng, dùng `_scan_count_for_cluster` (đếm theo Odr cụ thể) thay vì `_output_kcs`.

**Không được bỏ điều kiện này** khi tính Qty, DefectiveQty, hay bất kỳ KPI nào. Đây là nguồn sự thật duy nhất cho "sản lượng ra chuyền."

---

## Database — hai DB riêng biệt

```python
# db.py
SERVER  = os.environ["HANGING_SQL_SERVER"]   # mặc định: .\SQLEXPRESS
APP_DB  = os.environ["HANGING_APP_DB"]        # mặc định: hanging_app
MES_DB  = os.environ["HANGING_MES_DB"]        # mặc định: MSD
```

- **APP_DB** (`hanging_app`): schema `app.*`, chứa `app.tUser`, `app.tPlanMaster`, `app.tPlanDetail`, v.v.
- **MES_DB** (`MSD`): chứa `dbo.tRecentWork`, `dbo.tStation`, v.v. — **chỉ đọc, không ghi**

Query đọc MES dùng 3-part name: `{MES_DB}.dbo.tRecentWork`. Helper `db._expand(sql)` thay `{MES_DB}` bằng tên DB thực tế. **Luôn dùng sentinel `{MES_DB}` thay vì hardcode `MSD`.**

```python
# Cách dùng db.query()
rows = db.query("SELECT * FROM {MES_DB}.dbo.tRecentWork WHERE ...", params)
```

Connection dùng Windows Authentication (Trusted_Connection=yes), **không có username/password** trong code.

---

## Parse MONo → Tổ

`MONo` trong MES có thể có 2 dạng:

| Format | Ví dụ | Tổ |
|---|---|---|
| Cũ — có "LINE" | `LINE 3 #324230-4` | 3 |
| Cũ — có "LINE" | `LINE; 6-#D093-6` | 6 |
| Mới — StyleNo-LineNo | `376556-5` | 5 |
| Mới — với # | `#D093-6` | 6 |
| Mới — lần 2 | `376556-5-2` | 5 |

Hàm `admin.parse_mono(mono)` xử lý cả hai format.

---

## Authentication

- Cookie-based, không dùng JWT/OAuth
- Cookie name: `hc_user` (chứa `UserID`)
- Không có password — chỉ cần `UserID` tồn tại trong `app.tUser`
- Cookie max_age: 12 giờ

**Roles:**

| Role | Quyền | Home |
|---|---|---|
| `admin` | Toàn quyền + Admin panel | `/admin` |
| user/tổ trưởng | Nhập liệu tổ của mình | `/entry` |

Middleware helper:
- `auth.require_user(request)` — redirect 401 nếu chưa login
- `auth.require_admin(request)` — 403 nếu không phải admin

---

## Các router chính

### `/` → main.py
Redirect: nếu đã login → role_home, chưa login → `/login`

### `/admin` → admin.py
- Requires `Role == admin`
- Quản lý kế hoạch (tPlanMaster/tPlanDetail), users, demand_flow
- Tích hợp QLCL: push kế hoạch sang app QLCL qua HTTP + `X-API-Key`
- Parse danh sách kế hoạch từ MES, auto-populate từ MONo

### `/entry` → entry.py
- Requires login (bất kỳ role)
- Tổ trưởng nhập số liệu hàng ngày: output, defect KCS, v.v.
- Lọc kế hoạch theo `user.Dept` (= số tổ của tổ trưởng)

### `/tv` → tv.py
- Không yêu cầu login (màn hình TV nhà xưởng)
- **TV-1**: Dashboard sản lượng chính + KPI slot
- **TV-2**: Biểu đồ tiến độ theo giờ
- **TV-4**: Tổng hợp chất lượng (lấy data từ QLCL qua `/api/tv3/qc-data`)
- `/tv` (setup): cấu hình gallery + rotation (localStorage); tab "TV tổng · Cả xưởng" chỉ chọn ngày
- **TV tổng** (`/tv/overview?date=`, `app/tv_overview.py`, API `/tv/api/overview`): mỗi dòng = 1 kế hoạch có dữ liệu trong ngày — tổ có chuyền treo thì chỉ hiện treo, tổ không có treo mới lấy bệt; cột "Vấn đề cần giải quyết" nhập tay theo dòng (`PUT /tv/api/overview/issue`, bảng migration 028); số lấy lại từ TV-1 (`_cached_response("tv1")`); OWE xưởng = Σ(SAM×SL)/Σ(phút×LĐ), tỉ lệ đạt chỉ trên dòng có mục tiêu. Tốc độ: số liệu (`tv_overview.compute`) qua `_stale_response` (hết TTL vẫn trả bản cũ ≤30 phút + tính lại nền), vấn đề ghép lúc đọc (`attach_issues`) nên PUT issue không xoá cache (`_KEEP_CACHE_PATHS` trong main.py); trình duyệt vẽ ngay bản localStorage. Link không `?date=` = luôn hôm nay (setup: ô "Link tổng"). Doanh thu CM (USD, Bravo8 `cm_daily.doanh_thu_cm`): `app/cm_revenue.py` lấy từ general-dept `GET /api/hanging-output/cm-daily?don_vi=APP_UNIT[&date=]` bằng `B8_COMPARE_API_URL`/`B8_COMPARE_API_KEY`; luồng nền mỗi ngày từ `CM_SYNC_HOUR` (9h) lấy ngày mới nhất + `CM_SYNC_LOOKBACK_DAYS` ngày trước, lưu `app.tDailyCmRevenue` (Bravo chưa có hôm qua → thử lại 30 phút/lần tới 17h; tay: `POST /admin/api/cm-revenue/sync`); TV đọc DB trước, ngày chưa có thì gọi API (timeout 5 s, cache 10 phút) rồi lưu, ghép vào dòng theo tổ ∈ cụm Bravo ("2/2,8/2") + mã hàng rút gọn; tổng xưởng = tổng Bravo. Ngày Bravo chưa nhập (thường hôm nay) → CM ước tính "~$" = SL ra chuyền × đơn giá (CmUsd/SanLuong) ngày gần nhất ≤14 ngày cùng tổ + mã hàng (`prior_prices`/`_estimate`); tổ đổi mã mới chưa có giá → để trống. Mục tiêu CM ngày (`CM_TARGET_DAY`) chưa có
- Thời gian làm việc: 492 phút/ngày (8h12m, đã trừ break)
- 5 slot: 07:30-09:30, 09:30-11:30, 12:30-14:30, 14:30-16:30, Sau 16:30

### `/quality` → quality_dashboard.py
- Requires `Role == admin`
- Dashboard lỗi QC: nguồn lỗi `tRecentFail`; mẫu số SP đạt = cùng trạm lấy sản lượng như TV-1 (`tv._tv1_qc_filter`, `QcOdr = 0`)
- API: `GET /quality/api/filters`, `GET /quality/api/data?from&to&line_no&mono`
- Mục tiêu tỉ lệ lỗi 5% (như TV-3), chỉ áp cho kế hoạch đã gắn Nhu cầu mẹ; màu đạt/vượt theo token TV (`static/css/tv/tokens.css`)

Trang `/dashboard` cũ (cùng `queries.py`, `/api/summary`, `/api/output/*`...) đã bị xoá.

---

## Schema app.* (APP_DB)

Từ migration files:

| Bảng | Mô tả |
|---|---|
| `app.tUser` | UserID, DisplayName, Unit, Dept (số tổ), Role |
| `app.tPlanMaster` | MONo, LineNo, ngày bắt đầu/kết thúc |
| `app.tPlanDetail` | Chi tiết kế hoạch theo ngày |
| `app.tDemandFlow` | Demand flow / mục tiêu sản lượng |
| `app.tProductionCurve` | Đường cong sản xuất chuẩn |
| `app.tHoliday` | Ngày nghỉ lễ |
| `app.tDefectMachine` | Lỗi máy móc |
| `app.tPlanPhanLoai` | Phân loại kế hoạch |
| `app.tPlanAdjustment` | Điều chỉnh kế hoạch |
| `app.tPlanEmployeeAssignment` | Phân công nhân cho kế hoạch |

---

## Tích hợp QLCL

App này push kế hoạch sang **app QLCL trung tâm** (hachibavn.com) để tracking chất lượng:

```
QLCL_API_URL=http://localhost:8008      # local dev
QLCL_API_URL=https://qlcl.hachibavn.com # production
QLCL_API_KEY=<bearer token>
APP_UNIT=XN2                             # đơn vị xưởng này
```

- Push: `POST /api/prod-plan/upsert-batch` với header `X-API-Key`
- Pull (TV-4): `GET /api/tv3/qc-data?mono=...&date=...`
- Timeout TV: 5 giây (TV không chờ lâu)
- Auto-sync: background thread, interval cấu hình bởi `QLCL_AUTO_SYNC_INTERVAL_MINUTES`

---

## Design System — "The Digital Curator"

Định nghĩa đầy đủ trong `DESIGN.md`. Tóm tắt quy tắc bắt buộc:

**The "No-Line" Rule**: **Không dùng 1px solid border** để phân chia layout. Ranh giới chỉ tạo bằng chênh lệch màu nền (`surface-container-low` trên nền `surface`).

**Màu sắc chính:**
- Background: `#f8f9fa`
- Primary brand: `#001848` (navy) / `#0056d2` (blue)
- Cards: `#ffffff` (surface-container-lowest)
- Text: `#191c1d` / `#424654` (variant)

**Typography:**
- Headlines: **Manrope** (700/600)
- Body text: **Inter** (400)

**Glassmorphism**: Navigation bars dùng 80% opacity + `backdrop-blur: 24px`.

**Border radius**: buttons/cards `0.5rem`, large containers `1rem`–`1.5rem`.

---

## Conventions

### Python
- `from __future__ import annotations` ở mọi file
- Type hints đầy đủ
- Params SQL luôn dùng `?` placeholder (pyodbc), không f-string với user input
- Không có ORM — raw SQL qua `db.query()`
- Error handling: exception handler global trong main.py trả JSON 500

### SQL
- Dùng `{MES_DB}` sentinel thay vì hardcode DB name
- Parameterised queries — không string interpolate user input

### JavaScript (frontend)
- Vanilla JS, không framework
- Chart.js cho biểu đồ
- Fetch API cho AJAX calls

---

## Chạy local

```powershell
# 1. Tạo .env
copy .env.example .env       # Sửa HANGING_SQL_SERVER, HANGING_MES_DB

# 2. Setup môi trường
.\run.ps1 -Setup             # Tạo .venv + pip install

# 3. Chạy migrations
.\run.ps1 -Migrate           # Tạo hanging_app + schema + seed data

# 4. Chạy server
.\run.ps1                    # http://127.0.0.1:8016

# Login: /login → nhập UserID "admin"
```

App chỉ chạy port **8016**. Không chạy bản sao trên port khác.

---

## Migrations

Chạy theo thứ tự, không skip:

| File | Nội dung |
|---|---|
| 001 | Init schema app.* (tUser, tPlanMaster, tPlanDetail, tDemandFlow) |
| 002 | Demand flow adjustments |
| 003 | SAM / owe / target columns |
| 004 | Defect + machine schema |
| 005 | Drop tUser.IsActive |
| 006 | Seed production curve |
| 007 | Seed holidays |
| 008 | Plan phân loại |
| 009 | Plan adjustments + setup root |
| 010 | Plan employee assignment |
| … | … |
| 024 | Tách nhu cầu mẹ (MesMONo + khoảng ngày) |
| 025 | Ngày giao nhau khi tách nhu cầu |
| 026 | `tPlanMaster.MesMOMGuid` — lọc scan theo MOM_guid |
| 027 | `app.tPlanDailyHeadcount` — LĐ thực tế theo kế hoạch × ngày (nút lao động TV-1, OWE dùng số này thay LĐ định biên) |
| 028 | `app.tDailyQualityIssue` — "Vấn đề cần giải quyết" (chất lượng) theo PlanKey (= MONo TV, kể cả `flat:`) × ngày, nhập trên TV tổng |
| 029 | `app.tDailyCmRevenue` — doanh thu CM (USD) Bravo8 theo ngày × cụm tổ × mã hàng, app tự lấy từ general-dept lúc 9h (TV tổng) |

Thêm migration mới: tạo file `0NN_<tên>.sql`, chạy `.\run.ps1 -Migrate`.

---

## Điểm cần chú ý khi sửa code

0. **Lệnh ghi không trả dòng dùng `db.execute()`**, không dùng `db.query()` (query luôn `fetchall()` → lỗi "Previous SQL was not a query").

1. **Không dùng QLCL_APP_DB trực tiếp trong query** — chỉ đọc qua HTTP API.
2. **Không ghi vào MES_DB** — đó là DB nguồn của hệ thống nhà máy.
3. **Admin router** (`admin.py`) rất lớn (~1700 dòng) — khi sửa, chú ý không làm vỡ `_do_sync_to_qlcl()` vì auto-sync thread dùng trực tiếp hàm này.
4. **TV pages** không có authentication — đừng đưa thông tin nhạy cảm lên TV endpoints.
5. **Tách nhu cầu mẹ (migration 024)**: một MO MSD có thể thuộc nhiều kế hoạch nối tiếp (`tPlanMaster.MesMONo` + `DataFromDate`/`DataToDate`). Query MSD theo 1 kế hoạch phải đi qua `mes_scope.scope(mono)` (lọc scan bằng `.mo_clause()` / `{sc.mo()} = ?` + `sc.key`, giới hạn ngày bằng `.clause()`); query gom nhiều kế hoạch dùng `scan_key_col()` = `plan_key_sql()` + `window_sql()` / `owner_of()`. Không lọc `rw.MONo = <MONo app>` trực tiếp. **Ngày giao nhau** (migration 025, `app.tPlanSplitOverlap`): vài ngày đầu của kế hoạch tách, SẢN LƯỢNG ra chuyền chia kế hoạch mới = min(QtyNew, ALL), kế hoạch cũ = phần còn lại — query sản lượng dùng `qty_clause()` + `alloc()` / `alloc_slots()` (gom nhiều kế hoạch: `split_qty()`); scan chi tiết (cụm trên, lỗi, nhân sự, /quality) vẫn theo khoảng ngày.
6. **Tra route MES theo `RouteM_guid`, không theo `tMOM.MONo`**: MES cho đổi tên MO, scan cũ trong `tRecentWork` giữ tên cũ nên `JOIN tMOM ... WHERE mm.MONo = ?` sẽ trả rỗng. Query `tRouteDS`/`tRouteDT` dùng `WHERE ds.RouteM_guid = ?` với `mes_scope.route_of(<MONo MSD>)[1]` (hoặc `mes_scope.route_guid(<MONo app>)`); tên công đoạn join `tMOSeqM sm ON sm.MOM_guid = rm.MOM_guid`. `route_of`: `tMOM` có đúng 1 route → dùng luôn; tên mất (đổi tên) hoặc nhiều route → route của scan mới nhất (`ORDER BY ShtDate DESC` theo clustered index — `tRecentWork` không có index MONo, không `GROUP BY` cả bảng). Chỉ giữ tra theo tên ở danh sách MONo ứng viên và kiểm tra trùng tên khi tách nhu cầu.
7. **Lọc scan theo `MOM_guid` (migration 026)**: MES đổi tên MO thì scan mới mang tên mới nhưng cùng `MOM_guid`. Kế hoạch ghim guid ở `tPlanMaster.MesMOMGuid` (NULL → tự điền qua `route_of`, `ensure_guids()` trước query gom). Query 1 kế hoạch: `{sc.mo()} = ?` với `sc.key` (= `rw.MOM_guid` khi có guid, `rw.MONo` khi DB chưa migration 026). `tRecentFail` cũng lọc theo `MOM_guid`. View `vHangerRecentWorkSum` lấy MONo = tên **hiện tại** trong `tMOM` → lọc `w.MONo IN (SELECT MONo FROM tMOM WHERE guid = ?)`. So `uniqueidentifier` trực tiếp với tham số, không `CAST(rw.MOM_guid ...)`.
8. **Hiệu năng TV / cache** (`tRecentWork` ~3,6 triệu dòng, chỉ có clustered `(ShtDate, nid)`, không được tạo index): đếm scan theo cụm dùng `_seq_daily()` (1 query `(SeqNo, ShtDate)` cho cả route, không JOIN CTE route) + `_cluster_count()` trong Python. Scan MSD không chèn lùi ngày → phần các ngày trước hôm nay cache 6 giờ (`_SEQ_DAILY_CACHE`, cả `_kcs_bulk`), mỗi request chỉ query hôm nay. `api_tv1/2/4` qua `_cached_response` (30 s hôm nay / 10 phút ngày cũ, single-flight). Mọi request ghi (POST/PUT/DELETE) thành công → middleware xoá cache response; `mes_scope.clear_cache()` xoá luôn cache scan (hook `on_clear`). Test: `tests/conftest.py` xoá cache trước mỗi test. Đo: request `/tv/api/*` > 2 s tự log `[slow]`; `HANGING_SQL_TIMING=1` log query > 0,5 s.
9. **PLAN_CANDIDATE_START_DATE** trong admin.py hardcode `2026-04-18` — đây là ngày bắt đầu có dữ liệu thực tế của xưởng.

---

## Roadmap (ghi trong README)

- [ ] Filter theo MO ngoài Tổ
- [ ] Trang chi tiết 1 plan (sơ đồ tuyến, trạm chốt)
- [ ] So sánh tổ × tổ cùng MO
- [ ] Heatmap throughput theo giờ × ngày
- [ ] Export CSV/Excel
- [ ] Tổng hợp lỗi theo công đoạn / công nhân
- [ ] Real-time refresh (WebSocket khi có scan mới)
