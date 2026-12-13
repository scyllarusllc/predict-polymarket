from __future__ import annotations

import json
import hashlib
import csv
import io
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from urllib.parse import urlencode
from urllib.request import Request as URLRequest, urlopen

import httpx
from fastapi import FastAPI, Header, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from fastapi.responses import HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool
from translation import translate_many
import cheap_side
import browser_capture
import early_longshot
import lead_fade
import lead_fade_convergence
import lead_fade_volatility
import live_trade
import kalshi_data
import kalshi_firefox
import kalshi_calibration
import kalshi_credentials
import kalshi_live_dual_bid
import kalshi_live_pnl
import kalshi_dual_bid_hybrid
import kalshi_web
import lead_fade_books
import safe_lead
import safe_lead_collector
import safe_lead_realtime
import scalp
import fair_value
import follow_early_market
import sandwich_arbitrage
import four_studies
import collector_service
import stocks_data
import stocks_lab
import stocks_paper
import stocks_symbol
from settings import ResearchSettings, cheap_side_retest_start, load as load_settings, save as save_settings
from settings import initialize_safe_ask_schedule, seed_fade_thresholds

ROOT = Path(__file__).parent
GAMMA = 'https://gamma-api.polymarket.com'
app = FastAPI(title='Predict Polymarket')
app.include_router(live_trade.router)
app.include_router(kalshi_web.router)
app.include_router(kalshi_web.settings_router)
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
templates.env.globals['site_timezone'] = lambda: load_settings().timezone


def report_timezone(name):
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        raise HTTPException(422, '无效时区')


@app.get('/api/ui-version')
def get_ui_version():
    return {'version': ui_version()}


@app.on_event('startup')
def start_study_collector():
    initialize_safe_ask_schedule()
    seed_fade_thresholds(live_trade.current_round(), safe_lead.MIN_Z, safe_lead.MIN_TAKER_ROI)
    with live_trade.trade_db() as con, con:
        live_trade.initialize_fade_hedge_table(con)
    collector_service.ensure_started()
    app.state.auto_stopping = threading.Event()
    app.state.book_threads = [
        threading.Thread(target=live_trade.book_worker, args=(app.state.auto_stopping, strategy),
                         name=strategy + '-book', daemon=True)
        for strategy in (live_trade.SAFE_LEAD, live_trade.LEAD_FADE)
    ]
    app.state.book_threads.append(threading.Thread(
        target=lead_fade_books.stream.run, args=(app.state.auto_stopping,), name='lead-fade-market-stream', daemon=True))
    app.state.book_threads.extend(
        threading.Thread(target=live_trade.live_exit_worker, args=(app.state.auto_stopping, strategy),
                         name=strategy + '-exit', daemon=True)
        for strategy in (live_trade.SAFE_LEAD, live_trade.LEAD_FADE)
    )
    app.state.book_threads.append(threading.Thread(
        target=live_trade.fade_hedge_worker, args=(app.state.auto_stopping,), name='lead-fade-hedge', daemon=True))
    app.state.book_threads.append(threading.Thread(
        target=safe_lead_realtime.refresh_worker, args=(app.state.auto_stopping,),
        name='realtime-report', daemon=True))
    kalshi_data.initialize()
    kalshi_firefox.initialize()
    app.state.book_threads.append(threading.Thread(target=kalshi_live_dual_bid.worker,
        args=(app.state.auto_stopping,),name='kalshi-dual-live',daemon=True))
    app.state.book_threads.append(threading.Thread(target=kalshi_live_pnl.worker,
        args=(app.state.auto_stopping,),name='kalshi-dual-fills',daemon=True))
    app.state.book_threads.append(threading.Thread(target=kalshi_dual_bid_hybrid.worker,
        args=(app.state.auto_stopping,),name='kalshi-dual-paper-hybrid',daemon=True))
    app.state.book_threads.extend(kalshi_data.workers(app.state.auto_stopping, live_trade.admin_key))
    for thread in app.state.book_threads:
        thread.start()


@app.on_event('shutdown')
def stop_auto_worker():
    app.state.auto_stopping.set()
    for thread in app.state.book_threads:
        thread.join(timeout=2)


@app.get('/process', response_class=HTMLResponse)
def process_page(request: Request):
    return templates.TemplateResponse(request, 'process.html', {})


@app.get('/api/process')
def process_api():
    return collector_service.status()


@app.get('/process/browser-capture', response_class=HTMLResponse)
def browser_capture_page(request: Request):
    return templates.TemplateResponse(request, 'browser_capture.html', {})


@app.get('/api/process/browser-capture')
def browser_capture_progress(limit: int = Query(100, ge=1, le=500)):
    return browser_capture.progress(limit)


@app.post('/api/process/browser-capture')
def browser_capture_ingest(batch: browser_capture.Batch, request: Request, authorization: str | None = Header(None)):
    if not browser_capture.authorized(authorization):
        raise HTTPException(401, '无效的采集密钥')
    try:
        return browser_capture.ingest(batch, request.headers.get('user-agent', ''),
                                      on_firefox=lead_fade_books.notify_firefox)
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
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
        'end_at': raw.get('endDate') or '',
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
    return templates.TemplateResponse(request, 'index.html', {'markets': markets, 'q': q, 'category': category, 'category_label': label, 'categories': CATEGORIES, 'updated': datetime.now(timezone.utc).isoformat()})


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


@app.get('/strategy/early-longshot', response_class=HTMLResponse)
def early_longshot_page(request: Request):
    return templates.TemplateResponse(request, 'early_longshot.html',
                                      {'assets': early_longshot.ASSETS, 'periods': early_longshot.PERIODS})


@app.get('/strategy/safe-lead', response_class=HTMLResponse)
def safe_lead_page(request: Request):
    return templates.TemplateResponse(request, 'safe_lead.html', {})


@app.get('/strategy/safe-lead-realtime', response_class=HTMLResponse)
def safe_lead_realtime_page(request: Request):
    return templates.TemplateResponse(request, 'safe_lead_realtime.html', {})


@app.get('/strategy/lead-fade', response_class=HTMLResponse)
def lead_fade_page(request: Request):
    return templates.TemplateResponse(request, 'lead_fade.html', {})


@app.get('/api/strategy/lead-fade')
def lead_fade_api(offset: int = Query(0, ge=0), limit: int = Query(500, ge=1, le=500),
                  zone: str = Query('UTC', max_length=80), scope: Literal['forward','all'] = 'forward'):
    return lead_fade.report(offset, limit, report_timezone(zone), scope)


@app.get('/api/strategy/lead-fade/volatility-paper')
def lead_fade_volatility_api():
    return lead_fade_volatility.report()


STOCK_PAGES = {'overview':'股票研究（总览）', **stocks_lab.LABELS,
               'NVDA':'NVDA · 英伟达','paper':'Paper（模拟盘跟踪）', 'rules':'规则', 'settings':'股票设置'}
STOCK_SORT = {'exit_date':'退出日期','entry_date':'入场日期','symbol':'代码','pnl':'净盈亏','notional':'投入'}
STOCK_CSV = ('variant','symbol','entry_signal','entry_date','exit_signal','exit_date','entry','exit',
             'notional','pnl','sec','taf','liquidity_flag','reason','regime')


@lru_cache(maxsize=3)
def stock_report(run):
    with stocks_data.database() as con:
        report = stocks_lab.read_report(con, run)
    if report is None:
        raise HTTPException(404,'未找到该次回测')
    return report


def stock_trades(report, strategy):
    return [trade | {'variant': row['spec']['key']} for row in (report or {}).get('results', [])
            if row['spec']['strategy']==strategy for trade in row.get('trades', [])]


class AlpacaPaperKeys(BaseModel):
    model_config = ConfigDict(extra='forbid')
    key_id: SecretStr = Field(min_length=3, max_length=128)
    secret_key: SecretStr = Field(min_length=1, max_length=256)


def stocks_settings_status(con):
    error = None
    try:
        keys, source = stocks_data.saved_credentials(con, stocks_data.env())
    except ValueError as exc:
        keys, source = None, None
        error = str(exc)
    return {'configured':keys is not None, 'source':source, 'error':error,
            'key_preview':('••••'+(keys[0][-4:] if len(keys[0])>4 else '')) if keys else None,
            'status':stocks_data.state(con,'status','等待配置 Alpaca 纸盘密钥')}


@app.get('/stocks/settings', response_class=HTMLResponse)
def stocks_settings_page(request: Request):
    signed_in = live_trade.authorized(request)
    status = None
    if signed_in:
        with stocks_data.database() as con:
            status = stocks_settings_status(con)
    return templates.TemplateResponse(request, 'stocks_settings.html',
                                      {'signed_in':signed_in, 'paper_credentials':status})


@app.get('/api/stocks/settings')
def stocks_settings_api(request: Request):
    live_trade.require_session(request)
    with stocks_data.database() as con:
        return stocks_settings_status(con)


def verify_and_save_alpaca(submitted):
    values = {'ALPACA_PAPER_KEY_ID':submitted.key_id.get_secret_value().strip(),
              'ALPACA_PAPER_SECRET_KEY':submitted.secret_key.get_secret_value().strip()}
    try:
        keys = stocks_data.credentials(values)
        if keys is None:
            raise ValueError
    except ValueError:
        raise HTTPException(422,'请输入以 PK 开头的 Alpaca 纸盘 Key ID 和对应的 Secret Key。') from None
    try:
        with stocks_data.Alpaca(keys) as client:
            account_id = client.account.get('id')
    except httpx.HTTPStatusError as error:
        if error.response.status_code in (401,403):
            raise HTTPException(422,'Alpaca 纸盘验证失败，请核对 Key ID 和 Secret Key。') from None
        raise HTTPException(502,'Alpaca 纸盘暂时无法验证，请稍后重试。') from None
    except (httpx.HTTPError,ValueError,TypeError,AttributeError):
        raise HTTPException(502,'Alpaca 纸盘暂时无法验证，请稍后重试。') from None
    if not isinstance(account_id,str) or not account_id:
        raise HTTPException(502,'Alpaca 纸盘未返回可验证的账户。')
    with stocks_data.database() as con:
        try:
            stocks_data.save_credentials(con,keys,account_id)
        except stocks_data.PaperAccountConflict as error:
            raise HTTPException(409,str(error)) from None
        return stocks_settings_status(con)


@app.put('/api/stocks/settings')
async def save_stocks_settings(request: Request):
    live_trade.require_session(request)
    submitted = await live_trade.input_model(request, AlpacaPaperKeys, '请输入完整的 Alpaca 纸盘凭据。')
    return await run_in_threadpool(verify_and_save_alpaca,submitted)


@app.get('/stocks/NVDA', response_class=HTMLResponse)
def nvda_page(request: Request):
    with stocks_data.database() as con:
        report=stocks_symbol.report(con)
    trades=sorted(stock_trades(report,'pullback'),key=lambda row:row['exit_date'],reverse=True)
    return templates.TemplateResponse(request,'stocks_nvda.html',{'report':report,'trades':trades[:30]})


@app.get('/api/stocks/NVDA/trades.csv')
def nvda_csv(run: int = Query(ge=1)):
    with stocks_data.database() as con:
        report=stocks_symbol.report(con,run)
    if report is None:
        raise HTTPException(404,'未找到该次 NVDA 回测')
    return stock_csv_response(stock_trades(report,'pullback'),STOCK_CSV,f'NVDA-{run}.csv')


@app.get('/stocks', response_class=HTMLResponse)
@app.get('/stocks/{section}', response_class=HTMLResponse)
def stocks_page(request: Request, section: str = 'overview', run: int | None = Query(None, ge=1),
                sort: str = Query('exit_date'), direction: str = Query('desc', pattern='^(asc|desc)$'),
                page: int = Query(1, ge=1)):
    if section not in STOCK_PAGES or sort not in STOCK_SORT:
        raise HTTPException(404, '未找到股票研究页面')
    private = live_trade.authorized(request) if section=='paper' else False
    with stocks_data.database() as con:
        recent = [dict(row) for row in con.execute("""
            SELECT r.id,r.created,s.day,s.feed FROM runs r JOIN snapshots s ON s.id=r.snapshot
            ORDER BY r.id DESC LIMIT 20
        """)]
        viewed = run if run else (recent[0]['id'] if recent else None)
        report = stock_report(viewed) if viewed else None
        status = stocks_data.state(con,'status','等待服务器配置 Alpaca 纸盘密钥')
        audit = stocks_lab.read_u2_audit(con,report['snapshot']) if report else None
        context = {'paper_status':stocks_data.state(con,'paper_status',status),
                   'paper':stocks_paper.report(con,report) if private else None,
                   'u2_audit':audit}
    if private:
        paper_sort={'symbol':'symbol','entry_date':'signal_at','exit_date':'target_day','notional':'intended','pnl':'pnl'}[sort]
        rows=context['paper']['rows']
        known=[row for row in rows if row.get(paper_sort) is not None]
        unknown=[row for row in rows if row.get(paper_sort) is None]
        ordered=sorted(known,key=lambda row:row[paper_sort],reverse=direction=='desc')+unknown
        context['paper']['total']=len(ordered)
        context['paper']['rows']=ordered[(page-1)*100:page*100]
    trades=sorted(stock_trades(report,section),key=lambda row:(row[sort],row['entry_date'],row['symbol']),
                  reverse=direction=='desc')
    shown=trades[(page-1)*100:page*100]
    context.update(section=section, titles=STOCK_PAGES, report=report, status=status, recent=recent,
                   private=private, sort=sort, direction=direction, sort_labels=STOCK_SORT,
                   page=page, total=len(trades), trades=shown)
    response=templates.TemplateResponse(request,'stocks.html',context)
    if section=='paper':
        response.headers['Cache-Control']='no-store'
    return response


@app.get('/api/stocks/{strategy}/trades.csv')
def stocks_csv(strategy: str, run: int = Query(ge=1)):
    if strategy not in stocks_lab.LABELS:
        raise HTTPException(404,'未找到该次回测')
    report=stock_report(run)
    return stock_csv_response(stock_trades(report,strategy),STOCK_CSV,f'{strategy}-{run}.csv')


@app.get('/api/stocks/paper/orders.csv')
def stock_paper_csv(request: Request):
    live_trade.require_session(request)
    with stocks_data.database() as con:
        report=stocks_lab.read_report(con)
        rows=stocks_paper.report(con,report)['rows']
    fields=('stream','symbol','side','signal_at','target_day','quantity','intended','expected','filled_at',
            'fill_qty','fill','actual_slip','slip','slip_flag','liquidity_flag','pnl','status','run')
    return stock_csv_response(rows,fields,'swing-paper.csv')


def stock_csv_response(rows,fields,filename):
    content=io.StringIO()
    writer=csv.DictWriter(content,fieldnames=fields,extrasaction='ignore')
    writer.writeheader()
    writer.writerows(rows)
    return Response('\ufeff'+content.getvalue(),media_type='text/csv',
                    headers={'Content-Disposition':f'attachment; filename="{filename}"','Cache-Control':'no-store'})


@app.middleware('http')
async def protect_trade_responses(request: Request, call_next):
    response = await call_next(request)
    path = request.url.path
    kalshi_settings = path in ('/kalshi/settings','/kalshi/early-momentum/settings')
    dual_bid = path in ('/kalshi/dual-bid','/kalshi/dual-bid/speeds','/kalshi/dual-bid/paper') or path.startswith('/api/kalshi/early-momentum/one-share/live')
    admin_page = path.startswith('/trade/') or kalshi_settings or dual_bid or path in ('/stocks/settings', '/stocks/paper')
    if (path.startswith(('/trade/', '/api/trade/', '/api/kalshi/settings/'))
            or kalshi_settings or dual_bid or path in ('/stocks/settings','/api/stocks/settings',
                                           '/api/kalshi/early-momentum/settings', '/api/kalshi/early-momentum/feed')):
        response.headers['Cache-Control'] = 'no-store'
        response.headers['X-Frame-Options'] = 'DENY'
        response.headers['Referrer-Policy'] = 'no-referrer'
        response.headers['Content-Security-Policy'] = "default-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
    if (admin_page and request.method == 'GET' and response.status_code == 200
            and response.headers.get('content-type', '').startswith('text/html')
            and request.headers.get('sec-fetch-dest', 'document') == 'document'):
        live_trade.renew_session(request, response)
        response.headers['Cache-Control'] = 'no-store'
    return response


@app.get('/trade/lead-fade', response_class=HTMLResponse)
def trade_lead_fade_page(request: Request):
    return trade_page(request, live_trade.LEAD_FADE)


@app.get('/trade/safe-lead-realtime', response_class=HTMLResponse)
def trade_safe_lead_page(request: Request):
    return trade_page(request, live_trade.SAFE_LEAD)


def trade_page(request, strategy):
    is_fade = strategy == live_trade.LEAD_FADE
    filters = live_trade.fade_entry_filter_status()['active'] if is_fade else None
    return templates.TemplateResponse(request, 'trade_safe_lead.html', {
        'trade_strategy': strategy,
        'is_fade': is_fade,
        'fireworks_seconds': load_settings().fireworks_seconds,
        'entry_floor_cents': filters['min_ask_cents'] if filters else live_trade.safe_ask_settings()['active_cents'],
        'entry_window_seconds': filters['window'] if filters else safe_lead.ENTRY_WINDOW_SECONDS,
    })


@app.get('/trade/settings', response_class=HTMLResponse)
def trade_settings_page(request: Request):
    return trade_settings_template(request)


@app.get('/trade/safe-lead-realtime/settings', response_class=HTMLResponse)
def trade_safe_lead_settings_page(request: Request):
    return trade_settings_template(request, strategy=live_trade.SAFE_LEAD)


@app.get('/trade/lead-fade/settings', response_class=HTMLResponse)
def trade_lead_fade_settings_page(request: Request):
    return trade_settings_template(request, strategy=live_trade.LEAD_FADE)


@app.get('/trade/lead-fade/log', response_class=HTMLResponse)
def trade_lead_fade_log_page(request: Request):
    return trade_latency_page(request, live_trade.LEAD_FADE, 'Lead Fade')


@app.get('/trade/safe-lead-realtime/log', response_class=HTMLResponse)
def trade_safe_lead_log_page(request: Request):
    return trade_latency_page(request, live_trade.SAFE_LEAD, 'Safe Lead')


def trade_latency_page(request: Request, strategy, title):
    return templates.TemplateResponse(request, 'lead_fade_log.html', {
        'trade_authenticated': live_trade.authorized(request),
        'trade_strategy': strategy,
        'trade_title': title,
    })


@app.get('/trade/lead-fade/paper-gap-convergence', response_class=HTMLResponse)
def trade_lead_fade_convergence_page(request: Request):
    return templates.TemplateResponse(request, 'lead_fade_convergence.html', {'paper_trade_page': True})


@app.get('/api/trade/lead-fade/paper-gap-convergence')
def trade_lead_fade_convergence_api():
    return lead_fade_convergence.report()


def trade_settings_template(request: Request, *, strategy: live_trade.Strategy | None = None):
    return templates.TemplateResponse(request, 'trade_settings.html', {
        'trade_authenticated': live_trade.authorized(request),
        'strategy': strategy,
        'fade_settings': strategy == live_trade.LEAD_FADE,
    })


@app.get('/api/strategy/safe-lead-realtime')
def safe_lead_realtime_api(offset: int = Query(0, ge=0), limit: int = Query(500, ge=1, le=500),
                           zone: str = Query('UTC', max_length=80)):
    return safe_lead_realtime.report(offset, limit, report_timezone(zone))


@app.get('/api/strategy/safe-lead-realtime/book')
def safe_lead_realtime_book_api(spot: bool = False):
    return early_longshot.btc_round_chart(book_only=True, include_spot=spot)


@app.get('/api/strategy/safe-lead-realtime/divergences')
def safe_lead_realtime_divergences_api(offset: int = Query(0, ge=0), limit: int = Query(500, ge=1, le=500)):
    return safe_lead_realtime.divergence_page(offset, limit)


@app.get('/api/strategy/safe-lead')
def safe_lead_api(variant: str = Query('all', pattern='^(all|taker|maker|baseline_85|baseline_90|baseline_95|baseline_98)$'),
                  sizing: str = Query('flat', pattern='^(flat|kelly)$'),
                  offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=500),
                  sort: str = Query('recent', pattern='^(recent|roi)$'), timezone_name: str = 'UTC'):
    return safe_lead_collector.get_report(variant, sizing, offset, limit, sort, report_timezone(timezone_name))


def longshot_scope(scope):
    streams = {f'{asset}-{period}' for asset in early_longshot.ASSETS for period in early_longshot.PERIODS}
    if scope != 'all' and scope not in streams:
        raise HTTPException(422, '无效的资产或周期')
    return scope


@app.get('/api/strategy/early-longshot')
def early_longshot_api(scope: str = 'all', view: str = Query('bands', pattern='^(bands|first)$'),
                       offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=200),
                       day: str | None = Query(None, pattern=r'^\d{4}-\d{2}-\d{2}$'), timezone_name: str = 'UTC'):
    data = early_longshot.report(longshot_scope(scope), view, offset, limit, day, report_timezone(timezone_name))
    if data is None:
        raise HTTPException(404, '该日期暂无日报')
    return data


@app.get('/api/strategy/early-longshot/flagged')
def early_longshot_flagged(scope: str = 'all', offset: int = Query(0, ge=0), limit: int = Query(20, ge=1, le=100)):
    return early_longshot.flagged_markets(longshot_scope(scope), offset, limit)


@app.get('/api/strategy/early-longshot/btc-round')
def early_longshot_btc_round():
    chart = early_longshot.btc_round_chart()
    chart['target_price'] = cheap_side.recorded_target_price(chart['opened'])
    return chart


@app.get('/api/strategy/early-longshot/market/{market_id}')
def early_longshot_market(market_id: int):
    market = early_longshot.market_rules(str(market_id))
    if market is None:
        raise HTTPException(404, '该市场尚无记录')
    return market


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
def sandwich_arbitrage_api(timezone_name: str = 'UTC'):
    return sandwich_arbitrage.scan(report_timezone(timezone_name))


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
    report_timezone(timezone_name)
    since = cheap_side_retest_start() or 0
    collector = cheap_side.snapshot(limit=12, since=since)
    if collector_service.running_pid() is not None:
        collector['state']['running'] = True
    return {'collector': collector,
            'analysis': cheap_side.analyze(cheap_limit, early_seconds, lock_threshold, fee_per_share, timezone_name, since)}


@app.get('/api/strategy/cheap-side-early-entry/compare')
def cheap_side_compare_api(early_seconds: int = Query(120, ge=30, le=240),
                           lock_threshold: float = Query(0.97, ge=0.5, le=1),
                           fee_per_share: float = Query(0, ge=0, le=0.10)):
    return cheap_side.compare_levels(early_seconds, lock_threshold, fee_per_share, cheap_side_retest_start() or 0)


@app.get('/api/strategy/cheap-side-early-entry/spot')
@app.get('/api/process/browser-capture/firefox')
def firefox_spot_api(opened_ms: int | None = Query(None, ge=0), cursor: int = Query(0, ge=0)):
    return browser_capture.live_firefox(opened_ms, cursor)


@app.get('/api/process/browser-capture/opening/{slug}')
def browser_opening_target(slug: str):
    match = re.fullmatch(r'btc-updown-5m-(\d{10})', slug)
    if not match or int(match[1]) % early_longshot.PERIODS['5m']:
        raise HTTPException(422, '无效的 BTC 五分钟市场。')
    with safe_lead_collector.database() as con:
        row = con.execute('SELECT opening FROM boundaries WHERE opened=? ORDER BY open_seen DESC LIMIT 1',
                          (int(match[1]),)).fetchone()
    return {'slug': slug, 'official_target': row['opening'] if row else None}


@app.get('/kalshi/early-momentum', response_class=HTMLResponse)
def kalshi_momentum_page(request: Request):
    with kalshi_data.database() as con:
        versions = kalshi_data.versions(con)
    return templates.TemplateResponse(request, 'kalshi_momentum.html',
                                      {'versions': versions, 'verified': kalshi_data.VERIFIED})


@app.get('/kalshi/dual-bid', response_class=HTMLResponse)
def kalshi_dual_bid_page(request: Request):
    return templates.TemplateResponse(request, 'kalshi_dual_bid.html', {'authenticated':live_trade.authorized(request)})


@app.get('/kalshi/dual-bid/speeds', response_class=HTMLResponse)
def kalshi_dual_bid_speeds_page(request: Request):
    return templates.TemplateResponse(request, 'kalshi_dual_bid_speeds.html',
                                      {'authenticated':live_trade.authorized(request)})


@app.get('/kalshi/dual-bid/paper', response_class=HTMLResponse)
def kalshi_dual_bid_paper_page(request: Request):
    return templates.TemplateResponse(request, 'kalshi_dual_bid_paper.html',
                                      {'authenticated':live_trade.authorized(request)})


@app.get('/kalshi/calibration', response_class=HTMLResponse)
def kalshi_calibration_page(request: Request):
    return templates.TemplateResponse(request, 'kalshi_calibration.html', {})


@app.get('/api/kalshi/calibration')
def kalshi_calibration_api(browser_timezone: str | None = Query(None, max_length=80)):
    return kalshi_calibration.report(kalshi_web.site_zone(browser_timezone))


@app.get('/kalshi/settings', response_class=HTMLResponse)
def kalshi_account_settings_page(request: Request):
    authenticated = live_trade.authorized(request)
    with kalshi_data.database() as con:
        api, secret = kalshi_data.feed_settings(con)
        credentials = kalshi_credentials.status(con) if authenticated else None
    return templates.TemplateResponse(request, 'kalshi_settings.html', {
        'api':api, 'apis':kalshi_data.APIS, 'cf_configured':bool(secret),
        'authenticated':authenticated, 'credentials':credentials,
    })


@app.get('/kalshi/early-momentum/settings', response_class=HTMLResponse)
def kalshi_momentum_settings_page(request: Request):
    with kalshi_data.database() as con:
        version = kalshi_data.version(con)
    response = templates.TemplateResponse(request, 'kalshi_momentum_settings.html', {
        'kalshi_version': version, 'defaults': kalshi_data.Settings().model_dump(),
        'authenticated': live_trade.authorized(request),
    })
    response.headers['Cache-Control'] = 'no-store'
    return response
