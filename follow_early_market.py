"""Preregistered, read-only forward evaluation of the 35-second favorite rule."""
from __future__ import annotations

import math
import random
import sqlite3
import time
from bisect import bisect_right
from collections import defaultdict
from statistics import mean

import cheap_side
import fair_value

# Frozen at registration; do not derive these from the historical sample.
REGISTERED_MS = 1796223313793  # 2026-12-02T14:55:13.793Z
ENTRY_SECOND = 35
MAX_DELAY_SECONDS = 2
MIN_PROB, MAX_PROB = 0.55, 0.80
REVERSE_GAP = 0.05
MAX_TRADES = 200
MODEL_KEY = ('open', '1s', 'twap', 60)
BOOTSTRAP_SEED = 20261202
BOOTSTRAP_DRAWS = 5000


def bootstrap_ci(pnls):
    if not pnls:
        return None
    rng = random.Random(BOOTSTRAP_SEED)
    n = len(pnls)
    totals = sorted(sum(rng.choices(pnls, k=n)) for _ in range(BOOTSTRAP_DRAWS))
    return [round(totals[int(0.05 * BOOTSTRAP_DRAWS)], 4),
            round(totals[int(0.95 * BOOTSTRAP_DRAWS) - 1], 4)]


def summary(trades):
    settled = [t for t in trades if t['pnl'] is not None]
    pnls = [t['pnl'] for t in settled]
    return {
        'signals': len(trades), 'trades': len(settled),
        'pending': len(trades) - len(settled),
        'win_rate': round(sum(t['pnl'] > 0 for t in settled) / len(settled) * 100, 1) if settled else None,
        'avg_entry_price': round(mean(t['ask'] for t in settled), 4) if settled else None,
        'net_pnl': round(sum(pnls), 4) if settled else None,
        'bootstrap_90_ci_net_pnl': bootstrap_ci(pnls),
        'stopped': len(settled) >= MAX_TRADES,
        'recent': trades[-10:][::-1],
    }


def evaluate():
    with cheap_side.db() as con:
        con.row_factory = sqlite3.Row
        ticks = con.execute('''SELECT * FROM ticks WHERE period_start * 1000 >= ?
            ORDER BY observed_ms''', (REGISTERED_MS,)).fetchall()
        meta = {r['period_start']: dict(r) for r in con.execute(
            "SELECT * FROM rounds WHERE horizon='5m' AND period_start * 1000 >= ?", (REGISTERED_MS,))}
        # Volatility may use earlier Coinbase samples, but never future samples.
        spot = con.execute('SELECT observed_ms, btc_spot FROM ticks WHERE btc_spot IS NOT NULL ORDER BY observed_ms').fetchall()
    grouped = defaultdict(list)
    for row in ticks:
        grouped[row['period_start']].append(row)
    vol_rows = [dict(observed_ms=r['observed_ms'], btc_spot=r['btc_spot']) for r in spot]
    vol_index = fair_value.vol_index(vol_rows, fair_value.VOL_MODES['1s'])
    baseline, reverse = [], []
    excluded = defaultdict(int)
    for period, rows in sorted(grouped.items()):
        if len([t for t in baseline if t['pnl'] is not None]) >= MAX_TRADES:
            break
        if period + 300 > time.time():
            continue
        at = next((r for r in rows if ENTRY_SECOND <= r['observed_ms'] / 1000 - period <= ENTRY_SECOND + MAX_DELAY_SECONDS), None)
        if at is None:
            excluded['missing_35s_quote'] += 1
            continue
        info = meta.get(period)
        if (not info or info['k_price'] is None or info['backfilled']
                or info['k_recorded_ms'] is None or info['k_recorded_ms'] > at['observed_ms']):
            excluded['missing_causal_open_price'] += 1
            continue
        if info['winner'] not in ('Up', 'Down'):
            excluded['unresolved'] += 1
            continue
        if not at['btc_spot']:
            excluded['missing_spot'] += 1
            continue
        mids = {}
        for side in ('up', 'down'):
            bid, ask = at[f'{side}_bid'], at[f'{side}_ask']
            if bid is None or ask is None or not 0 < bid <= ask < 1:
                break
            mids[side] = (bid + ask) / 2
        if len(mids) != 2:
            excluded['missing_bid_ask'] += 1
            continue
        side = max(mids, key=mids.get)
        market_prob = mids[side]
        if not MIN_PROB <= market_prob <= MAX_PROB:
            excluded['outside_probability_band'] += 1
            continue
        ask, depth = at[f'{side}_ask'], at[f'{side}_size']
        if ask is None or depth is None or depth <= 0:
            excluded['missing_entry_depth'] += 1
            continue
        per_share = ask + fair_value.fee(ask)
        shares = min(depth, 1 / per_share)
        if shares <= 0:
            excluded['missing_entry_depth'] += 1
            continue
        cost = shares * per_share
        won = info['winner'].lower() == side
        trade = {'period_start': period, 'market_id': at['market_id'], 'observed_ms': at['observed_ms'],
                 'side': side, 'market_probability': round(market_prob, 5), 'ask': ask,
                 'ask_depth': depth, 'shares': round(shares, 5), 'cost': round(cost, 5),
                 'won': won, 'pnl': round((shares if won else 0) - cost, 5)}
        baseline.append(trade)
        # Model variant: a fixed, causal version of the existing fair-value model.
        opening = next((r for r in rows if period <= r['observed_ms'] / 1000 <= period + 5 and r['btc_spot']), None)
        sigma = fair_value.realized_sigma(vol_index, at['observed_ms'] / 1000, MODEL_KEY[3])
        if opening is None or sigma is None:
            excluded['reverse_missing_model_inputs'] += 1
            continue
        basis = info['k_price'] - opening['btc_spot']
        adjusted = at['btc_spot'] + basis
        if adjusted <= 0:
            excluded['reverse_invalid_basis'] += 1
            continue
        up_prob = fair_value.legacy_log_twap_prob(math.log(adjusted), math.log(info['k_price']),
                                       sigma, period + 300 - at['observed_ms'] / 1000, None)
        if up_prob is None:
            excluded['reverse_missing_model_probability'] += 1
            continue
        model_prob = up_prob if side == 'up' else 1 - up_prob
        if market_prob - model_prob > REVERSE_GAP:
            reverse.append(dict(trade, model_probability=round(model_prob, 5),
                                disagreement=round(market_prob - model_prob, 5)))
    return {
        'registered_ms': REGISTERED_MS, 'registered_utc': '2026-12-02T14:55:13.793Z',
        'entry_second': ENTRY_SECOND, 'quote_tolerance_seconds': MAX_DELAY_SECONDS,
        'probability_band': [MIN_PROB, MAX_PROB], 'reverse_gap': REVERSE_GAP,
        'model': {'basis': MODEL_KEY[0], 'vol': MODEL_KEY[1], 'kind': MODEL_KEY[2], 'sigma_window': MODEL_KEY[3]},
        'max_trades': MAX_TRADES, 'observed_post_registration_rounds': len(grouped),
        'excluded': dict(excluded), 'baseline': summary(baseline), 'reverse_model': summary(reverse),
        'note': 'Historical quote simulation only; no actual fills or orders.'
    }
