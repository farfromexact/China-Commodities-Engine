"""The first commodity research read, projected from the published report."""
from datetime import date, datetime
import json
import re


FORMAT = 'radar_commodity_screen_v2'
COLUMNS = (
    'product_key', 'product_name', 'sector', 'current_contract', 'current_contract_month',
    'main_contract_roll_flag', 'settlement_return_pct.1D', 'settlement_return_pct.3D',
    'settlement_return_pct.5D', 'settlement_return_pct.20D', 'delta_OI_1D', 'delta_OI_pct_1D',
    'volume_zscore', 'oi_level_zscore', 'oi_change_zscore', 'realized_vol_20d_annualized_pct',
    'curve.nearest_liquid_contract', 'curve.next_liquid_contract', 'curve.current', 'curve.zscore',
    'curve.pair_roll_flag',
)


def _field(product, column):
    value = product
    for key in column.split('.'):
        value = value.get(key) if isinstance(value, dict) else None
    return int(value) if type(value) is bool else value


def _locations(products, report_index, pages):
    """Locate exact original array positions, including records split across parts."""
    keys = [product['product_key'] for product in products]
    if (any(not isinstance(key, str) or not re.fullmatch(r'[A-Za-z0-9_]+:[A-Za-z0-9_]+', key) for key in keys)
            or len(keys) != len(set(keys)) or len(keys) != report_index['counts']['products']):
        raise ValueError('Invalid or duplicate commodity product identity')
    details = {key: {'pointer': f'/products/{i}', 'source_pages': []} for i, key in enumerate(keys)}
    product_pages, quality_pages = [], []
    for page, entry in zip(pages, report_index['parts'], strict=True):
        positions = set()
        has_quality = False
        for item in page['fragments']:
            path = item['path']
            if not path and 'value' in item:
                positions.update(range(len(keys)))
                has_quality = 'quality' in item['value']
            elif path[:1] == ['products']:
                if len(path) > 1:
                    positions.add(path[1])
                elif 'value' in item:
                    positions.update(range(len(keys)))
            elif path[:1] == ['quality']:
                has_quality = True
        if positions:
            product_pages.append(entry['path'])
            for pos in positions:
                details[keys[pos]]['source_pages'].append(entry['path'])
        if has_quality:
            quality_pages.append(entry['path'])
    if not quality_pages or any(not detail['source_pages'] for detail in details.values()):
        raise ValueError('Missing commodity product or quality source pages')
    return details, product_pages, quality_pages


def _aware(value):
    if not isinstance(value, str):
        return None
    try:
        instant = datetime.fromisoformat(value)
    except ValueError:
        return None
    return instant if instant.utcoffset() is not None else None


def _last_night_bar(night, source):
    start, end = _aware(night.get('session_start')), _aware(night.get('session_end'))
    day = night['trading_date']
    if not start or not end:
        return None
    latest = None
    for record in source.get('records', []):
        if (record.get('record_state') != 'night_session' or record.get('trading_date') != day
                or record.get('ohlcv_scope') != 'completed_night_5min_bars'):
            continue
        stamp = _aware(record.get('source_timestamp'))
        if stamp and start <= stamp <= end and (latest is None or stamp > latest):
            latest = stamp
    return latest


def _batch_clock(report, night_source):
    snapshot = report['current_market_snapshot']
    day = date.fromisoformat(snapshot.get('trading_date') or report['requested_date'])
    # The native EOD pointer constructs its 15:00 boundary from a trade date.
    # Wind daily observations establish the day, not a vendor snapshot clock.
    minute = snapshot.get('mode') == 'intraday'
    as_of = _aware(snapshot.get('as_of')) if minute else None
    night = report.get('night_session', {})
    night_day = night.get('trading_date')
    if (night_day and night_source.get('trading_date') == night_day
            and night.get('published') is True and night.get('validation_passed') is True):
        night_day = date.fromisoformat(night_day)
        if night_day > day or (night_day == day and minute):
            last_bar = _last_night_bar(night, night_source)
            if night_day > day or (last_bar and (as_of is None or last_bar > as_of)):
                day, as_of = night_day, last_bar
    return day.isoformat(), as_of.isoformat() if as_of else None


def build_screen(report, overview, manifest, report_index, pages, night_source):
    products = report['products']
    details, product_pages, quality_pages = _locations(products, report_index, pages)
    if sorted(details) != overview['product_keys']:
        raise ValueError('Commodity screen and overview have different product universes')
    labels = {key: list(dict.fromkeys(product.get(key) for product in products))
              for key in ('sector', 'current_contract_month')}
    rows, qualities, quality_ids = [], [], {}
    for product in products:
        quality = product['quality']
        signature = json.dumps(quality, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
        if signature not in quality_ids:
            quality_ids[signature] = len(qualities)
            qualities.append(quality)
        row = [labels[col].index(product.get(col)) if col in labels else _field(product, col) for col in COLUMNS]
        rows.append([*row, quality_ids[signature]])

    quality = report['quality']
    futures_status = quality.get('futures_status', {})
    market_state = next((item for item in report['module_freshness'] if item['module'] == 'market_state'), {})
    night = report.get('night_session', {})
    trade_date, as_of = _batch_clock(report, night_source)
    return {
        'format': FORMAT, 'layout': 'inline', 'source_repo': 'farfromexact/China-Commodities-Engine',
        'trade_date': trade_date, 'as_of': as_of,
        'generated_at': report['generated_at'], 'requested_date': report['requested_date'],
        'product_eod_date': market_state.get('requested_date'),
        'current_market_snapshot': report['current_market_snapshot'],
        'frequency': report['frequency'], 'intraday': report['intraday'],
        'has_night_session': report['has_night_session'],
        'night_session': {key: night.get(key) for key in (
            'trading_date', 'session_start_date', 'session_end_date', 'session_start', 'session_end')},
        'source': {
            'manifest': 'data/chat/manifest.json', 'overview': manifest['overview']['path'],
            'report_index': manifest['sources']['report']['path'],
            'report_index_sha256': manifest['sources']['report']['sha256'],
            'full_report': report_index['source_path'], 'full_report_sha256': report_index['source_sha256'],
            'full_report_content_sha256': report_index['content_sha256'],
            'source_hash_basis': report_index['source_hash_basis'],
            'product_pages': product_pages, 'quality_pages': quality_pages,
        },
        'product_count': len(rows), 'missing_sources': manifest['missing_sources'],
        'module_freshness': report['module_freshness'],
        'limitations': list(dict.fromkeys(overview['limitations'] + quality.get('limitations', []))),
        'execution_policy': report['execution_policy'], 'options_quality': overview['options_quality'],
        'futures_validation_errors': futures_status.get('validation_errors'),
        'module_quality': futures_status.get('module_quality'),
        'full_market_ready': report['futures'].get('full_market_ready'),
        'market_state_quality': quality.get('market_state_quality'),
        'night_session_status': quality.get('night_session_status'),
        **({'wind_unavailable': report['wind_unavailable']} if 'wind_unavailable' in report else {}),
        'labels': labels, 'product_quality': qualities, 'details': details,
        'columns': [*(col + '_index' if col in labels else col for col in COLUMNS), 'product_quality_index'],
        'rows': rows,
    }
