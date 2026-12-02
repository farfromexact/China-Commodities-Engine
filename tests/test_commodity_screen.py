import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from china_commodities.chat_export import encode, export_chat_data, restore, sha
from china_commodities.commodity_screen import COLUMNS
from china_commodities.reporting import publish_report_input


def example_report():
    product = {
        'product_key': 'SHFE:CU', 'product_name': '铜', 'sector': '有色', 'current_contract': 'CU2701',
        'current_contract_month': '2027-01', 'main_contract_roll_flag': False,
        'settlement_return_pct': {'1D': None, '3D': -0.123456789}, 'delta_OI_1D': 0,
        'curve': {'current': 0.0, 'pair_roll_flag': None},
        'quality': {'missing_metrics': ['1D'], 'warnings': [], 'history_complete': False},
    }
    return {
        'schema_version': 4, 'requested_date': '2026-11-27', 'generated_at': '2026-11-27T17:15:00+08:00',
        'frequency': 'EOD', 'intraday': False, 'has_night_session': False,
        'current_market_snapshot': {'mode': 'eod', 'as_of': '2026-11-27T15:00:00+08:00',
                                    'trading_date': '2026-11-27', 'path': 'data/latest.json'},
        'futures': {'full_market_ready': False}, 'execution_policy': {'default_status': 'research_only'},
        'module_freshness': [{'module': 'market_state', 'requested_date': '2026-11-27'}],
        'quality': {'futures_status': {'validation_errors': [], 'module_quality': {'options': 'partial'}},
                    'market_state_quality': {'warnings': ['partial']}, 'options_quality': {'execution_ready': False},
                    'night_session_status': {}, 'limitations': ['partial']},
        'products': [product], 'night_session': {},
    }


class CommodityScreenTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(tmp) / 'data'
        self.root.mkdir()
        self.report = example_report()

    def checked(self, ref):
        raw = (self.root.parent / ref['path']).read_bytes()
        self.assertEqual((len(raw), sha(raw)), (ref['bytes'], ref['sha256']))
        return json.loads(raw)

    def publish(self):
        source = self.root / 'report_input_latest.json'
        raw = json.dumps(self.report, ensure_ascii=False, indent=2).encode()
        source.write_bytes(raw.replace(b'\n', b'\r\n'))  # Same LF hash in a Windows checkout.
        native = json.loads(export_chat_data(self.root).read_bytes())
        manifest = json.loads((self.root / 'chat/radar_manifest.json').read_bytes())
        self.assertEqual(set(manifest), {'schema_version', 'domain', 'trade_date', 'as_of', 'screen', 'source_manifest'})
        self.assertEqual((type(manifest['schema_version']), manifest['schema_version'], manifest['domain']),
                         (int, 1, 'commodities'))
        self.assertEqual(manifest['source_manifest'], 'data/chat/manifest.json')
        self.assertEqual(manifest['screen']['path'], 'data/chat/radar_screen.json')
        self.assertEqual(manifest['screen'], native['commodity_screen'])
        descriptor = self.checked(manifest['screen'])
        screen = descriptor
        if descriptor['layout'] == 'json_path_fragments_v1':
            screen = restore([self.checked(ref) for ref in descriptor['parts']])
            self.assertEqual(sha(encode(screen)), descriptor['content_sha256'])
        self.assertEqual((screen['trade_date'], screen['as_of']), (manifest['trade_date'], manifest['as_of']))
        self.assertEqual(screen['source']['full_report_sha256'], sha(raw))
        self.assertEqual(screen['source']['full_report_content_sha256'], sha(encode(self.report)))
        self.assertEqual(screen['source']['report_index_sha256'], native['sources']['report']['sha256'])
        self.assertEqual(screen['missing_sources'], native['missing_sources'])
        return screen, descriptor

    def test_eod_supplement_and_repeat_preserve_precision_nulls_and_hashes(self):
        self.report['wind_unavailable'] = {'funding': {'reason': 'no observations'}}
        screen, descriptor = self.publish()
        self.assertEqual((screen['format'], descriptor['layout']), ('radar_commodity_screen_v2', 'inline'))
        self.assertEqual((screen['trade_date'], screen['product_eod_date'], screen['as_of']),
                         ('2026-11-27', '2026-11-27', None))
        row = dict(zip(screen['columns'], screen['rows'][0], strict=True))
        self.assertEqual(len(row), 22)
        self.assertEqual(row['settlement_return_pct.3D'], -0.123456789)
        self.assertIsNone(row['settlement_return_pct.1D'])
        self.assertEqual(row['delta_OI_1D'], 0)
        self.assertEqual(type(row['main_contract_roll_flag']), int)
        self.assertIsNone(row['curve.pair_roll_flag'])
        self.assertEqual(screen['labels']['sector'][row['sector_index']], '有色')
        self.assertEqual(screen['product_quality'][row['product_quality_index']], self.report['products'][0]['quality'])
        self.assertEqual(screen['wind_unavailable'], self.report['wind_unavailable'])
        self.assertEqual(screen['execution_policy'], self.report['execution_policy'])
        self.assertEqual(screen['market_state_quality'], self.report['quality']['market_state_quality'])
        first_hash = screen['source']['full_report_sha256']
        self.report['products'][0]['settlement_return_pct']['1D'] = 2.01
        self.report['products'][0]['quality']['missing_metrics'] = []
        repaired, _ = self.publish()
        self.assertEqual(repaired['rows'][0][COLUMNS.index('settlement_return_pct.1D')], 2.01)
        self.assertNotEqual(repaired['source']['full_report_sha256'], first_hash)
        before = {p: p.read_bytes() for p in (self.root / 'chat').rglob('*.json')}
        self.publish()
        self.assertEqual(before, {p: p.read_bytes() for p in (self.root / 'chat').rglob('*.json')})

    def test_friday_night_and_intraday_keep_the_prior_eod_rows(self):
        day = '2026-11-30'
        self.report.update(frequency='EOD+night_session', has_night_session=True,
                           generated_at='2026-11-28T08:05:00+08:00')
        self.report['night_session'] = {
            'published': True, 'validation_passed': True, 'trading_date': day,
            'session_start_date': '2026-11-27', 'session_end_date': '2026-11-28',
            'session_start': '2026-11-27T20:00:00+08:00', 'session_end': '2026-11-28T03:45:00+08:00',
        }
        observed = '2026-11-28T02:30:00+08:00'
        record = {'record_state': 'night_session', 'ohlcv_scope': 'completed_night_5min_bars',
                  'source_timestamp': observed, 'trading_date': day}
        source = self.root / 'night_session/latest.json'
        source.parent.mkdir()
        source.write_bytes(encode({'trading_date': day, 'records': [
            record, dict(record, source_timestamp='2026-11-30T12:00:00+08:00'),
            dict(record, source_timestamp='2026-11-28T03:00:00')]}))
        night, _ = self.publish()
        self.assertEqual((night['trade_date'], night['as_of'], night['product_eod_date']),
                         (day, observed, '2026-11-27'))
        source.write_bytes(encode({'trading_date': day, 'records': []}))
        empty, _ = self.publish()
        self.assertEqual((empty['trade_date'], empty['as_of']), (day, None))
        minute = '2026-11-30T09:35:00+08:00'
        self.report.update(intraday=True, generated_at='2026-11-30T09:43:00+08:00',
                           current_market_snapshot={'mode': 'intraday', 'trading_date': day, 'as_of': minute,
                                                    'path': 'data/intraday/latest.json'})
        intraday, _ = self.publish()
        self.assertEqual((intraday['trade_date'], intraday['as_of'], intraday['requested_date']),
                         (day, minute, '2026-11-27'))
        self.assertEqual(intraday['rows'], night['rows'])

    def test_normal_report_publisher_reuses_unchanged_original_and_screen(self):
        day = self.report['requested_date']
        (self.root/'latest.json').write_bytes(encode({'trade_date': day}))
        state = {'trade_date': day, 'products': [{'exchange': 'SHFE', 'product': 'CU', 'sector': '有色'}]}
        (self.root/'market_state_latest.json').write_bytes(encode(state))
        report_path = publish_report_input(self.root)
        files = [report_path, *(self.root/'chat').rglob('*.json')]
        before = {path: path.read_bytes() for path in files}
        self.assertIn(self.root/'chat/radar_manifest.json', before)
        publish_report_input(self.root)
        self.assertEqual(before, {path: path.read_bytes() for path in files})
        state['products'][0]['delta_OI_1D'] = -200
        (self.root/'market_state_latest.json').write_bytes(encode(state))
        publish_report_input(self.root)
        manifest = json.loads((self.root/'chat/radar_manifest.json').read_bytes())
        screen = self.checked(manifest['screen'])
        self.assertEqual(screen['rows'][0][COLUMNS.index('delta_OI_1D')], -200)
        self.assertEqual(screen['source']['full_report_sha256'], sha(report_path.read_bytes().replace(b'\r\n', b'\n')))

    def test_whole_product_array_ignores_mentions_in_other_sections(self):
        product = self.report['products'][0]
        self.report['trade_cards'] = [dict(product_key='SHFE:CU', commentary='x' * 1000) for _ in range(70)]
        screen, _ = self.publish()
        locator = screen['details']['SHFE:CU']
        self.assertEqual(len(locator['source_pages']), 1)
        page = json.loads((self.root.parent / locator['source_pages'][0]).read_bytes())
        whole_list = next(item['value'] for item in page['fragments'] if item['path'] == ['products'])
        self.assertEqual(whole_list[0], product)

    def test_drill_down_handles_whole_report_and_split_product_and_large_screen(self):
        small, _ = self.publish()
        self.assertEqual(small['details']['SHFE:CU'], {'pointer': '/products/0',
                                                       'source_pages': ['data/chat/report/part-001.json']})
        self.assertEqual(small['source']['quality_pages'], ['data/chat/report/part-001.json'])
        product = self.report['products'][0]
        product['large_field'] = [str(i) * 200 for i in range(65)]
        product['quality']['warnings'] = ['注意' * 45 + str(i) for i in range(30)]
        with patch('china_commodities.chat_export.MAX_BYTES', 4096):
            screen, descriptor = self.publish()
            self.assertEqual(descriptor['layout'], 'json_path_fragments_v1')
            detail = screen['details']['SHFE:CU']
            self.assertGreater(len(detail['source_pages']), 1)
            index = json.loads((self.root / 'chat/report/index.json').read_bytes())
            by_path = {ref['path']: ref for ref in index['parts']}
            parts = []
            for path in detail['source_pages']:
                items = self.checked(by_path[path])['fragments']
                parts.append({'fragments': [dict(item, path=item['path'][2:]) for item in items
                                            if item['path'][:2] == ['products', 0]]})
            self.assertEqual(restore(parts), product)
            self.assertTrue(all(p.stat().st_size <= 4096 for p in (self.root/'chat').rglob('*.json')))
        self.report = example_report()
        self.publish()
        self.assertFalse(list((self.root/'chat/radar_screen').glob('*.json')))

    def test_duplicate_identity_rejected_and_empty_universe_uses_native_fallback(self):
        self.publish()
        self.report['products'] *= 2
        with self.assertRaisesRegex(ValueError, 'duplicate commodity'):
            self.publish()
        self.report['products'] = []
        (self.root/'report_input_latest.json').write_bytes(encode(self.report))
        native = json.loads(export_chat_data(self.root).read_bytes())
        self.assertEqual(native['commodity_screen_unavailable'], 'empty_product_universe')
        self.assertNotIn('commodity_screen', native)
        for name in ('radar_manifest.json', 'radar_screen.json'):
            self.assertFalse((self.root/'chat'/name).exists())
