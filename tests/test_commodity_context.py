"""Offline acceptance of the optional commodity context and its reader contract."""
import gzip
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from china_commodities.chat_export import encode, export_chat_data, restore, sha


DAY, PREVIOUS, NIGHT = '2026-12-11', '2026-12-10', '2026-12-14'
START, END = DAY + 'T20:00:00+08:00', '2026-12-12T03:45:00+08:00'


def snapshot(day, oi, main):
    records = [dict(exchange='SHFE', product='CU', contract=code, open_interest=value,
                    source_trade_date=day, trade_date=day, source_date_match=True,
                    close=110 if day == DAY else 100, settle=100 if day == DAY else 90,
                    pre_settle=90 if day == DAY else 80) for code, value in oi.items()]
    return dict(trade_date=day, verified=True, scope_verified=True, futures_contracts=records,
                coverage_scope={'scope_id': 'full-market'},
                commodity_curves=[dict(exchange='SHFE', product='CU', trade_date=day,
                                       main_contract={'contract': main})],
                quality_metrics={'wind_eod_fields': {'directory_contract_count': len(records)}})


class CommodityContextTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'data'
        self.current = snapshot(DAY, {'CU2701': 20, 'CU2702': 70, 'CU2703': None, 'CU2704': 100}, 'CU2702')
        self.prior = snapshot(PREVIOUS, {'CU2612': 100, 'CU2701': 90, 'CU2702': 0, 'CU2703': 10}, 'CU2701')
        self.product = {'product_key': 'SHFE:CU', 'current_contract': 'CU2702', 'main_contract_roll_flag': True,
                        'quality': {}, 'curve': {'nearest_liquid_contract': 'CU2701',
                                                  'next_liquid_contract': 'CU2702', 'pair_roll_flag': False}}
        self.report = dict(schema_version=4, requested_date=DAY, generated_at='2026-12-12T08:00:00+08:00',
                           current_market_snapshot={'mode': 'eod', 'trading_date': DAY},
                           frequency='EOD+night_session', intraday=False, has_night_session=True,
                           module_freshness=[{'module': 'market_state', 'requested_date': DAY}],
                           futures={}, execution_policy={}, quality={}, products=[self.product],
                           night_session=dict(published=True, validation_passed=True, trading_date=NIGHT,
                                              session_start=START, session_end=END))
        self.bar = dict(exchange='SHFE', product='CU', contract='CU2702', record_state='night_session',
                        source_timestamp='2026-12-12T02:30:00+08:00', trading_date=NIGHT, prior_eod_trade_date=DAY,
                        ohlcv_scope='completed_night_5min_bars', price_semantics='last_completed_bar_close',
                        night_close=121, volume=9, open_interest=None)
        self.night = dict(trading_date=NIGHT, reference_eod_trade_date=DAY, session_start=START, session_end=END,
                          price_semantics=self.bar['price_semantics'], ohlcv_scope=self.bar['ohlcv_scope'],
                          records=[self.bar, dict(self.bar, contract='CU2701', volume=1000, night_close=999)])

    def put(self, filename, data):
        path = self.root / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        raw = encode(data)
        path.write_bytes(gzip.compress(raw) if filename.endswith('.gz') else raw)

    def read(self, ref):
        raw = (self.root.parent / ref['path']).read_bytes()
        if ref.get('source_hash_basis') == 'utf8_json_with_lf_newlines':
            raw = raw.replace(b'\r\n', b'\n')
        self.assertEqual((len(raw), sha(raw)), (ref['bytes'], ref['sha256']))
        return json.loads(raw)

    def publish(self):
        self.put('latest.json', self.current)
        self.put('night_session/latest.json', self.night)
        self.put('report_input_latest.json', self.report)
        if self.prior is not None:
            self.put(f'snapshots/{PREVIOUS}.json', self.prior)
        export_chat_data(self.root)
        radar = json.loads((self.root / 'chat/radar_manifest.json').read_bytes())
        self.assertEqual(self.read(radar['screen'])['format'], 'radar_commodity_screen_v2')
        if 'commodity_context' not in radar:
            return None
        descriptor = self.read(radar['commodity_context'])
        self.assertEqual(descriptor['format'], 'radar_commodity_context_v1')
        context = descriptor
        if descriptor['layout'] == 'json_path_fragments_v1':
            context = restore([self.read(ref) for ref in descriptor['parts']])
            self.assertEqual(sha(encode(context)), descriptor['content_sha256'])
        self.assertEqual((context['trade_date'], context['as_of']), (radar['trade_date'], radar['as_of']))
        self.assertEqual(len(context['rows']), context['product_count'])
        for ref in context['source']['indexes'].values():
            self.read(ref)
        if self.prior:
            self.assertEqual(self.read(context['source']['previous_futures']), self.prior)
        row = dict(zip(context['row_fields'], context['rows'][0], strict=True))
        for key, columns in context['columns'].items():
            if row[key] is not None:
                row[key] = dict(zip(columns, row[key], strict=True))
        return context, row

    def test_roll_comparable_oi_excludes_missing_new_exited_and_other_exchange(self):
        self.current['futures_contracts'].append(dict(self.current['futures_contracts'][1],
                                                        exchange='OTHER', open_interest=9999))
        self.current['quality_metrics']['wind_eod_fields']['directory_contract_count'] += 1
        self.current['futures_contracts'][0]['settle'] = 105
        context, row = self.publish()
        self.assertEqual((context['previous_eod_date'], context['product_eod_date']), (PREVIOUS, DAY))
        self.assertTrue(context['comparable_directory'])
        self.assertEqual(row['monthly_delta'], {'CU2701': -70, 'CU2702': 70})
        self.assertEqual(row['oi'], dict(main='CU2702', main_delta=70, prior_main='CU2701', prior_main_delta=-70,
                                         prior_count=4, current_count=4, comparable_count=2, prior_comparable_oi=90,
                                         current_comparable_oi=90, comparable_delta=0,
                                         largest_increase=['CU2702', 70], largest_decrease=['CU2701', -70],
                                         added=['CU2704'], exited=['CU2612'], missing_oi={'CU2703': ['current']}))
        self.assertEqual(row['curve']['near_minus_next_pct'], 5)
        self.assertAlmostEqual(row['day']['close_vs_prior_close_pct'], 10)
        self.assertAlmostEqual(row['day']['close_vs_prior_settle_pct'], (110 / 90 - 1) * 100)
        self.assertEqual(row['night']['last'], 121)
        self.assertEqual(row['night']['source_timestamp'], self.bar['source_timestamp'])
        self.assertEqual(context['night_session']['trading_date'], NIGHT)
        self.assertFalse(context['night_session']['official_night_close_verified'])
        self.assertAlmostEqual(row['night']['vs_close_pct'], 10)
        self.assertAlmostEqual(row['night']['vs_settle_pct'], 21)
        self.assertIsNone(row['night']['open_interest'])

    def test_missing_unverified_or_nonadjacent_previous_never_invents_oi(self):
        for prior in [None, dict(self.prior, verified=False), dict(self.prior, trade_date='2026-12-09')]:
            self.prior = prior
            context, row = self.publish()
            self.assertFalse(context['comparable_directory'])
            self.assertIsNone(row['monthly_delta'])
            for field in ('added', 'exited', 'prior_main', 'main_delta', 'comparable_count', 'comparable_delta'):
                self.assertIsNone(row['oi'][field])
            self.assertIsNone(row['day']['close_vs_prior_close_pct'])
            self.assertAlmostEqual(row['night']['vs_close_pct'], 10)
        self.current['verified'] = False
        self.assertIsNone(self.publish())
        self.assertFalse((self.root / 'chat/commodity_context.json').exists())

    def test_stale_rows_partial_directory_and_duplicate_keys(self):
        self.current['futures_contracts'][0]['source_trade_date'] = PREVIOUS
        self.prior['futures_contracts'][2]['source_date_match'] = False
        self.prior['quality_metrics']['wind_eod_fields']['directory_contract_count'] = 5
        context, row = self.publish()
        self.assertFalse(context['comparable_directory'])
        self.assertIsNone(row['oi']['added'])
        self.assertIsNone(row['oi']['exited'])
        self.assertEqual(row['oi']['comparable_count'], 0)
        self.assertIsNone(row['oi']['comparable_delta'])
        self.assertEqual(row['oi']['missing_oi']['CU2702'], ['prior'])
        self.assertIsNone(row['curve']['near_minus_next_pct'])
        self.current['futures_contracts'].append(self.current['futures_contracts'][0])
        with self.assertRaisesRegex(ValueError, 'duplicate commodity contract'):
            self.publish()

    def test_night_disallows_different_leg_wrong_session_or_no_trade(self):
        for updates, status in [
            ({'contract': 'CU2705'}, 'missing_contract'),
            ({'trading_date': DAY}, 'date_mismatch'),
            ({'prior_eod_trade_date': PREVIOUS}, 'date_mismatch'),
            ({'source_timestamp': DAY + 'T16:15:00+08:00'}, 'invalid_bar'),
            ({'source_timestamp': '2026-12-12T01:15:00'}, 'invalid_bar'),
            ({'record_state': 'no_night_trade'}, 'no_night_trade'),
        ]:
            self.night['records'][0] = dict(self.bar, **updates)
            _, row = self.publish()
            self.assertEqual(row['night']['status'], status)
            self.assertIsNone(row['night']['vs_close_pct'])
            self.assertIsNone(row['night']['last'])
        self.night['records'][0] = self.bar
        self.report['night_session']['validation_passed'] = False
        self.assertEqual(self.publish()[1]['night']['status'], 'unmatched_session')
        self.report['night_session']['validation_passed'] = True
        self.current['futures_contracts'][1]['close'] = None
        _, row = self.publish()
        self.assertIsNone(row['night']['vs_close_pct'])
        self.assertAlmostEqual(row['night']['vs_settle_pct'], 21)

    def test_stale_parameters_and_option_sample_are_research_only(self):
        self.put('contract_meta.json', dict(trade_date=PREVIOUS, contracts=[
            dict(exchange='SHFE', product='CU', contract='CU2702', source_date=PREVIOUS, multiplier=5)]))
        option = dict(exchange='SHFE', product='CU', trade_date=DAY, source_trade_date=DAY, source_date_match=True,
                      underlying_contract='CU2702', expiry_date='2027-01-20', volume=1, iv_percent=10,
                      delta=-0.4, gamma=0, book_state='two_sided', contract='CU2702P80000')
        shard = dict(trade_date=DAY, exchange='SHFE', product='CU', record_count=3, records=[
            option, dict(option, contract='CU2702C80000', volume=0, iv_percent=None, book_state='one_sided'),
            dict(option, contract='CU2701P81000', underlying_contract='CU2701', volume=None,
                 delta=None, book_state='no_day_ticks')])
        self.put('options/CU.json.gz', shard)
        descriptor = dict(exchange='SHFE', product='CU', path='CU.json.gz', record_count=3,
                          sha256=sha((self.root / 'options/CU.json.gz').read_bytes()))
        index = dict(trade_date=DAY, collection_scope='core_v1', shard_count=1, record_count=3,
                     storage_format='product_shards_gzip', shards=[descriptor])
        self.put('options/latest.json', index)
        context, row = self.publish()
        self.assertEqual(context['execution']['status'], 'research_only')
        self.assertEqual(row['parameters']['status'], 'stale')
        self.assertIsNone(row['parameters']['tick_size'])
        self.assertEqual(context['option_sample']['collection_scope'], 'core_v1')
        self.assertEqual(row['options'], dict(sample=3, positive_volume=1, unknown_volume=1, iv=2, delta=2,
                                              gamma=3, positive_iv=1, positive_delta=1, positive_gamma=1,
                                              historical_two_sided=1, unknown_book_state=0,
                                              underlyings=['CU2701', 'CU2702'], expiries=['2027-01-20'],
                                              main_sample=2, main_positive_volume=1))
        self.assertEqual(context['option_sample']['status'], 'verified')
        self.product['current_contract'] = 'CU2704'
        self.assertEqual(self.publish()[1]['options']['main_sample'], 0)
        for candidate, status in [
            (dict(index, trade_date=PREVIOUS), 'date_mismatch'),
            (dict(index, record_count=4), 'invalid'),
            (dict(index, shards=[dict(descriptor, record_count=4)]), 'invalid'),
            (dict(index, shards=[dict(descriptor, sha256='invalid')]), 'invalid'),
            (dict(index, shards=[dict(descriptor, sha256=None)]), 'unverified'),
        ]:
            self.put('options/latest.json', candidate)
            context, row = self.publish()
            self.assertEqual(context['option_sample']['status'], status)
            self.assertIsNone(row['options'])

    def test_repeated_export_hashes_paging_and_cleanup(self):
        self.current['futures_contracts'].extend(
            dict(self.current['futures_contracts'][0], contract=f'CU{i}') for i in range(2801, 2891))
        self.current['quality_metrics']['wind_eod_fields']['directory_contract_count'] += 90
        with patch('china_commodities.chat_export.MAX_BYTES', 4096):
            self.publish()
            chat = self.root / 'chat'
            first = {p: p.read_bytes() for p in chat.rglob('*.json')}
            self.assertTrue(list((chat / 'commodity_context').glob('*.json')))
            self.assertTrue(all(len(raw) <= 4096 for raw in first.values()))
            self.publish()
            self.assertEqual(first, {p: p.read_bytes() for p in chat.rglob('*.json')})
        del self.current['futures_contracts'][4:]
        self.current['quality_metrics']['wind_eod_fields']['directory_contract_count'] -= 90
        self.publish()
        self.assertFalse(list((chat / 'commodity_context').glob('*.json')))
