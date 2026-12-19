"""Contract lifetimes from the dated futurecc directory and observed main-contract units."""
from datetime import date, datetime

from .index_analytics import finite, positive
from .research_inputs import observed_multiplier
from .storage import read_json
from .wind_commodity_details import main_contracts
from .wind_daily import ZONE


def _directory_record(row, universe, day):
    code = row['source_code']
    item = universe.get(code, {})
    if (row.get('source_provider') != 'wind' or row.get('source_trade_date') != day
            or row.get('source_date_match') is not True or item.get('directory_date') != day
            or str(item.get('wind_code')).upper() != code
            or any(item.get(k) != row[k] for k in ('exchange', 'product', 'contract'))):
        raise ValueError('Wind metadata directory identity or date mismatch')
    issued = date.fromisoformat(str(item['contract_issue_date'])[:10])
    expiry = date.fromisoformat(str(item['last_trade_date'])[:10])
    if not issued <= date.fromisoformat(day) <= expiry:
        raise ValueError('Wind metadata contract outside listing period')
    # Keep vendor-native fields separate. The request date proves directory
    # membership, not the effective date or units of trading rule changes.
    raw = {k: item.get(k) if finite(item.get(k)) else None for k in ('target_margin', 'change_limit')}
    return dict(exchange=row['exchange'], product=row['product'], contract=row['contract'],
                source_code=code, source_date=day, metadata_vendor='wind',
                metadata_status='wind_directory_partial', original_source='WindPy.wset.futurecc',
                list_date=issued.isoformat(), last_trading_day=expiry.isoformat(), wind_futurecc_raw=raw)


def _observation_time(raw):
    times = raw.get('times') or []
    if len(times) != 1 or len(str(times[0])) <= 10:
        return None
    stamp = datetime.fromisoformat(str(times[0]))
    return stamp.astimezone(ZONE) if stamp.tzinfo else stamp.replace(tzinfo=ZONE)


def _wss(api, codes, field, day):
    """One optional, serial batch. WSS reports the observation clock, not a trade date."""
    args = (','.join(codes), field, '')
    try:
        # WSS has no date in its request key. Reuse only today's cache.
        if hasattr(api, 'path'):
            cached = read_json(api.path('wss', args))
            if cached:
                stamp = _observation_time(cached)
                if not stamp or stamp.date().isoformat() != day:
                    api.discard('wss', *args)
        raw = api.call('wss', *args)
        stamp = _observation_time(raw)
        if not stamp or stamp.date().isoformat() != day:
            return {}, dict(status='unverified_observation_time')
        if (raw.get('error') or raw['codes'] != codes
                or [name.lower() for name in raw['fields']] != [field]
                or len(raw['data']) != 1 or len(raw['data'][0]) != len(codes)):
            return {}, dict(status='invalid_response')
        return dict(zip(codes, raw['data'][0])), dict(status='observed', observed_at=stamp.isoformat())
    except Exception as exc:
        # An optional SDK failure must not invalidate the verified EOD quotes.
        return {}, dict(status='unavailable', error_type=type(exc).__name__)


def attach_metadata(result, universe, api=None, *, now=None):
    """Enrich a new verified EOD batch without querying historical parameters."""
    if not result.verified or result.primary_provider != 'wind' or not result.futures_records:
        return
    day = result.trade_date
    records = [_directory_record(row, universe, day) for row in result.futures_records]
    mains = sorted(main_contracts(dict(trade_date=day, futures_contracts=result.futures_records,
                                       commodity_curves=result.curves)))
    summary = dict(directory_date=day, directory_matches=len(records), main_contracts=len(mains),
                   main_multipliers=0, wss_fields={},
                   warning='The directory date verifies contract listing only. target_margin and '
                           'change_limit are raw, with unverified units and effective dates. '
                           'WSS multipliers require a same-day observation and product-specific quote unit.')
    today = (now or datetime.now(ZONE)).astimezone(ZONE).date().isoformat()
    if day != today:
        summary['wss_status'] = 'historical_skipped'
    elif not mains or api is None or (hasattr(api, 'client') and not callable(getattr(api.client, 'wss', None))):
        summary['wss_status'] = 'not_requested'
    else:
        fields = summary['wss_fields']
        multipliers, fields['contractmultiplier'] = _wss(api, mains, 'contractmultiplier', day)
        units, fields['punit'] = _wss(api, mains, 'punit', day)
        for record in records:
            code = record['source_code']
            if code not in multipliers and code not in units:
                continue
            value, unit = multipliers.get(code), units.get(code)
            unit = unit.strip() if isinstance(unit, str) else None
            record['wind_wss'] = dict(source='WindPy.wss', contractmultiplier=value if positive(value) else None,
                                      punit=unit or None)
            if observed_multiplier(record) is not None:
                record['multiplier'] = value
                summary['main_multipliers'] += 1
        summary['wss_status'] = 'complete' if summary['main_multipliers'] == len(mains) else 'partial'

    result.contract_metadata = records
    result.module_quality['contract_meta'] = 'partial'
    result.quality_metrics['wind_contract_metadata'] = summary
