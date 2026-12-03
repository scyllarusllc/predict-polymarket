document.addEventListener('DOMContentLoaded', () => {
  const board = document.getElementById('realtime-cards');
  const status = document.getElementById('realtime-status');
  const countdown = document.getElementById('countdown');
  let end = 0;
  let busy = false;
  function tick() {
    const seconds = Math.max(0, Math.ceil(end - Date.now() / 1000));
    countdown.textContent = end ? `${String(Math.floor(seconds / 60)).padStart(2, '0')}:${String(seconds % 60).padStart(2, '0')}` : '--:--';
    if (end && seconds === 0 && !busy) refresh();
  }
  function card(market) {
    const article = document.createElement('article');
    article.className = 'live-card';
    const head = document.createElement('div'); head.className = 'live-card-head';
    const icon = document.createElement('span'); icon.className = 'live-asset-icon'; icon.textContent = market.asset.slice(0, 1);
    const title = document.createElement('div'); title.className = 'live-asset-title'; title.textContent = `${market.name} · ${market.asset}`;
    head.append(icon, title);
    const label = document.createElement('div'); label.className = 'live-card-label'; label.textContent = '未来 5 分钟涨还是跌？';
    article.append(head, label);
    const results = document.createElement('div'); results.className = 'live-results';
    market.prices.forEach((value, i) => {
      const item = document.createElement('div'); item.className = `live-result ${i === 0 ? 'up' : 'down'}`;
      const name = document.createElement('span'); name.textContent = i === 0 ? '上涨' : '下跌';
      const price = document.createElement('strong'); price.textContent = value == null ? '—' : `${value.toFixed(1)}%`;
      item.append(name, price); results.append(item);
    });
    article.append(results);
    const link = document.createElement('a'); link.className = 'live-market-link'; link.href = market.url; link.target = '_blank'; link.rel = 'noopener noreferrer'; link.textContent = '查看 Polymarket 市场 ↗';
    article.append(link);
    return article;
  }
  async function refresh() {
    if (busy) return;
    busy = true;
    try {
      const response = await fetch('/api/realtime', {cache: 'no-store'});
      if (!response.ok) throw new Error('Market data unavailable');
      const data = await response.json();
      end = data.period_end;
      board.replaceChildren(...data.markets.map(card));
      const start = new Date(data.period_start * 1000);
      const finish = new Date(data.period_end * 1000);
      document.getElementById('round-time').textContent = `${start.toLocaleTimeString([], {hour: '2-digit', minute: '2-digit'})} – ${finish.toLocaleTimeString([], {hour: '2-digit', minute: '2-digit'})}（本地时间）`;
      document.getElementById('updated-at').textContent = new Date(data.updated_at).toLocaleTimeString();
      status.textContent = '';
      tick();
    } catch {
      status.textContent = '实时价格暂时不可用，正在重试。';
      board.replaceChildren();
      end = 0;
    } finally { busy = false; }
  }
  refresh();
  setInterval(refresh, 5000);
  setInterval(tick, 1000);
});
