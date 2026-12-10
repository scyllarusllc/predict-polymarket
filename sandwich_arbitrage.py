"""Read-only cross-timeframe BTC payoff scanner. Quoted liquidity is not a fill."""
from __future__ import annotations

import json
import sqlite3
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from urllib.request import urlopen

import cheap_side

SOURCE = 'https://data.chain.link/streams/btc-usd-twap-60s-streams'
MAX_AGE_MS = 2000


def rule_db(con):
    con.execute('''CREATE TABLE IF NOT EXISTS sandwich_market_rules (
        market_id TEXT PRIMARY KEY, resolution_source TEXT, description TEXT,
        end_ms INTEGER, valid_twap INTEGER, checked_ms INTEGER)''')


def market_rule(market_id):
    with urlopen(f'https://gamma-api.polymarket.com/markets/{market_id}', timeout=8) as response:
        market = json.load(response)
    description = market.get('description') or ''
    lower = description.lower()
    end = market.get('endDate') or ''
    try:
        end_ms = int(datetime.fromisoformat(end.replace('Z', '+00:00')).timestamp() * 1000)
    except ValueError:
        end_ms = None
    valid = all(part in lower for part in (
        'chainlink', 'btc/usd', 'twap', 'time-weighted average price',
        'greater than or equal', 'price at the beginning of that range'))
    return (market_id, market.get('resolutionSource'), description, end_ms, int(valid), int(time.time() * 1000))


def get_rules(ids):
    with cheap_side.db() as con:
        rule_db(con)
        known = {r[0]: r for r in con.execute('SELECT * FROM sandwich_market_rules WHERE market_id IN (' +
                 ','.join('?' for _ in ids) + ')', tuple(ids))} if ids else {}
    missing = sorted(set(ids) - set(known))
    if missing:
        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = {pool.submit(market_rule, mid): mid for mid in missing}
            fetched = []
            for future, mid in futures.items():
                try:
                    fetched.append(future.result())
                except (OSError, ValueError, KeyError, TypeError):
                    pass
        with cheap_side.db() as con:
            rule_db(con)
            con.executemany('INSERT OR REPLACE INTO sandwich_market_rules VALUES (?,?,?,?,?,?)', fetched)
            known = {r[0]: r for r in con.execute('SELECT * FROM sandwich_market_rules WHERE market_id IN (' +
                     ','.join('?' for _ in ids) + ')', tuple(ids))}
    return {mid: {'source': r[1], 'description': r[2], 'end_ms': r[3], 'valid': bool(r[4])}
            for mid, r in known.items()}


def mid(row, side):
    bid, ask = row[f'{side}_bid'], row[f'{side}_ask']
    return (bid + ask) / 2 if bid is not None and ask is not None and 0 <= bid <= ask <= 1 else None


def fee(price):
    return 0.05 * price * (1 - price)


def raw_best_snapshot(left, right, short_meta, long_meta, end):
    """Audit the cheapest displayed pairing, even when its rules disqualify it."""
    low_is_short = short_meta['k_price'] < long_meta['k_price']
    best = None
    for a, b in aligned_quotes(left, right):
        if a['observed_ms'] >= end * 1000 or b['observed_ms'] >= end * 1000:
            continue
        lo, hi = (a, b) if low_is_short else (b, a)
        if (lo['up_book_ms'] is None or hi['down_book_ms'] is None
                or lo['up_book_ms'] >= end * 1000 or hi['down_book_ms'] >= end * 1000):
            continue
        if any(lo[x] is None for x in ('up_ask', 'up_size')) or any(hi[x] is None for x in ('down_ask', 'down_size')):
            continue
        if min(lo['up_size'], hi['down_size']) <= 0:
            continue
        if mid(lo, 'up') is None or mid(hi, 'up') is None:
            continue
        cost = lo['up_ask'] + hi['down_ask'] + fee(lo['up_ask']) + fee(hi['down_ask'])
        if best is None or cost < best['cost_per_set']:
            best = {'cost_per_set': round(cost, 5), 'observed_ms': a['observed_ms'],
                    'low_leg': {'market_id': lo['market_id'], 'side': 'Up', 'ask': lo['up_ask'],
                                'ask_size': lo['up_size'], 'observed_ms': lo['observed_ms'],
                                'book_ms': lo['up_book_ms'],
                                'book_ahead_ms': lo['up_book_ms'] - lo['observed_ms']},
                    'high_leg': {'market_id': hi['market_id'], 'side': 'Down', 'ask': hi['down_ask'],
                                 'ask_size': hi['down_size'], 'observed_ms': hi['observed_ms'],
                                 'book_ms': hi['down_book_ms'],
                                 'book_ahead_ms': hi['down_book_ms'] - hi['observed_ms']}}
    return best


def aligned_quotes(left, right):
    """Use a left tick and the newest right tick no later than it, at most 2s old."""
    j = 0
    latest = None
    for a in left:
        while j < len(right) and right[j]['observed_ms'] <= a['observed_ms']:
            latest = right[j]
            j += 1
        if latest and a['observed_ms'] - latest['observed_ms'] <= MAX_AGE_MS:
            yield a, latest


def episodes(hits):
    if not hits:
        return []
    result = []
    current = None
    for hit in hits:
        second = hit['observed_ms'] // 1000
        if current is None or second > current['last_second'] + 1:
            if current:
                result.append(current)
            current = {'start_ms': hit['observed_ms'], 'end_ms': hit['observed_ms'],
                       'last_second': second, 'seconds': set(), 'best': hit}
        current['end_ms'] = hit['observed_ms']
        current['last_second'] = second
        current['seconds'].add(second)
        if hit['net_profit_fillable'] > current['best']['net_profit_fillable']:
            current['best'] = hit
    if current:
        result.append(current)
    return [{'start_ms': e['start_ms'], 'end_ms': e['end_ms'],
             'duration_seconds': len(e['seconds']), 'best': e['best']} for e in result]


def scan(display_zone=timezone.utc):
    with cheap_side.db() as con:
        con.row_factory = sqlite3.Row
        tables = {h: [dict(r) for r in con.execute(f'SELECT * FROM {cfg["table"]} ORDER BY observed_ms')]
                  for h, cfg in cheap_side.HORIZONS.items()}
        meta = {(r['horizon'], r['period_start']): dict(r) for r in con.execute('SELECT * FROM rounds')}
    grouped = {h: defaultdict(list) for h in tables}
    for h, rows in tables.items():
        for row in rows:
            grouped[h][row['period_start']].append(row)
    candidates = []
    for short_h, long_h in (('5m', '15m'), ('5m', '1h'), ('15m', '1h')):
        for sp, left in grouped[short_h].items():
            end = sp + cheap_side.HORIZONS[short_h]['seconds']
            lp = end - cheap_side.HORIZONS[long_h]['seconds']
            right = grouped[long_h].get(lp)
            if right and lp <= sp:
                candidates.append((short_h, long_h, sp, lp, left, right, end))
    ids = [meta[(h, p)]['market_id'] for sh, lh, sp, lp, _, _, _ in candidates
           for h, p in ((sh, sp), (lh, lp)) if (h, p) in meta]
    rules = get_rules(ids)
    flags, pair_reports, all_hits = [], [], []
    for sh, lh, sp, lp, left, right, end in candidates:
        m1, m2 = meta.get((sh, sp)), meta.get((lh, lp))
        if not m1 or not m2 or m1['k_price'] is None or m2['k_price'] is None:
            flags.append({'pair': f'{sh}/{lh}', 'end': end, 'reason': '缺少开盘基准价或市场元数据'})
            continue
        r1, r2 = rules.get(m1['market_id']), rules.get(m2['market_id'])
        raw_best = raw_best_snapshot(left, right, m1, m2, end)
        reason = None
        if not r1 or not r2:
            reason = '无法取得一侧市场规则'
        elif r1['end_ms'] != end * 1000 or r2['end_ms'] != end * 1000:
            reason = '结算结束时点不同'
        elif r1['source'] != SOURCE or r2['source'] != SOURCE or r1['source'] != r2['source']:
            reason = '结算价格来源不同或无法确认'
        elif not r1['valid'] or not r2['valid'] or r1['description'].strip() != r2['description'].strip():
            reason = 'TWAP或结算规则文字不同，无法证明同一个 X'
        elif (sp != lp and 'time range specified in the title' in r1['description'].lower()):
            reason = '规则虽同，但TWAP按各自标题时间区间计算；5m/15m/1h不是同一个结算值 X'
        if reason:
            flags.append({'pair': f'{sh}/{lh}', 'end': end, 'reason': reason,
                          'short_slug': f'{cheap_side.HORIZONS[sh]["prefix"]}-{sp}',
                          'long_slug': f'{cheap_side.HORIZONS[lh]["prefix"]}-{lp}',
                          'short_k': m1['k_price'], 'long_k': m2['k_price'],
                          'same_source': bool(r1 and r2 and r1['source'] == r2['source'] == SOURCE),
                          'same_end': bool(r1 and r2 and r1['end_ms'] == r2['end_ms'] == end * 1000),
                          'same_rule_text': bool(r1 and r2 and r1['description'].strip() == r2['description'].strip()),
                          'raw_best': raw_best, 'suspect': bool(raw_best and raw_best['cost_per_set'] < 0.5)})
            continue
        if m1['k_price'] == m2['k_price']:
            flags.append({'pair': f'{sh}/{lh}', 'end': end, 'reason': '两侧 K 相同，没有夹心区间'})
            continue
        low, high = ((m1, left), (m2, right)) if m1['k_price'] < m2['k_price'] else ((m2, right), (m1, left))
        low_h, high_h = (sh, lh) if m1['k_price'] < m2['k_price'] else (lh, sh)
        hits = []
        suspect_ticks = 0
        for a, b in aligned_quotes(left, right):
            if not max(sp, lp) * 1000 <= a['observed_ms'] < end * 1000:
                continue
            lo, hi = (a, b) if low_h == sh else (b, a)
            ask_lo, ask_hi = lo['up_ask'], hi['down_ask']
            size_lo, size_hi = lo['up_size'], hi['down_size']
            if any(x is None for x in (ask_lo, ask_hi, size_lo, size_hi)) or min(size_lo, size_hi) <= 0:
                continue
            p_lo, p_hi = mid(lo, 'up'), mid(hi, 'up')
            if p_lo is None or p_hi is None:
                continue
            interval_prob = max(0, min(1, p_lo - p_hi))
            cost = ask_lo + ask_hi + fee(ask_lo) + fee(ask_hi)
            size = min(size_lo, size_hi)
            if cost < 0.5:
                suspect_ticks += 1
                continue
            if (lo['up_book_ms'] is None or hi['down_book_ms'] is None
                    or lo['up_book_ms'] > lo['observed_ms'] + MAX_AGE_MS
                    or hi['down_book_ms'] > hi['observed_ms'] + MAX_AGE_MS
                    or lo['observed_ms'] - lo['up_book_ms'] > MAX_AGE_MS
                    or hi['observed_ms'] - hi['down_book_ms'] > MAX_AGE_MS
                    or lo['up_book_ms'] >= end * 1000 or hi['down_book_ms'] >= end * 1000):
                suspect_ticks += 1
                continue
            if cost >= 1 + interval_prob:
                continue
            riskless = cost < 1
            hits.append({'observed_ms': a['observed_ms'], 'pair': f'{sh}/{lh}',
                         'low_market_id': low[0]['market_id'], 'high_market_id': high[0]['market_id'],
                         'k_low': low[0]['k_price'], 'k_high': high[0]['k_price'],
                         'ask_up_low': ask_lo, 'ask_down_high': ask_hi, 'cost_per_set': round(cost, 5),
                         'market_interval_probability': round(interval_prob, 5),
                         'fillable_sets': round(size, 4), 'riskless': riskless,
                         'guaranteed_profit_per_set': round(1 - cost, 5),
                         'expected_profit_per_set': round(1 + interval_prob - cost, 5),
                         'net_profit_fillable': round((1 - cost if riskless else 1 + interval_prob - cost) * size, 4)})
        all_hits.extend(hits)
        pair_reports.append({'pair': f'{sh}/{lh}', 'end': end, 'k_low': low[0]['k_price'],
                             'k_high': high[0]['k_price'], 'samples': len(list(aligned_quotes(left, right))),
                             'riskless_ticks': sum(h['riskless'] for h in hits),
                             'positive_ev_ticks': sum(not h['riskless'] for h in hits),
                             'suspect_ticks': suspect_ticks,
                             'episodes': episodes(hits)})
    daily = defaultdict(lambda: {'riskless_ticks': 0, 'positive_ev_ticks': 0, 'opportunities': 0,
                                 'duration_seconds': 0, 'best_fillable_sets': 0, 'best_net_profit': 0})
    for report in pair_reports:
        for episode in report['episodes']:
            date = datetime.fromtimestamp(episode['start_ms'] / 1000, display_zone).date().isoformat()
            d = daily[date]
            d['opportunities'] += 1
            d['duration_seconds'] += episode['duration_seconds']
            best = episode['best']
            d['best_fillable_sets'] = max(d['best_fillable_sets'], best['fillable_sets'])
            d['best_net_profit'] = max(d['best_net_profit'], best['net_profit_fillable'])
    for hit in all_hits:
        date = datetime.fromtimestamp(hit['observed_ms'] / 1000, display_zone).date().isoformat()
        daily[date]['riskless_ticks' if hit['riskless'] else 'positive_ev_ticks'] += 1
    return {'checked_pairs': len(candidates), 'verified_pairs': len(pair_reports),
            'flags': flags[-30:][::-1], 'daily': [{'date': day, **stats} for day, stats in sorted(daily.items(), reverse=True)],
            'pairs': sorted(pair_reports, key=lambda p: p['end'], reverse=True)[:50],
            'source': SOURCE, 'quote_max_age_ms': MAX_AGE_MS,
            'note': 'Paper quote scanner: simultaneous display is not atomic execution; market-implied EV is not independent fair value.'}
