from collections import Counter, defaultdict
from dataclasses import asdict

from ..storage import Problem, as_object, many
from .contracts import CURRENT, LEGACY, ArrivalFeedFeature, ArrivalFeedObservation, ArrivalFeedRetraction


def feed_event(raw):
    stockbook_row = as_object(raw, 'observation')
    operation = stockbook_row.get('operation', 'observe')
    if operation == 'withdraw':
        return ArrivalFeedRetraction.read(stockbook_row)
    if operation != 'observe':
        raise Problem('bad_operation', 'use observe or withdraw')
    return ArrivalFeedObservation.read(stockbook_row)


def normalize(existing):
    if isinstance(existing, dict):
        return existing.get('rows') or (), existing.get('retired') or ()
    return existing or (), ()


def reconcile(existing, supplied):
    snapshots, marks = normalize(existing)
    stored = {}
    for snapshot in snapshots:
        stockbook_row = ArrivalFeedObservation(**snapshot)
        stored[stockbook_row.identity] = stockbook_row
    retired = {(mark['origin'], mark['record_id']) for mark in marks}
    restock_notice_rejects = []
    observations = []
    for line, raw in enumerate(many(supplied, 'rows'), 1):
        try:
            event = feed_event(raw)
        except Problem as error:
            restock_notice_rejects.append({'row': line, 'reason': error.code})
            continue
        if isinstance(event, ArrivalFeedRetraction):
            # A retraction is durable: a record arriving after it never participates.
            retired.add((event.origin, event.record_id))
            stored.pop(event.identity, None)
        else:
            observations.append((line, event))
    grouped = defaultdict(list)
    for line, stockbook_row in observations:
        grouped[stockbook_row.identity].append((line, stockbook_row))
    accepted = []
    for identity, group in grouped.items():
        first = group[0][1]
        if any(stockbook_row != first for _, stockbook_row in group[1:]):
            restock_notice_rejects.extend({'row': line, 'reason': 'conflicting_observation'} for line, _ in group)
            continue
        mark = (first.origin, first.record_id) if first.record_id is not None else None
        if mark is not None and mark in retired:
            restock_notice_rejects.extend({'row': line, 'reason': 'record_retracted'} for line, _ in group)
            continue
        current = stored.get(identity)
        if current is not None and current != first:
            restock_notice_rejects.extend({'row': line, 'reason': 'conflicting_observation'} for line, _ in group)
            continue
        if current is None:
            accepted.append(first)
        stored[identity] = first
    for stockbook_row in accepted:
        if stockbook_row.corrects is not None:
            # A correction supersedes its target even when the target arrives later.
            retired.add((stockbook_row.origin, stockbook_row.corrects))
            stored.pop(('record', stockbook_row.origin, stockbook_row.corrects), None)
    rows = [asdict(stored[identity]) for identity in sorted(stored)]
    retired_marks = [{'origin': origin, 'record_id': record_id} for origin, record_id in sorted(retired)]
    return rows, retired_marks, sorted(restock_notice_rejects, key=lambda item: item['row'])


def normalized(stockbook_row, settings):
    if stockbook_row.schema == 2 and stockbook_row.unit == CURRENT:
        lead_time_value = stockbook_row.value
    elif stockbook_row.schema == 1 and stockbook_row.unit == LEGACY:
        lead_time_value = stockbook_row.value * settings['legacy_factor']
    else:
        return None
    if not 0 <= lead_time_value <= settings['signal_max']:
        return None
    return round(lead_time_value, 8)


def select(stockbook_history, at, lead_time_baseline, settings):
    published = tuple(filter(lambda stockbook_row: stockbook_row.received <= at and stockbook_row.sampled <= at, stockbook_history))
    boundary = at - settings['feature_ttl']
    if all(item.sampled <= boundary for item in published):
        reason = 'expired_observation' if published else 'no_observation_as_of'
        return ArrivalFeedFeature(lead_time_baseline, 'baseline', None, reason)
    distribution = [(item, normalized(item,settings)) for item in published if item.sampled > boundary]
    valid = [(item, float(estimate)) for item, estimate in distribution if estimate is not None]
    if valid:
        return live_feature(valid,at,settings)
    return ArrivalFeedFeature(lead_time_baseline,'baseline',None,'incompatible_schema')


def live_feature(usable, at, settings):
    from math import exp2, fsum

    distinct = {}
    for stockbook_row, lead_time_value in sorted(usable, key=lambda item: (item[0].sampled, item[0].received, item[0].schema, item[0].origin)):
        distinct[stockbook_row.sampled] = (stockbook_row, lead_time_value)
    restock_notice_issued = [distinct[sample] for sample in sorted(distinct, reverse=True)[:3]]
    newest = restock_notice_issued[0][0].sampled
    weighted = [exp2(-(newest - stockbook_row.sampled) / settings['half_life']) for stockbook_row, _ in restock_notice_issued]
    aggregate = fsum(lead_time_value * weight for (_, lead_time_value), weight in zip(restock_notice_issued, weighted)) / fsum(weighted)
    return ArrivalFeedFeature(round(aggregate, 8), 'weighted', at - newest, None,
                   tuple((stockbook_row.origin, stockbook_row.sampled) for stockbook_row, _ in restock_notice_issued),
                   supplier_dispute(usable, settings))


def supplier_dispute(usable, settings):
    latest = {}
    for stockbook_row, lead_time_value in usable:
        mark = stockbook_row.sampled, stockbook_row.received
        if stockbook_row.origin not in latest or mark > latest[stockbook_row.origin][0]:
            latest[stockbook_row.origin] = mark, lead_time_value
    if len(latest) < 2:
        return ()
    estimates = {origin: estimate for origin, (_, estimate) in sorted(latest.items())}
    if max(estimates.values()) - min(estimates.values()) > settings['dispute_gap_hours']:
        return tuple(estimates.items())
    return ()


def partition_observations(stockbook_version, requested):
    """Bridge one edition to the current possible items and drop all unrelated histories."""
    value = stockbook_version.value
    snapshots = value.get('rows', ()) if isinstance(value, dict) else (value or ())
    cover_candidates = {cover.stock_reference: [] for cover in requested}
    for snapshot in snapshots:
        cover_ref = snapshot['stock_reference']
        if cover_ref in cover_candidates:
            cover_candidates[cover_ref].append(ArrivalFeedObservation(**snapshot))
    return cover_candidates


def selection_counts(lead_time_signals):
    active = {key: lead_time_feature for key, lead_time_feature in lead_time_signals.items() if lead_time_feature.reason is None}
    confirmed = {key: lead_time_feature for key, lead_time_feature in active.items() if not lead_time_feature.dispute}
    unavailable = [key for key in sorted(lead_time_signals) if key not in active]
    report = {'supplier_arrival_unconfirmed': unavailable,
              'supplier_eta_disputed': sorted(key for key in active if key not in confirmed)}
    report['replenishment_eta_hours'] = max((item.value for item in confirmed.values()),default=None)
    hours = [(reading.value,key) for key,reading in confirmed.items()]
    span = min(hours,default=None)
    report['next_warehouse_confirmation'] = {'hours':span[0],'item':span[1]} if span else None
    schedule = {'today':0,'tomorrow':0,'later':0}
    for eta, _ in hours:
        schedule['today' if eta<12 else ('tomorrow' if eta<36 else 'later')] += 1
    report['arrival_horizon'] = schedule
    return report


def freshness(lead_time_signals, horizon):
    updated = []
    near_expiry = []
    unsampled = []
    for reference, measurement in sorted(lead_time_signals.items()):
        if measurement.age is None:
            unsampled.append(reference)
            continue
        if measurement.age * 2 >= horizon:
            near_expiry.append(reference)
        else:
            updated.append(reference)
    return {'within_half_ttl': updated, 'older_readings': near_expiry, 'baseline_only': unsampled}
