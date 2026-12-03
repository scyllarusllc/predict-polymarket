"""Read-only fair-value study: model P(Up) vs. market asks. No orders are ever submitted."""
from __future__ import annotations

import json
import math
import sqlite3
import time
from bisect import bisect_left, bisect_right
from concurrent.futures import ThreadPoolExecutor
from urllib.request import urlopen

from cheap_side import HORIZONS, db, fetch_open_price, record_round, rules_check

SIGMA_WINDOWS = (60, 180, 300)          # realized-vol lookback, seconds
VOL_MODES = {'1s': None, '5s': 5}         # return interval used to estimate sigma, seconds
BASIS_MODES = ('raw', 'open')           # raw: S as is; open: S + (K - Coinbase at open), known at open
EDGE_THRESHOLDS = (0.02, 0.05, 0.10)
MODELS = ('spot', 'twap')               # spot: old N(ln(S/K)/(sigma sqrt T)); twap: 60s-average settlement
STRATEGIES = ('hold', 'lock', 'lock10')  # lock10: lock only if lock profit >= 10% of total cost
TWAP_WINDOW = 60                        # seconds averaged by the Chainlink TWAP stream
MIN_ELAPSED = 30                        # no edge entries in the first 30s
PERSIST = 5                             # edge must hold on the same side for this many consecutive seconds
LOCK_MIN_PROFIT = 0.10
MIN_REMAINING = 5                       # ignore the last seconds: book timestamps lag too much
MAX_GAP = 5                             # seconds; larger spot gaps are not used for volatility
MIN_VOL_COVERAGE = 0.5                  # share of the lookback that must be covered by valid spot pairs
CHEAP_LIMIT = 0.02
CHEAP_EARLY_FRACTION = 0.4              # 120s of 300s; the same share for 15m rounds
TIME_BUCKETS = {                        # seconds remaining at entry, (low, high)
    '5m': ((0, 30), (30, 60), (60, 120), (120, 180), (180, 300)),
    '15m': ((0, 90), (90, 180), (180, 360), (360, 540), (540, 900)),
}


def fee(price):
    """Taker fee per share (feeSchedule rate 0.05, exponent 1)."""
    return 0.05 * price * (1 - price)


def norm_cdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def bucket_label(low, high):
    return f'{low}–{high}s'


def fetch_market_by_id(market_id):
    with urlopen(f'https://gamma-api.polymarket.com/markets/{market_id}', timeout=8) as response:
        return json.load(response)


def enrich_rounds(horizon):
    """Backfill K for recorded rounds that have none and the official winner once resolved.

    Network fetches run in a pool; all writes happen in this thread.
    """
    seconds = HORIZONS[horizon]['seconds']
    table = HORIZONS[horizon]['table']
    now = time.time()
    with db() as con:
        con.row_factory = sqlite3.Row
        ticked = {row['period_start']: row['market_id'] for row in con.execute(
            f'SELECT period_start, MIN(market_id) AS market_id FROM {table} GROUP BY period_start')}
        known = {row['period_start']: dict(row) for row in con.execute(
            'SELECT * FROM rounds WHERE horizon=?', (horizon,))}
    todo = []
    for period, market_id in ticked.items():
        row = known.get(period)
        ended = period + seconds + 30 < now
        if row is None or row['k_price'] is None or (ended and row['winner'] is None):
            todo.append((period, market_id, row))

    def work(item):
        period, market_id, row = item
        out = {'period': period, 'market_id': market_id}
        try:
            if row is None or row['k_price'] is None:
                out['k'] = fetch_open_price(period, horizon)
            market = fetch_market_by_id(market_id)
            out['source'], out['rules_ok'] = rules_check(market)
            prices = [float(v) for v in json.loads(market['outcomePrices'])]
            outcomes = json.loads(market['outcomes'])
            if market.get('closed') and sorted(prices) == [0.0, 1.0]:
                winner = outcomes[prices.index(1.0)]
                out['winner'] = winner if winner in ('Up', 'Down') else None
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return out

    if not todo:
        return
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(work, todo))
    for out in results:
        if out.get('k') is not None:
            record_round(horizon, out['period'], {'id': out['market_id'], 'resolution_source': out.get('source'),
                                                  'rules_ok': out.get('rules_ok')}, out['k'], backfilled=True)
        with db() as con:
            if out.get('winner'):
                con.execute('UPDATE rounds SET winner=? WHERE horizon=? AND period_start=?',
                            (out['winner'], horizon, out['period']))
            if out.get('source') is not None:
                con.execute('''UPDATE rounds SET resolution_source=COALESCE(resolution_source, ?),
                    rules_ok=COALESCE(rules_ok, ?) WHERE horizon=? AND period_start=?''',
                            (out['source'], out['rules_ok'], horizon, out['period']))


def vol_index(rows, lag=None):
    """Prefix sums of squared log returns, elapsed seconds and pair counts.

    lag=None: consecutive 1s spot pairs. lag=5: for each tick the return over the last >= 5s
    (overlapping returns; each squared return is paired with its own elapsed time).
    """
    times, spots = [], []
    for row in rows:
        if row['btc_spot']:
            times.append(row['observed_ms'] / 1000)
            spots.append(row['btc_spot'])
    cum_r2, cum_dt, cum_n = [0.0], [0.0], [0]
    for i in range(1, len(times)):
        j = i - 1 if lag is None else bisect_right(times, times[i] - lag) - 1
        dt = times[i] - times[j] if j >= 0 else 0
        valid = (0 < dt <= MAX_GAP) if lag is None else (lag <= dt <= lag + MAX_GAP)
        if valid:
            cum_r2.append(cum_r2[-1] + math.log(spots[i] / spots[j]) ** 2)
            cum_dt.append(cum_dt[-1] + dt)
            cum_n.append(cum_n[-1] + 1)
        else:
            cum_r2.append(cum_r2[-1]); cum_dt.append(cum_dt[-1]); cum_n.append(cum_n[-1])
    return times, cum_r2, cum_dt, cum_n, lag


def realized_sigma(index, now_s, window):
    """Per-sqrt(second) volatility from spot ticks in (now - window, now]; None if too little data."""
    times, cum_r2, cum_dt, cum_n, lag = index
    hi = bisect_right(times, now_s) - 1
    lo = bisect_left(times, now_s - window)
    if hi <= lo:
        return None
    dt = cum_dt[hi] - cum_dt[lo]
    n = cum_n[hi] - cum_n[lo]
    # 1s mode: covered seconds; lag mode returns overlap, so count ticks (about one per second).
    if (dt if lag is None else n) < window * MIN_VOL_COVERAGE:
        return None
    var = (cum_r2[hi] - cum_r2[lo]) / dt
    return math.sqrt(var) if var > 0 else None


def spot_prob(x0, ln_k, sigma, remaining):
    """Old model: P(Up) = N(ln(S/K) / (sigma * sqrt(T))). sigma per sqrt(second), T in seconds."""
    return norm_cdf((x0 - ln_k) / (sigma * math.sqrt(remaining)))


def twap_prob(spot, k, sigma, remaining, realized_average):
    """Approximate P(end-boundary 60s arithmetic TWAP >= opening target K).

    Chainlink's stream is a rolling *price* average. Linearize the future price
    process locally as spot + spot*sigma*W, with sigma measured per sqrt(second).
    The already elapsed portion of the final window is an arithmetic price mean.
    This remains a Coinbase proxy, not a reconstruction of Chainlink reports.
    """
    length = TWAP_WINDOW
    dollar_sigma = spot * sigma
    if remaining >= length:
        return norm_cdf((spot - k) / (dollar_sigma * math.sqrt(remaining - length * 2 / 3)))
    if realized_average is None:
        return None
    mean = ((length - remaining) * realized_average + remaining * spot) / length
    var = dollar_sigma ** 2 * remaining ** 3 / (3 * length ** 2)
    return norm_cdf((mean - k) / math.sqrt(var))


def legacy_log_twap_prob(ln_spot, ln_k, sigma, remaining, ln_realized_average):
    """Frozen preregistration proxy; retain its original log-mean definition."""
    length = TWAP_WINDOW
    if remaining >= length:
        return norm_cdf((ln_spot - ln_k) / (sigma * math.sqrt(remaining - length * 2 / 3)))
    if ln_realized_average is None:
        return None
    mean = ((length - remaining) * ln_realized_average + remaining * ln_spot) / length
    var = sigma ** 2 * remaining ** 3 / (3 * length ** 2)
    return norm_cdf((mean - ln_k) / math.sqrt(var))


def load_rounds(horizon):
    """Eligible rounds (K and official winner known, full coverage) with per-second model rows."""
    seconds = HORIZONS[horizon]['seconds']
    table = HORIZONS[horizon]['table']
    with db() as con:
        con.row_factory = sqlite3.Row
        rows = con.execute(f'''SELECT period_start, observed_ms, market_id, up_ask, up_size, down_ask,
            down_size, btc_spot FROM {table} ORDER BY observed_ms''').fetchall()
        meta = {row['period_start']: dict(row) for row in con.execute(
            'SELECT * FROM rounds WHERE horizon=?', (horizon,))}
    indexes = {name: vol_index(rows, lag) for name, lag in VOL_MODES.items()}
    grouped = {}
    for row in rows:
        grouped.setdefault(row['period_start'], []).append(row)
    now = time.time()
    eligible, stats = {}, {'observed': len(grouped), 'with_k': 0, 'resolved': 0, 'covered': 0}
    for period, ticks in sorted(grouped.items()):
        info = meta.get(period) or {}
        stats['with_k'] += info.get('k_price') is not None
        stats['resolved'] += info.get('winner') is not None
        if info.get('k_price') is None or info.get('winner') is None or period + seconds > now:
            continue
        inside = [r for r in ticks if period <= r['observed_ms'] / 1000 < period + seconds]
        if not inside or inside[0]['observed_ms'] > (period + 5) * 1000 \
                or inside[-1]['observed_ms'] < (period + seconds - 5) * 1000 \
                or len({r['observed_ms'] // 1000 for r in inside}) < seconds * 0.8:
            continue
        stats['covered'] += 1
        k = info['k_price']
        ln_k = math.log(k)
        # Basis = official price-to-beat minus Coinbase at the first sample (<= 5s after open). Causal.
        basis = k - inside[0]['btc_spot'] if inside[0]['btc_spot'] else None
        offsets = {'raw': 0.0, 'open': basis}
        window_sum = {mode: 0.0 for mode in BASIS_MODES}   # arithmetic price sum in the final 60s window
        window_n = 0
        points = []
        for r in inside:
            remaining = period + seconds - r['observed_ms'] / 1000
            spot = r['btc_spot']
            if not spot:
                continue
            s0 = {mode: spot + off if off is not None and spot + off > 0 else None
                  for mode, off in offsets.items()}
            if remaining <= TWAP_WINDOW:
                window_n += 1
                for mode in BASIS_MODES:
                    if s0[mode] is not None:
                        window_sum[mode] += s0[mode]
            if remaining < MIN_REMAINING:
                continue
            realized_s = TWAP_WINDOW - remaining      # seconds of the TWAP window already elapsed
            covered = remaining >= TWAP_WINDOW or realized_s < 2 or window_n >= 0.8 * realized_s
            probs = {}
            for vol, index in indexes.items():
                for window in SIGMA_WINDOWS:
                    sigma = realized_sigma(index, r['observed_ms'] / 1000, window)
                    if not sigma:
                        continue
                    for mode in BASIS_MODES:
                        if s0[mode] is None:
                            continue
                        probs[(mode, vol, 'spot', window)] = spot_prob(math.log(s0[mode]), ln_k, sigma, remaining)
                        if covered:
                            abar = window_sum[mode] / window_n if remaining < TWAP_WINDOW else None
                            probs[(mode, vol, 'twap', window)] = twap_prob(s0[mode], k, sigma, remaining, abar)
            up_ask, down_ask = r['up_ask'], r['down_ask']
            mid = (up_ask + 1 - down_ask) / 2 if up_ask is not None and down_ask is not None else None
            spread = up_ask + down_ask - 1 if mid is not None else None
            points.append({'remaining': remaining, 'elapsed': seconds - remaining, 'row': r,
                           'probs': probs, 'mid': mid, 'spread': spread})
        eligible[period] = {'k': k, 'winner': info['winner'], 'points': points, 'basis': basis}
    return eligible, stats, meta


def reliability(pairs):
    """pairs: (probability, up) -> 20 calibration buckets."""
    buckets = [{'n': 0, 'p_sum': 0.0, 'up': 0, 'rounds': set()} for _ in range(20)]
    for p, up, period in pairs:
        b = buckets[min(int(p * 20), 19)]
        b['n'] += 1
        b['p_sum'] += p
        b['up'] += up
        b['rounds'].add(period)
    return [{'bucket': f'{i * 5}–{i * 5 + 5}%', 'ticks': b['n'], 'rounds': len(b['rounds']),
             'mean_prob': round(b['p_sum'] / b['n'] * 100, 1) if b['n'] else None,
             'actual_up': round(b['up'] / b['n'] * 100, 1) if b['n'] else None}
            for i, b in enumerate(buckets)]


def calibration(rounds, key):
    """Model vs market-implied probability on the identical ticks (both available)."""
    pairs, market, brier_k = [], [], 0.0
    brier_m = 0.0
    up_rounds = set()
    for period, info in rounds.items():
        up = 1 if info['winner'] == 'Up' else 0
        for point in info['points']:
            p, mid = point['probs'].get(key), point['mid']
            if p is None or mid is None or not 0 < mid < 1:
                continue
            pairs.append((p, up, period))
            market.append((mid, up, period))
            brier_k += (p - up) ** 2
            brier_m += (mid - up) ** 2
            up_rounds.add((period, up))
    n = len(pairs)
    return {'table': reliability(pairs), 'market_table': reliability(market), 'ticks': n,
            'brier': round(brier_k / n, 4) if n else None, 'brier_market': round(brier_m / n, 4) if n else None,
            'base_rate_ticks': round(sum(p[1] for p in pairs) / n * 100, 1) if n else None,
            'base_rate_rounds': round(sum(u for _, u in up_rounds) / len(up_rounds) * 100, 1) if up_rounds else None}


def market_calibration(rounds):
    """Market-implied P(Up) = (up ask + (1 - down ask)) / 2, over every tick with both asks."""
    pairs, brier, up_rounds = [], 0.0, set()
    for period, info in rounds.items():
        up = 1 if info['winner'] == 'Up' else 0
        up_rounds.add((period, up))
        for point in info['points']:
            mid = point['mid']
            if mid is not None and 0 < mid < 1:
                pairs.append((mid, up, period))
                brier += (mid - up) ** 2
    n = len(pairs)
    return {'table': reliability(pairs), 'ticks': n, 'brier': round(brier / n, 4) if n else None,
            'base_rate_ticks': round(sum(p[1] for p in pairs) / n * 100, 1) if n else None,
            'base_rate_rounds': round(sum(u for _, u in up_rounds) / len(up_rounds) * 100, 1) if up_rounds else None}


def side_quote(row, side):
    ask, size = row[f'{side}_ask'], row[f'{side}_size']
    if ask is None or size is None or not 0.01 <= ask <= 0.99 or size <= 0:
        return None
    return ask, size


def outcomes(entry, points, winner, lock_threshold):
    """PnL of one entry under hold / lock / lock10, plus whether the entry side won at settlement."""
    side, ask, shares = entry['side'], entry['ask'], entry['shares']
    per_share = ask + fee(ask)
    cost0 = shares * per_share
    won = winner.lower() == side
    held = ((shares if won else 0) - cost0, cost0, False)
    other = 'down' if side == 'up' else 'up'
    result = {'hold': held, 'won': won}
    for name, limit in (('lock', lock_threshold), ('lock10', min(lock_threshold, 1 / (1 + LOCK_MIN_PROFIT)))):
        result[name] = held
        for point in points[entry['index'] + 1:]:
            quote = side_quote(point['row'], other)
            if quote and quote[1] >= shares and per_share + quote[0] + fee(quote[0]) <= limit:
                cost = cost0 + shares * (quote[0] + fee(quote[0]))
                result[name] = (shares - cost, cost, True)
                break
    return result


def find_entry(points, rule, persist, min_elapsed):
    """First tick where the rule has held on the same side for `persist` consecutive seconds."""
    side, streak, last_t = None, 0, None
    for index, point in enumerate(points):
        candidate = rule(point) if point['elapsed'] >= min_elapsed else None
        if not candidate:
            side, streak, last_t = None, 0, None
            continue
        t = point['row']['observed_ms'] / 1000
        if candidate[0] == side and last_t is not None and t - last_t <= 2.5:
            streak += 1
        else:
            side, streak = candidate[0], 1
        last_t = t
        if streak >= persist:
            _, ask, size, edge, prob = candidate
            return {'index': index, 'side': candidate[0], 'ask': ask, 'size': size,
                    'shares': min(1 / (ask + fee(ask)), size), 'remaining': point['remaining'],
                    'elapsed': point['elapsed'], 'spread': point['spread'], 'edge': edge, 'prob': prob}
    return None


def quantile(values, q):
    values = sorted(values)
    return round(values[min(len(values) - 1, int(q * len(values)))], 3) if values else None


def summarize(trades, rounds_count):
    """trades: list of (period_start, pnl, cost, locked)."""
    trades = sorted(trades)
    pnls = [t[1] for t in trades]
    wins = sum(p > 0 for p in pnls)
    equity = peak = drawdown = 0.0
    for p in pnls:
        equity += p
        peak = max(peak, equity)
        drawdown = max(drawdown, peak - equity)
    return {'rounds': rounds_count, 'trades': len(trades), 'locked': sum(t[3] for t in trades),
            'win_rate': round(wins / len(trades) * 100, 1) if trades else None,
            'net_pnl': round(sum(pnls), 4), 'avg_pnl': round(sum(pnls) / len(trades), 4) if trades else None,
            'invested': round(sum(t[2] for t in trades), 2), 'max_drawdown': round(drawdown, 4)}


def run_entries(rounds, rule, persist, min_elapsed, lock_threshold):
    """-> {period: (entry, outcomes)} for rounds where the rule fired."""
    done = {}
    for period, info in rounds.items():
        entry = find_entry(info['points'], rule, persist, min_elapsed)
        if entry:
            done[period] = (entry, outcomes(entry, info['points'], info['winner'], lock_threshold))
    return done


def backtest(rounds, horizon, rule, persist, min_elapsed, lock_threshold):
    seconds = HORIZONS[horizon]['seconds']
    done = run_entries(rounds, rule, persist, min_elapsed, lock_threshold)
    rows = []
    for strategy in STRATEGIES:
        results = [(period, *o[strategy], e['remaining']) for period, (e, o) in done.items()]
        rows.append({'strategy': strategy, 'bucket': '全部', **summarize([r[:4] for r in results], len(rounds))})
        for low, high in TIME_BUCKETS[horizon]:
            part = [r[:4] for r in results if low <= r[4] < high or (high == seconds and r[4] == high)]
            rows.append({'strategy': strategy, 'bucket': bucket_label(low, high), **summarize(part, len(rounds))})
    entries = [e for e, _ in done.values()]
    split = {}
    for label, flag in (('win', True), ('lose', False)):
        group = [o for _, o in done.values() if o['won'] is flag]
        split[label] = {'trades': len(group),
                        **{name: round(sum(o[name][0] for o in group), 4) for name in STRATEGIES},
                        **{f'{name}_locked': sum(o[name][2] for o in group) for name in ('lock', 'lock10')}}
    detail = {'trigger': {'trades': len(entries),
                          'elapsed_p10': quantile([e['elapsed'] for e in entries], 0.1),
                          'elapsed_median': quantile([e['elapsed'] for e in entries], 0.5),
                          'elapsed_p90': quantile([e['elapsed'] for e in entries], 0.9),
                          'ask_size_median': quantile([e['size'] for e in entries], 0.5),
                          'spread_median': quantile([e['spread'] for e in entries if e['spread'] is not None], 0.5),
                          'edge_median': quantile([e['edge'] for e in entries if e['edge'] is not None], 0.5)},
              'outcome': split}
    return rows, detail


def edge_rule(key, threshold):
    def rule(point):
        p = point['probs'].get(key)
        if p is None:
            return None
        best = None
        for side, prob in (('up', p), ('down', 1 - p)):
            quote = side_quote(point['row'], side)
            if not quote:
                continue
            edge = prob - quote[0] - fee(quote[0])
            if edge > threshold and (best is None or edge > best[3]):
                best = (side, quote[0], quote[1], edge, prob)
        return best
    return rule


def cheap_rule(early_seconds):
    def rule(point):
        if point['elapsed'] >= early_seconds:
            return None
        choices = [(side, *quote) for side in ('up', 'down') if (quote := side_quote(point['row'], side))
                   and quote[0] <= CHEAP_LIMIT]
        if not choices:
            return None
        side, ask, size = min(choices, key=lambda c: c[1])
        return side, ask, size, None, None
    return rule


_cache = {}


def analyze(lock_threshold=0.97):
    result = {'lock_threshold': lock_threshold, 'sigma_windows': list(SIGMA_WINDOWS),
              'thresholds': list(EDGE_THRESHOLDS), 'basis_modes': list(BASIS_MODES),
              'vol_modes': list(VOL_MODES), 'models': list(MODELS), 'strategies': list(STRATEGIES),
              'rules': {'min_elapsed': MIN_ELAPSED, 'persist': PERSIST, 'lock_min_profit': LOCK_MIN_PROFIT,
                        'twap_window': TWAP_WINDOW},
              'horizons': {}}
    for horizon, config in HORIZONS.items():
        seconds = config['seconds']
        enrich_rounds(horizon)
        rounds, stats, meta = load_rounds(horizon)
        _cache[horizon] = (time.time(), rounds)
        rules = [m for m in meta.values() if m.get('resolution_source')]
        latest = max(meta.values(), key=lambda m: m['period_start']) if meta else None
        cells, details = [], []
        for mode in BASIS_MODES:
            for vol in VOL_MODES:
                for model in MODELS:
                    for window in SIGMA_WINDOWS:
                        for threshold in EDGE_THRESHOLDS:
                            rows, detail = backtest(rounds, horizon, edge_rule((mode, vol, model, window), threshold),
                                                    PERSIST, MIN_ELAPSED, lock_threshold)
                            tag = {'basis': mode, 'vol': vol, 'model': model, 'sigma': window, 'threshold': threshold}
                            cells.extend({'rule': 'edge', **tag, **row} for row in rows)
                            details.append({**tag, **detail})
        cheap_rows, cheap_detail = backtest(rounds, horizon, cheap_rule(seconds * CHEAP_EARLY_FRACTION), 1, 0,
                                            lock_threshold)
        basis = [i['basis'] for i in rounds.values() if i['basis'] is not None]
        mean_b = sum(basis) / len(basis) if basis else None
        result['horizons'][horizon] = {
            'seconds': seconds, 'buckets': [bucket_label(*b) for b in TIME_BUCKETS[horizon]],
            'cheap_early_seconds': round(seconds * CHEAP_EARLY_FRACTION),
            'rounds': {**stats, 'eligible': len(rounds), 'points': sum(len(i['points']) for i in rounds.values()),
                       'with_rules': len(rules), 'rules_ok': sum(bool(m['rules_ok']) for m in rules),
                       'backfilled': sum(bool(m['backfilled']) for m in meta.values() if m['k_price'] is not None)},
            'resolution_sources': sorted({m['resolution_source'] for m in rules}),
            'latest_k': {'period_start': latest['period_start'], 'k_price': latest['k_price'],
                         'recorded_lag_s': round(latest['k_recorded_ms'] / 1000 - latest['period_start'], 1)
                         if latest['k_recorded_ms'] and latest['k_price'] else None} if latest else None,
            'basis_stats': {'n': len(basis), 'mean': round(mean_b, 2) if basis else None,
                            'std': round((sum((b - mean_b) ** 2 for b in basis) / len(basis)) ** 0.5, 2) if basis else None,
                            'min': round(min(basis), 2) if basis else None,
                            'max': round(max(basis), 2) if basis else None},
            'market_calibration': market_calibration(rounds),
            'calibration': {'|'.join(map(str, (m, v, mo, w))): calibration(rounds, (m, v, mo, w))
                            for m in BASIS_MODES for v in VOL_MODES for mo in MODELS for w in SIGMA_WINDOWS},
            'cells': cells, 'details': details,
            'cheap': [{'rule': 'cheap', **row} for row in cheap_rows], 'cheap_detail': cheap_detail}
    return result


def trade_log(horizon, basis, vol, model, sigma, threshold, lock_threshold=0.97):
    """Every entry for one configuration, with ask size, spread and the three outcomes."""
    cached = _cache.get(horizon)
    if cached and time.time() - cached[0] < 120:
        rounds = cached[1]
    else:
        rounds, _, _ = load_rounds(horizon)
        _cache[horizon] = (time.time(), rounds)
    done = run_entries(rounds, edge_rule((basis, vol, model, sigma), threshold), PERSIST, MIN_ELAPSED, lock_threshold)
    out = []
    for period, (e, o) in sorted(done.items()):
        out.append({'period_start': period, 'side': e['side'], 'elapsed': round(e['elapsed'], 1),
                    'remaining': round(e['remaining'], 1), 'ask': e['ask'], 'ask_size': round(e['size'], 1),
                    'spread': round(e['spread'], 3) if e['spread'] is not None else None,
                    'model_prob': round(e['prob'], 3), 'edge': round(e['edge'], 3), 'won': o['won'],
                    **{f'{name}_pnl': round(o[name][0], 4) for name in STRATEGIES},
                    'lock_locked': o['lock'][2], 'lock10_locked': o['lock10'][2]})
    return out


def round_series(horizon, basis, vol, model, sigma, period=None):
    """Model P(Up) and market-implied P(Up) per second for one eligible round (default: the latest)."""
    cached = _cache.get(horizon)
    if cached and time.time() - cached[0] < 120:
        rounds = cached[1]
    else:
        rounds, _, _ = load_rounds(horizon)
        _cache[horizon] = (time.time(), rounds)
    if not rounds:
        return None
    period = period if period in rounds else max(rounds)
    info = rounds[period]
    key = (basis, vol, model, sigma)
    return {'period_start': period, 'seconds': HORIZONS[horizon]['seconds'], 'winner': info['winner'],
            'k': info['k'], 'series': [{'elapsed': round(p['elapsed'], 1),
                                        'model': round(p['probs'][key] * 100, 2) if key in p['probs'] else None,
                                        'market': round(p['mid'] * 100, 2) if p['mid'] is not None else None}
                                       for p in info['points']]}
