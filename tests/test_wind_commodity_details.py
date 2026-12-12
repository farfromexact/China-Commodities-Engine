from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from threading import Barrier
from unittest.mock import Mock, patch

from china_commodities import wind_commodity_details as details
from china_commodities.storage import read_json, write_json_atomic, write_json_gzip_atomic
from china_commodities.wind_daily import ZONE


DAY = '2026-11-26'
CODE = 'CU2701P84000.SHF'


def ticks(times, data):
    return dict(codes=[CODE], fields=details.BOOK_FIELDS.split(','), times=times, data=data)


def futures_snapshot():
    row = dict(exchange='SHFE', product='CU', contract='CU2701', source_code='CU2701.SHF',
               source_trade_date=DAY, source_provider='wind', close=85000)
    return dict(trade_date=DAY, verified=True, source=dict(provider='wind'), futures_contracts=[row],
                warehouse_inventory=[], proxy_basis=[], member_rankings=[],
                commodity_curves=[dict(exchange='SHFE', product='CU', main_contract={'contract':'CU2701'})])


def repaired_options():
    rows = [dict(trade_date=DAY, source_trade_date=DAY, source_date_match=True, source_provider='wind',
                 source_code=f'CU2701P{strike}.SHF', contract=f'CU2701P{strike}', option_type='P',
                 exchange='SHFE', product='CU', strike=strike, underlying_contract='CU2701',
                 expiry_date='2026-12-28', greeks=dict(quality='unavailable'))
            for strike in range(84000, 95000, 1000)]
    return dict(trade_date=DAY, source_provider='wind', collection_scope='core_v1', records=rows)


class CommodityDetailsTests(unittest.TestCase):
    @patch('china_commodities.wind_daily.eod_session_complete', return_value=True)
    def test_deferred_repair_reuses_legacy_books_and_checks_only_eight_per_day(self, _session):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            day_file = root/'snapshots'/(DAY+'.json')
            f = futures_snapshot()
            write_json_atomic(day_file, f)
            write_json_atomic(root/'latest.json', dict(f, latest_extra='preserved'))
            product = dict(exchange='SHFE', product='CU', contract='CU2701', source_code='CU2701.SHF',
                           warehouse_quantity=None, previous_warehouse_quantity=None,
                           vendor_basis=None, long=[], short=[])
            api = Mock(option_book_workers=1)
            api.call.return_value = ticks([DAY+'T14:59:59'], [[5],[6],[1],[2]])
            books = {CODE: details.option_book(api, CODE, DAY)}
            basis = {'CU2701.SHF': None}
            old = dict(schema_version=1, source_provider='wind', trade_date=DAY, previous_trade_date='2026-11-25',
                       checked_after_trade_date=True, execution_ready=False, products=[product], option_books=books,
                       contract_basis=basis, book_scope='core_v1', coverage=details.coverage([product], books, basis))
            write_json_gzip_atomic(details.dated_path(root, DAY), old)
            options = repaired_options()
            with self.assertRaisesRegex(ValueError, 'discard'):
                details.align_repaired_books(root, DAY, dict(options, records=options['records'][1:]))
            details.align_repaired_books(root, DAY, options)
            write_json_gzip_atomic(root/'options/snapshots'/(DAY+'.json.gz'), options)
            latest = read_json(root/'latest.json')
            details.validate_join(root, latest)
            self.assertEqual(latest['latest_extra'], 'preserved')
            self.assertEqual(latest['commodity_details_coverage']['option_book_states'],
                             dict(two_sided=1, deferred=10))
            self.assertEqual(options['records'][0]['bid'], 5)
            self.assertEqual(options['records'][1]['book_state'], 'deferred')
            self.assertIsNone(options['records'][1]['book_source_endpoint'])
            self.assertIsNone(options['records'][1]['book_source_timestamp'])
            now = datetime(2026, 11, 27, 8, tzinfo=ZONE)
            self.assertTrue(details.needs_collection(root, DAY, now))
            checked = []
            def mock_tick(method, code, *args):
                self.assertEqual(method, 'wst')
                self.assertNotIn(code, [CODE, *checked])
                checked.append(code)
                return dict(ticks([DAY+'T14:59:59'], [[4],[5],[2],[3]]), codes=[code])
            api.call.side_effect = mock_tick
            first = details.collect(api, DAY, root)
            self.assertEqual(len(checked), 8)
            self.assertEqual(first['coverage']['option_book_states'], dict(two_sided=9, deferred=2))
            self.assertTrue(details.needs_collection(root, DAY, now))
            second = details.collect(api, DAY, root)
            self.assertEqual(len(checked), 10)
            self.assertEqual(second['coverage']['option_book_states'], dict(two_sided=11))
            self.assertEqual(second['option_books'][CODE], books[CODE])
            self.assertFalse(details.needs_collection(root, DAY, now))

    @patch('china_commodities.wind_daily.eod_session_complete', return_value=True)
    def test_ranking_reasons_are_side_specific_and_validated(self, _session):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_json_atomic(root/'snapshots'/(DAY+'.json'), futures_snapshot())
            api = Mock()
            api.call.side_effect = [
                dict(fields=['date','member_name','ranks','long_position','long_position_increase'],
                     data=[[DAY],['total'],[None],[17],[1]]),
                details.WindUnavailable('Wind wset error: authority denied'),
            ]
            with patch.object(details, 'daily_values', return_value={}):
                payload = details.collect(api, DAY, root)
            product = payload['products'][0]
            self.assertEqual(product['member_rank_status'], dict(long='aggregate_only', short='permission_denied'))
            self.assertEqual(payload['coverage']['member_rank_states'],
                             dict(long={'aggregate_only':1}, short={'permission_denied':1}))
            self.assertEqual(api.call.call_count, 2)
            product['member_rank_status']['long'] = 'reported'
            payload['coverage'] = details.coverage(payload['products'], {}, payload['contract_basis'])
            with self.assertRaisesRegex(ValueError, 'ranking state'):
                details.validate(payload, DAY)

    def test_empty_or_unsupported_ranking_does_not_imply_permission_failure(self):
        api = Mock()
        api.call.side_effect = [dict(data=[]), details.WindUnavailable('unknown reason'),
                                details.WindUnavailable('Wind quota exceeded')]
        for status in ('empty_response', 'query_unavailable', 'quota_exceeded'):
            self.assertEqual(details._member_result(api, 'CU2701.SHF', 'long', DAY), ([], status))

    def test_verified_warehouse_reuse_requires_same_contract_date_and_unit(self):
        sample = dict(source_code='CU2701.SHF',exchange='SHFE',product='CU',contract='CU2701',
                      warehouse_quantity=0,previous_warehouse_quantity=None,vendor_basis=None,long=[],short=[])
        basis = {sample['source_code']:None}
        payload = dict(schema_version=1,source_provider='wind',trade_date=DAY,previous_trade_date='2026-11-25',
                       execution_ready=False,warehouse_field='WindPy.wss.st_stock',
                       warehouse_unit='Wind_native_product_specific',products=[sample],option_books={},
                       contract_basis=basis,coverage=details.coverage([sample],{},basis))
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            where = details.dated_path(root,DAY)
            write_json_gzip_atomic(where,payload)
            match, rolled, saved = dict(sample), dict(sample,contract='CU2702',source_code='CU2702.SHF'), dict(sample,previous_warehouse_quantity=8)
            details.reuse_previous_warehouse(root,DAY,[match,rolled,saved])
            self.assertEqual((match['previous_warehouse_quantity'],match['previous_warehouse_source_endpoint']),(0,'WindPy.wss'))
            self.assertIsNone(rolled['previous_warehouse_quantity'])
            self.assertEqual(saved['previous_warehouse_quantity'],8)
            for key,value in [('trade_date','2026-11-25'),('warehouse_unit','unknown')]:
                write_json_gzip_atomic(where,dict(payload,**{key:value}))
                row = dict(sample)
                details.reuse_previous_warehouse(root,DAY,[row])
                self.assertIsNone(row['previous_warehouse_quantity'])

    def test_two_books_overlap_only_missing_contracts_and_preserve_order(self):
        api = Mock(option_book_workers=2)
        barrier = Barrier(2)
        saved = {'B': {'book_state':'one_sided'}, 'obsolete':{}}
        def get(client, code, day):
            self.assertIs(client, api)
            self.assertEqual(day, DAY)
            self.assertIn(code, ('A','C'))
            barrier.wait(timeout=3)
            return {'code':code}
        with patch.object(details, 'option_book', side_effect=get) as called:
            result = details.option_books(api, ['C','B','A'], DAY, saved)
        self.assertEqual(list(result), ['A','B','C'])
        self.assertEqual(result, {'A':{'code':'A'},'B':saved['B'],'C':{'code':'C'}})
        self.assertEqual(called.call_count, 2)

    def test_summaries_preserve_current_and_previous_quote_sources(self):
        item = dict(exchange='SHFE', product='CU', contract='CU2701', source_code='CU2701.SHF',
                    warehouse_quantity=12, previous_warehouse_quantity=10, previous_warehouse_source_endpoint='WindPy.wsd',
                    vendor_basis=-3, long=[], short=[])
        payload = dict(trade_date=DAY, previous_trade_date='2026-11-25', products=[item],
                       contract_basis={item['source_code']: -3}, warehouse_field='WindPy.wss.st_stock',
                       basis_field='WindPy.wsd.anal_basis', warehouse_unit='Wind_native_product_specific',
                       basis_unit='underlying_contract_price_units')
        warehouse, bases, _ = details.product_summaries(payload, {'futures_contracts': [dict(item, close=80000)]})
        self.assertEqual(warehouse[0]['source_endpoint'], 'WindPy.wss')
        self.assertEqual(warehouse[0]['previous_source_endpoint'], 'WindPy.wsd')
        self.assertEqual(bases[0]['source_endpoint'], 'WindPy.wsd')

    def test_last_tick_preserves_one_side_and_timestamp(self):
        api = Mock()
        api.call.return_value = ticks([DAY+'T14:59:50',DAY+'T14:59:59.500'],
                                      [[5,5],[6,1.7976931348623157e308],[1,2],[1,0]])
        book = details.option_book(api,CODE,DAY)
        self.assertEqual((book['bid'],book['bid_size'],book['ask'],book['book_state']),(5,2,None,'one_sided'))
        self.assertEqual(book['book_source_timestamp'],DAY+'T14:59:59.500000+08:00')
        api.call.assert_called_once()

    def test_no_ticks_in_both_windows_is_observed_absence(self):
        api = Mock()
        api.call.return_value = ticks([], [[],[],[],[]])
        book = details.option_book(api,CODE,DAY)
        self.assertEqual(api.call.call_count,2)
        self.assertEqual(book['book_state'],'no_day_ticks')
        self.assertIsNone(book['book_source_timestamp'])

    def test_wrong_source_day_and_crossed_book(self):
        api = Mock()
        api.call.return_value = ticks(['2026-11-25T14:59:59'], [[7],[6],[1],[2]])
        with self.assertRaises(ValueError):
            details.option_book(api,CODE,DAY)
        api.discard.assert_called_once()
        api.call.return_value['times'] = [DAY+'T14:59:59']
        book = details.option_book(api,CODE,DAY)
        self.assertEqual(book['book_state'],'crossed')
        self.assertIsNone(book['bid'])

    def test_daily_values_distinguish_zero_blank_and_signed_basis(self):
        api = Mock()
        api.call.return_value = dict(codes=['A','B','C'],fields=['ANAL_BASIS'],times=[DAY],data=[[0,None,-4]])
        self.assertEqual(details.daily_values(api,['C','A','B'],'anal_basis',DAY),{'A':0,'B':None,'C':-4})
        api.call.return_value['times'] = ['2026-11-25']
        with self.assertRaises(ValueError):
            details.daily_values(api,['C','A','B'],'anal_basis',DAY)

    def test_members_exclude_totals_and_preserve_missing_change(self):
        api = Mock()
        api.call.return_value = dict(fields=['date','member_name','ranks','long_position','long_position_increase'],
            data=[[DAY]*3,['total','A','B'],[None,1,2],[17,9,8],[1,None,3]])
        rows = details.member_list(api,'CU2701.SHF','long',DAY)
        self.assertEqual([r['member'] for r in rows],['A','B'])
        self.assertIsNone(rows[0]['change'])
        api.call.return_value['data'][2] = [None,1,1]
        with self.assertRaises(ValueError):
            details.member_list(api,'CU2701.SHF','long',DAY)

    def test_only_vendor_blanks_in_a_same_day_publication_get_a_later_recheck(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            now = datetime(2026,11,27,8,tzinfo=ZONE)
            self.assertTrue(details.needs_collection(root,DAY,now))
            product = dict(exchange='SHFE',product='CU',contract='CU2701',source_code='CU2701.SHF',
                           warehouse_quantity=None,previous_warehouse_quantity=0,vendor_basis=-3,long=[],short=[])
            api = Mock()
            api.call.return_value = ticks([], [[],[],[],[]])
            books = {CODE:details.option_book(api,CODE,DAY)}
            basis = {'CU2701.SHF':-3}
            payload = dict(schema_version=1,source_provider='wind',trade_date=DAY,previous_trade_date='2026-11-25',
                           checked_after_trade_date=False,execution_ready=False,products=[product],option_books=books,
                           contract_basis=basis,coverage=details.coverage([product],books,basis))
            path = details.dated_path(root,DAY)
            write_json_gzip_atomic(path,payload)
            f = dict(trade_date=DAY, futures_contracts=[dict(product,source_trade_date=DAY,source_provider='wind')],
                     commodity_curves=[dict(exchange='SHFE',product='CU',main_contract={'contract':'CU2701'})])
            write_json_atomic(root/'snapshots'/(DAY+'.json'),f)
            write_json_gzip_atomic(root/'options/snapshots'/(DAY+'.json.gz'),{'records':[{'source_code':CODE}]})
            self.assertTrue(details.needs_collection(root,DAY,now))
            payload['checked_after_trade_date'] = True
            write_json_gzip_atomic(path,payload)
            self.assertFalse(details.needs_collection(root,DAY,now))
