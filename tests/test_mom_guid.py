"""Lọc scan theo MOM_guid (migration 026): MO bị đổi tên nhầm trên MES.

Ca thực tế: Tổ 1 may PL-26-351265-SS27-009, MES đổi tên MO thành PL-26-363298-SS27-001.
App có kế hoạch khác tên PL-26-363298-SS27-001 (Tổ 3) = kế hoạch tách của ...-006.
"""
import unittest
from datetime import date
from unittest.mock import patch

from app import admin, mes_scope, tv

D = date
G009 = "C77FF239-54D4-491D-8450-691047D36D7F"
G006 = "11111111-2222-3333-4444-555555555555"
OLD, NEW = "PL-26-351265-SS27-009", "PL-26-363298-SS27-001"


def windows():
    return [
        {"MONo": OLD, "MesMONo": OLD, "MesKey": G009, "DataFromDate": None, "DataToDate": None},
        {"MONo": "PL-26-351265-SS27-006", "MesMONo": "PL-26-351265-SS27-006", "MesKey": G006,
         "DataFromDate": None, "DataToDate": D(2026, 11, 30)},
        {"MONo": NEW, "MesMONo": "PL-26-351265-SS27-006", "MesKey": G006,
         "DataFromDate": D(2026, 12, 1), "DataToDate": None},
    ]


class GuidModeTests(unittest.TestCase):
    def setUp(self):
        mes_scope.clear_cache()
        self.addCleanup(mes_scope.clear_cache)

    def test_mo_clause(self):
        self.assertEqual(mes_scope.MesScope(OLD, mom_guid=G009).mo_clause(), ("rw.MOM_guid = ?", [G009]))
        self.assertEqual(mes_scope.MesScope(OLD).mo_clause("f"), ("f.MONo = ?", [OLD]))

    def test_scope_uses_pinned_guid(self):
        row = {"MesMONo": OLD, "DataFromDate": None, "DataToDate": None, "MesMOMGuid": G009.lower()}
        with patch.object(mes_scope, "guid_mode", return_value=True), \
                patch.object(mes_scope, "route_of") as route, \
                patch.object(mes_scope.db, "query",
                             side_effect=lambda sql, p=None: [] if "tPlanSplitOverlap" in sql else [row]):
            sc = mes_scope.scope(OLD)
        self.assertEqual((sc.mono, sc.mom_guid, sc.key), (OLD, G009, G009))
        route.assert_not_called()

    def test_scope_fills_null_guid_from_route_of(self):
        row = {"MesMONo": OLD, "DataFromDate": None, "DataToDate": None, "MesMOMGuid": None}
        with patch.object(mes_scope, "guid_mode", return_value=True), \
                patch.object(mes_scope, "route_of", return_value=(G009, "R")) as route, \
                patch.object(mes_scope, "_persist_guid") as persist, \
                patch.object(mes_scope.db, "query",
                             side_effect=lambda sql, p=None: [] if "tPlanSplitOverlap" in sql else [row]):
            sc = mes_scope.scope(OLD)
        route.assert_called_once_with(OLD)
        persist.assert_called_once_with(OLD, G009)
        self.assertEqual(sc.mom_guid, G009)

    def test_without_migration_falls_back_to_name(self):
        row = {"MesMONo": OLD, "DataFromDate": None, "DataToDate": None}
        calls = []

        def q(sql, p=None):
            calls.append(sql)
            if "COL_LENGTH" in sql:
                return [{"L": None}]
            return [] if "tPlanSplitOverlap" in sql else [row]
        with patch.object(mes_scope.db, "query", side_effect=q), patch("builtins.print"):
            sc = mes_scope.scope(OLD)
            self.assertEqual(mes_scope.scan_key_col("rw"), "rw.MONo")
        self.assertIsNone(sc.mom_guid)
        self.assertEqual(sc.mo_clause(), ("rw.MONo = ?", [OLD]))
        self.assertFalse(any("pm.MesMOMGuid" in s for s in calls))   # không đọc cột chưa có


class RenamedMoQueriesTests(unittest.TestCase):
    SC = mes_scope.MesScope(OLD, mom_guid=G009)

    def test_output_kcs_filters_by_guid(self):
        with patch.object(mes_scope, "scope", return_value=self.SC), \
                patch.object(tv.db, "query", return_value=[]) as q:
            tv._output_kcs(OLD, D(2026, 12, 4), D(2026, 12, 7), ("104", None))
        sql, params = q.call_args.args
        self.assertIn("rw.MOM_guid = ?", sql)
        self.assertNotIn("rw.MONo", sql)
        self.assertEqual(params[0], G009)

    def test_cluster_scan_and_route_by_guid(self):
        steps = [{"SeqNo": "104", "HeadOdr": 104, "IsCombine": 0}]
        with patch.object(mes_scope, "scope", return_value=self.SC), \
                patch.object(mes_scope, "route_of_mom", return_value="ROUTE") as rom, \
                patch.object(tv.db, "query",
                             side_effect=lambda s, p=None: steps if "tRouteDS" in s else []) as q:
            tv._scan_count_for_cluster(OLD, 104, D(2026, 12, 4), D(2026, 12, 4))
        rom.assert_called_once_with(G009)
        (_r_sql, r_params), (sql, params) = (c.args for c in q.call_args_list)
        self.assertEqual(r_params, ("ROUTE",))
        self.assertIn("rw.MOM_guid = ?", sql)
        self.assertEqual(params[0], G009)

    def test_trap_new_name_scans_go_to_009_not_to_to3_plan(self):
        """Scan mang tên mới (guid 009) về 009; kế hoạch Tổ 3 trùng tên chỉ nhận guid của 006."""
        w = windows()
        self.assertEqual(mes_scope.split_qty(w, {}, G009, D(2026, 12, 5), 345), [(OLD, 345)])
        self.assertEqual(mes_scope.split_qty(w, {}, G006, D(2026, 12, 5), 50), [(NEW, 50)])
        self.assertEqual(mes_scope.split_qty(w, {}, G006, D(2026, 11, 30), 40),
                         [("PL-26-351265-SS27-006", 40)])

    def test_qlcl_sync_groups_by_guid(self):
        mes_rows = [{"MONo": G009.lower(), "work_date": "2026-12-04", "Qty": 345},
                    {"MONo": G006, "work_date": "2026-12-04", "Qty": 50}]
        with patch.object(mes_scope, "plan_windows", return_value=windows()), \
                patch.object(mes_scope, "overlap_index", return_value={}), \
                patch.object(mes_scope, "guid_mode", return_value=True), \
                patch.object(admin, "_query_mes_output", return_value=mes_rows) as q:
            out = admin._mes_output_by_plan()
        self.assertEqual(q.call_args.args[0], sorted([G009, G006]))
        self.assertEqual(out, {(OLD, "2026-12-04"): 345, (NEW, "2026-12-04"): 50})

    def test_query_mes_output_joins_on_guid(self):
        with patch.object(mes_scope, "guid_mode", return_value=True), \
                patch.object(admin.db, "query", return_value=[]) as q:
            admin._query_mes_output([G009])
        sql = q.call_args.args[0]
        self.assertIn("rw.MOM_guid = m.MONo", sql)
        self.assertIn("rw0.MOM_guid = m.MONo", sql)


if __name__ == "__main__":
    unittest.main()
