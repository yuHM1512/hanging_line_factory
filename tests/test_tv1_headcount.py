"""TV-1: LĐ thực tế theo kế hoạch × ngày, OWE tính theo số đã nhập."""
import datetime as dt
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import tv
from app.main import app

GUID = "11111111-1111-1111-1111-111111111111"
PLAN = {"PlanMaster_guid": GUID}


class OweFormulaTests(unittest.TestCase):
    def test_owe_formula(self):
        # 30 CN × 492 phút, 500 SP đạt, SAM 20 -> 20×500/(492×30) = 67,8%
        self.assertEqual(tv._owe_pct(20, 500, 492, 30), 67.8)
        # Vắng 3 người: OWE tăng theo số CN thực tế
        self.assertEqual(tv._owe_pct(20, 500, 492, 27), 75.3)

    def test_missing_inputs_give_zero(self):
        for args in [(0, 500, 492, 30), (20, 0, 492, 30), (20, 500, 0, 30), (20, 500, 492, 0)]:
            self.assertEqual(tv._owe_pct(*args), 0.0)

    def test_headcount_lookup(self):
        with patch.object(tv.db, "query", return_value=[{"Headcount": 27}]):
            self.assertEqual(tv._plan_headcount_actual(GUID, dt.date(2026, 12, 21)), 27)
        with patch.object(tv.db, "query", return_value=[]):
            self.assertIsNone(tv._plan_headcount_actual(GUID, dt.date(2026, 12, 21)))

    def test_headcount_lookup_without_migration_keeps_old_behaviour(self):
        with patch.object(tv.db, "query", side_effect=Exception("Invalid object name")):
            self.assertIsNone(tv._plan_headcount_actual(GUID, dt.date(2026, 12, 21)))


class HeadcountApiTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        self.calls = []
        p1 = patch.object(tv, "_resolve_plan_full", return_value=PLAN)
        # Lệnh ghi phải đi qua db.execute: db.query fetchall() lỗi "Previous SQL was not a query".
        p2 = patch.object(tv.db, "execute", side_effect=lambda sql, params=None: self.calls.append((sql, params)) or 1)
        p3 = patch.object(tv.auth, "get_session_user", return_value=None)
        p4 = patch.object(tv.db, "query", side_effect=AssertionError("write via db.query"))
        for p in (p1, p2, p3, p4):
            p.start()
            self.addCleanup(p.stop)

    def put(self, **body):
        base = {"mono": "376556-5", "date": "2026-12-21"}
        return self.client.put("/tv/api/tv1/headcount", json={**base, **body})

    def test_save_upserts_for_plan_and_day(self):
        r = self.put(headcount=27)
        self.assertEqual(r.status_code, 200)
        sql, params = self.calls[-1]
        self.assertIn("UPDATE app.tPlanDailyHeadcount", sql)
        self.assertIn("INSERT INTO app.tPlanDailyHeadcount", sql)
        self.assertEqual(params[:5], (27, "376556-5", "tv", GUID, dt.date(2026, 12, 21)))

    def test_null_deletes_back_to_plan_headcount(self):
        r = self.put(headcount=None)
        self.assertEqual(r.status_code, 200)
        sql, params = self.calls[-1]
        self.assertIn("DELETE FROM app.tPlanDailyHeadcount", sql)
        self.assertEqual(params, (GUID, dt.date(2026, 12, 21)))

    def test_rejects_invalid_numbers(self):
        for bad in (0, -3, 501):
            self.assertEqual(self.put(headcount=bad).status_code, 422)
        self.assertEqual(self.calls, [])

    def test_flat_line_rejected(self):
        r = self.put(mono="flat:ABC", headcount=20)
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.calls, [])


class HourlyActionApiTests(unittest.TestCase):
    """Nguyên nhân / HĐKP nhập từ TV-1 -> cùng hàm lưu với /entry."""

    def setUp(self):
        self.client = TestClient(app)
        self.saved = []
        plan = {"PlanMaster_guid": GUID, "LineNoOut": 2}
        p1 = patch.object(tv, "_resolve_plan_full", return_value=plan)
        p2 = patch("app.entry.save_hourly_actions",
                   side_effect=lambda *a: self.saved.append(a))
        p3 = patch.object(tv.auth, "get_session_user", return_value={"UserID": "TT02"})
        for p in (p1, p2, p3):
            p.start()
            self.addCleanup(p.stop)

    def put(self, **body):
        base = {"mono": "376556-5", "date": "2026-12-21", "slot": 2}
        return self.client.put("/tv/api/tv1/hourly-action", json={**base, **body})

    def test_saves_slot_for_plan_with_user(self):
        r = self.put(root_cause="Thiếu BTP tra tay", cap_action="Điều 1 CN từ cụm 2")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.saved, [(GUID, 2, dt.date(2026, 12, 21),
                                       [(2, "Thiếu BTP tra tay", "Điều 1 CN từ cụm 2")], "TT02")])

    def test_rejects_bad_slot_and_flat_line(self):
        self.assertEqual(self.put(slot=6, root_cause="x").status_code, 422)
        self.assertEqual(self.put(mono="flat:ABC", root_cause="x").status_code, 400)
        self.assertEqual(self.saved, [])


class SaveHourlyActionsTests(unittest.TestCase):
    """Kiểm tra quy tắc chung trước khi chạm DB."""

    def test_cap_without_root_rejected(self):
        from fastapi import HTTPException
        from app.entry import save_hourly_actions
        with patch("app.entry.db.get_conn") as conn:
            with self.assertRaises(HTTPException) as e:
                save_hourly_actions(GUID, 2, dt.date(2026, 12, 21), [(1, "  ", "Làm gì đó")], "tv")
            self.assertEqual(e.exception.status_code, 422)
            conn.assert_not_called()

    def test_future_date_rejected(self):
        from fastapi import HTTPException
        from app.entry import save_hourly_actions
        with self.assertRaises(HTTPException):
            save_hourly_actions(GUID, 2, dt.date.today() + dt.timedelta(days=1), [(1, "a", "")], "tv")


if __name__ == "__main__":
    unittest.main()
