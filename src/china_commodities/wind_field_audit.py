"""Offline inspection of dated, already published Wind samples. No SDK or raw cache."""
from collections import defaultdict
from datetime import date
from math import isclose
from pathlib import Path

from .index_analytics import positive
from .option_quality import _valid_greek
from .storage import read_json
from .trading_calendar import previous_trading_day
from .wind_availability import FUTURES_FIELDS, OPTION_FIELDS, RESEARCH_FIELDS, declared_undated

SESSIONS = 20
FUTURES = 'commodity_futures'
OPTIONS = 'commodity_options'
INDEX = 'index_derivatives'
TREASURY = 'treasury_futures'
PATHS = {FUTURES: 'snapshots/{}.json', OPTIONS: 'options/snapshots/{}.json.gz',
         INDEX: 'index_derivatives/snapshots/{}.json', TREASURY: 'treasury_futures/snapshots/{}.json'}


def dated_rows(root, day, module):
    """Do not infer source dates from filenames or match contracts by product."""
    snapshot = read_json(Path(root) / PATHS[module].format(day), default={})
    provider = snapshot.get('source_provider') if module != FUTURES else snapshot.get('source', {}).get('provider')
    if snapshot.get('trade_date') != day or provider != 'wind':
        return {}, {}
    if module == OPTIONS and snapshot.get('collection_scope') != 'core_v1':
        return {}, {}
    if module == FUTURES and snapshot.get('verified') is not True:
        return {}, {}
    if module in (INDEX,TREASURY) and snapshot.get('validation_passed') is not True:
        return {}, {}
    records = snapshot.get({OPTIONS:'records', TREASURY:'contracts'}.get(module,'futures_contracts'), [])
    if module == INDEX:
        records = records + snapshot.get('options_contracts', [])
    rows = {}
    for row in records:
        code = row.get('source_code')
        dated = row.get('source_trade_date') == day and row.get('source_date_match', module == TREASURY) is True
        fields = OPTION_FIELDS if row.get('option_type') else FUTURES_FIELDS
        undated = module in (INDEX, TREASURY) and declared_undated(row, fields)
        if (not isinstance(code,str) or row.get('source_provider') != 'wind' or code in rows or not (dated or undated)
                or row.get('trade_date', day) != day or code.rpartition('.')[0] != row.get('contract')):
            return {}, {}
        rows[code] = row
    return snapshot, rows


def field_gaps(module, rows, references):
    """Untraded option Greeks and absent OHLC without trades are not retried."""
    targets, mismatches = defaultdict(list), {}
    confirmed = unconfirmed = missing = 0
    for code, row in rows.items():
        option = bool(row.get('option_type'))
        volume = row.get('volume')
        if module == OPTIONS and volume is None:
            targets['volume'].append(code)
        traded = positive(volume)
        value, reference = row.get('settle'), references.get(code)
        if not positive(value):
            missing += 1
            if module != OPTIONS or traded:
                targets['settle'].append(code)
        elif not positive(reference):
            unconfirmed += 1
        elif not isclose(value, reference, rel_tol=1e-9, abs_tol=1e-8):
            mismatches[code] = dict(settle=value, next_pre_settle=reference)
            targets['settle'].append(code)
        else:
            confirmed += 1
        if module == OPTIONS and traded:
            for field in RESEARCH_FIELDS:
                if not _valid_greek(field,row.get(field)) and not _valid_greek(
                        field, (row.get('greeks',{}).get('selected') or {}).get(field)):
                    targets[field].append(code)
        if module in (INDEX, TREASURY):
            for field in OPTION_FIELDS if option else FUTURES_FIELDS:
                if field == 'settle' or (row.get(field) is not None and not (field == 'pre_settle' and row[field] == 0)):
                    continue
                if row.get('volume') == 0 and field in ('open','high','low','close','turnover'):
                    continue
                targets[field].append(code)
    review = dict(confirmed=confirmed, unconfirmed=unconfirmed, missing=missing,
                  mismatch_count=len(mismatches), mismatches=mismatches)
    return {k:sorted(v) for k,v in targets.items()}, review


def scan_fields(root, closed):
    """Walk backwards one trading session at a time. Never bridge a missing day."""
    cursor = date.fromisoformat(closed)
    references, following = {}, None
    entries = []
    for _ in range(SESSIONS):
        day = str(cursor)
        eligible = set()
        for module in PATHS:
            snapshot, rows = dated_rows(root, day, module)
            targets, review = field_gaps(module, rows, references.get(module, {}))
            references[module] = {c:r['pre_settle'] for c,r in rows.items()
                                  if r.get('source_trade_date') == day and positive(r.get('pre_settle'))}
            if not rows:
                continue
            if module == FUTURES:
                eligible = {r['exchange']+':'+r['product'] for r in rows.values() if positive(r.get('settle'))}
            review['raw_zero_codes'] = sorted(c for c,r in rows.items() if r.get('settle') == 0
                                              or 'settle' in r.get('raw_zero_fields', ()))
            review['missing_codes'] = sorted(c for c,r in rows.items() if not positive(r.get('settle')))
            review['revisions'] = {c:r['settlement_revision'] for c,r in rows.items() if r.get('settlement_revision')}
            entry = dict(date=day, module=module, contract_count=len(rows), next_date=following,
                         settlement=review, target_counts={k:len(v) for k,v in targets.items()},
                         missing_by_field={k:[c for c in v if k != 'settle' or c not in review['mismatches']]
                                           for k,v in targets.items()})
            if module == OPTIONS:
                failed = set(snapshot.get('coverage', {}).get('failed_products', ()))
                entry.update(failed_products=sorted(failed), eligible_products=sorted(failed & eligible))
                traded = [r for r in rows.values() if positive(r.get('volume'))]
                entry['positive_volume_count'] = len(traded)
                entry['research_available'] = {field:len(traded)-len(targets.get(field,())) for field in RESEARCH_FIELDS}
            entry['status'] = ('needs_review' if review['mismatch_count'] else
                               'partial' if targets or entry.get('failed_products') or review['missing'] else
                               'unconfirmed' if review['unconfirmed'] else 'checked')
            entries.append(entry)
        following, cursor = day, previous_trading_day(cursor)
    return dict(schema_version=1, through=closed, sessions=SESSIONS, entries=entries,
                checked_groups=len(entries), expected_groups=SESSIONS * len(PATHS),
                scope='Dated Wind rows only. No following same-contract pre_settle means unconfirmed.',
                mismatch_count=sum(r['settlement']['mismatch_count'] for r in entries),
                pending_groups=sum(bool(r['target_counts'] or r.get('eligible_products')) for r in entries))


def attempt_key(task):
    return task['date'] + '/' + task['module']


def _priority(task):
    if task['module'] == FUTURES:
        return 0
    if task.get('eligible_products'):
        return 1
    if task['module'] == OPTIONS and task['target_counts'].get('volume'):
        return 2
    if task['target_counts'].get('iv_percent', 0) >= 10:
        return 2
    if task['module'] in (INDEX,TREASURY) and task['settlement']['mismatch_count']:
        return 3
    return 4 if task['target_counts'].get('settle') else 5


def extend_field_plan(work, root, settings, last_checked, attempted):
    """One bounded queue per explicit launch, after normal daily and history work."""
    audit = scan_fields(root, work['latest_completed_eod'])
    work['field_review'] = {k:v for k,v in audit.items() if k != 'entries'}
    blocked = {(t['module'],t['date']) for t in work['history_tasks']}
    for module, key in ((FUTURES,'dates'),(OPTIONS,'dates'),(INDEX,'index_dates'),(TREASURY,'treasury_dates')):
        for day in work.get('full_dates' if key=='dates' else key, []) + work.get('remaining_'+key, []):
            blocked.add((module,day))
    candidates = [r for r in audit['entries'] if (r['target_counts'] or r.get('eligible_products'))
                  and (r['module'],r['date']) not in blocked and (r['module']+'_fields',r['date']) not in attempted]
    # Oldest attempt first within the rolling window so a persistent vendor null
    # cannot consume the entire request allowance on every launch.
    candidates.sort(key=lambda r:(last_checked.get(attempt_key(r), ''), _priority(r)))
    limit = settings.get('max_field_tasks_per_run', 6)
    if not settings.get('max_field_requests_per_run', 24) or not settings.get('max_field_repair_seconds', 20):
        limit = 0
    if settings.get('max_field_requests_per_run', 24) < 9:
        candidates = [r for r in candidates if r['target_counts']]
    selected = sorted(candidates[:limit], key=lambda r:r['module'] != FUTURES)
    # Include a product-only dependent task only if its prerequisite is
    # scheduled too. Never connect Wind solely for an unselectable product.
    future_days = {r['date'] for r in selected if r['module']==FUTURES}
    if settings.get('max_field_requests_per_run',24) >= 10:
        for entry in audit['entries']:
            if (len(selected)<limit and entry['date'] in future_days and entry.get('failed_products')
                    and entry not in selected and (OPTIONS,entry['date']) not in blocked
                    and (OPTIONS+'_fields',entry['date']) not in attempted):
                selected.append(entry)
    work['field_repairs'] = [
        dict(module=r['module'], date=r['date'], next_date=r['next_date'], fields=r['target_counts'],
             settlement_mismatches=r['settlement']['mismatch_count'], products=r.get('failed_products', []))
        for r in selected]
    work['field_review']['deferred_groups'] = sum(r not in selected for r in candidates)
    work['has_work'] = work['has_work'] or bool(work['field_repairs'])
    return work
