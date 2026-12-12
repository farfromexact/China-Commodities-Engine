"""Optional, offline context for the exact contracts in the commodity screen."""
from collections import defaultdict
from datetime import date
from hashlib import sha256
import json
import math

from .commodity_screen import _aware
from .option_quality import _research_fields
from .trading_calendar import CALENDAR_VERSION, is_trading_day, night_session_dates, previous_trading_day


FORMAT = 'radar_commodity_context_v1'
ROW_FIELDS = ('product_key', 'oi', 'monthly_delta', 'curve', 'day', 'night', 'parameters', 'options')
COLUMNS = {
    'oi': ['main', 'main_delta', 'prior_main', 'prior_main_delta', 'prior_count', 'current_count',
           'comparable_count', 'prior_comparable_oi', 'current_comparable_oi', 'comparable_delta',
           'largest_increase', 'largest_decrease', 'added', 'exited', 'missing_oi'],
    'curve': ['near', 'next', 'near_settle', 'next_settle', 'near_minus_next_pct', 'pair_roll_flag'],
    'day': ['prior_close', 'prior_settle', 'close', 'settle', 'close_vs_prior_close_pct',
            'close_vs_prior_settle_pct', 'settle_vs_prior_settle_pct', 'reported_pre_settle'],
    'night': ['status', 'source_timestamp', 'last', 'reference_close', 'reference_settle',
              'vs_close_pct', 'vs_settle_pct', 'volume', 'open_interest'],
    'parameters': ['status', 'source_date', 'multiplier', 'tick_size', 'margin_rate_percent',
                   'price_limit_percent', 'last_trading_day'],
    'options': ['sample', 'positive_volume', 'unknown_volume', 'iv', 'delta', 'gamma',
                'positive_iv', 'positive_delta', 'positive_gamma', 'historical_two_sided', 'unknown_book_state',
                'underlyings', 'expiries', 'main_sample', 'main_positive_volume'],
}


def _number(value, *, positive=False):
    if type(value) in (float, int) and math.isfinite(value) and (value > 0 if positive else value >= 0):
        return int(value) if value == int(value) else value
    return None


def _pct(price, reference):
    return (price / reference - 1) * 100 if price is not None and reference else None


def _key(row):
    return f"{row['exchange']}:{row['product']}"


def _has_identity(row):
    return all(row.get(k) for k in ('exchange', 'product', 'contract'))


def _contracts(rows):
    grouped = defaultdict(dict)
    for row in rows:
        key, code = _key(row), row['contract']
        if not code or code in grouped[key]:
            raise ValueError(f'Missing or duplicate commodity contract: {key} {code}')
        grouped[key][code] = row
    return grouped


def _dated(rows, day):
    result = _contracts(rows)
    for contracts in result.values():
        for code, row in contracts.items():
            if (row.get('trade_date') != day or row.get('source_trade_date') != day
                    or row.get('source_date_match') is not True):
                contracts[code] = {}  # Keep the directory identity, exclude the undated observation.
    return result


def _directory_complete(snapshot):
    fields = snapshot.get('quality_metrics', {}).get('wind_eod_fields', {})
    return (snapshot.get('scope_verified') is True
            and fields.get('directory_contract_count') == len(snapshot.get('futures_contracts', [])))


def _previous(root, day):
    path = root / 'snapshots' / f'{day}.json'
    if not path.exists():
        return {}, None, 'missing'
    raw = path.read_bytes().replace(b'\r\n', b'\n')
    prior = json.loads(raw)
    source = {'path': f'data/snapshots/{day}.json', 'bytes': len(raw), 'sha256': sha256(raw).hexdigest(),
              'source_hash_basis': 'utf8_json_with_lf_newlines'}
    if (prior.get('trade_date') != day or prior.get('verified') is not True or not prior.get('futures_contracts')
            or not all(map(_has_identity, prior['futures_contracts']))):
        return {}, source, 'unverified_or_wrong_date'
    return prior, source, 'verified'


def _oi(today, prior, main, old_main, has_prior, comparable_directory):
    shared = today.keys() & prior.keys()
    deltas, missing = {}, {}
    old_total = new_total = 0
    for code in sorted(today.keys() | prior.keys()):
        old = _number(prior.get(code, {}).get('open_interest'))
        new = _number(today.get(code, {}).get('open_interest'))
        absent = [label for label, rows, value in [('prior', prior, old), ('current', today, new)]
                  if code in rows and value is None]
        if has_prior and not comparable_directory and code not in shared:
            absent.append('unpaired')
        if absent:
            missing[code] = absent
        if code in shared and old is not None and new is not None:
            deltas[code] = new - old
            old_total += old
            new_total += new
    # Dict order is by contract so ties have a reproducible representative.
    up = max(((k, d) for k, d in deltas.items() if d > 0), key=lambda pair: pair[1], default=None)
    down = min(((k, d) for k, d in deltas.items() if d < 0), key=lambda pair: pair[1], default=None)
    return [main, deltas.get(main), old_main, deltas.get(old_main), len(prior) if has_prior else None,
            len(today), len(deltas) if has_prior else None, old_total if deltas else None,
            new_total if deltas else None, new_total - old_total if deltas else None,
            list(up) if up else None, list(down) if down else None,
            sorted(today.keys() - prior.keys()) if comparable_directory else None,
            sorted(prior.keys() - today.keys()) if comparable_directory else None, missing], deltas


def _day(row, previous):
    close, settle, prior_close, prior_settle = (
        _number(record.get(field), positive=True) for record in (row, previous) for field in ('close', 'settle'))
    return [prior_close, prior_settle, close, settle, _pct(close, prior_close),
            _pct(close, prior_settle), _pct(settle, prior_settle), _number(row.get('pre_settle'), positive=True)]


def _night_session(report, source, reference_days):
    summary = report.get('night_session', {})
    day = source.get('trading_date')
    anchor = source.get('reference_eod_trade_date')
    info = {key: source.get(key) for key in ('trading_date', 'reference_eod_trade_date', 'session_start',
                                            'session_end', 'price_semantics', 'ohlcv_scope')}
    info.update(status='unmatched_session', official_night_close_verified=False)
    try:
        dates = night_session_dates(date.fromisoformat(day))
    except (TypeError, ValueError):
        dates = None
    start, end = _aware(info['session_start']), _aware(info['session_end'])
    if (not dates or not start or not end or start >= end or (start.date(), end.date()) != dates
            or anchor != str(dates[0]) or anchor not in reference_days
            or summary.get('published') is not True or summary.get('validation_passed') is not True
            or any(summary.get(k) != source.get(k) for k in ('trading_date', 'session_start', 'session_end'))
            or info['ohlcv_scope'] != 'completed_night_5min_bars'
            or info['price_semantics'] != 'last_completed_bar_close'):
        return info, {}
    info['status'] = 'matched'
    return info, _contracts(filter(_has_identity, source.get('records', [])))


def _night(info, row, ref):
    def unavailable(status):
        return [status] + [None] * (len(COLUMNS['night']) - 1)

    if info['status'] != 'matched':
        return unavailable('unmatched_session')
    if not row:
        return unavailable('missing_contract')
    if (row.get('trading_date') != info['trading_date']
            or row.get('prior_eod_trade_date') != info['reference_eod_trade_date']):
        return unavailable('date_mismatch')
    if row.get('record_state') == 'no_night_trade':
        return unavailable('no_night_trade')
    last = _number(row.get('night_close'), positive=True)
    stamp = _aware(row.get('source_timestamp'))
    if (row.get('record_state') != 'night_session' or row.get('ohlcv_scope') != info['ohlcv_scope']
            or row.get('price_semantics') != info['price_semantics'] or not stamp or last is None
            or not _aware(info['session_start']) <= stamp <= _aware(info['session_end'])):
        return unavailable('invalid_bar')
    close = _number(ref.get('close'), positive=True)
    settle = _number(ref.get('settle'), positive=True)
    return ['observed', row['source_timestamp'], last, close, settle, _pct(last, close), _pct(last, settle),
            _number(row.get('volume')), _number(row.get('open_interest'))]


def _parameters(row, day):
    observed = row.get('source_date')
    status = ('missing' if not row else 'undated' if not observed else
              'stale' if observed != day or row.get('is_stale') or row.get('carried_forward') else 'same_day')
    return [status, observed, *(row.get(k) for k in COLUMNS['parameters'][2:])]


def _option_records(root, index, day):
    """Reject stale or unverified data without taking down the futures screen."""
    from .option_storage import OptionSnapshotValidationError, read_option_latest

    if not index.get('trade_date'):
        return 'unavailable', {}
    if index['trade_date'] != day:
        return 'date_mismatch', {}
    shards = index.get('shards') or []
    if (not shards or len(shards) != index.get('shard_count') or any(not s.get('sha256') for s in shards)
            or isinstance(index.get('records'), list)):
        return 'unverified', {}
    try:
        snapshot = read_option_latest(root, default={})
    except OptionSnapshotValidationError:
        return 'invalid', {}
    records = snapshot.get('records', [])
    if (snapshot.get('trade_date') != day or not records or len(records) != index.get('record_count')
            or any(not _has_identity(r) or r.get('trade_date') != day or r.get('source_trade_date') != day
                   or r.get('source_date_match') is not True for r in records)):
        return 'invalid', {}
    grouped = defaultdict(list)
    for record in records:
        grouped[_key(record)].append(record)
    return 'verified', grouped


def _options(rows, main):
    if not rows:
        return None
    main_rows = [row for row in rows if row.get('underlying_contract') == main]
    matched = len(main_rows) if main and all(row.get('underlying_contract') for row in rows) else None
    traded = (sum(_number(row.get('volume'), positive=True) is not None for row in main_rows)
              if matched is not None else None)
    fields = _research_fields(rows, len(rows))
    counts = [fields[group][metric]['available'] for group in ('sample', 'positive_volume')
              for metric in ('iv_percent', 'delta', 'gamma')]
    books = sum(r.get('book_state') == 'two_sided' for r in rows)
    unknown = sum(not r.get('book_state') for r in rows)
    return [len(rows), fields['positive_volume']['contract_count'], fields['unknown_volume_count'],
            *counts, books if unknown < len(rows) else None, unknown,
            sorted({r['underlying_contract'] for r in rows if r.get('underlying_contract')}),
            sorted({r['expiry_date'] for r in rows if r.get('expiry_date')}), matched, traded]


def build_context(root, screen, report, inputs, indexes):
    """Derive only when verified EOD data underlies the same v2 product rows."""
    current = inputs.get('futures', {})
    day = screen['product_eod_date']
    if (not day or current.get('trade_date') != day or current.get('verified') is not True
            or not current.get('futures_contracts') or not all(map(_has_identity, current['futures_contracts']))):
        return None
    try:
        trading_day = date.fromisoformat(day)
        if not is_trading_day(trading_day):
            return None
        previous_day = str(previous_trading_day(trading_day))
    except (ValueError, TypeError):
        return None
    previous, previous_source, previous_status = _previous(root, previous_day)
    comparable_directory = (_directory_complete(current) and _directory_complete(previous)
                            and bool(current.get('coverage_scope'))
                            and current['coverage_scope'] == previous.get('coverage_scope'))
    today = _dated(current['futures_contracts'], day)
    prior = _dated(previous.get('futures_contracts', []), previous_day)
    old_mains = {_key(curve): (curve.get('main_contract') or {}).get('contract')
                 for curve in previous.get('commodity_curves', []) if curve.get('trade_date') == previous_day}
    metadata = inputs.get('contract_meta', {})
    parameters = _contracts(filter(_has_identity, metadata.get('contracts', [])))
    options = inputs.get('options_index', {})
    option_status, samples = _option_records(root, options, day)
    references = {day: today}
    if previous:
        references[previous_day] = prior
    night_info, night = _night_session(report, inputs.get('night', {}), references)
    anchor = references.get(night_info['reference_eod_trade_date'], {})
    rows = []
    for product in report['products']:
        key = product['product_key']
        main = product.get('current_contract')
        old_main = old_mains.get(key)
        now, before = today.get(key, {}), prior.get(key, {})
        oi, deltas = _oi(now, before, main, old_main, bool(previous), comparable_directory)
        curve = product.get('curve') or {}
        near, far = curve.get('nearest_liquid_contract'), curve.get('next_liquid_contract')
        near_price = _number(now.get(near, {}).get('settle'), positive=True)
        far_price = _number(now.get(far, {}).get('settle'), positive=True)
        curve_pct = ((near_price - far_price) / far_price * 100 if near_price and far_price else None)
        row = {
            'product_key': key, 'oi': oi, 'monthly_delta': deltas if previous else None,
            'curve': [near, far, near_price, far_price, curve_pct, curve.get('pair_roll_flag')],
            'day': _day(now.get(main, {}), before.get(main, {})),
            'night': _night(night_info, night.get(key, {}).get(main), anchor.get(key, {}).get(main, {})),
            'parameters': _parameters(parameters.get(key, {}).get(main, {}), day),
            'options': _options(samples.get(key), main),
        }
        rows.append([row[field] for field in ROW_FIELDS])
    return {
        'format': FORMAT, 'layout': 'inline', 'trade_date': screen['trade_date'], 'as_of': screen['as_of'],
        'generated_at': screen['generated_at'], 'product_eod_date': day, 'previous_eod_date': previous_day,
        'previous_status': previous_status, 'calendar': CALENDAR_VERSION, 'comparable_directory': comparable_directory,
        'exited_products': {k: sorted(prior[k]) for k in sorted(prior.keys() - today.keys())}
                           if comparable_directory else None,
        'source': {
            'manifest': 'data/chat/manifest.json', 'previous_futures': previous_source,
            'indexes': {k: indexes[k] for k in ('report', 'futures', 'night', 'contract_meta', 'options_index')
                        if k in indexes}, 'option_index_key': 'options_{exchange}_{product}',
        },
        'oi_basis': 'exact exchange/product/contract on adjacent EODs; only valid paired observations',
        'price_basis': 'day and night use oi.main; night references its own EOD; returns in percent',
        'night_session': night_info, 'contract_meta_date': metadata.get('trade_date'),
        'execution': {'status': 'research_only', 'missing_parameters': 'null by column',
                      'requires': ['current_contract_terms', 'fresh_executable_quotes', 'execution_validation']},
        'option_sample': {'status': option_status, 'scope': 'product sample; main_sample matches oi.main',
                          **{k: options.get(k) for k in ('trade_date', 'collection_scope', 'analytics_scope',
                                                        'book_scope', 'quote_contract_count')}},
        'product_count': len(rows), 'row_fields': list(ROW_FIELDS), 'columns': COLUMNS, 'rows': rows,
    }
