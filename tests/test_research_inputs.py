"""Regression for Friday's EOD data under the following Monday's night-session header."""
from copy import deepcopy
import unittest

from china_commodities.research_inputs import (
    REFERENCE, contract_terms, funding_repeats, index_inputs, observed_multiplier,
)


DAY = '2026-12-18'


def sample(key, multiplier, unit):
    exchange, product = key.split(':')
    return dict(exchange=exchange, product=product, contract=product+'2701', source_date=DAY,
                vendor='wind', wind_wss=dict(source='WindPy.wss', contractmultiplier=multiplier, punit=unit))


class ResearchTests(unittest.TestCase):
    def test_units_and_tick_sources(self):
        for rule in REFERENCE['products'].values():
            self.assertGreater(rule['tick_size'], 0)
            self.assertTrue(REFERENCE['sources'][rule['tick_source']].startswith('https://'))
        for key, value, unit in [('DCE:BZ',30,'人民币元/吨'), ('DCE:EB',5,'元/吨'),
                                 ('DCE:JD',10,'人民币元/500千克'), ('INE:EC',50,'指数点'),
                                 ('SHFE:RB',10,'元/吨'), ('INE:SC',1000,'人民币元/桶')]:
            self.assertEqual(observed_multiplier(sample(key,value,unit)), value)
            self.assertIsNone(observed_multiplier(sample(key,value*2,unit)))
            self.assertIsNone(observed_multiplier(sample(key,value,'元/克')))
        self.assertIsNone(observed_multiplier(sample('SHFE:EC',50,'指数点')))
        self.assertIsNone(observed_multiplier(sample('DCE:JD',10,'元/吨')))

    def test_same_day_both_fields_and_exact_main_only(self):
        screen = dict(trade_date='2026-12-21',product_eod_date=DAY,
                      columns=['product_key','current_contract'],rows=[['INE:EC','EC2701']])
        fields = {k: dict(status='observed', observed_at=DAY+'T17:05:00+08:00')
                  for k in ('punit','contractmultiplier')}
        row = sample('INE:EC',50,'指数点')
        data = dict(scope_verified=True,trade_date=DAY,contracts=[row,dict(row,contract='EC2702')],
                    wind_contract_metadata=dict(directory_date=DAY,wss_fields=fields))
        old = deepcopy(data)
        terms, context = contract_terms(screen,data,{})
        self.assertEqual(old, data)
        self.assertEqual(terms['trade_date'], DAY)
        self.assertEqual(terms['products']['INE:EC']['tick_value_cny_reference'], 25.)
        self.assertEqual([r.get('multiplier') for r in context['contracts']], [50, None])
        self.assertNotIn('tick_size', context['contracts'][0])
        for change in [dict(carried_forward=True),dict(is_stale=True),dict(source_date='2026-12-17'),
                       dict(multiplier=5),dict(contract='EC2703')]:
            test = dict(data, contracts=[dict(row,**change)])
            self.assertEqual(contract_terms(screen,test,{})[0]['observed_count'],0)
        fields['punit']['observed_at'] = DAY+'T23:00:00-05:00'
        self.assertEqual(contract_terms(screen,data,{})[0]['observed_count'],0)

    def test_group_repetition_requires_three_valid_comparisons(self):
        rows = [dict(key='DR'+tenor, source_date_verified=True,source_trade_date=DAY,record_state='ok',
                     changes_bp={'1d':0.},rate_percent=1.2) for tenor in ('001','007','014')]
        payload = dict(trade_date=DAY,records=rows)
        self.assertEqual(funding_repeats(payload)['review_groups'],['DR'])
        for change, expected in [(1e-10,False),(None,None)]:
            rows[0]['changes_bp']['1d'] = change
            result = funding_repeats(payload)
            self.assertEqual(result['review_groups'],[])
            self.assertIs(result['repeat_close']['DR001'],expected)

    def test_basis_is_percent_and_etf_repeat_is_not_zero_flow(self):
        main = dict(source_trade_date=DAY,contract='IF2703',source_date_match=True,close=990.)
        spot = dict(source_trade_date=DAY,source_code='000300.SH',close=1000.)
        etf = dict(total_shares_raw=100,previous_total_shares_raw=100,share_change_raw=0)
        payload = dict(trade_date=DAY,futures={'IF':dict(main_contract=main,cash_basis_pct=-.01)},
                       cash_market=dict(indices={'IF':spot},etfs={'IF':etf}))
        view = index_inputs(payload,DAY)
        self.assertEqual(view['main_basis']['IF']['basis_pct'],-1.)
        self.assertTrue(view['etfs']['IF']['repeat_shares'])
        self.assertFalse(view['etfs']['IF']['flow_available'])
        spot['source_trade_date'] = '2026-12-17'
        self.assertFalse(index_inputs(payload,DAY)['main_basis'])
