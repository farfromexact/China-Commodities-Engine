"""Offline, date-bound research views. No vendor calls or snapshot edits."""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path

from .index_analytics import finite, positive
from .trading_calendar import previous_trading_day


REFERENCE = json.loads((Path(__file__).resolve().parents[2] / 'config' /
                        'contract_terms.json').read_text(encoding='utf-8'))


def observed_multiplier(record):
    """CNY per lot for one quote increment of 1. Not necessarily tonnes per lot."""
    rule = REFERENCE['products'].get(f"{record['exchange']}:{record['product']}")
    raw = record.get('wind_wss') or {}
    unit, value = raw.get('punit'), raw.get('contractmultiplier')
    if not rule or raw.get('source') != 'WindPy.wss' or not positive(value):
        return None
    expected = rule['quote_unit']
    valid_units = (expected, '人民币' + expected) if expected.startswith('元/') else (expected,)
    if unit in valid_units and value == rule['multiplier']:
        return value
    return None


def _same_day(field, day):
    try:
        stamp = datetime.fromisoformat(field['observed_at'])
        return (field.get('status') == 'observed' and stamp.tzinfo is not None and
                str(stamp.astimezone(timezone(timedelta(hours=8))).date()) == day)
    except (KeyError, ValueError, TypeError):
        return False


def contract_terms(screen, metadata, index):
    """Re-interpret original same-day WSS fields even for exports made before unit normalization."""
    day = screen['product_eod_date']
    summary = metadata.get('wind_contract_metadata') or {}
    fields = summary.get('wss_fields', {})
    verified = (day and day == metadata.get('trade_date') == summary.get('directory_date')
                and metadata.get('scope_verified') is True
                and all(_same_day(fields.get(k, {}), day) for k in ('punit', 'contractmultiplier')))
    mains = {r['product_key']: r['current_contract']
             for r in (dict(zip(screen['columns'], row)) for row in screen['rows'])}
    rows = {}
    reference = bool(day and day >= REFERENCE['reference_date'])
    contracts = []
    for row in metadata.get('contracts', []):
        contracts.append(row)
        key = f"{row.get('exchange')}:{row.get('product')}"
        if not row.get('contract') or mains.get(key) != row['contract']:
            continue
        if key in rows:
            raise ValueError(f'duplicate contract terms for {key}')
        rule = REFERENCE['products'].get(key, {})
        value = None
        if (verified and row.get('vendor') == 'wind' and not row.get('is_stale')
                and not row.get('carried_forward') and row.get('source_date') == day):
            value = observed_multiplier(row)
            if row.get('multiplier') not in (None, value):
                value = None
            contracts[-1] = dict(row, multiplier=value)
        tick = rule.get('tick_size') if reference and value is not None else None
        unit = rule.get('quote_unit') if value else None
        lot_size, lot_unit = None, None
        if unit == '元/500千克':
            lot_size, lot_unit = value / 2, '吨'
        elif unit and unit.startswith('元/'):
            lot_size, lot_unit = value, unit[2:]
        rows[key] = dict(contract=row['contract'], multiplier=value,
                         quote_unit=unit, lot_size=lot_size, lot_unit=lot_unit,
                         tick_size_reference=tick, tick_source=rule.get('tick_source') if tick else None,
                         tick_value_cny_reference=float(Decimal(str(tick))*Decimal(str(value))) if tick else None)
    result = dict(schema_version=1, trade_date=day, source_index=index, wss_fields=fields,
                  reference={k: v for k, v in REFERENCE.items() if k != 'products'} if reference else None,
                  scope='research_only', multiplier_unit='CNY_per_lot_per_quote_point',
                  warning='Check current tick, limits and margins for the exact contract. JD quotes per 500 kg.',
                  main_count=len(mains), observed_count=sum(r['multiplier'] is not None for r in rows.values()),
                  products=rows)
    return result, dict(metadata, contracts=contracts)


def funding_repeats(payload):
    day = payload.get('trade_date')
    try:
        previous = str(previous_trading_day(date.fromisoformat(day)))
    except (TypeError, ValueError):
        previous = None
    flags = {}
    for row in payload.get('records', []):
        change = row.get('changes_bp', {}).get('1d')
        comparable = (previous and row.get('record_state') == 'ok' and row.get('source_trade_date') == day
                      and row.get('source_date_verified') is True and finite(row.get('rate_percent'))
                      and finite(change))
        flags[row['key']] = change == 0 if comparable else None
    review = [prefix for prefix in ('DR', 'R', 'GC', 'SZ_R')
              if all(flags.get(prefix + tenor) is True for tenor in ('001', '007', '014'))]
    return dict(source_date=day, previous_trade_date=previous, repeat_close=flags,
                review_groups=review, reason='All three tenors repeated. Recheck group and related spreads.'
                if review else None)


def index_inputs(payload, day):
    cash = payload.get('cash_market', {})
    basis, etfs = {}, {}
    for key, row in payload.get('futures', {}).items():
        main, spot = row.get('main_contract') or {}, cash.get('indices', {}).get(key, {})
        fraction = row.get('cash_basis_pct')
        if (day and day == payload.get('trade_date') == main.get('source_trade_date') == spot.get('source_trade_date')
                and main.get('source_date_match') is True and main.get('contract')
                and positive(spot.get('close')) and positive(main.get('close')) and finite(fraction)
                and abs((main['close'] - spot['close']) / spot['close'] - fraction) < 1e-10):
            basis[key] = dict(contract=main['contract'], spot_code=spot['source_code'], basis_pct=fraction*100)
    for key, row in cash.get('etfs', {}).items():
        a, b = row.get('total_shares_raw'), row.get('previous_total_shares_raw')
        etfs[key] = dict(code=row.get('source_code'), status=row.get('status'),
                         source_date=row.get('source_trade_date'), previous_date=row.get('previous_date'),
                         repeat_shares=a == b if positive(a) and positive(b) else None, flow_available=False)
    return dict(source_date=payload.get('trade_date'), basis_pct_unit='percent_of_spot',
                main_basis=basis, etfs=etfs, flow_status='unit_and_disclosure_unverified')
