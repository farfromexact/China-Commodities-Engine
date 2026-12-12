"""Focused checks for the foreground collect-and-push entry."""
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch
from scripts import run_wind_daily as runner
from china_commodities.wind_daily import DEFAULTS
from china_commodities.storage import write_json_atomic


class DailyRunTests(unittest.TestCase):
    def test_unavailable_module_does_not_block_other_data(self):
        from china_commodities.wind_availability import WindUnavailable
        self.work.update(night_date=None,index_dates=['2026-11-13'],treasury_dates=['2026-11-13'])
        self.index_eod.side_effect=WindUnavailable('no dated Wind observation')
        outcome=runner.once(DEFAULTS,self.cache)
        self.assertEqual(outcome['unavailable'],[('index_eod','2026-11-13')])
        self.treasury_eod.assert_called_once()
        self.publisher.prepare.assert_called_once()

    def setUp(self):
        stack = self.enterContext(ExitStack())
        self.root = Path(stack.enter_context(TemporaryDirectory()))
        self.cache = self.root / 'cache'
        self.cache.mkdir()
        write_json_atomic(self.root / 'data/latest.json', {'trade_date': '2026-11-12'})
        self.work = dict(start_date='2026-11-12', verified_dates=[], has_work=True,
                         full_dates=[], night_date='2026-11-13', remaining_dates=[])
        self.publisher = MagicMock()
        self.publisher.recover.return_value = False
        self.sdk = MagicMock()
        self.sdk.start.return_value.ErrorCode = 0
        self.sdk.isconnected.return_value = True
        for name, value in [('ROOT', self.root), ('Publisher', self.publisher), ('plan', self.work),
                            ('git', 'base'), ('load_wind', self.sdk), ('validate_snapshot', [])]:
            if name == 'ROOT':
                stack.enter_context(patch.object(runner, name, value))
            else:
                stack.enter_context(patch.object(runner, name, return_value=value))
        self.collect = stack.enter_context(patch.object(runner, 'collect_day', return_value={'date':'2026-11-13'}))
        stack.enter_context(patch.object(runner, 'publish_report_input'))
        self.index_eod = stack.enter_context(patch.object(runner, 'collect_index_eod', return_value={'mode':'index_derivatives_eod'}))
        self.index_intraday = stack.enter_context(patch.object(runner, 'collect_index_intraday', return_value={'mode':'index_derivatives_intraday'}))
        self.treasury_eod = stack.enter_context(patch.object(runner,'collect_treasury_eod',return_value={'mode':'treasury_eod'}))
        self.treasury_intraday = stack.enter_context(patch.object(runner,'collect_treasury_intraday',return_value={'mode':'treasury_intraday'}))
        self.funding_eod = stack.enter_context(patch.object(runner,'collect_funding_eod',return_value={'mode':'funding_eod','coverage_complete':True}))
        self.funding_intraday = stack.enter_context(patch.object(runner,'collect_funding_intraday',return_value={'mode':'funding_intraday'}))
        stack.enter_context(patch.object(runner, 'emit'))

    def test_direct_start_collects_and_pushes_without_signals_or_enabled_flag(self):
        result = runner.once(dict(DEFAULTS, enabled=False), self.cache)
        self.assertEqual(result['phase'], 'published')
        self.sdk.start.assert_called_once_with(waitTime=15)
        self.assertTrue(self.collect.call_args.kwargs['night_only'])
        self.publisher.prepare.assert_called_once()
        self.assertEqual(self.publisher.recover.call_count, 2)
        self.assertFalse((self.cache / 'progress.json').exists())
        self.sdk.stop.assert_not_called()

    def test_up_to_date_does_not_connect_wind(self):
        self.work.update(has_work=False, night_date=None)
        self.assertEqual(runner.once(DEFAULTS, self.cache)['phase'], 'up_to_date')
        self.sdk.start.assert_not_called()
        self.publisher.prepare.assert_not_called()

    def test_only_negative_repair_responses_do_not_publish_but_rotate_the_queue(self):
        self.work.update(night_date=None,field_repairs=[
            dict(module='commodity_futures',date='2026-11-12'),
            dict(module='commodity_options',date='2026-11-12')])

        def empty(budget, day, stage, task):
            budget.remaining -= 1
            budget.used += 1
            return dict(mode='field_repair', date=day, updated_fields=0)
        with patch.object(runner,'run_repair',side_effect=empty) as repair:
            result=runner.once(dict(DEFAULTS,max_field_requests_per_run=1),self.cache)
        self.assertEqual(result['phase'],'no_new_fields')
        repair.assert_called_once()
        self.assertEqual(list(runner.read_json(self.cache/'field-checks.json')),['2026-11-12/commodity_futures'])
        self.publisher.prepare.assert_not_called()

    def test_plan_never_loads_the_sdk_or_publisher(self):
        with patch.object(runner,'load_wind') as sdk, patch.object(runner,'Publisher') as publisher:
            self.assertEqual(runner.main(['--plan']),0)
            sdk.assert_not_called()
            publisher.assert_not_called()

    def test_only_restored_product_publishes_and_catchup_disables_additional_repairs(self):
        self.work.update(night_date=None,field_repairs=[dict(module='commodity_options',date='2026-11-12')])
        with patch.object(runner,'run_repair',return_value=dict(mode='field_repair',
                          updated_fields=0,added_products=['GFEX:SI'])):
            self.assertEqual(runner.once(DEFAULTS,self.cache)['phase'],'published')
        self.publisher.prepare.assert_called_once()
        self.work.update(has_work=False)
        runner.once(DEFAULTS,self.cache,attempted={('field_budget','used')})
        self.assertFalse(runner.plan.call_args.kwargs['include_fields'])

    def test_history_does_not_call_full_commodity_batch_or_index_books(self):
        self.work.update(night_date=None,history_tasks=[
            dict(module='commodity_futures',date='2026-11-04'),
            dict(module='index_derivatives',date='2026-11-10')])
        with patch.object(runner,'collect_futures_history',return_value={'mode':'futures_history'}) as history:
            runner.once(DEFAULTS,self.cache)
        history.assert_called_once()
        self.collect.assert_not_called()
        self.assertFalse(self.index_eod.call_args.kwargs['include_books'])

    def test_history_allowance_is_not_reset_by_daily_catchup_loop(self):
        with patch.object(runner,'config',return_value=DEFAULTS), \
             patch.object(runner,'once',side_effect=[
                 dict(phase='published',plan={'remaining_dates':['2026-11-13']}),
                 dict(phase='published',plan={'remaining_dates':[], 'deferred_history_tasks':[{'date':'old'}]})]) as once, \
             patch.object(runner,'save_timing'):
            try:
                self.assertEqual(runner.main([]),0)
                self.assertEqual([c.kwargs['history_budget'] for c in once.call_args_list],[2,0])
            finally:
                runner.TRACE=None

    def test_quota_stops_before_another_catchup_batch(self):
        result=dict(phase='published',wind_stop_reason='Wind quota exceeded',plan={'remaining_dates':['2026-11-13']})
        with patch.object(runner,'config',return_value=DEFAULTS), patch.object(runner,'once',return_value=result) as once, \
             patch.object(runner,'emit'), patch.object(runner,'save_timing'), patch.object(runner,'TRACE',None):
            self.assertEqual(runner.main([]),0)
            once.assert_called_once()

    def test_index_only_backfill_uses_same_publisher_and_blocks_partial_failure(self):
        self.work.update(night_date=None,index_dates=['2026-11-13'])
        runner.once(DEFAULTS,self.cache)
        self.collect.assert_not_called()
        self.index_eod.assert_called_once()
        self.publisher.prepare.assert_called_once()
        self.publisher.prepare.reset_mock()
        self.index_eod.side_effect=ValueError('index source date mismatch')
        with self.assertRaisesRegex(ValueError,'index source date'):
            runner.once(DEFAULTS,self.cache)
        self.publisher.prepare.assert_not_called()

    def test_bad_data_never_publishes(self):
        self.collect.side_effect = ValueError('wrong source date')
        with self.assertRaisesRegex(ValueError, 'wrong source date'):
            runner.once(DEFAULTS, self.cache)
        self.publisher.prepare.assert_not_called()

    def test_treasury_and_partial_funding_publish_with_explicit_retry_deferral(self):
        self.work.update(night_date=None,treasury_dates=['2026-11-13'],funding_dates=['2026-11-13'])
        self.funding_eod.return_value=dict(mode='funding_eod',date='2026-11-13',coverage_complete=False,available=11,expected=12)
        result=runner.once(DEFAULTS,self.cache)
        self.treasury_eod.assert_called_once()
        self.funding_eod.assert_called_once()
        self.assertEqual(result['deferred_funding_dates'],['2026-11-13'])
        self.publisher.prepare.assert_called_once()
        self.sdk.stop.assert_not_called()

    def test_rates_intraday_runs_when_commodity_already_closed(self):
        self.work.update(night_date=None,treasury_intraday={'cutoff':'treasury_cutoff'},funding_intraday={'cutoff':'repo_cutoff'})
        runner.once(DEFAULTS,self.cache)
        self.treasury_intraday.assert_called_once()
        self.funding_intraday.assert_called_once()
        self.index_intraday.assert_not_called()

    def test_login_failure_does_not_collect(self):
        self.sdk.start.return_value.ErrorCode = -1
        with self.assertRaisesRegex(RuntimeError, 'Wind'):
            runner.once(DEFAULTS, self.cache)
        self.collect.assert_not_called()
        self.publisher.prepare.assert_not_called()

    def test_unwritable_status_does_not_block_publishing(self):
        original = runner.write_json_atomic
        def write(path, payload):
            if path.name == 'status.json':
                raise PermissionError('locked display file')
            original(path, payload)
        with patch.object(runner, 'write_json_atomic', side_effect=write):
            self.assertEqual(runner.once(DEFAULTS, self.cache)['phase'], 'published')
        self.publisher.prepare.assert_called_once()

    def test_pending_push_failure_stops_before_new_requests(self):
        self.publisher.recover.side_effect = RuntimeError('push unavailable')
        with self.assertRaisesRegex(RuntimeError, 'push unavailable'):
            runner.once(DEFAULTS, self.cache)
        self.sdk.start.assert_not_called()

    def test_intraday_uses_fixed_cutoff_and_same_auto_publisher(self):
        from datetime import datetime
        from china_commodities.wind_daily import ZONE, intraday_window
        launch=datetime(2026,11,13,14,59,tzinfo=ZONE)
        self.work.update(intraday=intraday_window(launch),night_date=None)
        with patch.object(runner,'collect_intraday',return_value={'mode':'intraday'}) as collect:
            result=runner.once(DEFAULTS,self.cache,now=launch)
        self.assertEqual(result['phase'],'published')
        self.assertEqual(collect.call_args.args[1]['cutoff'],'2026-11-13T14:50:00+08:00')
        self.collect.assert_not_called()
        self.publisher.prepare.assert_called_once()
