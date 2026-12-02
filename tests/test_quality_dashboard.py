import unittest
from datetime import date, datetime

from app.quality_dashboard import build_dashboard

D1, D2 = date(2026, 11, 2), date(2026, 11, 3)


def fail(g, seq, t, stno=5, qc=30, role=13, mono="M1", d=D1):
    return dict(ProInfo_guid=g, MONo=mono, ShtDate=d, QcTime=t, SeqNo=seq,
                SeqName=f"CD {seq}", StNo=stno, StNo_QC=qc, StRole_QC=role,
                SeqName_QC="QC TP")


class BuildDashboardTests(unittest.TestCase):
    def setUp(self):
        t = lambda h: datetime(2026, 11, 2, h)
        self.plans = [dict(MONo="M1", LineNo=1, SoDonHang="M1", StyleNo="S1")]
        self.raw = {
            "fails": [
                fail("A", "10", t(8)),           # A lỗi 2 lần cùng công đoạn
                fail("A", "10", t(10)),
                fail("B", "10", t(9)),           # B lỗi 1 lần với 2 công đoạn (cùng lần loại)
                fail("B", "11", t(9)),
                fail("C", "11", t(15)),          # C chưa sửa xong
            ],
            # 100 SP đạt ngày 2, trong đó A và B (từng lỗi) đã đạt lại
            "output": [dict(MONo="M1", ShtDate=D1, dat=100, dat_tung_loi=2)],
            "passes": [
                dict(ProInfo_guid="A", t1=t(12), d1=D1),
                dict(ProInfo_guid="B", t1=t(11), d1=D1),
            ],
        }

    def test_kpi_counts_units_once(self):
        r = build_dashboard(self.plans, self.raw, D1, D2,
                            {(13, 30): 103}, {("M1", "10"): 50, ("M1", "11"): 40})
        k = r["kpi"]
        self.assertEqual(k["sp_loi"], 3)
        self.assertEqual(k["kiem"], 101)          # 100 đạt + C chưa đạt
        self.assertEqual(k["tai_che"], 2)
        self.assertEqual(k["chua_tai_che"], 1)
        self.assertEqual(k["ti_le_tai_che"], round(200 / 3, 2))
        self.assertEqual(k["ti_le_loi"], round(300 / 101, 2))
        self.assertEqual(k["fpy"], round(9800 / 101, 2))
        self.assertEqual(k["gio_sua_tb"], 3.0)    # A 4h, B 2h

    def test_pareto_rates_and_repeat(self):
        r = build_dashboard(self.plans, self.raw, D1, D2,
                            {(13, 30): 103}, {("M1", "10"): 50, ("M1", "11"): 40})
        top = r["pareto_cd"][0]
        self.assertEqual((top["SeqNo"], top["so_lan"], top["sp_loi"], top["ti_le"]),
                         ("10", 3, 2, 4.0))
        self.assertEqual(r["repeat"], [dict(MONo="M1", SeqNo="10", SeqName="CD 10",
                                            sp_lap=1, so_lan=2, max_lan=2)])
        self.assertEqual(r["qc_points"][0]["sp_loi"], 3)
        self.assertEqual(r["target"], None)

    def test_station_by_operation_and_insight(self):
        t = lambda h: datetime(2026, 11, 2, h)
        raw = {
            # công đoạn 10 chạy ở trạm 5 (4 SP lỗi) và trạm 6 (1 SP lỗi), trạm 7 không lỗi
            "fails": [fail(g, "10", t(8), stno=5) for g in "ABCD"] + [fail("E", "10", t(9), stno=6)],
            "output": [dict(MONo="M1", ShtDate=D1, dat=600, dat_tung_loi=0)],
            "passes": [],
        }
        made = {("M1", "10", 5): 200, ("M1", "10", 6): 200, ("M1", "10", 7): 200}
        r = build_dashboard(self.plans, raw, D1, D2, {}, {("M1", "10"): 600}, made)
        rows = [(x["StNo"], x["sp_loi"], x["sp_lam"], x["ti_le"]) for x in r["tram_cd"]]
        self.assertEqual(rows, [(5, 4, 200, 2.0), (6, 1, 200, 0.5), (7, 0, 200, 0.0)])
        ins = r["insights"][0]
        self.assertEqual((ins["so_tram"], ins["cao"]["StNo"], ins["thap"]["StNo"], ins["he_so"]),
                         (3, 5, 7, None))  # trạm thấp nhất 0 lỗi → không tính hệ số
        self.assertEqual(r["by_mo"][0]["top_cd"]["SeqNo"], "10")
        self.assertEqual([t["date"] for t in r["trend"]], ["2026-11-02"])

    def test_people_slots_and_pending(self):
        t = lambda h: datetime(2026, 11, 2, h)
        raw = dict(self.raw)
        raw["fails"] = [dict(f, EmpID="E1", EmpName="CN 1", EmpID_QC="Q1", EmpName_QC="QC 1",
                             ColorNo="RED", SizeNo="M") for f in self.raw["fails"]]
        raw["slot_output"] = [dict(slot=1, dat=40), dict(slot=2, dat=60)]
        r = build_dashboard(self.plans, raw, D1, D2, {}, {}, {},
                            {"E1": 300}, {"Q1": 103}, now=t(17))
        w = r["workers"][0]
        self.assertEqual((w["EmpID"], w["sp_loi"], w["sp_lam"], w["ti_le"]), ("E1", 3, 300, 1.0))
        self.assertEqual((r["qc_staff"][0]["sp_loi"], r["qc_staff"][0]["sp_kiem"]), (3, 103))
        # A 08h & 10h, B 09h → slot 1 có A,B; slot 2 có A; C 15h → slot 4
        self.assertEqual([s["sp_loi"] for s in r["slots"]], [2, 1, 0, 1, 0])
        self.assertEqual(r["slots"][0]["ti_le"], round(200 / 42, 2))
        self.assertEqual([b["sp"] for b in r["repair_hist"]], [0, 1, 1, 0, 0, 0])  # B 2h → 1–4h, A 4h → 4–8h
        self.assertEqual(r["pending_total"], 1)
        p = r["pending"][0]
        self.assertEqual((p["SeqNo"], p["ColorNo"], p["gio_ket"]), ("11", "RED", 2.0))

    def test_empty(self):
        r = build_dashboard([], {"fails": [], "output": [], "passes": []}, D1, D2, {}, {})
        self.assertIsNone(r["kpi"]["ti_le_loi"])
        self.assertEqual(r["by_mo"], [])


if __name__ == "__main__":
    unittest.main()
