document.addEventListener('DOMContentLoaded', () => {
  const ids = ['cheap-limit', 'early-seconds', 'lock-threshold', 'fee-per-share'];
  const refreshSeconds = Math.max(0.2, Math.min(60, Number(document.getElementById('collector-status').dataset.refreshSeconds) || 5));
  const fmt = (n, digits = 2) => n == null ? '—' : Number(n).toFixed(digits);
  const localTime = seconds => SiteTime.format(seconds * 1000);
  const usd = new Intl.NumberFormat('en-US', {style: 'currency', currency: 'USD'});
  const usdWhole = new Intl.NumberFormat('en-US', {style: 'currency', currency: 'USD', maximumFractionDigits: 0});
  const money = n => n == null ? '—' : usd.format(n);
  const distance = n => n == null ? '—' : n < 0 ? money(n) : `+${money(n)}`;
  let firefox;
  let coinbase;
  const chartBase = {
    responsive: true, maintainAspectRatio: false,
    interaction: {mode: 'index', intersect: false},
    plugins: {legend: {display: false}},
    scales: {x: {type: 'linear', display: false}, y: {grid: {color: '#edf0e8'}, border: {display: false}, ticks: {color: '#7d8981'}}}
  };
  const bookChart = new Chart(document.getElementById('book-chart'), {
    type: 'line', data: {labels: [], datasets: [
      {label: '上涨 Up', data: [], borderColor: '#219653', backgroundColor: '#21965312', fill: false, pointRadius: 0, borderWidth: 2.5, tension: .12},
      {label: '下跌 Down', data: [], borderColor: '#d45656', pointRadius: 0, borderWidth: 2.5, tension: .12},
      {label: '低价触发线', data: [], borderColor: '#a8b6a9', borderDash: [5, 5], pointRadius: 0, borderWidth: 1}
    ]}, options: {...chartBase, plugins: {...chartBase.plugins, tooltip: {callbacks: {label: c => `${c.dataset.label}: ${c.parsed.y.toFixed(1)}¢`}}}, scales: {...chartBase.scales, y: {...chartBase.scales.y, suggestedMin: 0, suggestedMax: 100, ticks: {...chartBase.scales.y.ticks, callback: v => `${v}¢`}}}}
  });
  const spotChart = new Chart(document.getElementById('spot-chart'), {
    type: 'line', data: {labels: [], datasets: [
      {label: 'Firefox 网页价', data: [], borderColor: '#21744f', spanGaps: 2500, pointRadius: 2, borderWidth: 2},
      {label: 'Coinbase 现货', data: [], borderColor: '#557cb0', spanGaps: 5000, pointRadius: 0, borderWidth: 1.5},
      {label: 'Polymarket 目标价', data: [], borderColor: '#e6a23b', borderDash: [6, 4], pointRadius: 0, borderWidth: 2, fill: false}
    ]}, options: {...chartBase, plugins: {...chartBase.plugins, tooltip: {callbacks: {
      label: c => `${c.dataset.label} · ${money(c.parsed.y)}`,
      title: items => items.length ? `${SiteTime.millis(items[0].parsed.x)} ${SiteTime.zone}` : '',
    }}}, scales: {...chartBase.scales, y: {...chartBase.scales.y, ticks: {...chartBase.scales.y.ticks, callback: money}}}}
  });
  function updateCharts(series, windowStart, windowEnd) {
    const points = key => {
      const result = [];
      let previous = null;
      for (const row of series) {
        if (previous && (row.period_start !== previous.period_start || row.observed_ms - previous.observed_ms > 5000)) {
          result.push({x: previous.observed_ms + 1, y: null});
        }
        result.push({x: row.observed_ms, y: row[key] == null ? null : row[key] * 100});
        previous = row;
      }
      return result;
    };
    bookChart.data.datasets[0].data = points('up_ask');
    bookChart.data.datasets[1].data = points('down_ask');
    const threshold = Number(document.getElementById('cheap-limit').value) * 100;
    bookChart.data.datasets[2].data = [{x: windowStart, y: threshold}, {x: windowEnd, y: threshold}];
    bookChart.options.scales.x.min = windowStart;
    bookChart.options.scales.x.max = windowEnd;
    bookChart.options.plugins.tooltip.callbacks.title = items => items.length ? SiteTime.clock(items[0].parsed.x) : '';
    document.getElementById('book-chart-start').textContent = SiteTime.clock(windowStart);
    document.getElementById('book-chart-end').textContent = SiteTime.clock(windowEnd);
    bookChart.update('none');
    coinbase = {start: windowStart, end: windowEnd, series};
    renderSpot(true);
  }

  function renderSpot(redraw) {
    const start = firefox?.opened_ms ?? coinbase?.start;
    const end = firefox?.ends_ms ?? coinbase?.end;
    const matchingCoinbase = coinbase?.start === start ? coinbase : null;
    const quotes = firefox?.quotes ?? [];
    const latest = quotes.at(-1);
    const target = latest?.target_price;
    const age = latest ? firefox.now_ms - latest.observed_ms : null;
    const fresh = age != null && age <= firefox.fresh_ms;
    const currentPrice = money(latest?.price);
    document.getElementById('btc-spot').textContent = currentPrice;
    document.getElementById('spot-current-price').textContent = currentPrice;
    document.getElementById('target-price').textContent = target == null ? '暂不可用' : money(target);
    const status = document.getElementById('firefox-spot-status');
    status.textContent = latest ? `Firefox ${fresh ? '实时' : '更新间隔过长'} · 报价距今 ${fmt(age / 1000, 1)} 秒 · 上传 ${latest.received_ms - latest.observed_ms} ms`
      : '等待 Firefox 上传本轮报价';
    const direction = document.getElementById('spot-direction');
    direction.className = 'spot-direction';
    direction.removeAttribute('title');
    const move = fresh && target != null ? Number((latest.price - target).toFixed(2)) : null;
    if (move != null) {
      direction.classList.add(move < 0 ? 'spot-down' : 'spot-up');
      direction.textContent = move === 0 ? '等于目标'
        : `${move < 0 ? '低于目标 −' : '高于目标 +'}${usdWhole.format(Math.abs(move))}`;
      direction.title = `精确差值 ${distance(move)}`;
    } else {
      direction.textContent = latest && !fresh ? 'Firefox 报价已过期' : '等待报价对照';
    }
    if (!redraw || start == null) return;
    spotChart.data.datasets[0].data = quotes.map(row => ({x: row.observed_ms, y: row.price}));
    spotChart.data.datasets[1].data = (matchingCoinbase?.series || []).map(row => ({x: row.observed_ms, y: row.btc_spot}));
    spotChart.data.datasets[2].data = target == null ? [] : [{x: start, y: target}, {x: end, y: target}];
    spotChart.options.scales.x.min = start;
    spotChart.options.scales.x.max = end;
    document.getElementById('spot-chart-start').textContent = SiteTime.clock(start);
    document.getElementById('spot-chart-end').textContent = SiteTime.clock(end);
    spotChart.update('none');
  }
  function render(data) {
    const current = data.collector.latest;
    const state = data.collector.state;
    const age = current ? Math.max(0, Date.now() - current.observed_ms) / 1000 : null;
    document.getElementById('collector-status').textContent = !state.running ? '采样器未运行'
      : state.last_error ? '采样异常，正在重试' : age != null && age <= 5 ? '盘口每秒采样中' : '等待新的盘口样本';
    document.getElementById('sample-age').textContent = age == null ? '· 尚无样本' : `· 最近样本 ${Math.round(age)} 秒前`;
    document.getElementById('up-ask').textContent = current?.up_ask == null ? '—' : `${fmt(current.up_ask * 100, 1)}¢`;
    document.getElementById('down-ask').textContent = current?.down_ask == null ? '—' : `${fmt(current.down_ask * 100, 1)}¢`;
    document.getElementById('up-size').textContent = `该价位可买：${fmt(current?.up_size, 1)} 份`;
    document.getElementById('down-size').textContent = `该价位可买：${fmt(current?.down_size, 1)} 份`;
    document.getElementById('api-latency').textContent = current ? `${current.latency_ms} ms` : '—';
    updateCharts(data.collector.series || [], data.collector.series_window_start_ms, data.collector.series_window_end_ms);
    const a = data.analysis;
    const retest = document.getElementById('retest-note');
    retest.hidden = !a.retest_start;
    if (a.retest_start) {
      const active = data.collector.series_window_start_ms >= a.retest_start * 1000;
      retest.textContent = [
        `Firefox 重测${active ? '进行中' : '等待开盘'} · ${localTime(a.retest_start)} ${SiteTime.zone} 起`,
        `仅计入首个卖一触发时已入库且在 2 秒内观察到的同轮 Firefox 报价`,
        `缺匹配报价排除 ${a.firefox_excluded} 笔`,
      ].join(' · ');
    }
    document.getElementById('sample-count').textContent = data.collector.samples.toLocaleString();
    document.getElementById('market-count').textContent = `覆盖 ${data.collector.markets} 个市场`;
    document.getElementById('trigger-count').textContent = a.triggers;
    document.getElementById('lock-rate').textContent = a.lock_rate == null ? '—' : `${a.lock_rate}%`;
    document.getElementById('locked-count').textContent = `已结束 ${a.complete_triggers} 次；锁定 ${a.locked} 次`;
    document.getElementById('avg-size').textContent = fmt(a.average_fillable_size, 1);
    const tbody = document.getElementById('study-events');
    tbody.replaceChildren();
    if (!a.studies.length) {
      const tr = tbody.insertRow(); const td = tr.insertCell(); td.colSpan = 8; td.textContent = '目前尚无符合条件的触发。采样器会继续记录。';
    }
    for (const item of a.studies) {
      const tr = tbody.insertRow();
      const cells = [localTime(item.period_start), `${item.side === 'up' ? 'Up' : 'Down'} · ${fmt(item.cheap_ask * 100, 1)}¢`, fmt(item.cheap_size, 1), `${fmt(300 - item.elapsed_seconds, 0)} 秒`, item.spot_move_percent == null ? '—' : `${fmt(item.spot_move_percent, 3)}%`, distance(item.firefox?.distance), item.best_later_opposite_ask == null ? '—' : `${fmt(item.best_later_opposite_ask * 100, 1)}¢`, item.lock_ms ? `已锁定 · ${fmt(item.locked_shares, 1)} 份` : (item.complete ? '未锁定' : '观察中')];
      cells.forEach(value => { const td = tr.insertCell(); td.textContent = value; });
      if (item.firefox?.distance) tr.cells[5].className = item.firefox.distance > 0 ? 'compare-positive' : 'compare-negative';
    }
    const breakdown = document.getElementById('firefox-distance-groups');
    if (a.firefox_breakdown) {
      const {near_limit: limit, groups} = a.firefox_breakdown;
      const labels = {near: `近 · ≤ $${limit}`, far: `远 · > $${limit}`, missing: '无匹配 Firefox 报价'};
      breakdown.replaceChildren();
      for (const group of groups) {
        if (a.retest_start && group.group === 'missing') continue;
        const row = breakdown.insertRow();
        [labels[group.group], group.triggers, group.complete, group.lock_rate == null ? '—' : `${group.lock_rate}%`,
          group.settled, money(group.net_pnl)].forEach(value => { row.insertCell().textContent = value; });
        if (group.net_pnl) row.cells[5].className = group.net_pnl > 0 ? 'compare-positive' : 'compare-negative';
      }
    }
    const buckets = document.getElementById('bucket-report'); buckets.replaceChildren();
    for (const item of a.by_bucket) {
      const row = document.createElement('div'); row.className = 'report-row';
      row.textContent = `${item.bucket}：触发 ${item.triggers} · 锁定 ${item.locked} · 锁定率 ${item.lock_rate == null ? '—' : item.lock_rate + '%'}`;
      buckets.append(row);
    }
    const days = document.getElementById('daily-report'); days.replaceChildren();
    if (!a.by_day.length) days.textContent = '尚无触发样本。';
    for (const item of a.by_day) {
      const row = document.createElement('div'); row.className = 'report-row';
      row.textContent = `${item.day}：触发 ${item.triggers} · 锁定 ${item.locked} · 模拟锁定利润 $${fmt(item.locked_profit)}`;
      days.append(row);
    }
  }
  function renderComparison(data) {
    const body = document.getElementById('level-comparison');
    body.replaceChildren();
    const touches = result => result.firefox_excluded
      ? `${result.touches}（缺 Firefox ${result.firefox_excluded}）` : result.touches;
    for (const level of data.levels) {
      const row = body.insertRow();
      const values = [`${Math.round(level.price * 100)}¢`, level.observed_markets,
        touches(level), level.touch_rate == null ? '—' : `${level.touch_rate}%`,
        level.median_touch_seconds == null ? '—' : `${fmt(level.median_touch_seconds, 1)} s`,
        level.median_ask_size == null ? '—' : `${fmt(level.median_ask_size, 1)} 份`,
        level.later_lock_quotes,
        level.later_lock_quote_rate == null ? '—' : `${level.later_lock_quote_rate}%`,
        level.paper_pnl_per_share_total == null ? '待结算' : `${level.paper_pnl_per_share_total >= 0 ? '+' : ''}$${fmt(level.paper_pnl_per_share_total, 3)}（${level.settled_signals} 笔）`,
        level.one_dollar_first_cost_total == null ? '待结算' : `$${fmt(level.one_dollar_first_cost_total, 2)}`,
        level.one_dollar_hedge_cost_total == null ? '待结算' : `$${fmt(level.one_dollar_hedge_cost_total, 2)}`,
        level.one_dollar_settled_pnl_total == null ? '待结算' : `${level.one_dollar_settled_pnl_total >= 0 ? '+' : ''}$${fmt(level.one_dollar_settled_pnl_total, 2)}`,
        '未知'];
      values.forEach((value, index) => {
        const cell = row.insertCell();
        cell.textContent = value;
        if (index === 2 || index === 3 || index === 6 || index === 7) {
          if ((index === 2 || index === 3 ? level.touches : level.later_lock_quotes) > 0) cell.classList.add('compare-positive');
        }
        if (index === 8 && level.paper_pnl_per_share_total != null) {
          cell.classList.add(level.paper_pnl_per_share_total >= 0 ? 'compare-positive' : 'compare-negative');
        }
        if (index === 11 && level.one_dollar_settled_pnl_total != null) {
          cell.classList.add(level.one_dollar_settled_pnl_total >= 0 ? 'compare-positive' : 'compare-negative');
        }
        if (index === 12) cell.classList.add('compare-neutral');
      });
    }
    const windows = document.getElementById('window-comparison');
    windows.replaceChildren();
    for (const result of data.window_comparison) {
      const row = windows.insertRow();
      const pnl = result.pnl_per_round;
      const values = [
        `${Math.round(result.price * 100)}¢`, `${result.early_seconds} 秒`,
        result.observed_markets, touches(result), fmt(result.touch_rate, 1),
        pnl == null ? (result.observed_markets ? '待结算' : '—') :
          `${pnl < 0 ? '−' : pnl > 0 ? '+' : ''}$${fmt(Math.abs(pnl), 4)}`,
        result.observed_markets ? `$${fmt(result.max_hedge_cost, 2)}` : '—'
      ];
      values.forEach(value => { row.insertCell().textContent = value; });
      if (pnl) row.cells[5].classList.add(pnl > 0 ? 'compare-positive' : 'compare-negative');
    }
    const matched = data.retest_start ? '触及只计首个触发时有及时 Firefox 报价的轮次。' : '';
    document.getElementById('comparison-note').textContent =
      `已观察 ${data.total_observed_markets} 轮，符合完整覆盖条件 ${data.eligible_markets} 轮。${matched}卖一挂量仅是快照；maker 排队顺位与真实成交均未知。`;
  }
  let liveRequest;
  let comparisonRequest;
  let spotLoading = false;
  async function refreshSpot() {
    if (spotLoading || document.hidden) return;
    spotLoading = true;
    const params = new URLSearchParams();
    if (firefox) {
      params.set('opened_ms', firefox.opened_ms);
      params.set('cursor', firefox.cursor);
    }
    try {
      const response = await fetch(`/api/strategy/cheap-side-early-entry/spot?${params}`, {cache: 'no-store'});
      if (!response.ok) throw new Error('Firefox unavailable');
      const data = await response.json();
      const rollover = firefox?.opened_ms !== data.opened_ms;
      const rows = rollover ? new Map() : firefox.rows;
      let cursor = rollover ? 0 : firefox.cursor;
      let changed = rollover;
      for (const quote of data.quotes) {
        const previous = rows.get(quote.observed_ms);
        if (!previous || previous.received_ms !== quote.received_ms
            || previous.price !== quote.price || previous.target_price !== quote.target_price) {
          rows.set(quote.observed_ms, quote);
          changed = true;
        }
        cursor = Math.max(cursor, quote.received_ms);
      }
      const quotes = changed ? [...rows.values()].sort((a, b) => a.observed_ms - b.observed_ms) : firefox.quotes;
      firefox = {...data, rows, cursor, quotes};
      renderSpot(changed);
    } catch {
      document.getElementById('firefox-spot-status').textContent = 'Firefox 报价连接暂不可用';
    } finally {
      spotLoading = false;
    }
  }

  async function refreshLive(apply = false) {
    if (liveRequest && !apply) return;
    liveRequest?.abort();
    const request = new AbortController();
    liveRequest = request;
    const params = new URLSearchParams();
    ids.forEach(id => params.set(id.replaceAll('-', '_'), document.getElementById(id).value));
    params.set('timezone_name', SiteTime.zone);
    try {
      const response = await fetch(`/api/strategy/cheap-side-early-entry?${params}`, {cache: 'no-store', signal: request.signal});
      if (!response.ok) throw new Error('Unavailable');
      const data = await response.json();
      if (liveRequest === request) render(data);
    } catch {
      if (liveRequest === request) document.getElementById('collector-status').textContent = '采样数据暂不可用';
    } finally {
      if (liveRequest === request) liveRequest = null;
    }
  }
  async function refreshComparison(apply = false) {
    if (comparisonRequest && !apply) return;
    comparisonRequest?.abort();
    const request = new AbortController();
    comparisonRequest = request;
    const params = new URLSearchParams();
    for (const id of ['early-seconds', 'lock-threshold', 'fee-per-share']) {
      params.set(id.replaceAll('-', '_'), document.getElementById(id).value);
    }
    try {
      const response = await fetch(`/api/strategy/cheap-side-early-entry/compare?${params}`, {cache: 'no-store', signal: request.signal});
      if (!response.ok) throw new Error('Comparison unavailable');
      const data = await response.json();
      if (comparisonRequest === request) renderComparison(data);
    } catch {
      if (comparisonRequest === request) document.getElementById('comparison-note').textContent = '历史对照暂不可用';
    } finally {
      if (comparisonRequest === request) comparisonRequest = null;
    }
  }
  function applyParameters() {
    refreshLive(true);
    refreshComparison(true);
  }
  const presets = [...document.querySelectorAll('.preset-button')];
  function selectPreset(selected) {
    for (const button of presets) {
      const active = button === selected;
      button.classList.toggle('selected', active);
      button.setAttribute('aria-pressed', String(active));
    }
  }
  for (const button of presets) button.addEventListener('click', () => {
    document.getElementById('cheap-limit').value = button.dataset.cheap;
    document.getElementById('early-seconds').value = button.dataset.early;
    document.getElementById('lock-threshold').value = button.dataset.lock;
    selectPreset(button);
    applyParameters();
  });
  for (const id of ['cheap-limit', 'early-seconds', 'lock-threshold']) {
    document.getElementById(id).addEventListener('input', () => selectPreset(null));
  }
  document.getElementById('apply-parameters').addEventListener('click', applyParameters);
  applyParameters();
  refreshSpot();
  document.addEventListener('visibilitychange', refreshSpot);
  setInterval(refreshSpot, Math.min(1, refreshSeconds) * 1000);
  setInterval(refreshLive, refreshSeconds * 1000);
  setInterval(refreshComparison, Math.max(2, refreshSeconds) * 1000);
});
document.addEventListener('DOMContentLoaded', () => {
  const read = id => Number(document.getElementById(id).value);
  const output = document.getElementById('sizing-results');
  const money = value => '$' + value.toFixed(2);
  function calculate() {
    const c = read('size-cheap-price'), n = Math.floor(read('size-cheap-shares'));
    const p = read('size-other-price'), depth = Math.floor(read('size-other-depth'));
    const capital = read('size-capital'), fee = read('size-fee');
    if (![c, n, p, depth, capital, fee].every(Number.isFinite) || c <= 0 || p <= 0 || n < 1 || depth < 0 || capital <= 0 || fee < 0) {
      output.textContent = '请输入有效的正数参数。'; return;
    }
    const cost = (cheapShares, otherShares) => cheapShares * (c + fee) + otherShares * (p + fee);
    const render = (label, cheapShares, m) => {
      const row = document.createElement('div'); row.className = 'sizing-row';
      if (m == null) { row.textContent = `${label}：在当前深度与资金上限下无法保证两侧盈利`; return row; }
      const total = cost(cheapShares, m), cheapProfit = cheapShares - total, otherProfit = m - total;
      row.textContent = `${label}：便宜侧 ${cheapShares} 份 / 另一侧 ${m} 份 · 总成本 ${money(total)} · 便宜侧赢 ${money(cheapProfit)} · 另一侧赢 ${money(otherProfit)}`;
      row.classList.toggle('sizing-positive', cheapProfit > 0 && otherProfit > 0);
      return row;
    };
    output.replaceChildren();
    const equal = n <= depth && cost(n, n) <= capital && n > cost(n, n) ? n : null;
    output.append(render('等份额', n, equal));
    const denominator = 1 - p - fee;
    let minimum = denominator > 0 ? Math.floor(n * (c + fee) / denominator) + 1 : null;
    if (minimum != null && (minimum > depth || cost(n, minimum) > capital || n <= cost(n, minimum))) minimum = null;
    output.append(render('最小对冲', n, minimum));
    let best = null;
    for (let cheapShares = 1; cheapShares <= Math.min(n, 10000); cheapShares++) {
      if (denominator <= 0) break;
      const otherShares = Math.floor(cheapShares * (c + fee) / denominator) + 1;
      const total = cost(cheapShares, otherShares);
      if (otherShares > depth || total > capital || cheapShares <= total) continue;
      const profit = cheapShares - total;
      if (!best || profit > best.profit) best = {cheapShares, otherShares, profit};
    }
    output.append(render('资金内最大便宜侧收益', best?.cheapShares ?? n, best?.otherShares ?? null));
  }
  ['size-cheap-price','size-cheap-shares','size-other-price','size-other-depth','size-capital','size-fee'].forEach(id => document.getElementById(id).addEventListener('input', calculate));
  calculate();
});
