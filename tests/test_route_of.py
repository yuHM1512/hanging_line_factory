"""Tra route MES theo RouteM_guid: MO bị đổi tên trên MES (tMOM.MONo đổi, scan giữ tên cũ)."""
import unittest
from datetime import date
from unittest.mock import patch

from app import admin, entry, mes_scope, tv

ROUTE = "1C0DAF9B-106E-4968-B685-966B1DE86DB1"
MOM = "C77FF239-54D4-491D-8450-691047D36D7F"


def fake_db(by_name, scanned):
    calls = []

    def q(sql, params=None):
        calls.append(sql)
        if "tRecentWork" in sql:
            return scanned
        return by_name
    return q, calls


class RouteOfTests(unittest.TestCase):
    def setUp(self):
        mes_scope.clear_cache()
        self.addCleanup(mes_scope.clear_cache)

    def test_normal_mo_uses_tmom_only(self):
        q, calls = fake_db([{"MOM_guid": MOM, "RouteM_guid": ROUTE}], [])
        with patch.object(mes_scope.db, "query", side_effect=q):
            self.assertEqual(mes_scope.route_of("PL-26-363298-SS27-001"), (MOM, ROUTE))
            mes_scope.route_of("PL-26-363298-SS27-001")       # cache
        self.assertEqual(len(calls), 1)                           # không đụng tRecentWork

    def test_renamed_mo_falls_back_to_latest_scan(self):
        q, calls = fake_db([], [{"MOM_guid": MOM, "RouteM_guid": ROUTE}])
        with patch.object(mes_scope.db, "query", side_effect=q):
            self.assertEqual(mes_scope.route_of("PL-26-351265-SS27-009"), (MOM, ROUTE))
        self.assertIn("ORDER BY rw.ShtDate DESC", calls[1])      # đi theo clustered index

    def test_multi_route_prefers_scanned_route(self):
        by_name = [{"MOM_guid": MOM, "RouteM_guid": "NEWER-NO-SCAN"},
                   {"MOM_guid": MOM, "RouteM_guid": ROUTE}]
        q, _ = fake_db(by_name, [{"MOM_guid": MOM, "RouteM_guid": ROUTE}])
        with patch.object(mes_scope.db, "query", side_effect=q), patch("builtins.print"):
            self.assertEqual(mes_scope.route_of("#352847-15"), (MOM, ROUTE))
        mes_scope.clear_cache()
        q, _ = fake_db(by_name, [])                               # chưa treo: route tạo sau cùng
        with patch.object(mes_scope.db, "query", side_effect=q), patch("builtins.print"):
            self.assertEqual(mes_scope.route_of("#352847-15"), (MOM, "NEWER-NO-SCAN"))

    def test_unknown_mono(self):
        q, _ = fake_db([], [])
        with patch.object(mes_scope.db, "query", side_effect=q):
            self.assertEqual(mes_scope.route_of("#none"), (None, None))
        self.assertEqual(mes_scope.route_of("  "), (None, None))


class RouteQueriesTests(unittest.TestCase):
    """Query route không còn JOIN tMOM theo tên; scan vẫn lọc rw.MONo = MONo MSD."""

    def setUp(self):
        tv._CLUSTER6_QC_CACHE.clear()

    def test_scan_count_uses_route_guid_and_scan_mono(self):
        sc = mes_scope.MesScope("PL-26-351265-SS27-009")
        steps = [{"SeqNo": "104", "HeadOdr": 104, "IsCombine": 0}]
        with patch.object(mes_scope, "scope", return_value=sc), \
                patch.object(mes_scope, "route_of", return_value=(MOM, ROUTE)), \
                patch.object(tv.db, "query",
                             side_effect=lambda s, p=None: steps if "tRouteDS" in s else []) as q:
            tv._scan_count_for_cluster("PL-26-351265-SS27-009", 104, date(2026, 12, 1), date(2026, 12, 1))
        (route_sql, route_params), (scan_sql, scan_params) = (c.args for c in q.call_args_list)
        self.assertNotIn("tMOM", route_sql)
        self.assertEqual(route_params, (ROUTE,))
        self.assertIn("rw.MONo = ?", scan_sql)
        self.assertEqual(scan_params[0], "PL-26-351265-SS27-009")

    def test_cluster_groups_and_stations(self):
        with patch.object(admin, "_resolve_canonical_mono", return_value="PL-26-351265-SS27-009"), \
                patch.object(mes_scope, "route_of", return_value=(MOM, ROUTE)), \
                patch.object(admin.db, "query", return_value=[]) as q:
            admin.api_cluster_groups("NCM-1")
        sql, params = q.call_args_list[0].args
        self.assertNotIn("tMOM", sql)
        self.assertEqual(params, (ROUTE,))
        with patch.object(mes_scope, "route_guid", return_value=ROUTE), \
                patch.object(entry.db, "query", return_value=[{"RouteStepOdr": 1}]) as q:
            entry.api_stations("PL-26-351265-SS27-009", {})
        self.assertEqual(q.call_args.args[1], (ROUTE,))


if __name__ == "__main__":
    unittest.main()
