"""Tách nhu cầu mẹ: 1 MONo MSD → nhiều kế hoạch nối tiếp theo khoảng ngày (migration 024)."""
import unittest
from datetime import date
from unittest.mock import patch

from app import admin, mes_scope, tv

D = date


def windows():
    # #352847 (A) → #B-3 từ 01/08 → #C-3 từ 10/08; #999 là kế hoạch thường.
    return [
        {"MONo": "#352847", "MesMONo": "#352847", "DataFromDate": None, "DataToDate": D(2026, 7, 31)},
        {"MONo": "#B-3", "MesMONo": "#352847", "DataFromDate": D(2026, 8, 1), "DataToDate": D(2026, 8, 9)},
        {"MONo": "#C-3", "MesMONo": "#352847", "DataFromDate": D(2026, 8, 10), "DataToDate": None},
        {"MONo": "#999", "MesMONo": "#999", "DataFromDate": None, "DataToDate": None},
    ]


class MesScopeTests(unittest.TestCase):
    def setUp(self):
        mes_scope.clear_cache()
        self.addCleanup(mes_scope.clear_cache)

    def test_owner_by_date_across_chain(self):
        w = windows()
        self.assertEqual(mes_scope.owner_of(w, "#352847", D(2026, 7, 31)), "#352847")
        self.assertEqual(mes_scope.owner_of(w, "#352847", D(2026, 8, 1)), "#B-3")
        self.assertEqual(mes_scope.owner_of(w, "#352847", D(2026, 8, 9)), "#B-3")
        self.assertEqual(mes_scope.owner_of(w, "#352847", D(2026, 8, 10)), "#C-3")
        self.assertEqual(mes_scope.owner_of(w, "#999", D(2020, 1, 1)), "#999")
        self.assertIsNone(mes_scope.owner_of(w, "#unknown", D(2026, 8, 1)))

    def test_clause_and_covers(self):
        sc = mes_scope.MesScope("#352847", D(2026, 8, 1), D(2026, 8, 9))
        self.assertEqual(sc.clause(), (" AND rw.ShtDate >= ? AND rw.ShtDate <= ?", [D(2026, 8, 1), D(2026, 8, 9)]))
        self.assertTrue(sc.covers(D(2026, 8, 5)))
        self.assertFalse(sc.covers(D(2026, 7, 31)))
        self.assertEqual(mes_scope.MesScope("#999").clause(), ("", []))

    def test_scope_lookup_and_fallbacks(self):
        row = {"MesMONo": "#352847", "DataFromDate": D(2026, 8, 1), "DataToDate": None}
        with patch.object(mes_scope.db, "query",
                          side_effect=lambda sql, p=None: [] if "tPlanSplitOverlap" in sql else [row]):
            self.assertEqual(mes_scope.scope("#B-3"), mes_scope.MesScope("#352847", D(2026, 8, 1), None))
        with patch.object(mes_scope.db, "query", return_value=[]):
            self.assertEqual(mes_scope.scope("#candidate"), mes_scope.MesScope("#candidate"))
        mes_scope.clear_cache()
        with patch.object(mes_scope.db, "query", side_effect=RuntimeError("Invalid column name 'MesMONo'")), \
                patch("builtins.print"):
            self.assertEqual(mes_scope.scope("#B-3"), mes_scope.MesScope("#B-3"))


class SplitQueriesTests(unittest.TestCase):
    def test_kcs_bulk_reads_source_mono_within_window(self):
        sc = mes_scope.MesScope("#352847", D(2026, 8, 1), None)
        with patch.object(mes_scope, "scope", return_value=sc), \
                patch.object(tv.db, "query", return_value=[]) as q:
            tv._kcs_bulk("#B-3", D(2026, 8, 14), ("104", None))
        (past_sql, past_params), (sql, params) = (c.args for c in q.call_args_list)
        # ngày trước gom theo ngày (cache), ngày xem đọc theo giờ; cả hai giới hạn từ 01/08
        self.assertEqual(past_params, ("104", "#352847", D(2026, 8, 13), D(2026, 8, 1)))
        self.assertIn("rw.ShtDate >= ?", sql)
        self.assertEqual(params, ("104", "#352847", D(2026, 8, 14), D(2026, 8, 14), D(2026, 8, 1)))

    def test_output_by_plan_splits_one_source_mono(self):
        mes_rows = [{"MONo": "#352847", "work_date": "2026-07-31", "Qty": 10},
                    {"MONo": "#352847", "work_date": "2026-08-01", "Qty": 20},
                    {"MONo": "#352847", "work_date": "2026-08-12", "Qty": 30}]
        with patch.object(mes_scope, "plan_windows", return_value=windows()), \
                patch.object(admin, "_query_mes_output", return_value=mes_rows) as q:
            out = admin._mes_output_by_plan()
        self.assertEqual(q.call_args.args[0], ["#352847", "#999"])
        self.assertEqual(out, {("#352847", "2026-07-31"): 10, ("#B-3", "2026-08-01"): 20,
                               ("#C-3", "2026-08-12"): 30})

    def test_stale_synced_days_are_zeroed(self):
        merged = admin._with_stale_zeros({("#B-3", "2026-08-01"): 20},
                                         {("#352847", "2026-08-01"): 20, ("#352847", "2026-07-31"): 0})
        self.assertEqual(merged, {("#B-3", "2026-08-01"): 20, ("#352847", "2026-08-01"): 0})


class OverlapTests(unittest.TestCase):
    """Ngày giao nhau: B (#B-3) rải chuyền 01/08, giao nhau 01-02/08 với A (#352847)."""
    A = mes_scope.MesScope("#352847", None, D(2026, 7, 31),
                           ((D(2026, 8, 1), 30, False), (D(2026, 8, 2), 500, False)))
    B = mes_scope.MesScope("#352847", D(2026, 8, 1), None,
                           ((D(2026, 8, 1), 30, True), (D(2026, 8, 2), 500, True)))

    def test_alloc_new_gets_qty_old_gets_rest_total_preserved(self):
        for d, all_qty in ((D(2026, 8, 1), 200), (D(2026, 8, 2), 120)):
            self.assertEqual(self.A.alloc(d, all_qty) + self.B.alloc(d, all_qty), all_qty)
        self.assertEqual((self.B.alloc(D(2026, 8, 1), 200), self.A.alloc(D(2026, 8, 1), 200)), (30, 170))
        # ALL < SL nhập (đang trong ngày): B nhận hết, A = 0
        self.assertEqual((self.B.alloc(D(2026, 8, 2), 120), self.A.alloc(D(2026, 8, 2), 120)), (120, 0))
        self.assertEqual(self.A.alloc(D(2026, 7, 31), 99), 99)
        self.assertEqual(self.A.alloc(D(2026, 8, 3), 99), 0)
        self.assertEqual(self.B.alloc(D(2026, 8, 3), 99), 99)

    def test_qty_clause_adds_overlap_days_outside_window(self):
        sql, params = self.A.qty_clause()
        self.assertEqual(sql, " AND ((rw.ShtDate <= ?) OR rw.ShtDate IN (?,?))")
        self.assertEqual(params, [D(2026, 7, 31), D(2026, 8, 1), D(2026, 8, 2)])
        self.assertEqual(self.B.qty_clause(), self.B.clause())
        self.assertTrue(self.A.qty_covers(D(2026, 8, 2)))
        self.assertFalse(self.A.covers(D(2026, 8, 2)))

    def test_alloc_slots_scales_to_share(self):
        slots = {1: 50, 2: 50, 3: 100, 4: 0, 5: 0}
        b = self.B.alloc_slots(D(2026, 8, 1), slots)
        a = self.A.alloc_slots(D(2026, 8, 1), slots)
        self.assertEqual(sum(b.values()), 30)
        self.assertEqual(sum(a.values()), 170)
        self.assertEqual({k: a[k] + b[k] for k in slots}, slots)
        self.assertEqual(self.B.alloc_slots(D(2026, 8, 5), slots), slots)

    def test_split_qty_multi_plan(self):
        ov = {("#352847", D(2026, 8, 1)): ("#B-3", "#352847", 30)}
        self.assertEqual(mes_scope.split_qty(windows(), ov, "#352847", D(2026, 8, 1), 200),
                         [("#B-3", 30), ("#352847", 170)])
        self.assertEqual(mes_scope.split_qty(windows(), ov, "#352847", D(2026, 8, 5), 200), [("#B-3", 200)])

    def test_kcs_bulk_old_plan_gets_remainder_on_overlap_day(self):
        rows = [{"ShtDate": D(2026, 7, 31), "BeginTime": None, "Qty": 100, "DefQty": 2},
                {"ShtDate": D(2026, 8, 1), "BeginTime": None, "Qty": 200, "DefQty": 5}]
        with patch.object(mes_scope, "scope", return_value=self.A), \
                patch.object(tv.db, "query",
                             side_effect=lambda s, p=None: rows[:1] if "CAST(NULL" in s else rows[1:]) as q:
            out = tv._kcs_bulk("#352847", D(2026, 8, 1), ("104", None))
        self.assertIn("rw.ShtDate IN (?)", q.call_args.args[0].replace("?,?", "?"))
        self.assertEqual(out["cum"], {"Qty": 270, "Def": 2})
        self.assertEqual(out["today"]["Qty"], 170)
        self.assertEqual(out["last_day_output"], 100)

    def test_overlap_day_validation(self):
        days = [admin.OverlapDayIn(WorkDate=D(2026, 8, 2), QtyNew=1),
                admin.OverlapDayIn(WorkDate=D(2026, 8, 1), QtyNew=2)]
        self.assertEqual([d.work_date for d in admin._check_overlap_days(days, D(2026, 8, 1))],
                         [D(2026, 8, 1), D(2026, 8, 2)])
        for bad, end in (([days[0], days[0]], None), ([admin.OverlapDayIn(WorkDate=D(2026, 7, 31), QtyNew=0)], None),
                         (days, D(2026, 8, 1))):
            with self.assertRaises(admin.HTTPException):
                admin._check_overlap_days(bad, D(2026, 8, 1), end)


if __name__ == "__main__":
    unittest.main()
