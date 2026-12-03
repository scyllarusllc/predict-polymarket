"""Read-only study helpers; never submit orders."""
from __future__ import annotations

import json
import re
import sqlite3
import time
from collections import defaultdict
from urllib.request import Request, urlopen

import cheap_side


def fee(price):
    return 0.05 * price * (1 - price)


def maker_crossing_study(bid=0.48, window_seconds=120, unwind_seconds=30):
    """Ask crossing is an upper bound on possible maker fills, not proof of fill."""
    with cheap_side.db() as con:
        con.row_factory = sqlite3.Row
        rows = con.execute('SELECT * FROM ticks ORDER BY period_start, observed_ms').fetchall()
        winners = {r['period_start']: r['winner'] for r in con.execute("SELECT period_start,winner FROM rounds WHERE horizon='5m'")}
    grouped = defaultdict(list)
    for row in rows:
        grouped[row['period_start']].append(row)
    events = []
    crossed_at_placement = 0
    for period, ticks in sorted(grouped.items()):
        if period + 300 > time.time():
            continue
        opening = next((r for r in ticks if 0 <= r['observed_ms'] / 1000 - period <= 5), None)
        if (opening is None or opening['up_ask'] is None or opening['down_ask'] is None
                or opening['up_ask'] <= bid or opening['down_ask'] <= bid):
            crossed_at_placement += 1
            continue
        crossed = {}
        first_ms = None
        for row in ticks:
            elapsed = row['observed_ms'] / 1000 - period
            if not 0 <= elapsed < window_seconds:
                continue
            if first_ms is not None and row['observed_ms'] - first_ms > unwind_seconds * 1000:
                break
            for side in ('up', 'down'):
                if side not in crossed and row[f'{side}_ask'] is not None and row[f'{side}_ask'] <= bid:
                    crossed[side] = row
                    first_ms = first_ms or row['observed_ms']
            if len(crossed) == 2:
                break
        if not crossed:
            continue
        winner = winners.get(period)
        pnl = None
        status = '双侧穿价' if len(crossed) == 2 else '单侧穿价'
        if len(crossed) == 2:
            pnl = round(1 - 2 * bid, 4)
        else:
            side = next(iter(crossed))
            # If timeout quote is available, unwind at real bid; otherwise settle.
            end_ms = first_ms + unwind_seconds * 1000
            unwind = next((r for r in ticks if r['observed_ms'] >= end_ms and
                           r[f'{side}_bid'] is not None and r[f'{side}_bid_size'] is not None and
                           r[f'{side}_bid_size'] >= 1), None)
            if unwind:
                pnl = round(unwind[f'{side}_bid'] - fee(unwind[f'{side}_bid']) - bid, 4)
                status += '／30秒后按买一退出'
            elif winner in ('Up', 'Down'):
                pnl = round((1 if winner.lower() == side else 0) - bid, 4)
                status += '／持有结算'
            else:
                status += '／等待结算'
        events.append({'period_start': period, 'status': status, 'crossed_sides': len(crossed),
                       'pnl_per_share': pnl, 'winner': winner})
    settled = [e for e in events if e['pnl_per_share'] is not None]
    return {'bid_each': bid, 'window_seconds': window_seconds, 'unwind_seconds': unwind_seconds,
            'observed_rounds': len(grouped), 'crossing_rounds': len(events),
            'both_crossed': sum(e['crossed_sides'] == 2 for e in events),
            'one_crossed': sum(e['crossed_sides'] == 1 for e in events),
            'crossed_at_placement_or_missing_open': crossed_at_placement,
            'settled_paper_pnl_per_share': round(sum(e['pnl_per_share'] for e in settled), 4),
            'events': events[-30:][::-1],
            'warning': '卖一穿过挂价不是 maker 成交证明；未记录排队位置或返佣，不把返佣计入收益。'}


def gamma_market(market_id):
    if not str(market_id).isdigit():
        raise ValueError('市场 ID 必须是数字')
    with urlopen(f'https://gamma-api.polymarket.com/markets/{market_id}', timeout=8) as response:
        return json.load(response)


def best_asks(market):
    tokens = json.loads(market.get('clobTokenIds') or '[]')
    outcomes = json.loads(market.get('outcomes') or '[]')
    if len(tokens) != len(outcomes):
        return {}
    request = Request('https://clob.polymarket.com/books',
                      data=json.dumps([{'token_id': token} for token in tokens]).encode(),
                      headers={'Content-Type': 'application/json', 'User-Agent': 'Mozilla/5.0'})
    with urlopen(request, timeout=8) as response:
        books = json.load(response)
    by_token = {b['asset_id']: b for b in books}
    return {outcome: {'ask': min((float(a['price']) for a in by_token.get(token, {}).get('asks', [])), default=None),
                      'ask_size': next((float(a['size']) for a in by_token.get(token, {}).get('asks', [])
                                        if float(a['price']) == min((float(x['price']) for x in by_token.get(token, {}).get('asks', [])), default=None)), None)}
            for outcome, token in zip(outcomes, tokens)}


def market_details(market_id):
    m = gamma_market(market_id)
    return {'id': str(m['id']), 'question': m.get('question'), 'description': m.get('description'),
            'end_date': m.get('endDate'), 'resolution_source': m.get('resolutionSource'),
            'slug': m.get('slug'), 'url': 'https://polymarket.com/event/' + (m.get('slug') or ''),
            'outcomes': json.loads(m.get('outcomes') or '[]'), 'asks': best_asks(m)}


def strike_pair(low_id, high_id, k_low, k_high):
    if k_low >= k_high:
        raise ValueError('低档行权价必须小于高档')
    low, high = market_details(low_id), market_details(high_id)
    reasons = []
    if low['end_date'] != high['end_date']:
        reasons.append('结束时间不同')
    if low['resolution_source'] != high['resolution_source']:
        reasons.append('结算来源不同')
    # Different question text can encode different settlement conditions, so require human review.
    low_yes = low['asks'].get('Yes') or low['asks'].get('Up')
    high_no = high['asks'].get('No') or high['asks'].get('Down')
    cost = None
    size = None
    if low_yes and high_no and low_yes['ask'] is not None and high_no['ask'] is not None:
        cost = low_yes['ask'] + high_no['ask'] + fee(low_yes['ask']) + fee(high_no['ask'])
        size = min(low_yes['ask_size'] or 0, high_no['ask_size'] or 0)
    return {'low': low, 'high': high, 'k_low': k_low, 'k_high': k_high,
            'mismatch': reasons, 'cost_per_set': round(cost, 5) if cost is not None else None,
            'fillable_sets': size, 'paper_margin_per_set': round(1-cost, 5) if cost is not None else None,
            'candidate': not reasons and cost is not None and cost < 1 and size and size > 0,
            'manual_rule_check_required': True}
