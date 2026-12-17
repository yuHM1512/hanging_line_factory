import unittest
from datetime import date
from unittest.mock import patch

from app import flat_quality, flat_tv, tv


class SharedTVTests(unittest.TestCase):
    def test_all_four_routes_dispatch_flat_mother_without_mes_lookup(self):
        with patch.object(flat_tv, 'dashboard', return_value={'source':'flat_line_sheet'}) as adapter, patch.object(tv, '_resolve_plan_full') as mes:
            for screen in range(1,5):
                result = getattr(tv, f'api_tv{screen}')('flat:mother', date(2026,9,12))
                self.assertEqual(result['source'], 'flat_line_sheet')
                adapter.assert_called_with(screen,'flat:mother',date(2026,9,12))
            mes.assert_not_called()

    def test_flat_plans_join_existing_line_and_keep_mother_identity(self):
        p = dict(demand='mother',style='s',team='U2 - L6',customer='c',quantity=100,first='2026-09-01',reports=[dict(day='2026-09-12')])
        with patch('app.flat_sheet.snapshot',return_value={'plans':[p]}):
            rows=flat_tv.plans(6)
            self.assertEqual(rows[0]['MONo'],'flat:mother')
            self.assertTrue(rows[0]['IsFlat'])
            self.assertEqual(flat_tv.plans(3),[])
            with patch.object(tv.db,'query',return_value=[{'LineNo':3},{'LineNo':6}]):
                self.assertEqual(tv.api_tv_plan_lines(),[{'line_no':3},{'line_no':6}])

    def test_qc_unknown_stays_unknown_and_report_date_is_preserved(self):
        payload=dict(plan=dict(team='U2-L6',demand='mother',style='s',customer='c',first='2026-09-01',category='Lặp lại'),
            qc=flat_quality.summarize([], 0),workers=44,wip=50,tpt=12,target=100,
            selected='2026-09-12',requested='2026-09-15',cutoff='09H30',synced_at='stamp',warnings=[],sync_error=None,
            daily=[10]*6,cumulative=[50]*6,slots=[dict(label='09H30',actual=10)])
        with patch('app.flat_sheet.dashboard_api',return_value=payload):
            result=flat_tv.dashboard(3,'flat:mother',date(2026,9,15))
        self.assertEqual(result['header']['ReportDate'],'2026-09-12')
        self.assertEqual(result['qc_source'],'sheet')
        self.assertEqual(result['kpi']['TongDat'],10)
        self.assertIsNone(result['kpi']['TongLoi'])
        self.assertIsNone(result['kpi']['TyLeLoi'])
        self.assertIsNone(result['kpi']['DefectStatus'])
        self.assertIsNone(result['kpi']['TyLeKiemLai'])
        self.assertEqual(result['quality']['rows'],[])
        self.assertEqual(result['quality']['top3'],[])


class LatestDemandTests(unittest.TestCase):
    plan = dict(demand='006', children=[dict(demand='006', date='2026-12-15'),
        dict(demand='008', date='2026-12-28'), dict(demand='007', date='2026-12-17')])

    def test_child_shows_from_its_start_date(self):
        self.assertEqual(flat_tv._latest_demand(self.plan, '2026-12-16'), ('006', None))
        self.assertEqual(flat_tv._latest_demand(self.plan, '2026-12-17'), ('007', '2026-12-17'))
        self.assertEqual(flat_tv._latest_demand(self.plan, '2026-12-28'), ('008', '2026-12-28'))

    def test_snapshot_without_children_keeps_mother(self):
        self.assertEqual(flat_tv._latest_demand(dict(demand='006'), '2026-12-17'), ('006', None))

    def test_children_are_parsed_from_factory_tab(self):
        from app import flat_sheet
        planning = [['Nhu cầu bắt đầu','Mã hàng','Loại chuyền','Tổ','Sản lượng KH','ĐMKT','Phân loại ĐH','LĐ biên chế','Ngày rải chuyền','Khách hàng'],
            ['006','338628','Chuyền bệt','XN2-L2','9936','10','Mới','80','15/12/2026','DECATHLON']]
        def header(child, start):
            head = ['']*31
            head[2], head[4], head[8], head[11] = child, start, 'Thông tin EHD', 'Nhu cầu bắt đầu'
            head[25:31] = [f'{i} (KTDM)' for i in range(1,7)]
            return head
        def row(child, day):
            r = ['']*31
            r[2], r[4], r[8], r[11] = child, day, 'PO1 - 48: 7-Jan-27', '006'
            return r
        data = ['']*74
        data[12], data[73] = 'KCS KIỂM ĐẠT (6)', 'Nhu cầu mẹ'
        def parse(head):
            with patch.object(flat_sheet, 'unit', return_value='XN2'):
                return flat_sheet.parse_sources(planning, [head, row('006','15/12/2026'), row('007','17/12/2026'), row('008','chưa có')], [data])
        # XN2 và XN3 đặt tiêu đề cột C/E khác nhau.
        for head in (header('Mã hàng-PO (Điều độ)','Ngày lên chuyền (Điều độ)'), header('Nhu cầu (Bình)','Ngày lên chuyền (Bình)')):
            with self.subTest(head[2]):
                result = parse(head)
                self.assertEqual(result['plans'][0]['children'], [dict(demand='006',date='2026-12-15'), dict(demand='007',date='2026-12-17')])
                self.assertEqual(len(result['plans'][0]['pos']), 3)
                self.assertTrue(any(w.startswith('008') for w in result['warnings']))
        wrong = parse(header('Nhu cầu bắt đầu','Ngày lên chuyền'))
        self.assertEqual(wrong['plans'][0]['children'], [])
        self.assertEqual(len(wrong['plans'][0]['pos']), 3)


class EndForecastTests(unittest.TestCase):
    """Số thật tổ 2 (B): 15/12 = 750, 16/12 = 750, 17/12 mới có 167 ở mốc 09H30."""

    def forecast(self, days, slot, today, quantity=9936):
        total = sum(days.values())
        selected = max(days)
        d = dict(plan=dict(first=min(days), quantity=quantity), selected=selected, end_target='2026-12-30',
            daily=[days[selected]]*6, cumulative=[total]*6,
            schedule=[dict(day=k, actual=v, cum_target=0) for k, v in sorted(days.items())])
        return flat_tv._end_forecast(d, slot, today, set())

    def test_running_day_uses_previous_full_day(self):
        days = {'2026-12-15': 750, '2026-12-16': 750, '2026-12-17': 167}
        end, calc = self.forecast(days, 1, date(2026, 12, 17))
        self.assertEqual(end, date(2026, 12, 30))
        self.assertEqual((calc['Remain'], calc['DayOutput'], calc['Days']), (8436, 750, 12))
        self.assertEqual((calc['RefDate'], calc['FromDate']), ('2026-12-16', '2026-12-17'))

    def test_finished_day_uses_its_own_output(self):
        days = {'2026-12-15': 750, '2026-12-16': 750}
        for slot, today in ((5, date(2026, 12, 16)), (4, date(2026, 12, 17))):
            end, calc = self.forecast(days, slot, today)
            self.assertEqual(end, date(2026, 12, 30))
            self.assertEqual(calc['RefDate'], '2026-12-16')

    def test_first_running_day_has_no_forecast_and_done_order_ends_today(self):
        self.assertIsNone(self.forecast({'2026-12-15': 167}, 1, date(2026, 12, 15))[0])
        end, calc = self.forecast({'2026-12-15': 100, '2026-12-16': 50}, 1, date(2026, 12, 16), 150)
        self.assertEqual(end, date(2026, 12, 16))
        self.assertTrue(calc['Finished'])


if __name__ == '__main__':
    unittest.main()
