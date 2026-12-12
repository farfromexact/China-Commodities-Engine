"""Dated Wind observations for the published commodity main contracts and core options."""
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import date, datetime, time
from itertools import islice
import math
from pathlib import Path

from .index_analytics import finite, positive
from .storage import read_json, write_json_if_changed, write_json_gzip_if_changed
from .trading_calendar import previous_trading_day
from .wind_daily import ZONE
from .wind_availability import WindUnavailable


FIRST_DATE = '2026-11-26'
BOOK_FIELDS = 'bid1,ask1,bsize1,asize1'
RANK_FIELDS = {'long': 'long_position', 'short': 'short_position'}
RANK_STATES = {'reported', 'empty_response', 'aggregate_only', 'outside_top20',
               'query_unavailable', 'permission_denied', 'quota_exceeded', 'session_unavailable'}
DEFERRED_BOOK_LIMIT = 8  # Per repaired day and explicit launch, at most two windows each.
DAY_OPTIONS = 'Days=Trading;Fill=Blank'


def main_contracts(futures):
    day = futures['trade_date']
    rows = {(r['exchange'], r['contract']): r for r in futures['futures_contracts']}
    result = {}
    for curve in futures['commodity_curves']:
        row = rows[curve['exchange'], curve['main_contract']['contract']]
        if (row['source_trade_date'] != day or row['source_provider'] != 'wind'
                or row['product'] != curve['product'] or row['source_code'] in result):
            raise ValueError('invalid dated main contract')
        result[row['source_code']] = {k: row[k] for k in ('exchange','product','contract','source_code')}
    return result


def daily_values(api, codes, field, day):
    """One dated value per instrument. Preserve actual zero, signed basis and blank separately."""
    if not codes:
        return {}
    args = (','.join(sorted(codes)), field, day, day, DAY_OPTIONS)
    try:
        raw = api.call('wsd', *args)
    except WindUnavailable:
        return dict.fromkeys(codes)
    if not raw['times'] and not any(raw['data']):
        return dict.fromkeys(codes)
    try:
        if (raw['codes'] != sorted(codes) or [f.lower() for f in raw['fields']] != [field]
                or [t[:10] for t in raw['times']] != [day] or len(raw['data']) != 1
                or len(raw['data'][0]) != len(codes)):
            raise ValueError(f'invalid Wind {field} date, codes or shape')
        values = dict(zip(raw['codes'], raw['data'][0]))
        values = {code:v if finite(v) and (field!='st_stock' or v>=0) else None for code,v in values.items()}
    except (KeyError, ValueError):
        api.discard('wsd', *args)
        raise
    # A later user launch can check blanks without a stale negative cache hit.
    if None in values.values():
        api.discard('wsd', *args)
    return values


def _member_result(api, code, side, day):
    metric = RANK_FIELDS[side]
    args = ('futureoir', f'startdate={day};enddate={day};wind_code={code};order_by={side};ranks=all')
    try:
        raw = api.call('wset', *args)
    except WindUnavailable as exc:
        message = str(exc).casefold()
        # Retain a safe explanation even when the raw result is not cacheable.
        if 'no observations' in message:
            return [], 'empty_response'
        if 'authority denied' in message:
            return [], 'permission_denied'
        if 'quota exceeded' in message:
            return [], 'quota_exceeded'
        if 'session/transport' in message:
            return [], 'session_unavailable'
        return [], 'query_unavailable'
    if not raw['data'] or not any(raw['data']):
        api.discard('wset', *args)
        return [], 'empty_response'
    try:
        fields = [f.lower() for f in raw['fields']]
        required = {'date', 'ranks', 'member_name', metric, metric + '_increase'}
        if (not required.issubset(fields) or len(fields) != len(raw['data'])
                or len({len(col) for col in raw['data']}) != 1):
            raise ValueError('invalid member ranking fields or shape')
        rows = []
        empty_reason = 'aggregate_only'
        for values in zip(*raw['data']):
            item = dict(zip(fields, values))
            if str(item['date'])[:10] != day:
                raise ValueError('member ranking source date mismatch')
            rank = item['ranks']
            if rank is None:  # Wind returns aggregate rows before its numbered members.
                continue
            if not positive(rank) or rank != int(rank):
                raise ValueError('invalid member rank')
            if rank > 20:
                empty_reason = 'outside_top20'
                continue
            name, quantity, change = item['member_name'], item[metric], item[metric + '_increase']
            if not isinstance(name, str) or not name.strip():
                raise ValueError('invalid ranked member identity')
            quantity=quantity if finite(quantity) and quantity>=0 else None
            change=change if finite(change) else None
            rows.append(dict(rank=int(rank), member=name.strip(), position=quantity, change=change))
        rows.sort(key=lambda row: row['rank'])
        validate_members(rows)
        if not rows:
            api.discard('wset', *args)
        return rows, 'reported' if rows else empty_reason
    except (KeyError, ValueError):
        api.discard('wset', *args)
        raise


def member_list(api, code, side, day):
    return _member_result(api, code, side, day)[0]


def last_tick(api, code, day, start, end):
    args = (code, BOOK_FIELDS, f'{day} {start}', f'{day} {end}', '')
    raw = api.call('wst', *args)
    try:
        fields = [f.lower() for f in raw['fields']]
        if (raw['codes'] != [code] or fields != BOOK_FIELDS.split(',') or len(raw['data']) != 4
                or any(len(column) != len(raw['times']) for column in raw['data'])):
            raise ValueError('invalid WST code, fields or shape')
        if not raw['times']:
            return None
        stamps = [datetime.fromisoformat(t) for t in raw['times']]
        stamps = [t.astimezone(ZONE).replace(tzinfo=None) if t.tzinfo else t for t in stamps]
        if (any(a > b for a, b in zip(stamps, stamps[1:]))
                or stamps[0] < datetime.fromisoformat(args[2]) or stamps[-1] > datetime.fromisoformat(args[3])):
            raise ValueError('WST tick outside requested date/window or out of sequence')
        # The longer window spans trading breaks. A session-break status tick is not a day quote.
        for idx in range(len(stamps) - 1, -1, -1):
            clock = stamps[idx].time()
            if day_quote_time(clock):
                return stamps[idx].replace(tzinfo=ZONE).isoformat(), [col[idx] for col in raw['data']]
        return None
    except (KeyError, ValueError):
        api.discard('wst', *args)
        raise


def option_book(api, code, day):
    try:
        tick = last_tick(api, code, day, '14:55:00', '15:00:00')
        if tick is None:
            tick = last_tick(api, code, day, '09:00:00', '14:55:00')
    except WindUnavailable as exc:
        return dict(book_state='query_unavailable',book_source_endpoint='WindPy.wst',book_source_timestamp=None,
                    bid=None,ask=None,bid_size=None,ask_size=None,book_error=str(exc))
    timestamp, values = tick or (None, [None] * 4)
    bid, ask, bid_size, ask_size = values
    # Empty quote sides can be 0, NaN or the vendor's maximum-double sentinel.
    if not all(positive(v) and v < 1e300 for v in (bid, bid_size)):
        bid = bid_size = None
    if not all(positive(v) and v < 1e300 for v in (ask, ask_size)):
        ask = ask_size = None
    state = 'no_day_ticks' if not timestamp else 'no_displayed_side'
    if bid is not None and ask is not None:
        if bid <= ask:
            state = 'two_sided'
        else:
            state = 'crossed'
            bid = ask = bid_size = ask_size = None
    elif bid is not None or ask is not None:
        state = 'one_sided'
    return dict(book_state=state, book_source_endpoint='WindPy.wst', book_source_timestamp=timestamp,
                bid=bid, ask=ask, bid_size=bid_size, ask_size=ask_size)


def dated_path(root, day):
    return Path(root) / 'commodity_details' / 'snapshots' / (day + '.json.gz')


def option_books(api, codes, day, saved):
    ordered = sorted(codes)
    missing = [code for code in ordered if code not in saved]
    deferred = [code for code in ordered if saved.get(code, {}).get('book_state') == 'deferred']
    missing.extend(deferred[:DEFERRED_BOOK_LIMIT])
    books = dict(saved)
    if len(missing) > 1 and getattr(api, 'option_book_workers', 1) == 2:
        # Only WST for distinct contracts overlaps. Each contract retains its own
        # fallback window. At most one other contract is in flight on a failure.
        codes_left = iter(missing)
        with ThreadPoolExecutor(max_workers=2) as pool:
            pending = {pool.submit(option_book, api, code, day):code for code in islice(codes_left, 2)}
            while pending:
                finished, _ = wait(pending, return_when=FIRST_COMPLETED)
                for future in finished:
                    books[pending.pop(future)] = future.result()
                for code in islice(codes_left, len(finished)):
                    pending[pool.submit(option_book, api, code, day)] = code
    else:
        books.update((code, option_book(api, code, day)) for code in missing)
    return {code: books[code] for code in ordered}


def reuse_previous_warehouse(root, day, products):
    try:
        prior = read_json(dated_path(root, day), default={})
        field = prior.get('warehouse_field')
        if (field not in ('WindPy.wsd.st_stock', 'WindPy.wss.st_stock')
                or prior.get('warehouse_unit') != 'Wind_native_product_specific'):
            return
        validate(prior, day)
    except (AttributeError, KeyError, TypeError, ValueError, OSError, EOFError):
        return
    prior_rows = {r['source_code']: r for r in prior['products']}
    for item in products:
        row = prior_rows.get(item['source_code'])
        if (item['previous_warehouse_quantity'] is None and row and row['warehouse_quantity'] is not None
                and all(item[k] == row[k] for k in ('exchange', 'product', 'contract'))):
            item['previous_warehouse_quantity'] = row['warehouse_quantity']
            item['previous_warehouse_source_endpoint'] = field.removesuffix('.st_stock')


def coverage(products, books, contract_basis):
    result = dict(expected_products=len(products),
                  warehouse_products=sum(p['warehouse_quantity'] is not None for p in products),
                  basis_products=sum(p['vendor_basis'] is not None for p in products),
                  expected_basis_contracts=len(contract_basis),
                  basis_contracts=sum(v is not None for v in contract_basis.values()),
                  long_rank_products=sum(bool(p['long']) for p in products),
                  short_rank_products=sum(bool(p['short']) for p in products),
                  expected_option_contracts=len(books),
                  option_book_states=dict(sorted(Counter(b['book_state'] for b in books.values()).items())))
    if any('member_rank_status' in p for p in products):
        if any(not isinstance(p.get('member_rank_status'), dict)
               or p['member_rank_status'].keys() != RANK_FIELDS.keys() for p in products):
            raise ValueError('incomplete member rank status')
        result['member_rank_states'] = {
            side: dict(sorted(Counter(p['member_rank_status'][side] for p in products).items()))
            for side in RANK_FIELDS
        }
    return result


def has_vendor_blanks(payload):
    counts = payload['coverage']
    return (counts['basis_contracts'] < counts['expected_basis_contracts']
            or any(counts[k] < counts['expected_products'] for k in
                   ('warehouse_products', 'long_rank_products', 'short_rank_products')))


def _recheck_blanks(payload, day, now):
    return (not payload.get('checked_after_trade_date') and now.date().isoformat() > day
            and has_vendor_blanks(payload))


def _store_details(root, payload):
    day = payload['trade_date']
    write_json_gzip_if_changed(dated_path(root, day), payload)
    latest = Path(root) / 'commodity_details/latest.json.gz'
    if read_json(latest, default={}).get('trade_date', '') <= day:
        write_json_gzip_if_changed(latest, payload)


def align_repaired_books(root, day, options):
    """Carry dated books into an expanded sample without requesting ticks during repair."""
    root = Path(root)
    payload = read_json(dated_path(root, day), default={})
    if not payload:
        return
    rows = options['records']
    codes = {r['source_code'] for r in rows if r['source_trade_date'] == day and r['source_provider'] == 'wind'}
    if options['trade_date'] != day or options['source_provider'] != 'wind' or len(rows) != len(codes):
        raise ValueError('option repair identity or source date mismatch')
    books = payload['option_books']
    validate(payload, day)
    if not books.keys() <= codes:
        raise ValueError('option repair would discard a published book')
    new = codes - books.keys()
    if new:
        for code in sorted(new):
            books[code] = dict(book_state='deferred', book_source_endpoint=None,
                               book_source_timestamp=None, bid=None, ask=None,
                               bid_size=None, ask_size=None)
        payload['coverage'] = coverage(payload['products'], books, payload['contract_basis'])
        path = root / 'snapshots' / (day + '.json')
        futures = read_json(path)
        if futures['trade_date'] != day or futures['source']['provider'] != 'wind' or not futures['verified']:
            raise ValueError('option repair requires verified dated Wind futures')
        validate(payload, day, set(main_contracts(futures)), codes)
        if set(payload['contract_basis']) != {r['source_code'] for r in futures['futures_contracts']}:
            raise ValueError('commodity basis universe differs from futures snapshot')
        _store_details(root, payload)
        futures['commodity_details_coverage'] = payload['coverage']
        write_json_if_changed(path, futures)
        latest = read_json(root / 'latest.json', default={})
        if latest.get('trade_date') == day:
            latest['commodity_details_coverage'] = payload['coverage']
            write_json_if_changed(root / 'latest.json', latest)
    for row in rows:
        row.update(books[row['source_code']])
    options['book_scope'] = payload['book_scope']


def needs_collection(root, day, now):
    payload = read_json(dated_path(root, day), default={})
    if not payload:
        return True
    futures = read_json(Path(root) / 'snapshots' / (day + '.json'))
    options = read_json(Path(root) / 'options' / 'snapshots' / (day + '.json.gz'),default={})
    try:
        validate(payload, day)
    except (KeyError, TypeError, ValueError):
        return True
    if (set(main_contracts(futures)) != {p['source_code'] for p in payload['products']}
            or set(payload['contract_basis']) != {r['source_code'] for r in futures['futures_contracts']}
            or set(payload['option_books']) != {r['source_code'] for r in options.get('records',[])}):
        return True
    return bool(payload['coverage']['option_book_states'].get('deferred')
                or _recheck_blanks(payload, day, now))


def collect(api, day, root):
    from .option_storage import validate_option_snapshot
    from .wind_daily import eod_session_complete

    if day < FIRST_DATE or not eod_session_complete(day):
        raise ValueError('commodity detail collection requires an eligible completed day')
    root = Path(root)
    futures = read_json(root / 'snapshots' / (day + '.json'))
    options = read_json(root / 'options' / 'snapshots' / (day + '.json.gz'),default={})
    if not futures:
        raise WindUnavailable('commodity details require dated futures contracts')
    if (futures['trade_date'] != day or not futures['verified'] or futures['source']['provider'] != 'wind'
            or (options and (options['trade_date']!=day or options['source_provider']!='wind'))):
        raise ValueError('commodity details require same-date Wind source snapshots')
    if options:
        validate_option_snapshot(options)
    mains = main_contracts(futures)
    source_rows=options.get('records',[])
    codes = {r['source_code'] for r in source_rows if r['source_trade_date'] == day}
    if len(codes) != len(source_rows):
        raise ValueError('option detail contract identity or source date mismatch')
    prior_date = previous_trading_day(date.fromisoformat(day)).isoformat()
    old = read_json(dated_path(root, day), default={})
    if old:
        try:
            validate(old, day)
        except (KeyError, TypeError, ValueError):
            old = {}  # Rebuild from dated vendor responses in the isolated publication stage.
    now = datetime.now(ZONE)
    if (old and old['coverage']['option_book_states'].get('deferred')
            and codes == set(old['option_books'])
            and set(mains) == {item['source_code'] for item in old['products']}
            and set(old['contract_basis']) == {row['source_code'] for row in futures['futures_contracts']}
            and not _recheck_blanks(old, day, now)):
        # Only new sampled contracts need ticks. Do not query old member/basis blanks again.
        old['option_books'] = option_books(api, codes, day, old['option_books'])
        old['coverage'] = coverage(old['products'], old['option_books'], old['contract_basis'])
        old['books_updated_at'] = datetime.now(ZONE).isoformat()
        validate(old, day, set(mains), codes)
        _store_details(root, old)
        return old
    saved = {r['source_code']: r for r in old.get('products', [])}
    products = [dict(**identity, warehouse_quantity=None, previous_warehouse_quantity=None,
                     vendor_basis=None, long=[], short=[]) for identity in mains.values()]
    for item in products:
        previous = saved.get(item['source_code'])
        if previous and all(previous[k] == item[k] for k in ('exchange','product','contract')):
            item.update(previous)
    reuse_previous_warehouse(root, prior_date, products)
    for name, field, target in [('warehouse_quantity','st_stock',day),
                                ('previous_warehouse_quantity','st_stock',prior_date)]:
        missing = [r['source_code'] for r in products if r[name] is None]
        values = daily_values(api, missing, field, target)
        for item in products:
            if item['source_code'] in values:
                item[name] = values[item['source_code']]
                if name == 'previous_warehouse_quantity' and item[name] is not None:
                    item['previous_warehouse_source_endpoint'] = 'WindPy.wsd'
    basis = {r['source_code']: old.get('contract_basis', {}).get(r['source_code'])
             for r in futures['futures_contracts']}
    missing_basis = sorted(code for code, value in basis.items() if value is None)
    for i in range(0, len(missing_basis), 200):
        basis.update(daily_values(api, missing_basis[i:i+200], 'anal_basis', day))
    for item in products:
        item['vendor_basis'] = basis[item['source_code']]
        item['member_rank_status'] = {}
        for side in RANK_FIELDS:
            if item[side]:
                item['member_rank_status'][side] = 'reported'
            else:
                item[side], item['member_rank_status'][side] = _member_result(api, item['source_code'], side, day)
    books = option_books(api, codes, day, old.get('option_books', {}))
    payload = dict(schema_version=1, trade_date=day, source_provider='wind',
                   generated_at=datetime.now(ZONE).isoformat(), previous_trade_date=prior_date,
                   checked_after_trade_date=datetime.now(ZONE).date().isoformat() > day,
                   contract_scope='one_published_main_contract_per_product',
                   warehouse_field='WindPy.wsd.st_stock', warehouse_unit='Wind_native_product_specific',
                   basis_field='WindPy.wsd.anal_basis', basis_unit='underlying_contract_price_units',
                   ranking_scope='WindPy.wset.futureoir: separate top 20 longs and shorts; contracts',
                   book_scope='core_v1 last observed day-session tick through 15:00 Asia/Shanghai',
                   execution_ready=False, products=sorted(products, key=lambda r: r['source_code']),
                   option_books=books, contract_basis=basis, coverage=coverage(products, books, basis))
    validate(payload, day, set(mains), codes)
    _store_details(root, payload)
    return payload


def validate(payload, day, expected_mains=None, expected_options=None):
    products, books = payload['products'], payload['option_books']
    mains = {r['source_code'] for r in products}
    if (payload.get('schema_version') != 1 or payload.get('source_provider') != 'wind'
            or payload.get('trade_date') != day or not products
            or len(mains) != len(products) or len({(r['exchange'],r['product']) for r in products}) != len(products)
            or (expected_mains is not None and mains != expected_mains)
            or (expected_options is not None and set(books) != expected_options)
            or coverage(products, books, payload['contract_basis']) != payload['coverage']):
        raise ValueError('invalid commodity detail coverage or date')
    basis = payload['contract_basis']
    if (payload['previous_trade_date'] != previous_trading_day(date.fromisoformat(day)).isoformat()
            or payload['execution_ready'] is not False
            or any(v is not None and not finite(v) for v in basis.values())):
        raise ValueError('invalid basis values, reference date or book policy')
    for item in products:
        if item['source_code'] not in basis or item['vendor_basis'] != basis[item['source_code']]:
            raise ValueError('main-contract basis differs from dated contract value')
        for key in ('warehouse_quantity', 'previous_warehouse_quantity'):
            if item[key] is not None and (not finite(item[key]) or item[key] < 0):
                raise ValueError('invalid warehouse quantity')
        for side in RANK_FIELDS:
            validate_members(item[side])
            if 'member_rank_status' in item:
                state = item['member_rank_status'][side]
                if state not in RANK_STATES or (state == 'reported') != bool(item[side]):
                    raise ValueError('member ranking state differs from recorded members')
    for book in books.values():
        state, ts = book['book_state'], book['book_source_timestamp']
        if state not in {'two_sided','one_sided','crossed','no_displayed_side','no_day_ticks','query_unavailable','deferred'}:
            raise ValueError('unknown option book state')
        expected_endpoint = None if state == 'deferred' else 'WindPy.wst'
        if ((ts is None) != (state in {'no_day_ticks','query_unavailable','deferred'})
                or book['book_source_endpoint'] != expected_endpoint):
            raise ValueError('missing option tick provenance')
        if ts:
            stamp = datetime.fromisoformat(ts)
            if (stamp.date().isoformat() != day or not ts.endswith('+08:00')
                    or not day_quote_time(stamp.time())):
                raise ValueError('invalid dated option tick')
        sides = 0
        for side in ('bid','ask'):
            px, size = book[side], book[side + '_size']
            if px is not None or size is not None:
                if not positive(px) or not positive(size) or max(px, size) >= 1e300:
                    raise ValueError('invalid option price or size')
                sides += 1
        if (sides != {'two_sided':2, 'one_sided':1}.get(state, 0)
                or (sides == 2 and book['bid'] > book['ask'])):
            raise ValueError('invalid option book state or spread')


def validate_members(rows):
    quantities=[r['position'] for r in rows if r['position'] is not None]
    if (len(rows) > 20 or [r['rank'] for r in rows] != list(range(1, len(rows) + 1))
            or len({r['member'] for r in rows}) != len(rows)
            or any(not r['member'] or (r['position'] is not None and (not finite(r['position']) or r['position'] < 0))
                   or (r['change'] is not None and not finite(r['change'])) for r in rows)
            or any(a < b for a, b in zip(quantities, quantities[1:]))):
        raise ValueError('invalid member ranking order, identity or continuity')


def day_quote_time(clock):
    return (time(9) <= clock <= time(10,15) or time(10,30) <= clock <= time(11,30)
            or time(13,30) <= clock <= time(15))


def product_summaries(payload, futures):
    warehouse, bases, rankings = [], [], []
    day = payload['trade_date']
    warehouse_endpoint = payload.get('warehouse_field', 'WindPy.wsd.st_stock').removesuffix('.st_stock')
    basis_endpoint = payload.get('basis_field', 'WindPy.wsd.anal_basis').removesuffix('.anal_basis')
    # Test the sign against differences between actual closes on different months.
    # This does not identify the location, grade or price of an observed spot quote.
    prices = {}
    for row in futures['futures_contracts']:
        value = payload['contract_basis'][row['source_code']]
        if value is not None and positive(row['close']):
            prices.setdefault((row['exchange'],row['product']), []).append((row['close'], value))
    for item in payload['products']:
        base = {k:item[k] for k in ('source_code','contract','product','exchange')}
        base.update(trade_date=day, source_trade_date=day, source_provider='wind')
        quantity, previous = item['warehouse_quantity'], item['previous_warehouse_quantity']
        if quantity is not None:
            warehouse.append(dict(base, warehouse_quantity=quantity, warehouse_scope='product',
                previous_quantity=previous, previous_trade_date=payload['previous_trade_date'],
                warehouse_change=quantity-previous if previous is not None else None,
                source_unit=payload['warehouse_unit'], quantity_column='st_stock',
                source_endpoint=warehouse_endpoint, aggregation_method='one_product_value',
                warehouse_quality='wind_reported_product_unit'))
            if 'previous_warehouse_source_endpoint' in item:
                warehouse[-1]['previous_source_endpoint'] = item['previous_warehouse_source_endpoint']
        if item['vendor_basis'] is not None:
            pairs = prices.get((item['exchange'],item['product']), [])
            consistent = (len({p for p,_ in pairs}) > 1 and
                          all(math.isclose(p+b, sum(pairs[0]), rel_tol=1e-8, abs_tol=1e-7) for p,b in pairs))
            bases.append(dict(base, vendor_basis=item['vendor_basis'], source_field='anal_basis',
                basis_kind='proxy_basis', basis_quality='wind_reported_benchmark',
                basis_definition='Wind ANAL_BASIS in native sign', source_endpoint=basis_endpoint,
                source_unit=payload['basis_unit'], spot_price=None, spot_grade=None, spot_region=None,
                sign_check='consistent_with_spot_minus_close_across_months' if consistent else 'unverified'))
        if item['long'] or item['short']:
            summary = dict(base, source_endpoint='WindPy.wset.futureoir', ranking_scope='contract',
                           ranking_reconciled=bool(item['long'] and item['short'] and all(r['position'] is not None for r in item['long']+item['short'])), source_unit='contracts')
            for side in RANK_FIELDS:
                members = item[side]
                summary[side + '_member_count'] = len(members)
                summary['reported_' + side + '_open_interest'] = (
                    sum(r['position'] for r in members) if members and all(r['position'] is not None for r in members) else None)
                summary['reported_' + side + '_open_interest_change'] = (
                    sum(r['change'] for r in members) if members and all(r['change'] is not None for r in members)
                    else None)
            rankings.append(summary)
    return warehouse, bases, rankings


def publish_details(root, payload):
    """Join normalized observations into existing readers without fetching or redating core prices."""
    from .features import enrich_and_score_curves, select_candidates
    from .option_storage import publish_option_eod

    root, day = Path(root), payload['trade_date']
    future_path = root / 'snapshots' / (day + '.json')
    futures = read_json(future_path)
    options = read_json(root / 'options/snapshots' / (day + '.json.gz'),default={})
    validate(payload, day, set(main_contracts(futures)), {r['source_code'] for r in options.get('records',[])})
    if set(payload['contract_basis']) != {r['source_code'] for r in futures['futures_contracts']}:
        raise ValueError('commodity basis universe differs from futures snapshot')
    warehouse, bases, rankings = product_summaries(payload, futures)
    if options:
        for row in options['records']:
            row.update(payload['option_books'][row['source_code']])
        options['book_scope'] = payload['book_scope']
        # The option publisher handles historical corrections without touching today's shards.
        publish_option_eod(options, root, surface_shadow_days=1)
    curves = enrich_and_score_curves(futures['commodity_curves'], warehouse, bases,
                                     futures['commodity_options'], rankings)
    candidates = select_candidates(curves)
    rows_by_name = {'warehouse':warehouse,'basis':bases,'member_rankings':rankings}
    endpoints = {'warehouse':payload['warehouse_field'], 'basis':payload['basis_field'],
                 'member_rankings':'WindPy.wset.futureoir'}
    expected = len(payload['products'])
    status_rows = {}
    for name, rows in rows_by_name.items():
        count = len(rows)
        status_rows[name] = dict(dataset=name, scope='selected_main_per_product',state='ok' if count else 'empty',
            trade_date=day, requested_trade_date=day, source_trade_date=day if count else None,
            source_date_match=True if count else None, is_fresh=bool(count), is_proxy=name=='basis',
            is_fallback=False, records=count, expected_products=expected, source_function=endpoints[name],
            source_endpoint=endpoints[name], upstream_source='Wind Quant API', error=None,
            fetched_at=payload['generated_at'])
    def replace_statuses(rows):
        return [r for r in rows if r['dataset'] not in status_rows] + list(status_rows.values())

    quality = {name:('wind_reported' if len(rows)==expected else 'wind_partial' if rows else 'unavailable')
               for name,rows in rows_by_name.items()}
    quality['member_rankings'] = ('wind_reported' if len(rankings)==expected and
        all(r['ranking_reconciled'] for r in rankings) else 'wind_partial' if rankings else 'unavailable')
    reconciled = bool(rankings) and all(r['ranking_reconciled'] for r in rankings)
    futures['module_quality'].update(quality)
    futures['quality_metrics']['member_rankings_reconciled'] = reconciled
    futures['source']['modules'] = replace_statuses(futures['source']['modules'])
    futures.update(warehouse_inventory=warehouse, proxy_basis=bases, member_rankings=rankings,
                   commodity_curves=curves, heatmap_candidates=candidates,
                   commodity_details_coverage=payload['coverage'])
    write_json_if_changed(future_path, futures)
    if read_json(root/'latest.json', default={}).get('trade_date') == day:
        write_json_if_changed(root/'latest.json', futures)
        status = read_json(root/'last_run_status.json')
        status['modules'] = replace_statuses(status['modules'])
        status['module_quality'].update(quality)
        status['quality_metrics']['member_rankings_reconciled'] = reconciled
        write_json_if_changed(root/'last_run_status.json', status)
        radar = read_json(root/'radar_latest.json')
        radar['module_quality'].update(quality)
        radar['quality_metrics']['member_rankings_reconciled'] = reconciled
        radar.update(warehouse_inventory=warehouse, member_rankings=rankings, heatmap=candidates,
                     session_freshness=replace_statuses(radar['session_freshness']))
        enriched = {(r['exchange'],r['product']):r for r in curves}
        for row in radar['curve_basis']:
            found = enriched[row['exchange'],row['product']]
            row.update({k:found[k] for k in ('basis','evidence','evidence_count')})
        write_json_if_changed(root/'radar_latest.json', radar)


def collect_and_publish(api, day, root):
    payload = collect(api, day, root)
    publish_details(root, payload)
    return dict(mode='commodity_details', date=day, coverage=payload['coverage'])


def validate_join(root, futures):
    """Check that the latest futures and option readers expose the same dated observations."""
    root = Path(root)
    day = futures['trade_date']
    payload = read_json(root/'commodity_details/latest.json.gz')
    if payload is None and 'commodity_details_coverage' not in futures:
        return
    if (payload and payload['trade_date'] < day and 'commodity_details_coverage' not in futures
            and not dated_path(root,day).exists()):
        return
    if not payload or day != payload.get('trade_date') or read_json(dated_path(root, day)) != payload:
        raise ValueError('commodity detail latest and dated snapshots disagree')
    options = read_json(root/'options/snapshots'/(day+'.json.gz'),default={})
    validate(payload, day, set(main_contracts(futures)), {r['source_code'] for r in options.get('records',[])})
    if (futures.get('commodity_details_coverage') != payload['coverage']
            or set(payload['contract_basis']) != {r['source_code'] for r in futures['futures_contracts']}):
        raise ValueError('commodity detail coverage differs from futures snapshot')
    for rows, key in zip(product_summaries(payload, futures), ('warehouse_inventory','proxy_basis','member_rankings')):
        if futures[key] != rows:
            raise ValueError('commodity detail summary mismatch: ' + key)
    for row in options.get('records',[]):
        book = payload['option_books'][row['source_code']]
        if any(key not in row or row[key] != value for key,value in book.items()):
            raise ValueError('commodity option bid/ask differs from historical tick')
