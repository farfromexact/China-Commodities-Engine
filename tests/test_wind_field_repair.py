"""Regression tests for bounded repairs. Only simulated SDK payloads and temporary data."""
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import pyarrow.parquet as pq

from china_commodities.storage import read_json, write_json_atomic, write_json_gzip_atomic
from china_commodities.wind_availability import fill_fields, normalize_settlements
from china_commodities.wind_daily import DEFAULTS, config, options_observed
from china_commodities.wind_daily_collect import CachedWind, collect_day
from china_commodities.wind_field_audit import (FUTURES, INDEX, OPTIONS, TREASURY, PATHS, attempt_key,
                                                dated_rows, extend_field_plan, field_gaps, scan_fields)
from china_commodities.wind_field_repair import RepairBudget, run_repair
from china_commodities import index_analytics, wind_index, wind_treasury
from test_wind_availability import PartialTreasury
from test_wind_daily_collect import CATALOG, FakeWind, response
from test_wind_index import IndexWind
from test_wind_rates import RatesWind

DAY = '2026-11-13'
NEXT = '2026-11-16'


class GapWind(FakeWind):
    def wsd(self, code, fields, start, end, options):
        result = super().wsd(code, fields, start, end, options)
        for i, field in enumerate(fields.split(',')):
            if field == 'settle' and code.endswith('.GFE'):
                result.Data[i][0] = 0
            if field in ('delta','gamma','us_impliedvol') and code.startswith('AU'):
                result.Data[i][0] = None
        return result


class Batch:
    def __init__(self):
        self.calls = []
        self.values = dict(close=101.,settle=100.,pre_settle=100.,volume=1.,oi=25.,us_impliedvol=.25,
                           delta=-.3,gamma=0.)

    def wsd(self, codes, field, start, end, options):
        self.calls.append((field,codes))
        return response([field.upper()], [[self.values[field]] for _ in codes.split(',')],
                        codes=codes.split(','), times=[datetime.fromisoformat(start)])

    def wset(self, name, params):
        self.calls.append((name,params))
        return FakeWind().wset(name,params)


class RepairTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.sdk = Batch()
        self.api = CachedWind(self.sdk,self.root/'raw',lambda:None,0)
        self.budget = RepairBudget(self.api,DEFAULTS)

    def plan(self, settings=DEFAULTS, checked=None, **extra):
        work = dict(latest_completed_eod=DAY, history_tasks=[], has_work=False, **extra)
        return extend_field_plan(work,self.root,settings,checked or {},())

    def sample(self):
        write_json_atomic(self.root/'snapshots/2026-11-12.json',
                          dict(trade_date='2026-11-12',futures_contracts=[]))
        collect_day(CachedWind(GapWind(),self.root/'initial',lambda:None,0), DAY, self.root,
                    self.root/'normal',catalog=CATALOG)

    def test_one_launch_adds_only_failed_product_after_repair_and_never_requests_books(self):
        self.sample()
        before, old = dated_rows(self.root,DAY,OPTIONS)
        self.assertEqual(before['coverage']['failed_products'],['GFEX:SI'])
        tasks = self.plan()['field_repairs']
        self.assertEqual([task['module'] for task in tasks], [FUTURES,OPTIONS])
        for task in tasks:
            result = run_repair(self.budget, DAY, self.root, task, catalog=CATALOG)
        self.assertEqual(result['added_products'], ['GFEX:SI'])
        self.assertEqual(self.budget.used, 13)
        self.assertEqual(self.sdk.calls[0],('settle','SI2701.GFE'))
        self.assertEqual(read_json(self.root/'latest.json')['futures_contracts'][-1]['raw_zero_fields'],['settle'])
        self.assertEqual([call[0] for call in self.sdk.calls[1:4]],['us_impliedvol','delta','gamma'])
        self.assertEqual([v for method,v in self.sdk.calls if method=='optionchain'],
                         ['date='+DAY+';us_code=SI2701.GFE;option_var=all;call_put=all'])
        self.assertTrue(all('.GFE' in v for _,v in self.sdk.calls[5:]))
        new, rows = dated_rows(self.root,DAY,OPTIONS)
        self.assertTrue(options_observed(new,DAY,CATALOG))
        self.assertTrue(new['coverage']['scope_complete'])
        self.assertTrue(old.keys() < rows.keys())
        for code,row in old.items():
            self.assertEqual(row['close'],rows[code]['close'])
            if code.startswith('AU'):
                self.assertEqual(rows[code]['greeks']['vendor'],dict(iv_percent=25.,delta=-.3,gamma=0.))
        self.assertEqual(read_json(self.root/f'wind_daily/completed/{DAY}.json')['option_product_count'],5)
        self.assertEqual(read_json(self.root/'options/latest.json')['quote_contract_count'],len(rows))
        self.assertFalse(self.plan()['has_work'])
        futures = read_json(self.root/'latest.json')
        main = next(c['main_contract'] for c in futures['commodity_curves'] if c['product']=='SI')
        self.assertEqual(main['settle_return_pct'],0.)
        history = pq.ParquetFile(self.root/'history/futures.parquet').read().to_pylist()
        self.assertEqual([r['settle'] for r in history if r['contract']=='SI2701'],[100.])

    def test_zero_and_null_response_do_not_publish_or_overwrite_and_later_request_bypasses_cache(self):
        self.sample()
        task = self.plan()['field_repairs'][0]
        path = self.root/PATHS[FUTURES].format(DAY)
        before = path.read_bytes()
        for value in (None,0.,1.7976931348623157e308):
            self.sdk.values['settle'] = value
            self.assertEqual(run_repair(self.budget,DAY,self.root,task,catalog=CATALOG)['updated_fields'],0)
            self.assertEqual(path.read_bytes(),before)
        self.sdk.values['settle'] = 100.
        self.assertEqual(run_repair(self.budget,DAY,self.root,task,catalog=CATALOG)['updated_fields'],1)
        self.assertEqual(len(self.sdk.calls),4)

    def test_older_option_repair_preserves_newer_latest_shards_and_surface(self):
        self.sample()
        latest = self.root/'options/latest.json'
        write_json_atomic(latest,dict(trade_date=NEXT))
        paths = [latest,self.root/'options/surface_latest.json',*list((self.root/'options/latest_shards').rglob('*.gz'))]
        contents = [path.read_bytes() for path in paths]
        task = self.plan()['field_repairs'][1]
        result = run_repair(self.budget,DAY,self.root,task,catalog=CATALOG)
        self.assertGreater(result['updated_fields'],0)
        self.assertEqual(result['added_products'],[])
        self.assertEqual([path.read_bytes() for path in paths],contents)
        self.assertEqual(self.budget.used,3)
        changed = read_json(self.root/PATHS[OPTIONS].format(DAY))
        self.assertEqual(changed['quality']['research_fields']['positive_volume']['iv_percent']['coverage'],1.)

    def test_missing_volume_only_batches_nulls_and_resumes_after_budget(self):
        rows = {f'C{i:03}': dict(volume=None, settle=100.) for i in range(226)}
        rows['zero'] = dict(volume=0, settle=None)
        rows['valid'] = dict(volume=7, settle=100., iv_percent=20., delta=.2, gamma=0.)
        targets, _ = field_gaps(OPTIONS, rows, {})
        self.assertEqual(targets, {'volume': sorted(rows)[:226]})
        limited = RepairBudget(self.api, dict(DEFAULTS, max_field_requests_per_run=1))
        self.sdk.values['volume'] = 0.
        self.assertEqual(fill_fields(limited, DAY, rows, targets, {}), 200)
        remaining, _ = field_gaps(OPTIONS, rows, {})
        self.assertEqual(remaining, {'volume': targets['volume'][200:]})
        self.assertEqual(fill_fields(self.budget, DAY, rows, remaining, {}), 26)
        self.assertEqual([len(c.split(',')) for _, c in self.sdk.calls], [200, 26])
        self.assertEqual(field_gaps(OPTIONS, rows, {})[0], {})
        self.assertEqual(rows['valid']['volume'], 7)

    def test_volume_repair_rechecks_only_confirmed_trades_and_updates_history(self):
        self.sample()
        snapshot, rows = dated_rows(self.root, DAY, OPTIONS)
        codes = sorted(c for c in rows if c.startswith('AU'))
        for code in codes:
            rows[code]['volume'] = None
        path = self.root/PATHS[OPTIONS].format(DAY)
        write_json_gzip_atomic(path, snapshot)
        task = next(t for t in self.plan()['field_repairs'] if t['module'] == OPTIONS)
        self.assertEqual(task['fields'], {'volume': len(codes)})
        before = path.read_bytes()
        self.sdk.values['volume'] = None
        self.assertEqual(run_repair(self.budget, DAY, self.root, task, catalog=CATALOG)['updated_fields'], 0)
        self.assertEqual(self.sdk.calls, [('volume', ','.join(codes))])
        self.assertEqual(path.read_bytes(), before)

        original = self.sdk.wsd
        def mixed(batch, field, *args):
            result = original(batch, field, *args)
            if field == 'volume':
                result.Data[0] = [5., 0.] + [None] * (len(codes) - 2)
            return result

        self.sdk.wsd = mixed
        self.sdk.calls.clear()
        result = run_repair(self.budget, DAY, self.root, task, catalog=CATALOG)
        self.assertEqual(result['updated_fields'], 5)
        self.assertEqual(self.sdk.calls, [('volume', ','.join(codes)),
                          ('us_impliedvol', codes[0]), ('delta', codes[0]), ('gamma', codes[0])])
        after, repaired = dated_rows(self.root, DAY, OPTIONS)
        self.assertEqual([repaired[c]['volume'] for c in codes], [5., 0.] + [None] * (len(codes) - 2))
        missing = after['coverage']['field_availability']['missing_by_field']
        self.assertEqual(missing.get('volume', []), codes[2:])
        self.assertEqual(after['quality']['research_fields']['positive_volume']['iv_percent']['coverage'], 1.)
        partition = next((self.root/'options/history').rglob(f'{DAY}.parquet'))
        history = {r['contract']:r['volume'] for r in pq.ParquetFile(partition).read().to_pylist()}
        for code in codes:
            self.assertEqual(history[repaired[code]['contract']], repaired[code]['volume'])

    def test_rotation_skip_whole_day_and_disabled_budgets(self):
        self.sample()
        limited = dict(DEFAULTS, max_field_tasks_per_run=1)
        first, = self.plan(limited)['field_repairs']
        following, = self.plan(limited,{attempt_key(first):'2026-11-15'})['field_repairs']
        self.assertNotEqual(first['module'],following['module'])
        self.assertFalse(self.plan(full_dates=[DAY])['has_work'])
        for key in ('max_field_tasks_per_run','max_field_requests_per_run','max_field_repair_seconds'):
            self.assertFalse(self.plan(dict(DEFAULTS,**{key:0}))['has_work'])
            for bad in (True,-1,1.5,121):
                path = self.root/'config.json'
                write_json_atomic(path,{key:bad})
                with self.assertRaisesRegex(ValueError,key):
                    config(path)

    def test_treasury_oi_repair_refreshes_following_trading_day_without_replaying_it(self):
        for day, sdk in ((DAY,PartialTreasury()),(NEXT,RatesWind())):
            wind_treasury.collect_eod(CachedWind(sdk,self.root/day,lambda:None,0),day,self.root)
        self.sdk.values.update(settle=99.5,oi=91.)
        result = run_repair(self.budget,DAY,self.root,dict(module=TREASURY,next_date=NEXT))
        self.assertGreater(result['updated_fields'],0)
        latest = read_json(self.root/'treasury_futures/latest.json')
        self.assertEqual(latest['trade_date'], NEXT)
        self.assertEqual(latest['products']['TL']['total_oi_change'],18.)
        self.assertEqual([field for field,_ in self.sdk.calls],['settle','oi'])

    def test_incremental_pricing_migrates_old_data_and_matches_full_history(self):
        api = CachedWind(IndexWind(),self.root/'cache',lambda:None,0)
        for day in ('2026-11-12',DAY,NEXT):
            wind_index.collect_eod(api,day,self.root,include_books=False,refresh_analytics=False)
        root = self.root/'index_derivatives'
        old_path = root/'snapshots'/f'{DAY}.json'
        old = read_json(old_path)
        old['analytics'].update(analytics_version='delta_quality_v2',price_basis=index_analytics.LEGACY_PRICE_BASIS)
        write_json_atomic(old_path,old)
        with patch.object(index_analytics,'analyze',wraps=index_analytics.analyze) as price:
            wind_index.rebuild_analytics(self.root,changed_days=set())
            self.assertEqual([call.args[1] for call in price.call_args_list],[DAY,NEXT])
        before = {p:p.read_bytes() for p in root.rglob('*.json')}
        with patch.object(index_analytics,'analyze',side_effect=AssertionError('no quotes changed')):
            wind_index.rebuild_analytics(self.root,changed_days=set())
        wind_index.rebuild_analytics(self.root)
        self.assertEqual(before,{p:p.read_bytes() for p in root.rglob('*.json')})

    def test_same_contract_adjacent_trading_day_only_never_imports_next_day_value(self):
        self.sample()
        day_path = self.root/PATHS[FUTURES].format(DAY)
        snapshot = read_json(day_path)
        for row in snapshot['futures_contracts']:
            row.update(trade_date=NEXT, source_trade_date=NEXT,pre_settle=101.)
        snapshot['trade_date'] = NEXT
        write_json_atomic(self.root/PATHS[FUTURES].format(NEXT),snapshot)
        entries = scan_fields(self.root,NEXT)['entries']
        item = next(e for e in entries if e['date']==DAY and e['module']==FUTURES)
        self.assertEqual(item['settlement']['mismatch_count'],4)
        self.assertEqual(item['settlement']['missing'],1)
        task = dict(module=FUTURES,next_date=NEXT)
        self.sdk.values['settle'] = 102.
        self.assertFalse(run_repair(self.budget,DAY,self.root,task,catalog=CATALOG)['updated_fields'])
        self.sdk.values['settle'] = 101.
        self.assertEqual(run_repair(self.budget,DAY,self.root,task,catalog=CATALOG)['updated_fields'],5)
        self.assertEqual(read_json(day_path)['futures_contracts'][0]['settlement_revision']['original'],100.)
        self.assertEqual(scan_fields(self.root,NEXT)['mismatch_count'],0)
        # A missing session must break the comparison, including across a weekend.
        write_json_atomic(self.root/PATHS[FUTURES].format(NEXT),{})
        later = '2026-11-17'
        for row in snapshot['futures_contracts']:
            row.update(trade_date=later,source_trade_date=later,pre_settle=99.)
        snapshot['trade_date'] = later
        write_json_atomic(self.root/PATHS[FUTURES].format(later),snapshot)
        self.assertFalse(scan_fields(self.root,later)['mismatch_count'])

    def test_budget_applies_to_batches_and_stops_before_new_call(self):
        rows = {str(k):dict(settle=None) for k in range(401)}
        budget = RepairBudget(self.api,dict(DEFAULTS,max_field_requests_per_run=2))
        self.assertEqual(fill_fields(budget,DAY,rows,{'settle':list(rows)},{}),400)
        self.assertIsNone(rows['400']['settle'])
        self.assertEqual(len(self.sdk.calls),2)
        with patch('china_commodities.wind_field_repair.time.monotonic', return_value=self.budget.deadline):
            self.assertEqual(fill_fields(self.budget,DAY,rows,{'settle':['400']},{}),0)
        self.assertEqual(len(self.sdk.calls),2)

    def test_do_not_retry_no_trade_ohlc_or_greeks_and_preserve_raw_zeros(self):
        row = dict(volume=0, option_type='P',settle=0.,pre_settle=0.,close=None)
        self.assertTrue(normalize_settlements(row))
        self.assertFalse(normalize_settlements(row))
        self.assertEqual(row['raw_zero_fields'],['pre_settle','settle'])
        self.assertEqual(field_gaps(OPTIONS,{'A':row},{})[0],{})
        traded = dict(row,volume=1.,delta=-.1,iv_percent=0.,gamma=0.)
        self.assertEqual(field_gaps(OPTIONS,{'A':traded},{})[0],{'settle':['A'],'iv_percent':['A']})
        self.assertNotIn('close',field_gaps(INDEX,{'A':row},{})[0])
        self.assertNotIn('open',field_gaps(TREASURY,{'T':dict(volume=0)},{})[0])

    def test_wrong_source_day_and_duplicate_identifiers_are_never_repaired(self):
        self.sample()
        path = self.root/PATHS[OPTIONS].format(DAY)
        snapshot = read_json(path)
        row = snapshot['records'][0]
        row['source_trade_date'] = NEXT
        write_json_gzip_atomic(path,snapshot)
        self.assertFalse(dated_rows(self.root,DAY,OPTIONS)[1])
        row['source_trade_date'] = DAY
        snapshot['records'].append(row)
        write_json_gzip_atomic(path,snapshot)
        self.assertFalse(dated_rows(self.root,DAY,OPTIONS)[1])
        self.assertFalse(self.sdk.calls)
