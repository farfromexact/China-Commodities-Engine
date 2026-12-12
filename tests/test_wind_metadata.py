import unittest
from datetime import datetime, timedelta
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock

from china_commodities.models import PipelineResult
from china_commodities.storage import _contract_meta, write_json_if_changed
from china_commodities.wind_daily import ZONE
from china_commodities.wind_daily_collect import CachedWind
from china_commodities.wind_metadata import attach_metadata


DAY = '2026-12-11'
NOW = datetime(2026, 12, 11, 16, 30, tzinfo=ZONE)


def sample():
    result = PipelineResult(DAY, NOW.isoformat(), 'test', primary_provider='wind', verified=True)
    universe = {}
    for exchange, product, code, main in (
        ('INE', 'SC', 'SC2702.INE', True), ('INE', 'SC', 'SC2703.INE', False),
        ('GFEX', 'SI', 'SI2701.GFE', True),
    ):
        identity = dict(exchange=exchange, product=product, contract=code.split('.')[0])
        result.futures_records.append(dict(**identity, source_code=code, source_provider='wind',
                                           source_date_match=True, source_trade_date=DAY))
        universe[code] = dict(**identity, directory_date=DAY, wind_code=code,
                              contract_issue_date='2026-02-02T00:00:00', last_trade_date='2027-01-29',
                              target_margin=16, change_limit=14)
        if main:
            result.curves.append(dict(exchange=exchange, product=product,
                                      main_contract={'contract': identity['contract']}))
    return result, universe


class UnitSDK:
    def __init__(self):
        self.calls = []
        self.values = dict(contractmultiplier=[1000, 5], punit=['元/桶', '元/吨'])
        self.stamp = NOW

    def wss(self, codes, field, options):
        self.calls.append((codes, field, options))
        return SimpleNamespace(ErrorCode=0, Fields=[field.upper()], Codes=codes.split(','),
                               Times=[self.stamp], Data=[self.values[field]])


class WindMetadataTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.sdk = UnitSDK()
        self.api = CachedWind(self.sdk, tmp.name, lambda: None, interval=0)
        self.result, self.directory = sample()

    def test_historical_directory_only_no_relabelled_parameters(self):
        attach_metadata(self.result, self.directory, self.api, now=NOW + timedelta(days=1))
        self.assertEqual(self.sdk.calls, [])
        payload = _contract_meta(self.result)
        self.assertEqual(self.result.module_quality['contract_meta'], 'partial')
        self.assertEqual(payload['quality_state'], 'partial')
        self.assertEqual(payload['contract_match_coverage'], 1)
        self.assertEqual(payload['last_trading_day_coverage'], 1)
        row = payload['contracts'][0]
        self.assertEqual(row['vendor'], 'wind')
        self.assertEqual(row['original_source'], 'WindPy.wset.futurecc')
        self.assertEqual(row['source_date'], DAY)
        self.assertEqual(row['list_date'], '2026-02-02')
        self.assertEqual(row['last_trading_day'], '2027-01-29')
        self.assertEqual(row['wind_futurecc_raw'], dict(target_margin=16, change_limit=14))
        for key in ('price_limit_percent', 'margin_rate_percent', 'tick_size', 'multiplier'):
            self.assertIsNone(row[key])

    def test_only_two_main_batches_and_reuse_same_day_observations(self):
        codes = 'SC2702.INE,SI2701.GFE'
        args = (codes, 'contractmultiplier', '')
        stale = dict(codes=codes.split(','), fields=['CONTRACTMULTIPLIER'], data=[[1, 1]],
                     times=['2026-12-10T16:30:00'])
        write_json_if_changed(self.api.path('wss', args), stale)
        for _ in range(2):
            attach_metadata(self.result, self.directory, self.api, now=NOW)
        self.assertEqual(self.sdk.calls, [args, (codes, 'punit', '')])
        payload = _contract_meta(self.result)
        self.assertEqual([r['multiplier'] for r in payload['contracts']], [1000, None, 5])
        self.assertEqual(payload['multiplier_coverage'], 2 / 3)
        self.assertEqual(payload['contracts'][0]['wind_wss']['punit'], '元/桶')
        summary = payload['wind_contract_metadata']
        self.assertEqual(summary['main_multipliers'], 2)
        self.assertEqual(summary['wss_fields']['punit']['observed_at'], NOW.isoformat())
        self.assertEqual(payload['quality_state'], 'partial')

    def test_old_observation_never_promoted_to_current_multiplier(self):
        self.sdk.stamp = NOW - timedelta(days=1)
        attach_metadata(self.result, self.directory, self.api, now=NOW)
        payload = _contract_meta(self.result)
        self.assertEqual(payload['multiplier_coverage'], 0)
        self.assertEqual(payload['wind_contract_metadata']['wss_fields']['punit']['status'],
                         'unverified_observation_time')

    def test_placeholders_and_missing_units_remain_partial(self):
        self.sdk.values = dict(contractmultiplier=[0, 5], punit=['元/桶', None])
        attach_metadata(self.result, self.directory, self.api, now=NOW)
        payload = _contract_meta(self.result)
        self.assertEqual(payload['multiplier_coverage'], 0)
        self.assertEqual(payload['contracts'][2]['wind_wss']['contractmultiplier'], 5)
        self.assertEqual(payload['wind_contract_metadata']['wss_status'], 'partial')

    def test_no_wss_interface_or_unavailable_vendor_does_not_block_directory(self):
        self.api.client = object()
        attach_metadata(self.result, self.directory, self.api, now=NOW)
        self.assertEqual(self.api.metrics['sdk_requests'], 0)
        self.api.client = Mock()
        self.api.client.wss.side_effect = RuntimeError('optional SDK field unavailable')
        attach_metadata(self.result, self.directory, self.api, now=NOW)
        payload = _contract_meta(self.result)
        self.assertEqual(payload['last_trading_day_coverage'], 1)
        self.assertEqual(payload['multiplier_coverage'], 0)
        self.assertLessEqual(self.api.client.wss.call_count, 2)

    def test_wrong_codes_cannot_cross_assign_wss_fields(self):
        self.api.client = Mock()
        self.api.client.wss.side_effect = lambda codes, field, options: self.sdk.wss(
            ','.join(reversed(codes.split(','))), field, options)
        attach_metadata(self.result, self.directory, self.api, now=NOW)
        payload = _contract_meta(self.result)
        self.assertEqual(payload['multiplier_coverage'], 0)
        self.assertEqual(payload['wind_contract_metadata']['wss_fields']['punit']['status'], 'invalid_response')

    def test_directory_mismatch_rejected_before_optional_queries(self):
        for key, value in [('directory_date', '2026-12-10'), ('product', 'SI'),
                           ('wind_code', 'SC2703.INE'), ('last_trade_date', '2026-12-10')]:
            with self.subTest(key=key):
                result, directory = sample()
                directory['SC2702.INE'][key] = value
                with self.assertRaises(ValueError):
                    attach_metadata(result, directory, self.api, now=NOW)
        self.assertEqual(self.sdk.calls, [])


if __name__ == '__main__':
    unittest.main()
