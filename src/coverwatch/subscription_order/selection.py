from collections import Counter
from dataclasses import replace
from itertools import groupby
from math import log1p

from .contracts import SubscriptionOrderDecision, SubscriptionOrderLine


def ordered(cover_candidates, penalty):
    return sorted(cover_candidates, key=lambda item: (*penalty(item), -item.match.relevance, item.stock_reference))


def allocate(cover_candidates, limit, amount, reason):
    remaining = amount
    accepted = []
    for cover_candidate in cover_candidates:
        allocated = min(remaining, cover_candidate.entry.in_stock)
        if allocated > 0:
            accepted.append(SubscriptionOrderLine(cover_candidate, allocated, reason))
            remaining -= allocated
        if remaining == 0 or len(accepted) == limit:
            break
    return tuple(accepted), remaining


def placed(borough_records, limit, quantity, why):
    return tuple(SubscriptionOrderLine(item, quantity, why) for item in borough_records[:limit])


def diversify(borough_records, limit, per_group, attribute, penalty):
    remaining = list(borough_records)
    used = Counter()
    restock_notice_issued = []
    while remaining and len(restock_notice_issued) < limit:
        valid = [item for item in remaining if used[getattr(item.entry, attribute)] < per_group]
        if not valid:
            break
        choice = min(valid, key=lambda c: (*penalty(c, used[getattr(c.entry, attribute)]),
                                           -c.match.relevance, c.stock_reference))
        used[getattr(choice.entry, attribute)] += 1
        remaining.remove(choice)
        restock_notice_issued.append(choice)
    return restock_notice_issued, dict(used)


def plan(cover_candidates, view, settings):
    if not cover_candidates:
        return SubscriptionOrderDecision(reasons={'no_candidates': 1})
    return decide(cover_candidates, view, settings)


def decide(cover_candidates, view, settings):
    acknowledged = {stockbook_row['item_id'] for stockbook_row in view.events if stockbook_row['kind'] == 'acknowledge'}
    def notification_key(item):
        return item.stock_reference + '@' + str(item.entry.stocked_since)

    pending = [item for item in cover_candidates if notification_key(item) not in acknowledged]
    rank = lambda item: (item.feature.value, -item.entry.in_stock, -item.entry.supplier_grade)
    confirmed = ordered([item for item in pending if not item.feature.dispute], rank)
    disputed = ordered([item for item in pending if item.feature.dispute], rank)
    limited = (confirmed + disputed)[:view.limit]
    held = {item.stock_reference for item in limited}
    lines = tuple(SubscriptionOrderLine(item, 1, 'supplier_eta_unconfirmed' if item.feature.dispute else 'subscriber_has_not_received_notice')
                  for item in limited)
    reasons = {'already_received': len(cover_candidates) - len(pending)}
    if disputed:
        reasons['supplier_eta_disputed'] = len(disputed)
    return SubscriptionOrderDecision(lines, 'arrival_notice_ready' if limited else 'subscriber_up_to_date',
                    reasons=reasons,
                    details={'delivery_keys': {item.stock_reference: notification_key(item) for item in limited},
                             'slot_arbitration': tuple({'identifier': item.stock_reference,
                                                        'ruling': 'held_unconfirmed' if item.stock_reference in held else 'released',
                                                        'reason': 'supplier_eta_disputed'} for item in disputed)})


def explain(plan, cover_candidates, view):
    arriving = {line.candidate.stock_reference:line.candidate.feature.value for line in plan.lines}
    used = len({item['item_id'] for item in view.events})
    return {'earliest_notice_hours':min(arriving.values(),default=None),'current_arrivals_by_source':arriving,
            'subscription_acknowledgments':used,'eligible_span_mm':view.demand.frame_span_mm,
            'supplier_eta_disputed':sorted(item.stock_reference for item in cover_candidates if item.feature.dispute)}
