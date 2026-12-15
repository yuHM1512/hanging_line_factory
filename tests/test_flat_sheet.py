import unittest

from app.flat_sheet import LOCK, SyncBusy, daily_totals, headcount, key, sync


class FlatSheetAggregationTests(unittest.TestCase):
    def report(self, child, team, slot, bp, direct=40, indirect=4):
        return {
            "child": child,
            "team": team,
            "slot": slot,
            "source_row": slot + 2,
            "direct": direct,
            "indirect": indirect,
            "quantities": [bp, bp, bp, bp, bp, bp],
        }

    def test_last_cumulative_value_per_child_is_summed_for_mother(self):
        reports = [
            self.report("child-a", "U2 - L6", 0, 60),
            self.report("child-a", "U2 - L6", 1, 120),
            self.report("child-b", "U2 - L6", 0, 15),
            self.report("child-b", "U2 - L6", 1, 30),
        ]
        self.assertEqual(daily_totals(reports), [150] * 6)

    def test_headcount_uses_first_milestone_once_per_team(self):
        reports = [
            self.report("child-a", "U2 - L6", 0, 60, 40, 4),
            self.report("child-a", "U2 - L6", 1, 120, 42, 4),
            self.report("child-b", "U2-L6", 0, 10, 99, 9),
        ]
        self.assertEqual(headcount(reports, 50), (40, 44))
        self.assertEqual(key("U2 - L6"), key("U2-L6"))

    def test_manual_sync_does_not_overlap_background_sync(self):
        LOCK.acquire()
        try:
            with self.assertRaises(SyncBusy):
                sync(wait=False)
        finally:
            LOCK.release()


if __name__ == "__main__":
    unittest.main()


class FlatDashboardMissingFirstDayTests(unittest.TestCase):
    def test_missing_ngay_rai_chuyen_falls_back_to_first_report_day(self):
        from unittest.mock import patch
        from app import flat_sheet
        report = {"day": "2026-11-13", "team": "XN1-V1-L3", "child": "PL-1", "slot": 0, "source_row": 2,
                  "direct": 46, "indirect": 4, "quantities": [100, 100, 98, 90, 90, 90],
                  "action": "", "quality": None}
        plan = dict(demand="PL-1", style="311160", team="XN1-V1-L3", quantity=1000, dmkt=6.6,
                    category="Mới", workers=46, first=None, customer="DECATHLON", pos=[],
                    names=[f"Trạm {i}" for i in range(1, 7)], reports=[report])
        state = dict(plans=[plan], warnings=[], synced_at=None, sync_error=None)
        with patch.object(flat_sheet, "snapshot", return_value=state), \
             patch.object(flat_sheet.db, "query", return_value=[]), \
             patch("app.admin.get_holidays", return_value=set()), \
             patch.object(flat_sheet.flat_quality, "summarize", return_value={"status": "empty"}):
            d = flat_sheet.dashboard_api("PL-1", "2026-11-13")
        self.assertEqual(d["plan"]["first"], "2026-11-13")
        self.assertEqual(d["daily"][5], 90)
        self.assertTrue(any("Ngày rải chuyền" in w for w in d["warnings"]))
        self.assertIsNone(plan["first"])  # không sửa snapshot gốc


class FlatTargetOverrideTests(unittest.TestCase):
    """Mục tiêu tự gán phải thay curve ở mọi số của TV-1/TV-2, không chỉ ô SL ngày."""

    def dashboards(self, overrides, day="2026-12-15"):
        from datetime import date
        from unittest.mock import patch
        from app import flat_sheet, flat_tv
        report = {"day": day, "team": "XN2-L2", "child": "PL-1", "slot": 2, "source_row": 2,
                  "direct": 80, "indirect": 0, "quantities": [512] * 6, "action": "", "quality": None}
        plan = dict(demand="PL-1", style="338628", team="XN2-L2", quantity=1904, dmkt=10,
                    category="Mới", workers=80, first="2026-12-14", customer="DECATHLON", pos=[],
                    names=[f"Trạm {i}" for i in range(1, 7)], reports=[report])
        state = dict(plans=[plan], warnings=[], synced_at=None, sync_error=None)

        def query(sql, params=()):
            if "tProductionCurve" in sql:
                return [{"DayN": 1, "Ratio": 0.376}]  # 10 x 80 x 0.376 = 301
            if "tFlatTargetOverride" in sql:
                return overrides
            return []

        with patch.object(flat_sheet, "snapshot", return_value=state), \
             patch.object(flat_sheet.db, "query", side_effect=query), \
             patch("app.admin.get_holidays", return_value=set()), \
             patch.object(flat_sheet.flat_quality, "summarize", return_value={"status": "empty"}):
            return [flat_tv.dashboard(i, "flat:PL-1", date.fromisoformat(day)) for i in (1, 2)]

    def test_assigned_target_drives_slots_takt_tv2_and_end_day(self):
        tv1, tv2 = self.dashboards([{"DayN": 2, "TargetQty": 740}])
        self.assertEqual(tv1["stats"]["DayQty"]["KH"], 740)
        self.assertEqual(tv1["header"]["DailyAim"], 740)
        self.assertEqual([h["kh"] for h in tv1["hours"]], [167, 180, 181, 167, 45])
        self.assertEqual(tv1["stats"]["Takt"]["KH"], 39.9)
        self.assertEqual(tv1["stats"]["EndDay"]["Target"], "17-12")  # 301 + 740 x 3 >= 1904
        self.assertEqual(tv2["target_full_day"], 740)
        self.assertEqual(tv2["target"], 528)

    def test_curve_is_used_before_the_assigned_day(self):
        tv1, _ = self.dashboards([{"DayN": 3, "TargetQty": 740}])
        self.assertEqual(tv1["stats"]["DayQty"]["KH"], 301)
        self.assertEqual(sum(h["kh"] for h in tv1["hours"]), 301)
