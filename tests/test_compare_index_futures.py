"""Synthetic local inputs only. No network, other repository or production writes."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import pyarrow as pa
import pyarrow.parquet as pq

from scripts.compare_index_futures import main, read_day


class CompareIndexFuturesTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.local = Path(tmp.name)/'local.json'
        self.external = Path(tmp.name)/'other.json'
        self.row = dict(source_code='IF2612.CFE', trade_date='2026-12-11', price_unit='index_points',
                        volume_unit='contracts', close=4020.4, settle=4022., volume=0, open_interest=20)
        self.local.write_text(json.dumps(dict(trade_date='2026-12-11', futures_contracts=[self.row])))

    def check_report(self, expected, *extra):
        output = StringIO()
        with redirect_stdout(output):
            status = main(['--date','2026-12-11','--local',str(self.local),'--external',str(self.external),*extra])
        self.assertEqual(status, expected)
        return json.loads(output.getvalue())

    def test_parquet_unit_declaration_date_and_oi_alias(self):
        from datetime import date
        self.external = self.external.with_suffix('.parquet')
        row = dict(wind_code='IF2612.CFE', trade_date=date(2026,12,11), close=4020.4, settle=4022,
                   volume=0, position=None, oi=20)
        pq.write_table(pa.Table.from_pylist([row]), self.external)
        with self.assertRaisesRegex(ValueError,'price_unit'):
            read_day(self.external, row['trade_date'])
        result = self.check_report(0, '--external-price-unit','index_points','--external-volume-unit','contracts')
        self.assertTrue(result['matched'])
        self.assertEqual(result['field_counts'], {'equal':4})

    def test_missing_sides_invalid_zero_and_different_values(self):
        self.local.write_text(json.dumps([dict(self.row,close=None,settle=0)]))
        self.external.write_text(json.dumps([dict(self.row,settle=None,volume=None,open_interest=21)]))
        result = self.check_report(1)
        self.assertEqual(result['field_counts'], {'missing_local':1,'missing_both':1,'missing_external':1,'mismatch':1})
        self.assertEqual(result['differences'][-1], dict(code='IF2612.CFE',field='open_interest',
                                                       reason='mismatch',local=20,external=21))

    def test_only_identical_full_contracts_are_compared(self):
        self.external.write_text(json.dumps({'records':[dict(self.row,source_code='IF2701.CFE')]}))
        result = self.check_report(1)
        self.assertEqual(result['shared_contracts'], 0)
        self.assertEqual(result['local_only'], ['IF2612.CFE'])
        self.assertEqual(result['external_only'], ['IF2701.CFE'])

    def test_date_duplicate_frequency_and_unit_fail_closed(self):
        for rows in ([], [self.row,self.row], [dict(self.row,trade_date='2026-12-10')],
                     [dict(self.row,source_trade_date='2026-12-10')], [dict(self.row,frequency='5m')],
                     [dict(self.row,volume_unit='lots')], [dict(self.row,price_unit='CNY')],
                     [dict(self.row,source_code='IF.CFE')], [dict(self.row,position=21)],
                     {'source_trade_date':'2026-12-10','rows':[self.row]},
                     {'trade_date':'2026-12-10','rows':[self.row]}):
            self.external.write_text(json.dumps(rows))
            with self.subTest(rows=rows), redirect_stderr(StringIO()), self.assertRaises(SystemExit) as error:
                self.check_report(0, '--external-price-unit','index_points','--external-volume-unit','contracts')
            self.assertEqual(error.exception.code, 2)
