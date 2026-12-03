from __future__ import annotations

import json
import hashlib
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from urllib.parse import urlencode
from urllib.request import Request as URLRequest, urlopen

from fastapi import FastAPI, HTTPException, Query, Request
from pydantic import BaseModel, Field
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from translation import translate_many
import cheap_side
import scalp
import fair_value
import follow_early_market
import sandwich_arbitrage
import four_studies
import collector_service
from settings import ResearchSettings, load as load_settings, save as save_settings

ROOT = Path(__file__).parent
GAMMA = 'https://gamma-api.polymarket.com'
app = FastAPI(title='Predict Polymarket')
app.mount('/static', StaticFiles(directory=ROOT / 'static'), name='static')
templates = Jinja2Templates(directory=ROOT / 'templates')
_cache = {}


def ui_version():
    """Version only source/UI files, not frequently changing SQLite data."""
    files = list(ROOT.glob('*.py')) + list((ROOT / 'templates').rglob('*')) + list((ROOT / 'static').rglob('*'))
    digest = hashlib.sha256()
    for path in sorted((path for path in files if path.is_file()), key=lambda p: str(p)):
        stat = path.stat()
        digest.update(f'{path.relative_to(ROOT)}:{stat.st_mtime_ns}:{stat.st_size}\n'.encode())
    return digest.hexdigest()[:16]


templates.env.globals['ui_version'] = ui_version


@app.get('/api/ui-version')
def get_ui_version():
    return {'version': ui_version()}


@app.on_event('startup')
def start_study_collector():
    collector_service.ensure_started()


@app.get('/process', response_class=HTMLResponse)
def process_page(request: Request):
    return templates.TemplateResponse(request, 'process.html', {})


@app.get('/api/process')
def process_api():
    return collector_service.status()
CATEGORIES = [
    ('hot', '热门', None), ('realtime', '● 实时', None), ('combo', '◫ 组合', None), ('breaking', '突发', None),
    ('new', '最新', None), ('politics', '政治', 'politics'),
    ('sports', '体育', 'sports'), ('crypto', '加密', 'crypto'),
    ('compute', 'Compute ✦', 'compute'), ('esports', '电竞', 'esports'),
    ('iran', '伊朗', 'iran'), ('finance', '财务', 'finance'),
    ('geopolitics', '地缘政治', 'geopolitics'), ('technology', '科技', 'technology'),
    ('elections', '选举', 'elections'), ('culture', '文化', 'culture'),
    ('economy', '经济', 'economy'), ('weather', '天气', 'weather'),
    ('art', '艺术', 'art'),
]
CATEGORY_TAGS = {key: tag for key, _, tag in CATEGORIES}


class TranslationRequest(BaseModel):
    ids: list[str] = Field(min_length=1, max_length=20)
    category: str = 'hot'


def gamma(path: str, params: dict | None = None):
    url = GAMMA + path + ('?' + urlencode(params) if params else '')
    now = time.monotonic()
    cached = _cache.get(url)
    if cached and now - cached[0] < 60:
        return cached[1]
    try:
        req = URLRequest(url, headers={'User-Agent': 'predict-polymarket/0.1', 'Accept': 'application/json'})
        with urlopen(req, timeout=10) as response:
            result = json.load(response)
    except Exception as error:
        if cached:
            return cached[1]
        raise HTTPException(502, 'Polymarket 資料暫時無法取得') from error
    _cache[url] = now, result
    return result


def parse_list(value):
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        try:
            result = json.loads(value)
            return result if isinstance(result, list) else []
        except ValueError:
            return []
    return []


def clean_market(raw):
    outcomes = parse_list(raw.get('outcomes'))
    prices = parse_list(raw.get('outcomePrices'))
    options = []
    for name, price in zip(outcomes, prices):
        try:
            probability = float(price) * 100
        except (TypeError, ValueError):
            continue
        options.append({'name': name, 'probability': round(probability, 1)})
    event = (raw.get('events') or [{}])[0]
    return {
        'id': str(raw.get('id', '')),
        'question': raw.get('question') or '未命名市場',
        'slug': raw.get('slug') or '',
        'event_slug': event.get('slug') or '',
        'description': raw.get('description') or '',
        'options': options,
        'volume24hr': float(raw.get('volume24hr') or 0),
        'liquidity': float(raw.get('liquidityNum') or 0),
        'end_date': (raw.get('endDate') or '')[:10],
        'url': 'https://polymarket.com/event/' + (event.get('slug') or raw.get('slug') or ''),
        'restricted': bool(raw.get('restricted')),
        'updated_at': raw.get('updatedAt') or '',
    }


def list_markets(category: str):
    if category not in CATEGORY_TAGS:
        raise HTTPException(404, '分类不存在')
    if category == 'realtime':
        raise HTTPException(400, '实时市场请使用 /api/realtime')
    if category == 'hot':
        raw = gamma('/markets', {'active': 'true', 'closed': 'false', 'order': 'volume24hr', 'ascending': 'false', 'limit': 100})
        return [clean_market(item) for item in raw if not item.get('closed')]
    params = {'active': 'true', 'closed': 'false', 'limit': 50,
              'order': 'createdAt' if category == 'new' else 'updatedAt' if category == 'breaking' else 'volume24hr',
              'ascending': 'false'}
    if CATEGORY_TAGS[category]:
        params['tag_slug'] = CATEGORY_TAGS[category]
    events = gamma('/events', params)
    markets = []
    seen = set()
    for event in events:
        raw_markets = event.get('markets') or []
        if category == 'combo' and len(raw_markets) < 2:
            continue
        for raw in raw_markets:
            if raw.get('closed') or not raw.get('active') or str(raw.get('id')) in seen:
                continue
            raw = dict(raw)
            raw['events'] = [{'slug': event.get('slug', '')}]
            markets.append(clean_market(raw))
            seen.add(str(raw.get('id')))
            if len(markets) >= 100:
                return markets
    return markets


@app.get('/', response_class=HTMLResponse)
def home(request: Request, q: str = '', category: str = 'hot'):
    if category == 'realtime':
        return templates.TemplateResponse(request, 'realtime.html', {'category': category, 'categories': CATEGORIES})
    markets = list_markets(category)
    if q:
        markets = [item for item in markets if q.casefold() in item['question'].casefold()]
    label = next(label for key, label, _ in CATEGORIES if key == category)
    return templates.TemplateResponse(request, 'index.html', {'markets': markets, 'q': q, 'category': category, 'category_label': label, 'categories': CATEGORIES, 'updated': datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')})


@app.get('/market/{market_id}', response_class=HTMLResponse)
def market_page(request: Request, market_id: int):
    market = clean_market(gamma(f'/markets/{market_id}'))
    return templates.TemplateResponse(request, 'market.html', {'market': market})


@app.get('/api/markets')
def markets_api(category: str = 'hot'):
    return {'markets': list_markets(category)}


@app.post('/api/translations')
def translations_api(payload: TranslationRequest):
    if payload.category == 'realtime':
        raise HTTPException(400, '实时市场无需翻译')
    by_id = {item['id']: item['question'] for item in list_markets(payload.category)}
    selected = {market_id: by_id[market_id] for market_id in payload.ids if market_id in by_id}
    try:
        translated = translate_many(list(selected.values()))
    except (OSError, ValueError, KeyError, IndexError):
        translated = {}
    return {'translations': {market_id: translated[english] for market_id, english in selected.items() if english in translated}}


@app.get('/api/translations/market/{market_id}')
def market_translation_api(market_id: int):
    raw = gamma(f'/markets/{market_id}')
    fields = [raw.get('question', ''), raw.get('description', '')]
    try:
        translated = translate_many(fields)
    except (OSError, ValueError, KeyError, IndexError):
        translated = {}
    return {'question': translated.get(fields[0]), 'description': translated.get(fields[1])}


@app.get('/api/realtime')
def realtime_api():
    period_start = int(time.time()) // 300 * 300
    assets = [('btc', 'Bitcoin', 'BTC'), ('eth', 'Ethereum', 'ETH'),
              ('sol', 'Solana', 'SOL'), ('xrp', 'XRP', 'XRP')]
    def fetch(asset):
        slug = f'{asset[0]}-updown-5m-{period_start}'
        result = gamma('/markets', {'slug': slug})
        if not result:
            return None
        raw = result[0]
        if raw.get('closed'):
            return None
        tokens = parse_list(raw.get('clobTokenIds'))
        outcomes = parse_list(raw.get('outcomes'))
        if len(tokens) != 2 or len(outcomes) != 2:
            return None
        return {'asset': asset[2], 'name': asset[1], 'slug': slug,
                'id': str(raw.get('id', '')), 'tokens': tokens, 'outcomes': outcomes,
                'url': 'https://polymarket.com/zh/event/' + slug}
    with ThreadPoolExecutor(max_workers=4) as executor:
        markets = [market for market in executor.map(fetch, assets) if market]
    if not markets:
        raise HTTPException(503, '当前轮次的实时市场暂不可用')
    token_ids = [token for market in markets for token in market['tokens']]
    request = URLRequest('https://clob.polymarket.com/midpoints',
                         data=json.dumps([{'token_id': token} for token in token_ids]).encode(),
                         headers={'Content-Type': 'application/json', 'User-Agent': 'Mozilla/5.0'})
    try:
        with urlopen(request, timeout=8) as response:
            midpoints = json.load(response)
    except Exception as error:
        raise HTTPException(502, '实时订单簿价格暂不可用') from error
    for market in markets:
        market['prices'] = [round(float(midpoints[token]) * 100, 1) if token in midpoints else None for token in market.pop('tokens')]
    return {'period_start': period_start, 'period_end': period_start + 300,
            'updated_at': datetime.now(timezone.utc).isoformat(), 'markets': markets,
            'price_type': 'CLOB order-book midpoint'}


@app.get('/strategy/cheap-side-early-entry', response_class=HTMLResponse)
def cheap_side_page(request: Request):
    return templates.TemplateResponse(request, 'cheap_side.html', {'settings': load_settings()})


@app.get('/strategy/cheap-side-early-entry/scalp', response_class=HTMLResponse)
def scalp_page(request: Request):
    return templates.TemplateResponse(request, 'scalp.html', {})


@app.get('/api/strategy/cheap-side-early-entry/scalp')
def scalp_api(early_seconds: int = Query(120, ge=30, le=240),
              volatility_seconds: int = Query(30, ge=5, le=120),
              time_exit_seconds: int = Query(30, ge=5, le=120)):
    return scalp.replay(early_seconds, volatility_seconds, time_exit_seconds)


@app.get('/strategy/fair-value', response_class=HTMLResponse)
def fair_value_page(request: Request):
    return templates.TemplateResponse(request, 'fair_value.html', {})


@app.get('/strategy/follow-early-market', response_class=HTMLResponse)
def follow_early_market_page(request: Request):
    return templates.TemplateResponse(request, 'follow_early_market.html', {})


@app.get('/strategy/sandwich-arbitrage', response_class=HTMLResponse)
def sandwich_arbitrage_page(request: Request):
    return templates.TemplateResponse(request, 'sandwich_arbitrage.html', {})


@app.get('/api/strategy/sandwich-arbitrage')
def sandwich_arbitrage_api():
    return sandwich_arbitrage.scan()


@app.get('/strategy/two-sided-maker', response_class=HTMLResponse)
def two_sided_maker_page(request: Request):
    return templates.TemplateResponse(request, 'two_sided_maker.html', {})


@app.get('/api/strategy/two-sided-maker')
def two_sided_maker_api():
    return four_studies.maker_crossing_study()


@app.get('/strategy/strike-ladder', response_class=HTMLResponse)
def strike_ladder_page(request: Request):
    return templates.TemplateResponse(request, 'strike_ladder.html', {})


@app.get('/api/strategy/strike-ladder')
def strike_ladder_api(low_id: str, high_id: str, k_low: float, k_high: float):
    try:
        return four_studies.strike_pair(low_id, high_id, k_low, k_high)
    except ValueError as error:
        raise HTTPException(422, str(error)) from error


@app.get('/strategy/traditional-market-comparison', response_class=HTMLResponse)
def traditional_market_comparison_page(request: Request):
    return templates.TemplateResponse(request, 'traditional_market_comparison.html', {})


@app.get('/strategy/rules-arbitrage', response_class=HTMLResponse)
def rules_arbitrage_page(request: Request):
    return templates.TemplateResponse(request, 'rules_arbitrage.html', {})


@app.get('/api/strategy/rules-arbitrage/market')
def rules_arbitrage_market_api(market_id: str):
    try:
        return four_studies.market_details(market_id)
    except ValueError as error:
        raise HTTPException(422, str(error)) from error


@app.get('/api/strategy/follow-early-market')
def follow_early_market_api():
    return follow_early_market.evaluate()


@app.get('/api/strategy/fair-value')
def fair_value_api(lock_threshold: float = Query(0.97, ge=0.5, le=1)):
    return fair_value.analyze(lock_threshold)


@app.get('/api/strategy/fair-value/trades')
def fair_value_trades_api(horizon: str = '5m', basis: str = 'open', vol: str = '5s', model: str = 'twap',
                          sigma: int = 300, threshold: float = 0.05,
                          lock_threshold: float = Query(0.97, ge=0.5, le=1)):
    if (horizon not in cheap_side.HORIZONS or basis not in fair_value.BASIS_MODES or vol not in fair_value.VOL_MODES
            or model not in fair_value.MODELS or sigma not in fair_value.SIGMA_WINDOWS):
        raise HTTPException(422, '无效参数')
    return fair_value.trade_log(horizon, basis, vol, model, sigma, threshold, lock_threshold)


@app.get('/api/strategy/fair-value/round')
def fair_value_round_api(horizon: str = '5m', basis: str = 'open', vol: str = '5s', model: str = 'twap',
                         sigma: int = 300):
    if (horizon not in cheap_side.HORIZONS or basis not in fair_value.BASIS_MODES or vol not in fair_value.VOL_MODES
            or model not in fair_value.MODELS or sigma not in fair_value.SIGMA_WINDOWS):
        raise HTTPException(422, '无效参数')
    return fair_value.round_series(horizon, basis, vol, model, sigma)


@app.get('/settings', response_class=HTMLResponse)
def settings_page(request: Request):
    snapshot = cheap_side.snapshot(limit=1)
    return templates.TemplateResponse(request, 'settings.html', {'settings': load_settings(), 'collector': snapshot})


@app.get('/api/settings', response_model=ResearchSettings)
def get_settings():
    return load_settings()


@app.put('/api/settings', response_model=ResearchSettings)
def update_settings(settings: ResearchSettings):
    return save_settings(settings)


@app.get('/api/strategy/cheap-side-early-entry')
def cheap_side_api(cheap_limit: float = Query(0.02, ge=0.005, le=0.10),
                   early_seconds: int = Query(120, ge=30, le=240),
                   lock_threshold: float = Query(0.97, ge=0.5, le=1),
                   fee_per_share: float = Query(0, ge=0, le=0.10),
                   timezone_name: str = 'UTC'):
    try:
        ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, ValueError):
        raise HTTPException(422, '无效时区')
    return {'collector': cheap_side.snapshot(limit=12),
            'analysis': cheap_side.analyze(cheap_limit, early_seconds, lock_threshold, fee_per_share, timezone_name)}


@app.get('/api/strategy/cheap-side-early-entry/compare')
def cheap_side_compare_api(early_seconds: int = Query(120, ge=30, le=240),
                           lock_threshold: float = Query(0.97, ge=0.5, le=1),
                           fee_per_share: float = Query(0, ge=0, le=0.10)):
    return cheap_side.compare_levels(early_seconds, lock_threshold, fee_per_share)
