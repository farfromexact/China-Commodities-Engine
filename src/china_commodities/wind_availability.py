"""Field availability for identity- and date-checked Wind observations."""
from .index_analytics import finite


class WindUnavailable(ValueError):
    """Wind supplied no usable observation for this request."""


FUTURES_FIELDS = ('open', 'high', 'low', 'close', 'settle', 'pre_settle', 'volume', 'open_interest', 'turnover')
OPTION_FIELDS = ('close', 'settle', 'pre_settle', 'volume', 'open_interest')
RESEARCH_FIELDS = ('iv_percent', 'delta', 'gamma')


def normalize_settlements(row):
    """Keep the vendor's zero observation separate from a usable settlement."""
    zeros = [key for key in ('settle', 'pre_settle') if finite(row.get(key)) and row[key] == 0]
    if not zeros:
        return False
    row['raw_zero_fields'] = sorted(set(row.get('raw_zero_fields', ())).union(zeros))
    for key in zeros:
        row[key] = None
    return True


def greek_value(field, value):
    if not finite(value) or abs(value) >= 1e300:
        return None
    if field == 'iv_percent':
        return value * 100 if value > 0 and finite(value * 100) else None
    if field == 'gamma':
        return value if value >= 0 else None
    return value if -1 <= value <= 1 else None


def numeric_quote(quote, fields, positive=()):
    for field in fields:
        value = quote[field]
        if not finite(value) or value >= 1e300 or value < 0 or (field in positive and value == 0):
            quote[field] = None
    return quote


def field_coverage(*groups):
    count = complete = 0
    missing = {}
    for rows, fields in groups:
        for row in rows:
            absent = [field for field in fields if row.get(field) is None]
            count += 1
            complete += not absent
            for field in absent:
                missing.setdefault(field, []).append(row['source_code'])
    return dict(status='partial' if missing else 'complete', contract_count=count,
                complete_contract_count=complete, missing_by_field={k:sorted(v) for k,v in missing.items()})


def valid_fields(row, fields, partial):
    return all(field in row and ((partial and row[field] is None)
               or (finite(row[field]) and row[field] >= 0)) for field in fields)


def no_dated_quote(fields):
    return dict.fromkeys(fields.split(',')) | dict(source_trade_date=None,source_date_match=False,
        record_state='no_dated_quote',source_date_basis='dated contract directory; no WindPy.wsd observation')


def declared_undated(row, fields):
    return (row.get('record_state')=='no_dated_quote' and row.get('source_trade_date') is None
            and row.get('source_date_match') is False and all(row.get(k) is None for k in fields))


def fill_fields(api, day, rows, targets, references):
    """Only target-day WSD can supply a value, even when T+1 suggests a correction."""
    from math import isclose
    from .option_quality import _valid_greek
    from .wind_daily_collect import batched_eod

    changes = 0
    for field, codes in targets.items():
        native = {'open_interest':'oi', 'turnover':'amt', 'iv_percent':'us_impliedvol'}.get(field,field)
        for offset in range(0, len(codes), 200):
            if getattr(api, 'exhausted', False):
                return changes
            batch = codes[offset:offset+200]
            api.discard('wsd', ','.join(batch), native, day, day, 'Days=Trading;Fill=Blank')
            values = batched_eod(api, batch, native, day, undated=set())
            for code, quote in values.items():
                row = rows[code]
                old = row.get(field)
                if field in RESEARCH_FIELDS:
                    value = greek_value(field, quote[native])
                else:
                    value = numeric_quote(quote, (native,), ('close','settle','pre_settle'))[native]
                if value is None or old == value:
                    continue
                if field == 'settle' and code in references:
                    if not isclose(value, references[code], rel_tol=1e-9, abs_tol=1e-8):
                        continue
                    if old and old > 0:
                        row['settlement_revision'] = dict(original=old, verified_wsd=value,
                                                          next_pre_settle=references[code])
                elif (old is not None and not (field in ('settle','pre_settle') and old == 0)
                      and not (field in RESEARCH_FIELDS and not _valid_greek(field, old))):
                    raise ValueError('field repair would replace a valid observation')
                normalize_settlements(row)
                row[field] = value
                if field in RESEARCH_FIELDS:
                    row['greeks'].update(quality='vendor_reported', selected_source='vendor')
                    for key in ('selected','vendor'):
                        if not isinstance(row['greeks'].get(key), dict):
                            row['greeks'][key] = {}
                        row['greeks'][key][field] = value
                if row.get('record_state') == 'no_dated_quote':
                    del row['record_state']
                    row.update(source_trade_date=day,source_date_match=True,source_date_basis='WindPy.wsd.Times')
                changes += 1
    return changes


def repair_fields(api, day, root, module, *, targets=None, references=None):
    """Repair validated index or treasury rows, retaining all other observations."""
    from datetime import date, datetime
    from pathlib import Path
    from . import wind_index, wind_treasury
    from .storage import read_json, write_json_if_changed
    from .trading_calendar import previous_trading_day, next_trading_day
    from .wind_daily import ZONE

    index=module=='index_derivatives'
    directory=Path(root)/module
    path=directory/'snapshots'/f'{day}.json'
    snapshot=read_json(path)
    validate=wind_index.validate if index else wind_treasury.validate
    if snapshot['trade_date']!=day or validate(snapshot):
        raise ValueError('invalid input for dated field repair')
    futures=snapshot['futures_contracts'] if index else snapshot['contracts']
    groups=[(futures,FUTURES_FIELDS)]
    if index:
        groups.append((snapshot['options_contracts'],OPTION_FIELDS))
    container=snapshot['coverage'] if index else snapshot
    rows={r['source_code']:r for records,_ in groups for r in records}
    if targets is None:
        targets = container['field_availability']['missing_by_field']
    changes = fill_fields(api, day, rows, targets, references or {})
    if changes:
        prior_day=str(previous_trading_day(date.fromisoformat(day)))
        previous=read_json(directory/'snapshots'/f'{prior_day}.json',default={})
        if previous.get('trade_date') != prior_day or validate(previous):
            previous={}
        prior={r['source_code']:r.get('open_interest') for r in previous.get('futures_contracts' if index else 'contracts',[])}
        for r in futures:
            close,settle=r['close'],r['pre_settle']
            if index:
                r['close_vs_pre_settle_pct']=(close/settle-1)*100 if close is not None and settle else None
            else:
                r['close_change_points']=close-settle if close is not None and settle is not None else None
            before=prior.get(r['source_code'])
            r['oi_change']=r['open_interest']-before if finite(before) and finite(r['open_interest']) else None
        if not index:
            snapshot['products']=wind_treasury.summary(futures)
        container['field_availability']=field_coverage(*groups)
        snapshot['fields_updated_at']=datetime.now(ZONE).isoformat()
        if validate(snapshot):
            raise ValueError('repaired Wind fields failed validation')
        write_json_if_changed(path,snapshot)
        latest_day = read_json(directory/'latest.json',default={}).get('trade_date')
        if latest_day == day:
            write_json_if_changed(directory/'latest.json',snapshot)
        elif not index and latest_day and latest_day > day and targets.get('open_interest'):
            # Treasury summaries are not part of the offline index history rebuild.
            following = str(next_trading_day(date.fromisoformat(day)))
            next_path = directory/'snapshots'/f'{following}.json'
            after = read_json(next_path, default={})
            if after.get('trade_date') == following and not validate(after):
                for row in after['contracts']:
                    before = rows.get(row['source_code'],{}).get('open_interest')
                    row['oi_change'] = row['open_interest']-before if finite(before) and finite(row['open_interest']) else None
                after['products'] = wind_treasury.summary(after['contracts'])
                write_json_if_changed(next_path, after)
                if latest_day == following:
                    write_json_if_changed(directory/'latest.json', after)
    return dict(mode='field_repair',date=day,updated_fields=changes)
