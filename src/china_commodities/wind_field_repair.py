"""Bounded second-pass Wind requests for gaps in already released EOD rows."""
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
import time

from .catalog import load_catalog
from .features import build_curve_features, enrich_and_score_curves, select_candidates
from .history_storage import append_parquet_history, _futures_history_rows
from .index_analytics import positive
from .option_storage import publish_option_eod, validate_option_snapshot
from .quality import validate_snapshot
from .storage import read_json, write_json_if_changed
from .trading_calendar import previous_trading_day
from .wind_availability import (FUTURES_FIELDS, OPTION_FIELDS, WindUnavailable, field_coverage,
                                fill_fields, normalize_settlements, repair_fields)
from .wind_daily import options_observed, ZONE
from .wind_daily_collect import options
from .wind_field_audit import (FUTURES, OPTIONS, INDEX, TREASURY, PATHS, dated_rows, field_gaps)


class RepairBudget:
    """One per launch. Never interrupt or retry an in-flight synchronous SDK call."""
    def __init__(self, api, settings):
        self.api = api
        self.remaining = settings['max_field_requests_per_run']
        self.deadline = time.monotonic() + settings['max_field_repair_seconds']
        self.used = 0
        self.blocked = False

    @property
    def exhausted(self):
        return self.remaining <= 0 or time.monotonic() >= self.deadline or bool(self.api.session_error)

    def discard(self, method, *args):
        self.api.discard(method, *args)

    def call(self, method, *args):
        # Leave room for the eight single-field quote batches after option selection.
        if self.exhausted or (method == 'wset' and self.remaining <= 8):
            if method == 'wsd':
                self.blocked = True
            raise WindUnavailable('repair request budget exhausted')
        self.remaining -= 1
        self.used += 1
        # Every repair request represents a known gap. An old empty result may
        # still exist for a complete batch of previously absent contracts.
        if method == 'wset':
            self.discard(method, *args)
        return self.api.call(method, *args)


def _save_futures(root, snapshot, catalog):
    day, rows = snapshot['trade_date'], snapshot['futures_contracts']
    for row in rows:
        settle, before = row.get('settle'), row.get('pre_settle')
        row['settle_return_pct'] = (settle/before-1)*100 if positive(before) and positive(settle) else None
    curves = enrich_and_score_curves(build_curve_features(rows, catalog), snapshot['warehouse_inventory'],
                                     snapshot['proxy_basis'], snapshot['commodity_options'], snapshot['member_rankings'])
    candidates = select_candidates(curves)
    snapshot.update(commodity_curves=curves, heatmap_candidates=candidates,
                    fields_updated_at=datetime.now(ZONE).isoformat())
    coverage = snapshot['quality_metrics'].setdefault('wind_eod_fields', {})
    coverage.update(field_coverage((rows, FUTURES_FIELDS)))
    if coverage.get('undated_contracts') or coverage.get('unavailable_product_directories'):
        coverage['status'] = 'partial'
    if validate_snapshot(snapshot):
        raise ValueError('invalid repaired futures snapshot')
    write_json_if_changed(root / PATHS[FUTURES].format(day), snapshot)
    append_parquet_history(root / 'history/futures.parquet', _futures_history_rows(day,'wind',rows),
                           key_fields=('trade_date','exchange','contract'))
    by_product = {(r['exchange'],r['product']):r for r in curves}
    history_path = root / 'radar_history.json'
    history = read_json(history_path, default={})
    for record in history.get('records', []):
        if record['trade_date'] == day:
            for product in record['products']:
                curve = by_product[product['exchange'], product['product']]
                product.update(near_minus_next_pct=curve['near_next_curve'].get('near_minus_deferred_pct'),
                               cross_sectional_activity_score=curve.get('cross_sectional_activity_score'))
            write_json_if_changed(history_path, history)
            break
    latest = read_json(root/'latest.json', default={})
    if latest.get('trade_date') != day:
        return
    # The latest view can already have separately joined option status and provenance.
    latest.update({k:snapshot[k] for k in ('futures_contracts','commodity_curves','heatmap_candidates','fields_updated_at')})
    latest['quality_metrics']['wind_eod_fields'] = coverage
    write_json_if_changed(root/'latest.json', latest)
    for filename in ('last_run_status.json','radar_latest.json'):
        view = read_json(root/filename, default={})
        if view.get('trade_date', view.get('run_date')) != day:
            continue
        view['quality_metrics']['wind_eod_fields'] = coverage
        if filename == 'radar_latest.json':
            view['heatmap'] = candidates
            for item in view['curve_basis']:
                curve = by_product[item['exchange'],item['product']]
                item.update({k:curve.get(k) for k in ('main_contract','near_next_curve','basis',
                            'cross_sectional_activity_score','score_rank','evidence','evidence_count')})
        write_json_if_changed(root/filename, view)


def _save_options(root, snapshot):
    from .wind_commodity_details import align_repaired_books
    day, records = snapshot['trade_date'], snapshot['records']
    for row in records:
        normalize_settlements(row)
    snapshot['coverage']['field_availability'] = field_coverage((records, OPTION_FIELDS))
    snapshot['fields_updated_at'] = datetime.now(ZONE).isoformat()
    validate_option_snapshot(snapshot)
    align_repaired_books(root, day, snapshot)
    publish_option_eod(snapshot, root, surface_shadow_days=1)
    status = read_json(root/'options/last_run_status.json', default={})
    if status.get('trade_date') == day:
        status.update(coverage=snapshot['coverage'], quote_contract_count=len(records))
        write_json_if_changed(root/'options/last_run_status.json', status)
    path = root / f'wind_daily/completed/{day}.json'
    receipt = read_json(path, default={})
    if receipt.get('trade_date') == day and receipt.get('provider') == 'wind':
        receipt['option_product_count'] = snapshot['coverage']['successful_product_count']
        write_json_if_changed(path, receipt)


def _add_failed_products(api, day, root, snapshot, products, catalog):
    """Select only previously absent products. Keep every existing strike and quote."""
    if not products or api.remaining < 9 or api.exhausted:
        return []
    futures, rows = dated_rows(root, day, FUTURES)
    if not rows or validate_snapshot(futures):
        return []
    eligible = set(products).intersection(snapshot['coverage']['failed_products'])
    eligible &= {r['exchange']+':'+r['product'] for r in rows.values() if positive(r.get('settle'))}
    sample = tuple(p for p in catalog.options if p.exchange+':'+p.product in eligible)[:5]
    if not sample:
        return []
    prior = str(previous_trading_day(date.fromisoformat(day)))
    previous, prior_rows = dated_rows(root, prior, OPTIONS)
    if prior_rows and not options_observed(previous, prior, catalog):
        prior_rows = {}
    try:
        new = options(api, day, list(rows.values()), catalog=replace(catalog, options=sample),
                      previous=list(prior_rows.values()), batched=True)
    except WindUnavailable:
        return []
    # A truncated eight-field fetch must not promote a new product on partial identity.
    if not new['quote_coverage_complete'] or api.blocked:
        return []
    additions = {p['product_key']:p for p in new['collection_plans'] if not p.get('state')}
    snapshot['collection_plans'] = [additions.get(p['product_key'],p) for p in snapshot['collection_plans']]
    records = snapshot['records']
    records.extend(new['records'])
    records.sort(key=lambda r:(r['exchange'], r['product'], r['contract']))
    coverage = snapshot['coverage']
    failed = sorted(set(coverage['failed_products']) - additions.keys())
    found = sorted({r['exchange']+':'+r['product'] for r in records})
    restored = {r['source_code'] for r in new['records']}
    coverage['undated_contracts'] = sorted(set(coverage.get('undated_contracts',[])) - restored)
    coverage.update(failed_products=failed, failed_product_count=len(failed), successful_products=found,
                    successful_product_count=len(found), product_coverage=len(found)/coverage['expected_product_count'],
                    scope_complete=not failed)
    expected = sum(p['selected_contract_count'] for p in snapshot['collection_plans'])
    snapshot.update(directory_contract_count=sum(p.get('directory_contract_count',0) for p in snapshot['collection_plans']),
                    universe_contract_count=expected, quote_contract_count=len(records),
                    quote_coverage_complete=len(records)==expected)
    if not options_observed(snapshot, day, catalog):
        raise ValueError('repaired option sample failed coverage validation')
    return sorted(additions)


def run_repair(api, day, root, task, *, catalog=None):
    """Re-evaluate the announced gap against staging just before reading the vendor."""
    root = Path(root)
    module = task['module']
    snapshot, rows = dated_rows(root, day, module)
    result = dict(mode='field_repair', date=day, updated_fields=0, added_products=[])
    if not rows or api.exhausted:
        return result
    references = {}
    following = task.get('next_date')
    if following and str(previous_trading_day(date.fromisoformat(following))) == day:
        _, following_rows = dated_rows(root, following, module)
        references = {c:r['pre_settle'] for c,r in following_rows.items()
                      if r.get('source_trade_date') == following and positive(r.get('pre_settle'))}
    targets, _ = field_gaps(module, rows, references)
    if module in (INDEX, TREASURY):
        return repair_fields(api, day, root, module, targets=targets, references=references)
    catalog = catalog or load_catalog()
    if module == FUTURES:
        if validate_snapshot(snapshot):
            raise ValueError('invalid input for commodity settlement repair')
        old_prices = {code:row.get('settle') for code,row in rows.items()}
        changes = fill_fields(api, day, rows, targets, references)
        if changes:
            _save_futures(root, snapshot, catalog)
            # Maintain the underlying join even when the chosen sample itself is unchanged.
            chain, option_rows = dated_rows(root, day, OPTIONS)
            updated = False
            for option in option_rows.values():
                code = option['underlying_contract'] + '.' + option['source_code'].rsplit('.',1)[1]
                price = rows.get(code,{}).get('settle')
                if positive(price) and old_prices[code] != price and price != option['underlying_settle']:
                    option['underlying_settle'] = price
                    updated = True
            if updated:
                _save_options(root, chain)
    else:
        if not options_observed(snapshot, day, catalog):
            raise ValueError('invalid input for commodity option repair')
        changes = 0
        if 'volume' in targets:
            # Volume determines which contracts qualify for settlement and Greek checks.
            changes = fill_fields(api, day, rows, {'volume': targets['volume']}, references)
            if changes and not api.exhausted:
                targets, _ = field_gaps(module, rows, references)
            # A blank response stays pending until another manual launch.
            targets.pop('volume', None)
        changes += fill_fields(api, day, rows, targets, references)
        result['added_products'] = _add_failed_products(api, day, root, snapshot, task.get('products'), catalog)
        if changes or result['added_products']:
            _save_options(root, snapshot)
    result['updated_fields'] = changes
    return result
