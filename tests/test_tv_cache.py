"""Tăng tốc TV: 1 query scan cho cả route, cache ngày đã qua, cache response + single-flight."""
import datetime as dt
import threading
import time
import unittest
from unittest.mock import patch

from app import mes_scope, tv

D = dt.date
SC = mes_scope.MesScope("MO-1")


class FakeDate(dt.date):
    @classmethod
    def today(cls):
        return D(2026, 12, 7)


class SeqDailyCacheTests(unittest.TestCase):
    def setUp(self):
        tv.clear_scan_caches()
        p = patch.object(tv, "date", FakeDate)
        p.start()
        self.addCleanup(p.stop)

    def test_past_days_cached_today_always_queried(self):
        calls = []

        def q(sql, params=None):
            calls.append(list(params))
            lo, hi = params[1], params[2]
            rows = [{"SeqNo": "104 ", "ShtDate": D(2026, 12, 4), "Qty": 10},
                    {"SeqNo": "104", "ShtDate": D(2026, 12, 7), "Qty": 3}]
            return [r for r in rows if lo <= r["ShtDate"] <= hi]
        with patch.object(tv.db, "query", side_effect=q):
            a = tv._seq_daily(SC, D(2026, 11, 13), D(2026, 12, 7))
            b = tv._seq_daily(SC, D(2026, 11, 13), D(2026, 12, 7))
        self.assertEqual(a, {("104", D(2026, 12, 4)): 10, ("104", D(2026, 12, 7)): 3})
        self.assertEqual(a, b)
        # lần 1: quá khứ [13/11, 06/12] + hôm nay; lần 2: chỉ hôm nay
        self.assertEqual([c[1:3] for c in calls], [[D(2026, 11, 13), D(2026, 12, 6)],
                                                   [D(2026, 12, 7), D(2026, 12, 7)],
                                                   [D(2026, 12, 7), D(2026, 12, 7)]])

    def test_past_date_fully_cached(self):
        with patch.object(tv.db, "query", return_value=[]) as q:
            tv._seq_daily(SC, D(2026, 11, 13), D(2026, 11, 26))
            tv._seq_daily(SC, D(2026, 11, 13), D(2026, 11, 26))
        self.assertEqual(q.call_count, 1)

    def test_clear_cache_hook(self):
        with patch.object(tv.db, "query", return_value=[]) as q:
            tv._seq_daily(SC, D(2026, 11, 13), D(2026, 11, 26))
            mes_scope.clear_cache()
            tv._seq_daily(SC, D(2026, 11, 13), D(2026, 11, 26))
        self.assertEqual(q.call_count, 2)


class ClusterCountTests(unittest.TestCase):
    def test_min_over_seqs_with_scans_and_alloc(self):
        daily = {("A", D(2026, 8, 1)): 200, ("A", D(2026, 8, 2)): 50,
                 ("B", D(2026, 8, 1)): 180, ("C", D(2026, 7, 1)): 5}
        self.assertEqual(tv._cluster_count(daily, {"A", "B", "X"}, SC, D(2026, 8, 1), D(2026, 8, 2)), 180)
        self.assertEqual(tv._cluster_count(daily, {"A"}, SC, D(2026, 8, 2), D(2026, 8, 2)), 50)
        self.assertEqual(tv._cluster_count(daily, {"X"}, SC, None, D(2026, 8, 2)), 0)
        # kế hoạch cũ A ngày giao nhau 01/08: chỉ nhận ALL − 30 ở cụm ra sản lượng
        old = mes_scope.MesScope("MO-1", None, D(2026, 7, 31), ((D(2026, 8, 1), 30, False),))
        self.assertEqual(tv._cluster_count(daily, {"A"}, old, None, D(2026, 8, 2), alloc=True), 170)
        self.assertEqual(tv._cluster_count(daily, {"A"}, old, None, D(2026, 8, 2)), 0)


class ResponseCacheTests(unittest.TestCase):
    def setUp(self):
        tv.clear_response_cache()

    def test_single_flight_and_copy(self):
        n = {"calls": 0}

        def compute():
            n["calls"] += 1
            time.sleep(0.2)
            return {"clusters": [1, 2]}
        out = []
        threads = [threading.Thread(target=lambda: out.append(
            tv._cached_response("tv2", "MO-1", D(2026, 12, 7), compute))) for _ in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(n["calls"], 1)
        self.assertEqual(out, [{"clusters": [1, 2]}] * 5)
        out[0]["clusters"].append(3)                     # không làm hỏng bản cache
        self.assertEqual(tv._cached_response("tv2", "MO-1", D(2026, 12, 7), compute),
                         {"clusters": [1, 2]})

    def test_errors_not_cached(self):
        def boom():
            raise RuntimeError("db down")
        with self.assertRaises(RuntimeError):
            tv._cached_response("tv1", "MO-1", D(2026, 12, 7), boom)
        self.assertEqual(tv._cached_response("tv1", "MO-1", D(2026, 12, 7), lambda: {"ok": 1}), {"ok": 1})


if __name__ == "__main__":
    unittest.main()
