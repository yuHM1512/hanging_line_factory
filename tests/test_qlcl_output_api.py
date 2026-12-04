"""GET /api/qlcl/hanging-output — QLCL kéo sản lượng ra chuyền (giống TV-1, cụm 6, mọi bàn QC)."""
import unittest
from pathlib import Path
from datetime import date
from unittest.mock import patch

from datetime import datetime

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import mes_scope, qlcl_output_api

KEY = 'test-only-key'
MONO = 'PL-26-351265-SS27-016'


class QLCLOutputApiTests(unittest.TestCase):
    def setUp(self):
        app = FastAPI()
        app.include_router(qlcl_output_api.router)
        self.client = TestClient(app)
        key_patch = patch.object(qlcl_output_api, 'QLCL_API_KEY', KEY)
        key_patch.start()
        self.addCleanup(key_patch.stop)
        # Kế hoạch thường: MONo MSD = MONo app, không giới hạn ngày.
        scope_patch = patch.object(mes_scope, 'scope', side_effect=lambda m: mes_scope.MesScope(m))
        self.scope = scope_patch.start()
        self.addCleanup(scope_patch.stop)

    def get(self, key=KEY, **params):
        query = {'mono': MONO, 'date': '2026-11-26', **params}
        headers = {'X-API-Key': key} if key is not None else {}
        return self.client.get('/api/qlcl/hanging-output', params=query, headers=headers)

    def test_returns_cluster6_output_for_all_qc_tables(self):
        with patch('app.tv._tv1_qc_filter', return_value=(104, None)) as qc_filter, \
                patch('app.tv._output_kcs', return_value={'Qty': 182, 'Def': 3}) as kcs, \
                patch.object(qlcl_output_api, 'slot_output', return_value=[{'slot': 1, 'qty': 182}]) as slots:
            response = self.get()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {
            'mono': MONO, 'date': '2026-11-26', 'qty': 182, 'defective_qty': 3, 'seq_no': 104, 'st_no': None,
            'slots': [{'slot': 1, 'qty': 182}],
        })
        slots.assert_called_once_with(MONO, date(2026, 11, 26), (104, None))
        qc_filter.assert_called_once_with(MONO)
        # Một ngày, cùng bước cụm 6, StNo=None → cộng mọi bàn QC (như TV-1).
        kcs.assert_called_once_with(MONO, date(2026, 11, 26), date(2026, 11, 26), (104, None))

    def test_plan_without_qc_step_returns_zero(self):
        with patch('app.tv._tv1_qc_filter', return_value=(None, None)), \
                patch('app.tv._output_kcs') as kcs, patch('app.tv.db.query') as query:
            response = self.get()
        self.assertEqual(response.json()['qty'], 0)
        query.assert_not_called()
        kcs.assert_not_called()

    def test_slot_output_split_plan_reads_source_mono_within_window(self):
        self.scope.side_effect = lambda m: mes_scope.MesScope('#352847', date(2026, 11, 20), None)
        rows = [{'BeginTime': datetime(2026, 11, 26, 8, 0), 'Qty': 4}]
        with patch('app.tv.db.query', return_value=rows) as query:
            slots = qlcl_output_api.slot_output('#NEW-3', date(2026, 11, 26), (104, None))
            self.assertEqual(slots[0]['qty'], 4)
            self.assertEqual(query.call_args.args[1][0], '#352847')
            # Trước ngày tách: không thuộc kế hoạch mới → 0, không đọc MSD.
            query.reset_mock()
            early = qlcl_output_api.slot_output('#NEW-3', date(2026, 11, 19), (104, None))
        self.assertEqual(sum(s['qty'] for s in early), 0)
        query.assert_not_called()

    def test_slot_output_buckets_by_begin_time(self):
        rows = [{'BeginTime': datetime(2026, 11, 26, h, m), 'Qty': q}
                for h, m, q in ((7, 40, 10), (9, 29, 5), (9, 30, 20), (12, 0, 7), (16, 30, 3), (18, 0, 2))]
        with patch('app.tv.db.query', return_value=rows) as query:
            slots = qlcl_output_api.slot_output(MONO, date(2026, 11, 26), (104, None))
        self.assertEqual([s['qty'] for s in slots], [15, 20, 7, 0, 5])
        sql, params = query.call_args[0]
        self.assertNotIn('StNo', sql)  # StNo=None → mọi bàn QC, như TV-1
        self.assertEqual(params, [MONO, 104, date(2026, 11, 26)])

    def test_slot_output_without_qc_step_is_zero(self):
        with patch('app.tv.db.query') as query:
            slots = qlcl_output_api.slot_output(MONO, date(2026, 11, 26), (None, None))
        self.assertEqual([s['qty'] for s in slots], [0] * 5)
        query.assert_not_called()

    def test_requires_matching_key(self):
        with patch('app.tv._tv1_qc_filter') as qc_filter:
            self.assertEqual(self.get(key='wrong').status_code, 403)
            self.assertEqual(self.get(key=None).status_code, 403)
        qc_filter.assert_not_called()

    def test_rejects_when_server_key_not_configured(self):
        with patch.object(qlcl_output_api, 'QLCL_API_KEY', ''):
            self.assertEqual(self.get(key='').status_code, 403)

    def test_validates_parameters(self):
        self.assertEqual(self.get(date='26/11/2026').status_code, 422)
        self.assertEqual(self.client.get('/api/qlcl/hanging-output', params={'date': '2026-11-26'},
                                         headers={'X-API-Key': KEY}).status_code, 422)

    def test_registered_in_main_app(self):
        source = Path('app/main.py').read_text(encoding='utf-8')
        self.assertIn('app.include_router(qlcl_output_api.router)', source)


if __name__ == '__main__':
    unittest.main()
