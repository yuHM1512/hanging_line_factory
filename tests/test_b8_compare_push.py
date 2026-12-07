"""Đẩy sản lượng ngày × MONo sang module đối chiếu Bravo8 (general-dept)."""
import unittest
from datetime import date
from unittest.mock import patch

from app import b8_compare_push as push


PLANS = [{"MONo": "#352847", "StyleNo": "352847", "LineNoOut": 3, "MesMONo": "#352847",
          "DataFromDate": None, "DataToDate": None},
         {"MONo": "#382621", "StyleNo": "382621", "LineNoOut": 1, "MesMONo": "#382621",
          "DataFromDate": None, "DataToDate": None}]


def fake_query(sql, params=None, **kw):
    if "tPlanSplitOverlap" in sql:
        return []
    if "tPlanMaster" in sql:
        return [dict(p) for p in PLANS]
    if "COL_LENGTH" in sql:
        return [{"L": None}]                       # chưa migration 026: khoá MSD = MONo
    # tRecentWork: MONo mẹ + MONo con (#352847-6 không có trong tPlanMaster -> bỏ)
    return [{"MesKey": "#352847", "ShtDate": date(2026, 8, 10)},
            {"MesKey": "#352847", "ShtDate": date(2026, 8, 11)},
            {"MesKey": "#352847-6", "ShtDate": date(2026, 8, 10)},
            {"MesKey": "#382621", "ShtDate": date(2026, 8, 10)}]


def fake_kcs(mono, d_from, d_to, qc_filter):
    table = {("#352847", 10): 168, ("#352847", 11): 0, ("#382621", 10): 617}
    q = table.get((mono, d_from.day), 0)
    return {"Qty": q, "Def": 0}


class B8ComparePushTests(unittest.TestCase):
    @patch.object(push, "_isoutput_qty", return_value=0)
    @patch.object(push.tv, "_output_kcs", side_effect=fake_kcs)
    @patch.object(push.tv, "_tv1_qc_filter", return_value=(10, None))
    @patch.object(push.db, "query", side_effect=fake_query)
    def test_collect_rows_parent_monos_only_and_skips_zero(self, *_):
        rows = push.collect_rows(date(2026, 8, 10), date(2026, 8, 11))
        self.assertEqual(
            sorted((r["mono"], r["ngay_sx"], r["qty"], r["line_no"], r["style_no"]) for r in rows),
            [("#352847", "2026-08-10", 168, 3, "352847"), ("#382621", "2026-08-10", 617, 1, "382621")],
        )

    @patch.object(push, "_isoutput_qty", return_value=0)
    @patch.object(push.tv, "_output_kcs", return_value={"Qty": 5, "Def": 0})
    @patch.object(push.tv, "_tv1_qc_filter", return_value=(10, None))
    def test_split_plan_takes_source_mono_days_from_split_date(self, *_):
        # #352847 tách sang #NEW-3 từ 11/08: scan ngày 11 của MONo MSD #352847 thuộc #NEW-3.
        split = [dict(PLANS[0], DataToDate=date(2026, 8, 10)),
                 {"MONo": "#NEW-3", "StyleNo": "NEW", "LineNoOut": 3, "MesMONo": "#352847",
                  "DataFromDate": date(2026, 8, 11), "DataToDate": None}]

        def query(sql, params=None, **kw):
            if "tPlanMaster" in sql and "tPlanSplitOverlap" not in sql:
                return [dict(p) for p in split]
            return fake_query(sql, params)

        with patch.object(push.db, "query", side_effect=query):
            rows = push.collect_rows(date(2026, 8, 10), date(2026, 8, 11))
        self.assertEqual(sorted((r["mono"], r["ngay_sx"], r["style_no"]) for r in rows),
                         [("#352847", "2026-08-10", "352847"), ("#NEW-3", "2026-08-11", "NEW")])

    @patch.object(push.tv, "_output_kcs", return_value={"Qty": 0, "Def": 0})
    @patch.object(push.tv, "_tv1_qc_filter", return_value=("103", None))
    @patch.object(push.db, "query", side_effect=fake_query)
    def test_falls_back_to_isoutput_when_tv1_is_zero(self, *_):
        # vd XN3 PL-26-307236-SS27-01: cụm 6 ra 0 cả tháng, IsOutput 634-780/ngày
        with patch.object(push, "_isoutput_qty", side_effect=lambda m, d: 634 if m == "#382621" else 0):
            rows = push.collect_rows(date(2026, 8, 10), date(2026, 8, 11))
        self.assertEqual([(r["mono"], r["qty"]) for r in rows], [("#382621", 634)])

    @patch.object(push, "_isoutput_qty", return_value=55)
    @patch.object(push.tv, "_tv1_qc_filter", return_value=(None, None))
    @patch.object(push.db, "query", side_effect=fake_query)
    def test_no_qc_step_still_uses_isoutput(self, *_):
        rows = push.collect_rows(date(2026, 8, 10), date(2026, 8, 10))
        # fake_query trả 3 cặp (MONo mẹ, ngày) -> cả 3 dùng IsOutput
        self.assertEqual(sorted(r["qty"] for r in rows), [55, 55, 55])

    def test_push_range_chunks_by_week_and_sends_unit(self):
        sent = []
        with patch.object(push, "collect_rows", return_value=[]), \
             patch.object(push, "_post", side_effect=lambda p: sent.append(p) or {"status": "ok"}), \
             patch.object(push, "APP_UNIT", "XN2"):
            result = push.push_range(date(2026, 11, 1), date(2026, 11, 20))
        self.assertEqual(result["status"], "ok")
        self.assertEqual([(p["date_from"], p["date_to"]) for p in sent],
                         [("2026-11-01", "2026-11-07"), ("2026-11-08", "2026-11-14"), ("2026-11-15", "2026-11-20")])
        self.assertTrue(all(p["don_vi"] == "XN2" for p in sent))

    def test_push_range_reports_partial_failure(self):
        calls = {"n": 0}

        def flaky(p):
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("timeout")
            return {}

        with patch.object(push, "collect_rows", return_value=[]), patch.object(push, "_post", side_effect=flaky):
            result = push.push_range(date(2026, 11, 1), date(2026, 11, 10))
        self.assertEqual(result["status"], "partial")
        self.assertEqual(len(result["errors"]), 1)

    def test_post_sends_browser_user_agent_and_key(self):
        captured = {}

        class Resp:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return b'{"status": "ok"}'

        def fake_urlopen(req, timeout=None):
            captured["req"] = req
            return Resp()

        with patch.object(push, "API_URL", "https://tonghop.example"), patch.object(push, "API_KEY", "k"),              patch.object(push.urllib.request, "urlopen", side_effect=fake_urlopen):
            push._post({"don_vi": "XN2"})
        req = captured["req"]
        self.assertEqual(req.full_url, "https://tonghop.example/api/hanging-output/push")
        self.assertIn("Mozilla/5.0", req.get_header("User-agent"))
        self.assertEqual(req.get_header("X-api-key"), "k")


if __name__ == "__main__":
    unittest.main()
