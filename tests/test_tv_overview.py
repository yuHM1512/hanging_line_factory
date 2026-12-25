"""TV tổng: gom số TV-1 của mọi kế hoạch trong ngày thành 1 bảng + KPI xưởng."""
import datetime as dt
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import cm_revenue, tv, tv_overview
from app.main import app

DAY = dt.date(2026, 12, 21)

PLANS = [
    {"MONo": "#352847", "LineNoOut": 3, "StyleNo": "352847", "SoDonHang": "#352847",
     "FirstHangDate": "2026-12-01", "DataFrom": "2026-12-01", "DataTo": "2026-12-21"},
    {"MONo": "flat:PL-1", "LineNoOut": 6, "StyleNo": "339716", "SoDonHang": "PL-1", "IsFlat": True,
     "FirstHangDate": "2026-12-11", "DataFrom": "2026-12-11", "DataTo": "2026-12-25"},
    {"MONo": "flat:PL-2", "LineNoOut": 2, "StyleNo": "363372", "SoDonHang": "PL-2", "IsFlat": True,
     "FirstHangDate": "2026-12-18", "DataFrom": "2026-12-18", "DataTo": "2026-12-21"},
    # Tổ 3 có chuyền treo -> kế hoạch bệt cùng tổ, cùng ngày bị ẩn.
    {"MONo": "flat:L3", "LineNoOut": 3, "StyleNo": "999", "SoDonHang": "L3", "IsFlat": True,
     "FirstHangDate": "2026-12-15", "DataFrom": "2026-12-15", "DataTo": "2026-12-30"},
    {"MONo": "flat:OLD", "LineNoOut": 2, "StyleNo": "x", "SoDonHang": "OLD", "IsFlat": True,
     "FirstHangDate": "2026-11-01", "DataFrom": "2026-11-01", "DataTo": "2026-11-30"},
]

TV1 = {
    # Chuyền treo: 30 CN định biên, nhập thực tế 27; SAM 20 × 400 SP, 492 phút.
    "#352847": {
        "header": {"StyleNo": "352847", "LatestDemand": "352847-2", "FirstHangDate": "2026-12-01", "Workers": 30},
        "stats": {"DayQty": {"KH": 500, "TH": 400, "Pct": 80.0},
                  "OWE": {"Pct": 60.2, "Target": 85.0, "SAM": 20, "Qty": 400, "Minutes": 492,
                          "Workers": 27, "WorkersPlan": 30, "WorkersActual": 27}},
        "hdkp": [{"Slot": 1, "RootCause": "Thiếu NPL", "CAPAction": "Gọi kho"},
                 {"Slot": 2, "RootCause": "", "CAPAction": ""}],
    },
    # Chuyền bệt: OWE nằm trong Calc, lỗi endline từ Sheet.
    "flat:PL-1": {
        "header": {"StyleNo": "339716", "LatestDemand": "PL-1", "FirstHangDate": "2026-12-11", "Workers": 42},
        "stats": {"DayQty": {"KH": 100, "TH": 102, "Pct": 102.0},
                  "OWE": {"Pct": 20.3, "Target": 81.0,
                          "Calc": {"Sam": 41.08, "Qty": 102, "Minutes": 492, "Workers": 42}},
                  "DefectRate": {"Pct": 2.9}},
        "hdkp": [{"Slot": 1, "RootCause": "", "CAPAction": "Hết po"}],
        "report_date": "2026-12-21",
    },
    # Chuyền bệt chưa có mục tiêu / SAM: không được kéo OWE và tỉ lệ đạt xưởng.
    "flat:PL-2": {
        "header": {"StyleNo": "363372", "LatestDemand": "PL-2", "FirstHangDate": "2026-12-18", "Workers": 47},
        "stats": {"DayQty": {"KH": None, "TH": 320, "Pct": None},
                  "OWE": {"Pct": None, "Target": None,
                          "Calc": {"Sam": None, "Qty": 320, "Minutes": 492, "Workers": 47}},
                  "DefectRate": {"Pct": 3.3}},
        "hdkp": [],
    },
}


def fake_cached(kind, mono, the_date, compute):
    return compute() if kind == "tv1qc" else TV1[mono]


class OverviewBuildTests(unittest.TestCase):
    def build(self, issues=None):
        with patch.object(tv_overview, "quality_issues", return_value=issues or {}), \
             patch.object(tv, "api_tv_plans", return_value=PLANS), \
             patch.object(tv, "_cached_response", side_effect=fake_cached), \
             patch.object(tv, "api_tv1_qc", return_value={"DefectRate": {"Pct": 4.0}}):
            return tv_overview.build(DAY)

    def test_hanging_has_priority_over_flat_on_same_line(self):
        monos = [r["MONo"] for r in self.build()["rows"]]
        self.assertIn("#352847", monos)
        self.assertNotIn("flat:L3", monos)
        # tổ 2 và 6 không có chuyền treo -> vẫn dùng chuyền bệt
        self.assertIn("flat:PL-1", monos)
        self.assertIn("flat:PL-2", monos)

    def test_only_plans_running_that_day_sorted_by_line(self):
        d = self.build()
        self.assertEqual([r["MONo"] for r in d["rows"]], ["flat:PL-2", "#352847", "flat:PL-1"])
        self.assertEqual(d["summary"]["Plans"], 3)
        self.assertEqual(d["summary"]["Lines"], 3)

    def test_row_fields(self):
        issues = {"#352847": {"PlanKey": "#352847", "Issue": "Vắt sổ sườn lệch", "UpdatedBy": "tv",
                              "UpdatedAt": "2026-12-21 10:00"}}
        r = next(r for r in self.build(issues)["rows"] if r["MONo"] == "#352847")
        self.assertEqual((r["Workers"], r["Absent"]), (30, 3))   # biên chế; thực tế chỉ vào Vắng/OWE
        self.assertEqual(r["Absent"], 3)
        self.assertEqual((r["Target"], r["Actual"], r["NsPct"]), (500, 400, 80.0))
        self.assertEqual(r["EndlinePct"], 4.0)
        self.assertEqual(r["NhuCau"], "352847-2")
        # Vấn đề lấy từ bảng nhập trên TV tổng, không lấy HĐKP của TV-1
        self.assertEqual(r["Issues"], "Vắt sổ sườn lệch")
        self.assertEqual(r["IssueBy"], "tv")
        self.assertNotIn("_sam_qty", r)

    def test_flat_row_uses_sheet_defects_and_no_absent(self):
        r = next(r for r in self.build()["rows"] if r["MONo"] == "flat:PL-1")
        self.assertEqual(r["EndlinePct"], 2.9)
        self.assertIsNone(r["Absent"])
        self.assertEqual(r["Issues"], "")

    def test_summary_weighted(self):
        s = self.build()["summary"]
        self.assertEqual(s["Workers"], 30 + 42 + 47)
        # Tỉ lệ đạt chỉ trên dòng có mục tiêu: (400 + 102) / (500 + 100)
        self.assertEqual(s["AchievePct"], 83.7)
        self.assertEqual(s["ActualAll"], 822)
        # OWE xưởng = Σ(SAM×SL) / Σ(phút×LĐ), bỏ dòng thiếu SAM
        expected = round((20 * 400 + 41.08 * 102) / (492 * 27 + 492 * 42) * 100, 1)
        self.assertEqual(s["OwePct"], expected)
        # Endline xưởng có trọng số theo SL
        self.assertEqual(s["EndlinePct"], round((4.0 * 400 + 2.9 * 102 + 3.3 * 320) / 822, 1))
        self.assertIsNone(s["CmActual"])

    def test_failing_plan_becomes_error_row(self):
        def boom(kind, mono, the_date, compute):
            if mono == "flat:PL-1":
                raise RuntimeError("sheet down")
            return fake_cached(kind, mono, the_date, compute)
        with patch.object(tv_overview, "quality_issues", return_value={}), \
             patch.object(tv, "api_tv_plans", return_value=PLANS), \
             patch.object(tv, "_cached_response", side_effect=boom), \
             patch.object(tv, "api_tv1_qc", return_value={}):
            d = tv_overview.build(DAY)
        err = next(r for r in d["rows"] if r["MONo"] == "flat:PL-1")
        self.assertEqual(err["Error"], "sheet down")
        self.assertEqual(d["summary"]["Workers"], 30 + 47)


class OverviewApiTests(unittest.TestCase):
    def test_page_and_api(self):
        client = TestClient(app)
        self.assertEqual(client.get("/tv/overview?date=2026-12-21").status_code, 200)
        data = {"rows": [{"MONo": "#352847"}], "summary": {}, "kpi": {}}
        issue = {"#352847": {"Issue": "Đầu lưng sole", "UpdatedBy": "tv", "UpdatedAt": "2026-12-21 10:00"}}
        with patch.object(tv_overview, "compute", return_value=data) as c, \
             patch.object(tv_overview, "quality_issues", return_value=issue), \
             patch.object(cm_revenue, "cm_daily", return_value=None):
            res = client.get("/tv/api/overview?date=2026-12-21")
            client.get("/tv/api/overview?date=2026-12-21")
        self.assertEqual(res.status_code, 200)
        c.assert_called_once_with(DAY)                     # lần 2 lấy cache
        self.assertEqual(res.json()["rows"][0]["Issues"], "Đầu lưng sole")
        self.assertEqual(client.get("/tv/api/overview").status_code, 422)

    def test_stale_served_while_refreshing(self):
        key = ("overview", "*", DAY)
        tv._RESP_CACHE[key] = (tv._time_mod.monotonic() - tv._RESP_TTL_PAST_SEC - 5, {"v": "old"})
        done = __import__("threading").Event()

        def slow():
            done.wait(2)
            return {"v": "new"}
        self.assertEqual(tv._stale_response("overview", "*", DAY, slow), {"v": "old"})   # không chờ
        done.set()
        for _ in range(50):
            if tv._RESP_CACHE[key][1] == {"v": "new"}:
                break
            __import__("time").sleep(0.02)
        self.assertEqual(tv._RESP_CACHE[key][1], {"v": "new"})


class IssueApiTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        self.calls = []

    def put(self, **body):
        with patch.object(tv.db, "execute", side_effect=lambda sql, params=None: self.calls.append((sql, params)) or 1), \
             patch.object(tv.db, "query", side_effect=AssertionError("write via db.query")):
            return self.client.put("/tv/api/overview/issue", json=body)

    def test_upsert(self):
        res = self.put(mono="flat:PL-1", date="2026-12-21", issue="  Đầu lưng sole  ")
        self.assertEqual(res.status_code, 200)
        sql, params = self.calls[0]
        self.assertIn("app.tDailyQualityIssue", sql)
        self.assertIn("INSERT", sql)
        self.assertEqual(params, ("Đầu lưng sole", "tv", "flat:PL-1", DAY, "flat:PL-1", DAY, "Đầu lưng sole", "tv"))

    def test_save_keeps_number_cache(self):
        tv._RESP_CACHE[("overview", "*", DAY)] = (tv._time_mod.monotonic(), {"rows": []})
        self.assertEqual(self.put(mono="#352847", date="2026-12-21", issue="x").status_code, 200)
        self.assertIn(("overview", "*", DAY), tv._RESP_CACHE)

    def test_empty_deletes(self):
        self.assertEqual(self.put(mono="#352847", date="2026-12-21", issue="   ").status_code, 200)
        self.assertTrue(self.calls[0][0].startswith("DELETE FROM app.tDailyQualityIssue"))

    def test_validation(self):
        self.assertEqual(self.put(mono="#352847", date="2026-12-21", issue="x" * 1001).status_code, 422)
        future = (dt.date.today() + dt.timedelta(days=1)).isoformat()
        self.assertEqual(self.put(mono="#352847", date=future, issue="x").status_code, 422)
        self.assertEqual(self.calls, [])

    def test_issue_lookup_without_migration(self):
        with patch.object(tv.db, "query", side_effect=Exception("Invalid object name")):
            self.assertEqual(tv_overview.quality_issues(DAY), {})


class CmRevenueTests(unittest.TestCase):
    def data(self):
        rows = [
            {"MONo": "flat:PL-26-363372-SS27-003", "To": 2, "MaHang": "363372", "NhuCau": "PL-26-363372-SS27-003"},
            {"MONo": "flat:PL-26-339716-SS27-003", "To": 6, "MaHang": "339716", "NhuCau": ""},
            {"MONo": "flat:PL-26-351265-SS27-030", "To": 6, "MaHang": "351265", "NhuCau": ""},
            {"MONo": "#999", "To": 9, "MaHang": "111111", "NhuCau": "", "Error": "x"},
        ]
        return {"rows": rows, "summary": {"CmActual": None}}

    def test_matches_cluster_and_style(self):
        cm = {"total_cm_usd": 2928.55, "latest_date": "2026-12-21", "rows": [
            {"tokens": ["2", "8"], "ma_hang_rut_gon": "363372", "cm_usd": 1152.64},
            {"tokens": ["6"], "ma_hang_rut_gon": "339716", "cm_usd": 335.012},
            {"tokens": ["6"], "ma_hang_rut_gon": "351265", "cm_usd": 332.9},
            {"tokens": ["1"], "ma_hang_rut_gon": "351265", "cm_usd": 1108.0},   # tổ 1 không có dòng TV
        ]}
        with patch.object(cm_revenue, "cm_daily", return_value=cm):
            d = cm_revenue.attach(self.data(), DAY)
        by = {r["MONo"]: r for r in d["rows"]}
        self.assertEqual(by["flat:PL-26-363372-SS27-003"]["CmUsd"], 1152.64)
        self.assertEqual(by["flat:PL-26-363372-SS27-003"]["CmGroup"], "2+8")
        self.assertEqual(by["flat:PL-26-339716-SS27-003"]["CmUsd"], 335.01)
        self.assertEqual(by["flat:PL-26-351265-SS27-030"]["CmUsd"], 332.9)
        self.assertIsNone(by["#999"]["CmUsd"])
        s = d["summary"]
        self.assertEqual((s["CmActual"], s["CmStatus"], s["CmUnmatched"]), (2928.55, "ok", 1))

    def test_status_when_missing(self):
        self.enterContext(patch.object(cm_revenue, "prior_prices", return_value=[]))
        with patch.object(cm_revenue, "cm_daily", return_value=None):
            self.assertEqual(cm_revenue.attach(self.data(), DAY)["summary"]["CmStatus"], "unavailable")
        with patch.object(cm_revenue, "cm_daily",
                          return_value={"total_cm_usd": None, "latest_date": "2026-12-20", "rows": []}):
            s = cm_revenue.attach(self.data(), DAY)["summary"]
        self.assertEqual((s["CmStatus"], s["CmLatest"], s["CmActual"]), ("empty", "2026-12-20", None))

    def test_estimate_from_prior_price_when_bravo_empty(self):
        data = self.data()
        data["rows"][0]["Actual"] = 100          # tổ 2, mã 363372: có giá ngày trước
        data["rows"][1]["Actual"] = 50           # tổ 6, mã 339716: có giá
        data["rows"][2]["Actual"] = 40           # tổ 6, mã 351265: mã mới với tổ 6 → trống
        prices = [
            {"date": "2026-12-21", "tokens": ["2", "8"], "style": "363372", "price": 3.6},
            {"date": "2026-12-19", "tokens": ["6"], "style": "339716", "price": 3.2},
            {"date": "2026-12-18", "tokens": ["6"], "style": "339716", "price": 9.9},   # cũ hơn: bỏ qua
            {"date": "2026-12-21", "tokens": ["1"], "style": "351265", "price": 2.0},   # tổ khác
        ]
        with patch.object(cm_revenue, "cm_daily",
                          return_value={"total_cm_usd": None, "latest_date": "2026-12-21", "rows": []}), \
             patch.object(cm_revenue, "prior_prices", return_value=prices):
            d = cm_revenue.attach(data, DAY)
        by = {r["MONo"]: r for r in d["rows"]}
        a, b, c = (by["flat:PL-26-363372-SS27-003"], by["flat:PL-26-339716-SS27-003"],
                   by["flat:PL-26-351265-SS27-030"])
        self.assertEqual((a["CmUsd"], a["CmEstimated"], a["CmGroup"], a["CmPriceDate"]), (360.0, True, "2+8", "2026-12-21"))
        self.assertEqual((b["CmUsd"], b["CmPriceDate"]), (160.0, "2026-12-19"))
        self.assertEqual((c["CmUsd"], c["CmNewStyle"]), (None, True))
        s = d["summary"]
        self.assertEqual((s["CmActual"], s["CmStatus"], s["CmPriceDate"]), (520.0, "estimate", "2026-12-21"))

    def test_no_prior_price_keeps_empty_status(self):
        with patch.object(cm_revenue, "cm_daily",
                          return_value={"total_cm_usd": None, "latest_date": "2026-12-20", "rows": []}), \
             patch.object(cm_revenue, "prior_prices", return_value=[]):
            self.assertEqual(cm_revenue.attach(self.data(), DAY)["summary"]["CmStatus"], "empty")

    def test_prior_prices_unit_price(self):
        rows = [{"D": "2026-12-21", "Tokens": "2,8", "MaHangRutGon": "363372", "Cm": 1152.64, "Sl": 320}]
        cm_revenue._price_cache.clear()
        with patch.object(cm_revenue.db, "query", return_value=rows) as q:
            p = cm_revenue.prior_prices(DAY)
        cm_revenue._price_cache.clear()
        self.assertEqual((p[0]["tokens"], p[0]["style"], round(p[0]["price"], 3)), (["2", "8"], "363372", 3.602))
        self.assertIn("ShtDate < ?", q.call_args[0][0])

    def test_not_configured_skips_network(self):
        cm_revenue._cache.clear()
        with patch.dict("os.environ", {"B8_COMPARE_API_URL": "", "B8_COMPARE_API_KEY": ""}), \
             patch.object(cm_revenue, "stored", return_value=None), \
             patch.object(cm_revenue.urllib.request, "urlopen", side_effect=AssertionError("network")):
            self.assertIsNone(cm_revenue.cm_daily(DAY))
        cm_revenue._cache.clear()


API_DAY = {"date": "2026-12-21", "latest_date": "2026-12-21", "total_cm_usd": 1487.65, "rows": [
    {"to": "2/2,8/2", "tokens": ["2", "8"], "ma_hang": "TMBDES-363372", "ma_hang_rut_gon": "363372",
     "cm_usd": 1152.64, "san_luong": 320.0},
    {"to": "6/2", "tokens": ["6"], "ma_hang": "TMBDES-339716", "ma_hang_rut_gon": "339716",
     "cm_usd": 335.01, "san_luong": 102.0},
]}


class CmStoreSyncTests(unittest.TestCase):
    def setUp(self):
        cm_revenue._cache.clear()
        self.addCleanup(cm_revenue._cache.clear)

    def test_save_replaces_day_in_one_transaction(self):
        calls = []
        with patch.object(cm_revenue.db, "execute", side_effect=lambda sql, params=None: calls.append((sql, params)) or 1), \
             patch.object(cm_revenue.db, "query", side_effect=AssertionError("write via db.query")):
            self.assertEqual(cm_revenue.save(API_DAY), 2)
            self.assertEqual(cm_revenue.save({"date": "2026-12-22", "rows": []}), 0)   # ngày trống: giữ nguyên
        sql, params = calls[0]
        self.assertEqual(len(calls), 1)
        self.assertIn("BEGIN TRAN", sql)
        self.assertIn("DELETE FROM app.tDailyCmRevenue WHERE ShtDate = ?", sql)
        self.assertEqual(sql.count("(?, ?, ?, ?, ?, ?, ?)"), 2)
        self.assertEqual(params[:8], ["2026-12-21", "2026-12-21", "2/2,8/2", "2,8", "TMBDES-363372", "363372", 1152.64, 320.0])

    def test_stored_maps_rows(self):
        rows = [{"ToRaw": "2/2,8/2", "Tokens": "2,8", "MaHang": "TMBDES-363372", "MaHangRutGon": "363372",
                 "CmUsd": 1152.64, "SanLuong": 320, "Latest": "2026-12-21"}]
        with patch.object(cm_revenue.db, "query", return_value=rows):
            d = cm_revenue.stored(DAY)
        self.assertEqual(d["rows"][0]["tokens"], ["2", "8"])
        self.assertEqual((d["total_cm_usd"], d["latest_date"], d["source"]), (1152.64, "2026-12-21", "db"))
        with patch.object(cm_revenue.db, "query", side_effect=Exception("Invalid object name")):
            self.assertIsNone(cm_revenue.stored(DAY))

    def test_cm_daily_prefers_db_then_live_and_saves(self):
        with patch.object(cm_revenue, "stored", return_value={"rows": [], "source": "db"}), \
             patch.object(cm_revenue, "_fetch", side_effect=AssertionError("no network")):
            self.assertEqual(cm_revenue.cm_daily(DAY)["source"], "db")
        with patch.object(cm_revenue, "stored", return_value=None), \
             patch.object(cm_revenue, "_fetch", return_value=API_DAY) as f, \
             patch.object(cm_revenue, "save", return_value=2) as sv:
            self.assertEqual(cm_revenue.cm_daily(DAY)["total_cm_usd"], 1487.65)
            cm_revenue.cm_daily(DAY)                       # lần 2: cache, không gọi lại
        f.assert_called_once_with(DAY)
        sv.assert_called_once_with(API_DAY)

    def test_sync_now_latest_plus_lookback(self):
        fetched = []

        def fake_fetch(d, raise_errors=False):
            fetched.append(d)
            if d is None:
                return API_DAY
            return {"date": d.isoformat(), "rows": [API_DAY["rows"][0]] if d == dt.date(2026, 12, 20) else []}
        with patch.object(cm_revenue, "_fetch", side_effect=fake_fetch), \
             patch.object(cm_revenue, "save", side_effect=lambda p: len(p["rows"])), \
             patch.object(cm_revenue, "SYNC_LOOKBACK_DAYS", 2):
            res = cm_revenue.sync_now()
        self.assertEqual(fetched, [None, dt.date(2026, 12, 20), dt.date(2026, 12, 19)])
        self.assertEqual(res, {"status": "ok", "latest_date": "2026-12-21",
                               "saved": {"2026-12-21": 2, "2026-12-20": 1}})


if __name__ == "__main__":
    unittest.main()
