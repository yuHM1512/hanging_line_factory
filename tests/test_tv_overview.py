"""TV tổng: gom số TV-1 của mọi kế hoạch trong ngày thành 1 bảng + KPI xưởng."""
import datetime as dt
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import tv, tv_overview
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
    return TV1[mono]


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
        self.assertEqual(r["Workers"], 27)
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
        self.assertEqual(s["Workers"], 27 + 42 + 47)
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
            return TV1[mono]
        with patch.object(tv_overview, "quality_issues", return_value={}), \
             patch.object(tv, "api_tv_plans", return_value=PLANS), \
             patch.object(tv, "_cached_response", side_effect=boom), \
             patch.object(tv, "api_tv1_qc", return_value={}):
            d = tv_overview.build(DAY)
        err = next(r for r in d["rows"] if r["MONo"] == "flat:PL-1")
        self.assertEqual(err["Error"], "sheet down")
        self.assertEqual(d["summary"]["Workers"], 27 + 47)


class OverviewApiTests(unittest.TestCase):
    def test_page_and_api(self):
        client = TestClient(app)
        self.assertEqual(client.get("/tv/overview?date=2026-12-21").status_code, 200)
        with patch.object(tv_overview, "build", return_value={"rows": [], "summary": {}, "kpi": {}}) as b:
            res = client.get("/tv/api/overview?date=2026-12-21")
        self.assertEqual(res.status_code, 200)
        b.assert_called_once_with(DAY)
        self.assertEqual(client.get("/tv/api/overview").status_code, 422)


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


if __name__ == "__main__":
    unittest.main()
