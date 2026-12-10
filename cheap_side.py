"""Read-only BTC five-minute order-book study. No order placement."""
from __future__ import annotations

import json
import sqlite3
from statistics import median
import threading
import time
from contextlib import closing, contextmanager, nullcontext
from functools import lru_cache
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode
from zoneinfo import ZoneInfo
from urllib.request import Request, urlopen

import app_store
import browser_capture

ROOT = Path(__file__).parent
DB = ROOT / 'data' / 'cheap_side.sqlite3'
HORIZONS = {
    '5m': {'seconds': 300, 'prefix': 'btc-updown-5m', 'table': 'ticks', 'variant': 'fiveminute'},
    '15m': {'seconds': 900, 'prefix': 'btc-updown-15m', 'table': 'ticks_15m', 'variant': 'fifteen'},
    '1h': {'seconds': 3600, 'prefix': 'btc-updown-1h', 'table': 'ticks_1h', 'variant': 'hourly'},
}
STATES = {name: {'running': False, 'last_error': None, 'last_sample_ms': None} for name in HORIZONS}
STATE = STATES['5m']
_stop = threading.Event()
_threads = {}
_target_cache = {}
_outcome_cache = {}


def fetch_open_price(period_start, horizon='5m'):
    """Polymarket's price-to-beat for one round (also works after the round ended)."""
    config = HORIZONS[horizon]
    fmt = '%Y-%m-%dT%H:%M:%SZ'
    query = urlencode({'symbol': 'BTC',
                       'eventStartTime': datetime.fromtimestamp(period_start, timezone.utc).strftime(fmt),
                       'endDate': datetime.fromtimestamp(period_start + config['seconds'], timezone.utc).strftime(fmt),
                       'variant': config['variant']})
    request = Request('https://polymarket.com/api/crypto/crypto-price?' + query,
                      headers={'User-Agent': 'Mozilla/5.0', 'Accept': 'application/json'})
    with urlopen(request, timeout=5) as response:
        price = float(json.load(response)['openPrice'])
    if price <= 0:
        raise ValueError('Invalid target price')
    return price


def target_price(period_start, horizon='5m'):
    """Polymarket's displayed Chainlink opening target, never a Coinbase proxy."""
    now = time.monotonic()
    key = (horizon, period_start)
    cached = _target_cache.get(key)
    if cached and now - cached[0] < (60 if cached[1] is not None else 5):
        return cached[1]
    try:
        price = fetch_open_price(period_start, horizon)
    except (OSError, ValueError, KeyError, TypeError):
        price = cached[1] if cached else None
    if len(_target_cache) > 20:
        _target_cache.clear()
    _target_cache[key] = (now, price)
    return price


def recorded_target_price(period_start, horizon='5m'):
    """Read the opening target already recorded by the collector."""
    try:
        with read_db() as con:
            row = con.execute('''
                SELECT k_price FROM rounds WHERE horizon=? AND period_start=?
                  AND k_source LIKE 'polymarket crypto-price openPrice%'
            ''', (horizon, period_start)).fetchone()
    except (sqlite3.OperationalError, app_store.AppStoreError):
        return None
    return row[0] if row else None


def resolved_winner(market_id):
    """Return Up/Down only after Gamma marks the market closed at 1/0."""
    now = time.monotonic()
    cached = _outcome_cache.get(market_id)
    if cached and now - cached[0] < (3600 if cached[1] else 30):
        return cached[1]
    # The collector has already verified most settled rounds. Reuse those
    # results across strategy cells instead of refetching the same market.
    with db() as con:
        row = con.execute("SELECT winner FROM rounds WHERE market_id=? AND winner IN ('Up','Down') LIMIT 1",
                          (market_id,)).fetchone()
    if row:
        _outcome_cache[market_id] = (now, row[0])
        return row[0]
    try:
        with urlopen(f'https://gamma-api.polymarket.com/markets/{market_id}', timeout=5) as response:
            market = json.load(response)
        outcomes = json.loads(market['outcomes'])
        prices = [float(value) for value in json.loads(market['outcomePrices'])]
        winner = outcomes[prices.index(1.0)] if market.get('closed') and sorted(prices) == [0.0, 1.0] else None
        if winner not in ('Up', 'Down'):
            winner = None
    except (OSError, ValueError, KeyError, TypeError):
        winner = cached[1] if cached else None
    _outcome_cache[market_id] = (now, winner)
    return winner


TICK_SCHEMA = '''CREATE TABLE IF NOT EXISTS {table} (
        period_start INTEGER NOT NULL, observed_ms INTEGER NOT NULL,
        market_id TEXT NOT NULL, up_ask REAL, up_size REAL,
        down_ask REAL, down_size REAL, btc_spot REAL,
        up_book_ms INTEGER, down_book_ms INTEGER, latency_ms INTEGER NOT NULL,
        PRIMARY KEY (period_start, observed_ms)
    )'''


def initialize_db(con):
    con.execute('PRAGMA journal_mode=WAL')
    for config in HORIZONS.values():
        table = config['table']
        con.execute(TICK_SCHEMA.format(table=table))
        con.execute(f'CREATE INDEX IF NOT EXISTS {table}_time ON {table}(observed_ms)')
        columns = {row[1] for row in con.execute(f'PRAGMA table_info({table})')}
        for name in ('up_bid', 'up_bid_size', 'down_bid', 'down_bid_size'):
            if name not in columns:
                con.execute(f'ALTER TABLE {table} ADD COLUMN {name} REAL')
    # One row per round: price-to-beat K, the rules text's source and the official winner.
    con.execute('''CREATE TABLE IF NOT EXISTS rounds (
        horizon TEXT NOT NULL, period_start INTEGER NOT NULL, market_id TEXT NOT NULL,
        k_price REAL, k_source TEXT, k_recorded_ms INTEGER, backfilled INTEGER NOT NULL DEFAULT 0,
        resolution_source TEXT, rules_ok INTEGER, winner TEXT,
        PRIMARY KEY (horizon, period_start)
    )''')


@contextmanager
def db():
    if app_store.configured_url():
        with closing(app_store.connect('cheap')) as con, con:
            yield con
        return
    DB.parent.mkdir(exist_ok=True)
    with closing(sqlite3.connect(DB, timeout=10)) as con, con:
        initialize_db(con)
        yield con


@contextmanager
def read_db():
    if app_store.configured_url():
        with db() as con:
            yield con
    else:
        with closing(sqlite3.connect(f'{DB.as_uri()}?mode=ro', uri=True, timeout=2)) as con:
            con.row_factory = sqlite3.Row
            yield con


def rules_check(market):
    """Does the market's own rules text name the Chainlink BTC/USD TWAP stream and >= start price?"""
    text = (market.get('description') or '').lower()
    ok = 'chainlink' in text and 'twap' in text and 'btc/usd' in text and 'greater than or equal' in text
    return market.get('resolutionSource'), int(ok)


def record_round(horizon, period_start, market, price, backfilled=False):
    source, ok = market.get('resolution_source'), market.get('rules_ok')
    with db() as con:
        con.execute('''INSERT INTO rounds (horizon, period_start, market_id, k_price, k_source,
            k_recorded_ms, backfilled, resolution_source, rules_ok) VALUES (?,?,?,?,?,?,?,?,?)
            ON CONFLICT(horizon, period_start) DO UPDATE SET k_price=COALESCE(rounds.k_price, excluded.k_price),
            k_source=COALESCE(rounds.k_source, excluded.k_source), k_recorded_ms=COALESCE(rounds.k_recorded_ms, excluded.k_recorded_ms),
            resolution_source=COALESCE(rounds.resolution_source, excluded.resolution_source),
            rules_ok=COALESCE(rounds.rules_ok, excluded.rules_ok)''',
            (horizon, period_start, market['id'], price,
             'polymarket crypto-price openPrice' + (' (backfill)' if backfilled else ''),
             int(time.time() * 1000), int(backfilled), source, ok))


def fetch_market(period_start, horizon='5m'):
    slug = f"{HORIZONS[horizon]['prefix']}-{period_start}"
    with urlopen('https://gamma-api.polymarket.com/markets?slug=' + slug, timeout=8) as response:
        data = json.load(response)
    if not data:
        raise ValueError('Market not published yet')
    market = data[0]
    tokens = json.loads(market['clobTokenIds'])
    outcomes = json.loads(market['outcomes'])
    if len(tokens) != 2 or set(outcomes) != {'Up', 'Down'}:
        raise ValueError('Unexpected market outcomes')
    source, ok = rules_check(market)
    return {'id': str(market['id']), 'slug': slug, 'tokens': dict(zip(outcomes, tokens)),
            'resolution_source': source, 'rules_ok': ok}


def fetch_books(tokens):
    request = Request('https://clob.polymarket.com/books',
                      data=json.dumps([{'token_id': tokens['Up']}, {'token_id': tokens['Down']}]).encode(),
                      headers={'Content-Type': 'application/json', 'User-Agent': 'Mozilla/5.0'})
    with urlopen(request, timeout=8) as response:
        books = json.load(response)
    by_token = {book['asset_id']: book for book in books}
    def best(token):
        book = by_token[token]
        asks = book.get('asks') or []
        bids = book.get('bids') or []
        lowest = min(asks, key=lambda level: float(level['price'])) if asks else None
        highest = max(bids, key=lambda level: float(level['price'])) if bids else None
        return (float(lowest['price']) if lowest else None,
                float(lowest['size']) if lowest else None,
                int(book.get('timestamp') or 0),
                float(highest['price']) if highest else None,
                float(highest['size']) if highest else None)
    return best(tokens['Up']), best(tokens['Down'])


def fetch_spot():
    request = Request('https://api.coinbase.com/v2/prices/BTC-USD/spot', headers={'User-Agent': 'Mozilla/5.0'})
    with urlopen(request, timeout=8) as response:
        return float(json.load(response)['data']['amount'])


def sample(market, horizon='5m'):
    from concurrent.futures import ThreadPoolExecutor
    start = time.monotonic()
    with ThreadPoolExecutor(max_workers=2) as executor:
        books_future = executor.submit(fetch_books, market['tokens'])
        spot_future = executor.submit(fetch_spot)
        up, down = books_future.result()
        spot = spot_future.result()
    observed_ms = int(time.time() * 1000)
    latency_ms = round((time.monotonic() - start) * 1000)
    period_start = int(market['slug'].rsplit('-', 1)[1])
    with db() as con:
        con.execute(f'''INSERT OR REPLACE INTO {HORIZONS[horizon]['table']}
            (period_start, observed_ms, market_id, up_ask, up_size, down_ask, down_size,
             btc_spot, up_book_ms, down_book_ms, latency_ms,
             up_bid, up_bid_size, down_bid, down_bid_size)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
            (period_start, observed_ms, market['id'], up[0], up[1], down[0], down[1],
             spot, up[2], down[2], latency_ms, up[3], up[4], down[3], down[4]))
    STATES[horizon].update(last_sample_ms=observed_ms, last_error=None)


def loop(horizon='5m'):
    state = STATES[horizon]
    seconds = HORIZONS[horizon]['seconds']
    state['running'] = True
    market = None
    period = None
    k_recorded = False
    while not _stop.is_set():
        started = time.monotonic()
        current = int(time.time()) // seconds * seconds
        try:
            if current != period:
                market = fetch_market(current, horizon)
                period = current
                k_recorded = False
            sample(market, horizon)
            if not k_recorded:
                price = target_price(period, horizon)
                if price is not None:
                    record_round(horizon, period, market, price)
                    k_recorded = True
        except Exception as error:
            state['last_error'] = f'{type(error).__name__}: {error}'[:180]
        _stop.wait(max(0.1, 1.0 - (time.monotonic() - started)))
    state['running'] = False


def start():
    with db():
        pass
    _stop.clear()
    for horizon in HORIZONS:
        thread = _threads.get(horizon)
        if thread is None or not thread.is_alive():
            _threads[horizon] = threading.Thread(target=loop, args=(horizon,),
                                                 name=f'collector-{horizon}', daemon=True)
            _threads[horizon].start()


def stop():
    _stop.set()
    for thread in _threads.values():
        thread.join(timeout=2)


def snapshot(limit=100, since=0):
    period_start = int(time.time()) // 300 * 300
    window_start_ms = period_start * 1000
    window_end_ms = (period_start + 300) * 1000
    with db() as con:
        con.row_factory = sqlite3.Row
        rows = [dict(row) for row in con.execute(
            'SELECT * FROM ticks WHERE period_start>=? ORDER BY observed_ms DESC LIMIT ?', (since, limit))]
        count, periods = con.execute('SELECT COUNT(*), COUNT(DISTINCT period_start) FROM ticks WHERE period_start>=?',
                                     (since,)).fetchone()
        series = [dict(row) for row in con.execute('''SELECT observed_ms, period_start, up_ask, down_ask, btc_spot
            FROM ticks WHERE period_start=? AND period_start>=? AND observed_ms >= ? AND observed_ms < ?
            ORDER BY observed_ms''', (period_start, since, window_start_ms, window_end_ms))]
    return {'state': STATE.copy(), 'samples': count, 'markets': periods,
            'latest': rows[0] if rows else None, 'ticks': rows, 'series': series,
            'series_window_start_ms': window_start_ms, 'series_window_end_ms': window_end_ms,
            'target_price': target_price(period_start),
            'target_source': 'Polymarket Chainlink opening price'}


def firefox_trigger_quote(con, clients, period, trigger):
    quotes = browser_capture.firefox_quotes(
        con, clients, period * 1000, trigger - browser_capture.FIREFOX_FRESH_MS, trigger)
    sample = next((row for row in reversed(quotes) if row['target_price'] is not None), None)
    return None if sample is None else dict(sample, distance=round(sample['price'] - sample['target_price'], 2))


def firefox_context(studies):
    with browser_capture.database() as con:
        con.execute('BEGIN')
        clients = browser_capture.firefox_clients(con)
        for study in studies:
            study['firefox'] = firefox_trigger_quote(con, clients, study['period_start'], study['trigger_ms'])


def firefox_breakdown(studies, near_limit=25):
    groups = {'near': [], 'far': [], 'missing': []}
    for study in studies:
        quote = study['firefox']
        key = 'missing' if quote is None else 'near' if abs(quote['distance']) <= near_limit else 'far'
        groups[key].append(study)
    rows = []
    for label, group in groups.items():
        complete = [study for study in group if study['complete']]
        locked = sum(study['lock_ms'] is not None for study in complete)
        settled = [study['paper_pnl'] for study in complete if study['paper_pnl'] is not None]
        rows.append({'group': label, 'triggers': len(group), 'complete': len(complete), 'locked': locked,
                     'lock_rate': round(100 * locked / len(complete), 1) if complete else None,
                     'settled': len(settled), 'net_pnl': round(sum(settled), 4) if settled else None})
    return {'near_limit': near_limit, 'groups': rows}


def analyze(cheap_limit=0.02, early_seconds=120, lock_threshold=0.97, fee_per_share=0.0, timezone_name='UTC',
            since=0):
    """One first qualifying trigger per market; use later observations only."""
    with db() as con:
        con.row_factory = sqlite3.Row
        observed_markets = con.execute('SELECT COUNT(DISTINCT period_start) FROM ticks WHERE period_start>=?',
                                       (since,)).fetchone()[0]
        periods = [row[0] for row in con.execute('''SELECT DISTINCT period_start FROM ticks
            WHERE period_start>=? AND observed_ms BETWEEN period_start * 1000 AND (period_start + ?) * 1000
              AND ((up_ask <= ? AND up_size > 0) OR (down_ask <= ? AND down_size > 0))
            ORDER BY period_start''', (since, early_seconds, cheap_limit, cheap_limit))]
        grouped = {period: con.execute('SELECT * FROM ticks WHERE period_start=? ORDER BY observed_ms', (period,)).fetchall()
                   for period in periods}
        winners = {row['market_id']: row['winner'] for row in con.execute("""
            SELECT market_id, winner FROM rounds WHERE horizon='5m' AND period_start>=? AND winner IN ('Up', 'Down')
        """, (since,))}
    studies = []
    for period, ticks in grouped.items():
        trigger = None
        for row in ticks:
            elapsed = row['observed_ms'] / 1000 - period
            if elapsed < 0 or elapsed > early_seconds:
                continue
            choices = [(side, row[f'{side}_ask'], row[f'{side}_size']) for side in ('up', 'down')]
            choices = [(s, p, z) for s, p, z in choices if p is not None and z is not None and z > 0 and p <= cheap_limit]
            if choices:
                side, price, size = min(choices, key=lambda value: value[1])
                trigger = (row, side, price, size)
                break
        if not trigger:
            continue
        row, side, cheap_price, cheap_size = trigger
        opposite = 'down' if side == 'up' else 'up'
        later = [r for r in ticks if r['observed_ms'] > row['observed_ms'] and r[f'{opposite}_ask'] is not None and (r[f'{opposite}_size'] or 0) > 0]
        best_later = min(later, key=lambda r: r[f'{opposite}_ask']) if later else None
        lock = next((r for r in later if cheap_price + r[f'{opposite}_ask'] + 2 * fee_per_share <= lock_threshold), None)
        locked_shares = min(cheap_size, lock[f'{opposite}_size']) if lock else 0
        locked_profit = locked_shares * (1 - cheap_price - lock[f'{opposite}_ask'] - 2 * fee_per_share) if lock else None
        elapsed = row['observed_ms'] / 1000 - period
        bucket = 'A (>4分钟)' if elapsed < 60 else 'B (3–4分钟)' if elapsed <= 120 else 'C/D (较晚)'
        opening_spot = next((r['btc_spot'] for r in ticks if r['btc_spot']), None)
        complete = time.time() >= period + 300
        winner = winners.get(row['market_id']) if complete else None
        paper_pnl = None
        if winner and cheap_price > 0:
            paper_pnl = one_dollar_position(
                cheap_price, cheap_size, lock[f'{opposite}_ask'] if lock else None,
                lock[f'{opposite}_size'] if lock else None, fee_per_share, side, winner)['one_dollar_pnl']
        studies.append({
            'period_start': period, 'market_id': row['market_id'], 'side': side,
            'trigger_ms': row['observed_ms'], 'elapsed_seconds': round(elapsed, 1),
            'bucket': bucket, 'cheap_ask': cheap_price, 'cheap_size': cheap_size,
            'spot_at_trigger': row['btc_spot'], 'best_later_opposite_ask': best_later[f'{opposite}_ask'] if best_later else None,
            'spot_move_percent': round((row['btc_spot'] / opening_spot - 1) * 100, 3) if opening_spot and row['btc_spot'] else None,
            'best_later_ms': best_later['observed_ms'] if best_later else None,
            'lock_ask': lock[f'{opposite}_ask'] if lock else None,
            'lock_ms': lock['observed_ms'] if lock else None,
            'locked_shares': round(locked_shares, 2),
            'locked_profit': round(locked_profit, 2) if locked_profit is not None else None,
            'complete': complete, 'paper_pnl': paper_pnl,
        })
    if studies:
        firefox_context(studies)
    excluded = 0
    if since:
        matched = [study for study in studies if study['firefox'] is not None]
        excluded = len(studies) - len(matched)
        studies = matched
    complete = [s for s in studies if s['complete']]
    locked = [s for s in complete if s['lock_ms']]
    by_bucket = []
    for name in ['A (>4分钟)', 'B (3–4分钟)', 'C/D (较晚)']:
        group = [s for s in complete if s['bucket'] == name]
        wins = [s for s in group if s['lock_ms']]
        by_bucket.append({'bucket': name, 'triggers': len(group), 'locked': len(wins),
                          'lock_rate': round(len(wins) / len(group) * 100, 1) if group else None,
                          'locked_profit': round(sum(s['locked_profit'] for s in wins), 2)})
    by_day = {}
    for study in studies:
        day = datetime.fromtimestamp(study['period_start'], ZoneInfo(timezone_name)).date().isoformat()
        item = by_day.setdefault(day, {'day': day, 'triggers': 0, 'locked': 0, 'locked_profit': 0.0})
        item['triggers'] += 1
        if study['complete'] and study['lock_ms']:
            item['locked'] += 1
            item['locked_profit'] += study['locked_profit']
    for item in by_day.values():
        item['locked_profit'] = round(item['locked_profit'], 2)
    return {'parameters': {'cheap_limit': cheap_limit, 'early_seconds': early_seconds,
                           'lock_threshold': lock_threshold, 'fee_per_share': fee_per_share},
            'observed_markets': observed_markets, 'triggers': len(studies),
            'complete_triggers': len(complete), 'locked': len(locked),
            'lock_rate': round(len(locked) / len(complete) * 100, 1) if complete else None,
            'average_fillable_size': round(sum(s['cheap_size'] for s in studies) / len(studies), 2) if studies else None,
            'average_locked_profit_per_share': round(sum(s['locked_profit'] / s['locked_shares'] for s in locked if s['locked_shares']) / len(locked), 4) if locked else None,
            'locked_profit_total': round(sum(s['locked_profit'] for s in locked), 2),
            'retest_start': since or None, 'firefox_excluded': excluded,
            'firefox_breakdown': firefox_breakdown(studies),
            'by_bucket': by_bucket, 'by_day': sorted(by_day.values(), key=lambda x: x['day'], reverse=True)[:14],
            'report_timezone': timezone_name,
            'studies': studies[-30:][::-1]}


def compare_levels(early_seconds=120, lock_threshold=0.97, fee_per_share=0.0, since=0):
    """Compare ask-touch signals on complete, well-covered five-minute rounds.

    A touch is not evidence that a hypothetical maker bid filled.
    """
    with db() as con:
        con.row_factory = sqlite3.Row
        rows = con.execute("""
            SELECT period_start, market_id, observed_ms, up_ask, up_size, down_ask, down_size
            FROM ticks WHERE period_start>=? ORDER BY period_start, observed_ms
        """, (since,)).fetchall()
    grouped = {}
    for row in rows:
        grouped.setdefault(row['period_start'], []).append(row)
    now = time.time()
    eligible = {}
    for period, ticks in grouped.items():
        if period + 300 > now:
            continue
        early = [r for r in ticks if period * 1000 <= r['observed_ms'] < (period + early_seconds) * 1000]
        if not early:
            continue
        # Require beginning/end coverage and at least 80% of the early-window seconds.
        if ticks[0]['observed_ms'] > (period + 5) * 1000 or ticks[-1]['observed_ms'] < (period + 295) * 1000:
            continue
        if len({r['observed_ms'] // 1000 for r in early}) < early_seconds * 0.8:
            continue
        eligible[period] = ticks
    windows = (30, 60, 120)
    shared = {}
    for period, ticks in grouped.items():
        ticks = [row for row in ticks if period * 1000 <= row['observed_ms'] < (period + 300) * 1000]
        if period + 300 > now or not ticks:
            continue
        seconds = {row['observed_ms'] // 1000 - period for row in ticks}
        if min(seconds) <= 5 and max(seconds) >= 295 and all(
            sum(second < window for second in seconds) >= 0.8 * window for window in windows
        ):
            shared[period] = ticks
    with browser_capture.database() if since else nullcontext() as capture:
        clients = ()
        if capture is not None:
            capture.execute('BEGIN')
            clients = browser_capture.firefox_clients(capture)

        @lru_cache(maxsize=None)
        def firefox_match(period, trigger):
            return firefox_trigger_quote(capture, clients, period, trigger) is not None

        lookup = firefox_match if since else None
        results = summarize_levels(eligible, early_seconds, lock_threshold, fee_per_share,
                                   (0.02, 0.03, 0.05, 0.10, 0.15, 0.20, 0.25, 0.30, 0.40, 0.50), lookup)
        window_comparison = [
            dict(result, early_seconds=window)
            for window in windows
            for result in summarize_levels(shared, window, lock_threshold, fee_per_share, (0.05, 0.10), lookup)
        ]
    return {'early_seconds': early_seconds, 'lock_threshold': lock_threshold,
            'retest_start': since or None,
            'fee_per_share': fee_per_share, 'coverage_rule': 'first <= 5s, last >= 295s, >=80% early seconds',
            'eligible_markets': len(eligible), 'total_observed_markets': len(grouped), 'levels': results,
            'window_comparison': window_comparison,
            'fill_status': 'unknown: maker queue and actual fills are not observed'}


def one_dollar_position(price, depth, lock_price, lock_depth, fee_per_share, side, winner):
    # One dollar of first-leg notional. Fees and a hedge are additional costs.
    cheap_shares = min(1 / price, depth)
    opposite_shares = min(cheap_shares, lock_depth) if lock_price is not None else 0
    first_cost = cheap_shares * (price + fee_per_share)
    hedge_cost = opposite_shares * (lock_price + fee_per_share) if opposite_shares else 0
    pnl = None
    if winner:
        payout = cheap_shares if winner.lower() == side else opposite_shares
        pnl = round(payout - first_cost - hedge_cost, 4)
    return {'one_dollar_cheap_shares': round(cheap_shares, 4), 'one_dollar_first_cost': round(first_cost, 4),
            'one_dollar_hedge_cost': round(hedge_cost, 4), 'one_dollar_total_cost': round(first_cost + hedge_cost, 4),
            'one_dollar_pnl': pnl, 'paper_pnl_per_share': round(pnl / cheap_shares, 4) if pnl is not None else None}


def summarize_levels(eligible, early_seconds, lock_threshold, fee_per_share, levels, firefox_match=None):
    results = []
    for level in levels:
        touches = []
        excluded = 0
        for period, ticks in eligible.items():
            hit = None
            for tick in ticks:
                if not period * 1000 <= tick['observed_ms'] < (period + early_seconds) * 1000:
                    continue
                choices = [(side, tick[f'{side}_ask'], tick[f'{side}_size']) for side in ('up', 'down')]
                valid = [(side, price, size) for side, price, size in choices
                         if price is not None and size is not None and size > 0 and price <= level]
                if valid:
                    side, price, size = min(valid, key=lambda item: item[1])
                    hit = (tick, side, price, size)
                    break
            if hit is None:
                continue
            tick, side, price, size = hit
            if firefox_match is not None and not firefox_match(period, tick['observed_ms']):
                excluded += 1
                continue
            opposite = 'down' if side == 'up' else 'up'
            lock = next((later for later in ticks if later['observed_ms'] > tick['observed_ms']
                         and later[f'{opposite}_ask'] is not None and later[f'{opposite}_size'] is not None
                         and later[f'{opposite}_size'] > 0
                         and price + later[f'{opposite}_ask'] + 2 * fee_per_share <= lock_threshold), None)
            touches.append({'period_start': period, 'market_id': tick['market_id'], 'side': side, 'price': price,
                            'ask_size': size, 'elapsed_seconds': round(tick['observed_ms'] / 1000 - period, 1),
                            'later_lock_quote': bool(lock),
                            'lock_price': lock[f'{opposite}_ask'] if lock else None,
                            'lock_ask_size': lock[f'{opposite}_size'] if lock else None})
        locked = sum(t['later_lock_quote'] for t in touches)
        for touch in touches:
            winner = resolved_winner(touch['market_id'])
            touch['winner'] = winner
            touch.update(one_dollar_position(touch['price'], touch['ask_size'],
                                            touch['lock_price'], touch['lock_ask_size'],
                                            fee_per_share, touch['side'], winner))
        settled = [touch for touch in touches if touch['paper_pnl_per_share'] is not None]
        results.append({'price': level, 'observed_markets': len(eligible), 'touches': len(touches),
                        'firefox_excluded': excluded,
                        'touch_rate': round(len(touches) / len(eligible) * 100, 1) if eligible else None,
                        'median_touch_seconds': round(median(t['elapsed_seconds'] for t in touches), 1) if touches else None,
                        'later_lock_quotes': locked,
                        'later_lock_quote_rate': round(locked / len(touches) * 100, 1) if touches else None,
                        'average_ask_size': round(sum(t['ask_size'] for t in touches) / len(touches), 2) if touches else None,
                        'median_ask_size': round(median(t['ask_size'] for t in touches), 2) if touches else None,
                        'settled_signals': len(settled),
                        'paper_pnl_per_share_total': round(sum(t['paper_pnl_per_share'] for t in settled), 4) if settled else None,
                        'paper_loss_signals': sum(t['paper_pnl_per_share'] < 0 for t in settled),
                        'one_dollar_settled_pnl_total': round(sum(t['one_dollar_pnl'] for t in settled), 4) if settled else None,
                        'one_dollar_first_cost_total': round(sum(t['one_dollar_first_cost'] for t in settled), 4) if settled else None,
                        'one_dollar_hedge_cost_total': round(sum(t['one_dollar_hedge_cost'] for t in settled), 4) if settled else None,
                        'pnl_per_round': (
                            sum(t['one_dollar_pnl'] for t in settled) / len(eligible)
                            if eligible and len(settled) == len(touches) else None
                        ),
                        'max_hedge_cost': max((t['one_dollar_hedge_cost'] for t in touches), default=0),
                        'one_dollar_loss_signals': sum(t['one_dollar_pnl'] < 0 for t in settled),
                        'touches_detail': touches[-20:][::-1]})
    return results
