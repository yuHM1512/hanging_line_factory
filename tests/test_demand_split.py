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
        with patch.object(mes_scope.db, "query", return_value=[row]):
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
        sql, params = q.call_args.args
        self.assertIn("rw.ShtDate >= ?", sql)
        self.assertEqual(params, ("104", "#352847", D(2026, 8, 14), D(2026, 8, 1)))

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


if __name__ == "__main__":
    unittest.main()
