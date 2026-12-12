"""Compare two explicitly dated index-futures EOD files offline, writing only stdout."""
import argparse
from collections import Counter
from datetime import date, datetime
from decimal import Decimal
import json
import math
from pathlib import Path
import re


FIELDS = ('close', 'settle', 'volume', 'open_interest')
UNITS = {'price_unit': 'index_points', 'volume_unit': 'contracts'}
SNAPSHOTS = Path(__file__).resolve().parents[1] / 'data/index_derivatives/snapshots'


def _day(value):
    if isinstance(value, datetime):
        return value.date()
    return date.fromisoformat(str(value))


def _quote(row, field):
    names = ('open_interest', 'position', 'oi') if field == 'open_interest' else (field,)
    values = []
    for name in names:
        value = row.get(name)
        if value is None or (isinstance(value, float) and math.isnan(value)):
            continue
        if (isinstance(value, bool) or not isinstance(value, (int, float, Decimal))
                or not math.isfinite(value) or value < 0):
            raise ValueError(f'invalid {name}')
        if field in ('close', 'settle'):
            return float(value) if value else None
        if int(value) != value:
            raise ValueError(f'non-integral contract count in {name}')
        values.append(int(value))
    if len(set(values)) > 1:
        raise ValueError('conflicting open_interest / position / oi')
    return values[0] if values else None


def read_day(path, day, *, price_unit=None, volume_unit=None):
    header = {}
    if path.suffix.lower() == '.parquet':
        from pyarrow.parquet import ParquetFile
        with ParquetFile(path) as parquet:
            rows = parquet.read().to_pylist()
    elif path.suffix.lower() == '.json':
        rows = json.loads(path.read_text(encoding='utf-8-sig'))
        if isinstance(rows, dict):
            header = rows
            rows = header.get('futures_contracts', header.get('records', header.get('rows')))
    else:
        raise ValueError('expected .parquet or .json')
    if not isinstance(rows, list) or not rows:
        raise ValueError('expected a nonempty single-day table')
    if _day(header.get('trade_date', day)) != day:
        raise ValueError('file trade_date mismatch')
    declared = dict(price_unit=price_unit, volume_unit=volume_unit)
    result = {}
    for row in rows:
        if not isinstance(row, dict) or _day(row.get('trade_date', header.get('trade_date'))) != day:
            raise ValueError('row trade_date mismatch')
        code = str(row.get('source_code') or row.get('wind_code') or row.get('code') or '').upper()
        if not re.fullmatch(r'(IF|IH|IC|IM)\d{2}(0[1-9]|1[0-2])\.CFE', code):
            raise ValueError(f'expected a dated CFFEX contract code, got {code!r}')
        if code in result:
            raise ValueError(f'duplicate contract {code}')
        quote = {field: _quote(row, field) for field in FIELDS}
        for source in (header, row):
            source_day = source.get('source_trade_date', day)
            if source_day is not None and _day(source_day) != day:
                raise ValueError(f'{code} source_trade_date mismatch')
            if (source_day is None or source.get('source_date_match', True) is not True) and any(
                    value is not None for value in quote.values()):
                raise ValueError(f'{code} unverified source date')
            if str(source.get('frequency','EOD')).upper() not in ('EOD', 'D', '1D', 'DAILY'):
                raise ValueError(f'{code} expected daily data')
            if source.get('open_interest_unit','contracts') != 'contracts':
                raise ValueError(f'{code} incompatible open_interest_unit')
        for field, expected in UNITS.items():
            units = {source[field] for source in (header, row, declared) if source.get(field) is not None}
            if units != {expected}:
                raise ValueError(f'{code} missing or incompatible {field}, expected {expected}')
        result[code] = quote
    return result


def compare(local, external, day):
    shared = local.keys() & external.keys()
    local_only, external_only = sorted(local.keys()-shared), sorted(external.keys()-shared)
    differences, counts = [], Counter()
    for code in sorted(shared):
        for field in FIELDS:
            left, right = local[code][field], external[code][field]
            if left is None or right is None:
                reason = 'missing_both' if left is right else 'missing_local' if left is None else 'missing_external'
            elif left == right or (field in ('close', 'settle') and abs(left-right) <= 1e-8):
                counts['equal'] += 1
                continue
            else:
                reason = 'mismatch'
            counts[reason] += 1
            differences.append(dict(code=code, field=field, reason=reason, local=left, external=right))
    return dict(trade_date=day.isoformat(), units=UNITS, shared_contracts=len(shared),
                local_only=local_only, external_only=external_only, field_counts=dict(counts),
                differences=differences, matched=not (differences or local_only or external_only))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--date', type=date.fromisoformat, required=True)
    parser.add_argument('--external', type=Path, required=True)
    parser.add_argument('--local', type=Path, help='Default: dated snapshot in data/index_derivatives')
    parser.add_argument('--external-price-unit', choices=['index_points'])
    parser.add_argument('--external-volume-unit', choices=['contracts'])
    args = parser.parse_args(argv)
    try:
        local = read_day(args.local or SNAPSHOTS / f'{args.date}.json', args.date)
        external = read_day(args.external, args.date, price_unit=args.external_price_unit,
                            volume_unit=args.external_volume_unit)
    except (OSError, ValueError, TypeError) as exc:
        parser.error(str(exc))
    report = compare(local, external, args.date)
    print(json.dumps(report, ensure_ascii=False, allow_nan=False, indent=2))
    return 0 if report['matched'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
