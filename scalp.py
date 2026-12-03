"""Read-only, top-of-book scalp replay. No orders are ever submitted."""
from __future__ import annotations

from collections import defaultdict
from bisect import bisect_right
from itertools import product
from statistics import mean
import sqlite3
import time

from cheap_side import db, resolved_winner

ENTRY_CAPS = (0.10, 0.20, 0.30, 0.40)
TAKE_PROFITS = (('2¢', 0.02, 'absolute'), ('5¢', 0.05, 'absolute'),
                ('10¢', 0.10, 'absolute'), ('50%', 0.50, 'relative'))
STOP_LOSSES = (('无', None, 'none'), ('5¢', 0.05, 'absolute'),
               ('10¢', 0.10, 'absolute'), ('50%', 0.50, 'relative'))
EXIT_METHODS = ('卖买一', '买对侧锁定', '择优')
VOL_BUCKETS = ('<0.05%', '0.05–0.10%', '0.10–0.20%', '≥0.20%')


def taker_fee(price, shares):
    return shares * 0.05 * price * (1 - price)


def volatility_bucket(current, before):
    if not current or not before:
        return None
    change = abs(current / before - 1) * 100
    if change < 0.05:
        return VOL_BUCKETS[0]
    if change < 0.10:
        return VOL_BUCKETS[1]
    if change < 0.20:
        return VOL_BUCKETS[2]
    return VOL_BUCKETS[3]


def exit_quotes(row, side, shares):
    """Independent net liquidation values for the visible top levels."""
    other = 'down' if side == 'up' else 'up'
    bid, bid_size = row[f'{side}_bid'], row[f'{side}_bid_size']
    ask, ask_size = row[f'{other}_ask'], row[f'{other}_size']
    sell_shares = min(shares, bid_size) if bid is not None and bid_size and bid_size > 0 else 0
    lock_shares = min(shares, ask_size) if ask is not None and ask_size and ask_size > 0 else 0
    return {
        '卖买一': (sell_shares, sell_shares * (bid - 0.05 * bid * (1 - bid))) if sell_shares else None,
        '买对侧锁定': (lock_shares, lock_shares * (1 - ask - 0.05 * ask * (1 - ask))) if lock_shares else None,
    }


def choose_exit(quotes, method):
    available = [(name, value) for name, value in quotes.items()
                 if value is not None and (method == '择优' or name == method)]
    # Compare net value per share, since the two displayed depths may differ.
    return max(available, key=lambda item: item[1][1] / item[1][0]) if available else None


def replay(early_seconds=120, volatility_seconds=30, time_exit_seconds=30):
    with db() as con:
        con.row_factory = sqlite3.Row
        rows = con.execute('SELECT * FROM ticks ORDER BY period_start, observed_ms').fetchall()
    grouped = defaultdict(list)
    for row in rows:
        grouped[row['period_start']].append(row)
    spot_times = [row['observed_ms'] for row in rows if row['btc_spot'] is not None]
    spot_values = [row['btc_spot'] for row in rows if row['btc_spot'] is not None]
    complete = {period: ticks for period, ticks in grouped.items()
                if period + 300 <= time.time() and ticks[0]['observed_ms'] <= (period + 5) * 1000
                and ticks[-1]['observed_ms'] >= (period + 295) * 1000}
    # Every strategy cell uses the same complete rounds with genuine bid/ask and Coinbase context.
    eligible = {}
    for period, ticks in complete.items():
        early = [r for r in ticks if 0 <= r['observed_ms'] / 1000 - period < early_seconds]
        seconds = {r['observed_ms'] // 1000 for r in early}
        if len(seconds) < early_seconds * 0.8:
            continue
        if not all(r['up_bid'] is not None or r['down_bid'] is not None for r in early):
            continue
        eligible[period] = ticks

    # Cache the first qualifying entry per cap and round; never look ahead when choosing a signal.
    entries = {}
    for period, ticks in eligible.items():
        for cap in ENTRY_CAPS:
            for index, row in enumerate(ticks):
                elapsed = row['observed_ms'] / 1000 - period
                if not 0 <= elapsed < early_seconds:
                    continue
                choices = [(side, row[f'{side}_ask'], row[f'{side}_size']) for side in ('up', 'down')]
                choices = [(side, ask, size) for side, ask, size in choices
                           if ask is not None and size is not None and size >= 1 / (ask + 0.05 * ask * (1 - ask))
                           and 0.10 <= ask <= cap]
                if not choices:
                    continue
                side, ask, size = min(choices, key=lambda item: item[1])
                target_ms = row['observed_ms'] - volatility_seconds * 1000
                prior_index = bisect_right(spot_times, target_ms) - 1
                prior_spot = spot_values[prior_index] if prior_index >= 0 and target_ms - spot_times[prior_index] <= 3000 else None
                bucket = volatility_bucket(row['btc_spot'], prior_spot)
                if bucket:
                    shares = 1 / (ask + 0.05 * ask * (1 - ask))
                    entries[period, cap] = (index, side, ask, shares, bucket)
                    break

    cells = []
    for cap, vol, tp, sl, hold, method in product(
            ENTRY_CAPS, VOL_BUCKETS, TAKE_PROFITS, STOP_LOSSES,
            ('结算', f'收盘前{time_exit_seconds}秒'), EXIT_METHODS):
        pnls = []
        pending = 0
        partial_count = 0
        quote_checks = []
        for period, ticks in eligible.items():
            entry = entries.get((period, cap))
            if not entry or entry[4] != vol:
                continue
            index, side, price, shares, _ = entry
            cost = shares * price + taker_fee(price, shares)
            tp_level = price + (tp[1] if tp[2] == 'absolute' else price * tp[1])
            sl_level = None if sl[1] is None else price - (sl[1] if sl[2] == 'absolute' else price * sl[1])
            exited_shares = exit_value = 0.0
            for row in ticks[index + 1:]:
                elapsed = row['observed_ms'] / 1000 - period
                if not 0 <= elapsed < 300:
                    continue
                quotes = exit_quotes(row, side, shares)
                chosen = choose_exit(quotes, method)
                if chosen is None:
                    continue
                name, (available_shares, value) = chosen
                net_price = value / available_shares
                time_due = hold != '结算' and elapsed >= 300 - time_exit_seconds
                if not (time_due or net_price >= tp_level or
                        (sl_level is not None and net_price <= sl_level)):
                    continue
                exited_shares, exit_value = available_shares, value
                if len(quote_checks) < 3:
                    quote_checks.append({
                        'period_start': period, 'observed_ms': row['observed_ms'],
                        'chosen': name, 'entry_price': price,
                        'sell_bid': row[f'{side}_bid'], 'opposite_ask': row['down_ask' if side == 'up' else 'up_ask'],
                        'sell_net_per_share': round(quotes['卖买一'][1] / quotes['卖买一'][0], 5) if quotes['卖买一'] else None,
                        'lock_net_per_share': round(quotes['买对侧锁定'][1] / quotes['买对侧锁定'][0], 5) if quotes['买对侧锁定'] else None,
                        'exited_shares': round(exited_shares, 4),
                        'remaining_shares': round(shares - exited_shares, 4),
                    })
                break
            remaining = max(0.0, shares - exited_shares)
            if remaining > 1e-9:
                winner = resolved_winner(ticks[index]['market_id'])
                if not winner:
                    pending += 1
                    continue
                if exited_shares > 0:
                    partial_count += 1
                payout = remaining if winner.lower() == side else 0
            else:
                payout = 0
            pnls.append((period, exit_value + payout - cost))
        pnl_values = [value for _, value in pnls]
        wins = [value for value in pnl_values if value > 0]
        losses = [value for value in pnl_values if value < 0]
        avg_win = mean(wins) if wins else None
        avg_loss = mean(losses) if losses else None
        threshold = abs(avg_loss) / (avg_win + abs(avg_loss)) * 100 if avg_win and avg_loss else None
        equity = peak = drawdown = 0.0
        for _, value in sorted(pnls):
            equity += value
            peak = max(peak, equity)
            drawdown = max(drawdown, peak - equity)
        cells.append({'entry_cap': cap, 'volatility_bucket': vol, 'take_profit': tp[0],
                      'stop_loss': sl[0], 'time_exit': hold,
                      'exit_method': method,
                      'sample_size': len(pnl_values) + pending,
                      'signals': len(pnl_values) + pending,
                      'trades': len(pnl_values), 'pending': pending, 'partial_exits': partial_count,
                      'quote_checks': quote_checks,
                      'win_rate': round(len(wins) / len(pnl_values) * 100, 1) if pnl_values else None,
                      'breakeven_win_rate': round(threshold, 1) if threshold is not None else None,
                      'avg_win': round(avg_win, 4) if avg_win is not None else None,
                      'avg_loss': round(avg_loss, 4) if avg_loss is not None else None,
                      'net_pnl': round(sum(pnl_values), 4), 'max_drawdown': round(drawdown, 4)})
    return {'eligible_rounds': len(eligible), 'new_bid_rounds': sum(
                any(r['up_bid'] is not None or r['down_bid'] is not None for r in ticks)
                for ticks in complete.values()),
            'btc_source': 'Coinbase BTC/USD (volatility context only)',
            'fee_formula': 'shares × 0.05 × price × (1 - price)',
            'volatility_lookback_seconds': volatility_seconds,
            'time_exit_seconds': time_exit_seconds, 'cells': cells}
