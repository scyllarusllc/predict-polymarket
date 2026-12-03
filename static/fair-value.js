document.addEventListener('DOMContentLoaded', () => {
  const $ = id => document.getElementById(id);
  const money = v => v == null ? '—' : `$${Number(v).toFixed(3)}`;
  const pct = v => v == null ? '—' : `${v}%`;
  const HNAME = {'5m': '5 分钟', '15m': '15 分钟'};
  const SNAME = {hold: '持有到结算', lock: '锁定（总价≤阈值）', lock10: '锁定（利润≥成本10%）'};
  const VNAME = {'1s': '1 秒收益', '5s': '5 秒收益'};
  const BNAME = {raw: '无基差修正', open: '开盘基差修正'};
  const MNAME = {spot: '原模型（现价）', twap: 'TWAP 模型'};
  let data = null;

  const el = (tag, text, cls) => { const e = document.createElement(tag); if (text != null) e.textContent = text; if (cls) e.className = cls; return e; };
  const cell = (row, text, cls) => { const td = row.insertCell(); td.textContent = text; if (cls) td.className = cls; return td; };
  function table(headers) {
    const wrap = el('div', null, 'study-table-wrap');
    const t = el('table', null, 'study-table compare-table');
    t.createTHead().insertRow().append(...headers.map(h => el('th', h)));
    t.createTBody(); wrap.append(t); return [wrap, t.tBodies[0]];
  }
  const sign = v => v == null || Math.abs(v) < 0.0005 ? 'compare-neutral' : (v > 0 ? 'compare-positive' : 'compare-negative');
  const pnlClass = r => r.trades ? sign(r.net_pnl) : '';
  function statCells(row, r) {
    cell(row, r.trades); cell(row, r.locked); cell(row, pct(r.win_rate));
    cell(row, money(r.net_pnl), pnlClass(r)); cell(row, money(r.avg_pnl), r.trades ? sign(r.avg_pnl) : ''); cell(row, money(r.max_drawdown));
  }
  const TRADE_HEAD = ['入场剩余时间', '策略', '合格轮次', '交易', '已锁定', '胜率', '净盈亏', '每笔平均', '最大回撤'];
  const sel = () => ({sigma: Number($('sigma').value), mode: $('basis').value, vol: $('vol').value, model: $('model').value});
  const match = (x, s, th) => x.basis === s.mode && x.vol === s.vol && x.model === s.model && x.sigma === s.sigma && (th == null || x.threshold === th);

  // ---- hero charts (light text on the dark hero) ----
  const GRID = 'rgba(255,255,255,.12)', TICK = '#b9cfbd';
  const axis = (title, extra = {}) => ({grid: {color: GRID}, ticks: {color: TICK, font: {size: 10}}, border: {color: GRID},
    title: {display: true, text: title, color: TICK, font: {size: 10}}, ...extra});
  const chartBase = {responsive: true, maintainAspectRatio: false, animation: false, interaction: {mode: 'nearest', intersect: false},
    plugins: {legend: {labels: {color: TICK, boxWidth: 10, font: {size: 10}}}}};
  let calChart = null, roundChart = null;
  function initCharts() {
    if (!window.Chart) return;
    calChart = new Chart($('cal-chart'), {type: 'scatter', data: {datasets: [
      {label: '完美校准', data: [{x: 0, y: 0}, {x: 100, y: 100}], type: 'line', borderColor: '#ffffff66', borderDash: [5, 5], pointRadius: 0, borderWidth: 1},
      {label: '模型', data: [], borderColor: '#e6a23b', backgroundColor: '#e6a23b', showLine: true, pointRadius: 3, borderWidth: 2},
      {label: '市场隐含', data: [], borderColor: '#7bbd37', backgroundColor: '#7bbd37', showLine: true, pointRadius: 3, borderWidth: 2}]},
      options: {...chartBase, scales: {x: axis('预测概率 %', {min: 0, max: 100}), y: axis('实际 Up 比例 %', {min: 0, max: 100})},
        plugins: {...chartBase.plugins, tooltip: {callbacks: {label: c => `${c.dataset.label}: 预测 ${c.parsed.x}% → 实际 ${c.parsed.y}%`}}}}});
    roundChart = new Chart($('round-chart'), {type: 'line', data: {datasets: [
      {label: '模型 P(Up)', data: [], borderColor: '#e6a23b', pointRadius: 0, borderWidth: 2, tension: .1},
      {label: '市场隐含 P(Up)', data: [], borderColor: '#7bbd37', pointRadius: 0, borderWidth: 2, tension: .1},
      {label: '50%', data: [], borderColor: '#ffffff44', borderDash: [4, 4], pointRadius: 0, borderWidth: 1}]},
      options: {...chartBase, parsing: false, scales: {x: axis('开盘后秒数', {type: 'linear', min: 0}), y: axis('P(Up) %', {min: 0, max: 100})},
        plugins: {...chartBase.plugins, tooltip: {callbacks: {label: c => `${c.dataset.label}: ${c.parsed.y}%`}}}}});
  }
  function updateCalChart() {
    if (!calChart || !data) return;
    const s = sel(), h = $('chart-h').value, d = data.horizons[h];
    const c = d.calibration[[s.mode, s.vol, s.model, s.sigma].join('|')];
    const line = rows => rows.filter(b => b.ticks > 0).map(b => ({x: b.mean_prob, y: b.actual_up}));
    calChart.data.datasets[1].data = line(c.table);
    calChart.data.datasets[2].data = line(c.market_table);
    calChart.update();
    $('cal-chart-note').textContent = c.ticks
      ? `${HNAME[h]}盘 · ${c.ticks} 个时点 · 模型 Brier ${c.brier}，市场 ${c.brier_market} · ${MNAME[s.model]}、σ ${s.sigma}s。越贴近虚线越准；点在虚线上方表示实际 Up 比预测更常见。`
      : `${HNAME[h]}盘还没有合格轮次，正在积累数据。`;
  }
  async function updateRoundChart() {
    if (!roundChart || !data) return;
    const s = sel(), h = $('chart-h').value;
    const params = new URLSearchParams({horizon: h, basis: s.mode, vol: s.vol, model: s.model, sigma: s.sigma});
    try {
      const r = await fetch(`/api/strategy/fair-value/round?${params}`, {cache: 'no-store'});
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      const j = await r.json();
      if (!j) { roundChart.data.datasets.forEach(x => x.data = []); roundChart.update(); $('round-chart-note').textContent = '暂无合格轮次。'; return; }
      const pts = key => j.series.filter(p => p[key] != null).map(p => ({x: p.elapsed, y: p[key]}));
      roundChart.options.scales.x.max = j.seconds;
      roundChart.data.datasets[0].data = pts('model');
      roundChart.data.datasets[1].data = pts('market');
      roundChart.data.datasets[2].data = [{x: 0, y: 50}, {x: j.seconds, y: 50}];
      roundChart.update();
      $('round-chart-note').textContent = `${HNAME[h]}盘 · 开始 ${new Date(j.period_start * 1000).toISOString().slice(5, 16).replace('T', ' ')} UTC · K = $${j.k.toFixed(2)} · 官方结算 ${j.winner}。${MNAME[s.model]}，σ ${s.sigma}s。`;
    } catch (error) { $('round-chart-note').textContent = `读取失败：${error.message}`; }
  }
  function updateHeroCharts() { updateCalChart(); updateRoundChart(); }

  function render() {
    const s = sel();
    const [cov, rules, cal, sig, edge, cmp] = ['coverage', 'rules-box', 'calibration', 'sigma-table', 'edge-tables', 'compare'].map($);
    [cov, rules, cal, sig, edge, cmp].forEach(e => e.replaceChildren());
    const [sw, sb] = table(['周期', '模型', 'σ 回看', '时点数', '模型 Brier', '市场 Brier', '模型 − 市场', '优势>5¢ 持有 净盈亏']);
    sig.append(sw);
    for (const [h, d] of Object.entries(data.horizons)) {
      const r = d.rounds, lag = d.latest_k && d.latest_k.recorded_lag_s, m = d.market_calibration;
      const row = cov.insertRow();
      [HNAME[h], r.observed, `${r.with_k}（回填 ${r.backfilled}）`, r.resolved, r.eligible, r.points,
       `${r.rules_ok}／${r.with_rules}`, lag == null ? '—' : `${lag}s`,
       d.basis_stats.n ? `均值 ${d.basis_stats.mean}，标准差 ${d.basis_stats.std}，范围 ${d.basis_stats.min} ~ ${d.basis_stats.max}` : '—',
       m.base_rate_rounds == null ? '—' : `轮次 ${m.base_rate_rounds}%／时点 ${m.base_rate_ticks}%`].forEach(v => cell(row, v));
      rules.append(el('p', `${HNAME[h]}盘规则：结算源 ${d.resolution_sources.join('、') || '—'}；` +
        (r.with_rules ? (r.rules_ok === r.with_rules ? '规则文本已核对为 Chainlink BTC/USD TWAP，起始价以上（含等于）为 Up。' : '部分市场的规则文本与预期不符，请人工核对。') : '尚无规则记录。')));

      // calibration: model vs market on identical ticks
      const c = d.calibration[[s.mode, s.vol, s.model, s.sigma].join('|')];
      cal.append(el('h3', `${HNAME[h]}盘 · ${MNAME[s.model]} · ${BNAME[s.mode]} · ${VNAME[s.vol]} · σ 回看 ${s.sigma}s`));
      cal.append(el('p', `同一批 ${c.ticks} 个时点（两侧都有卖价）：模型 Brier ${c.brier ?? '—'}，市场隐含 Brier ${c.brier_market ?? '—'}。` +
        `Up 基准率：${c.base_rate_rounds ?? '—'}%（按轮次），${c.base_rate_ticks ?? '—'}%（按时点）。市场隐含概率 = (Up 卖一 + (1 − Down 卖一)) / 2。`, 'study-hint'));
      const [cw, cb] = table(['概率桶', '模型 时点', '模型 轮次', '模型均值', '模型 实际 Up', '市场 时点', '市场 轮次', '市场均值', '市场 实际 Up']);
      c.table.forEach((b, i) => {
        const k = c.market_table[i], x = cb.insertRow();
        [b.bucket, b.ticks, b.rounds, pct(b.mean_prob), pct(b.actual_up), k.ticks, k.rounds, pct(k.mean_prob), pct(k.actual_up)].forEach(v => cell(x, v));
      });
      cal.append(cw);

      // sigma lookback comparison (selected basis and sigma estimator)
      for (const model of data.models) for (const w of data.sigma_windows) {
        const k = d.calibration[[s.mode, s.vol, model, w].join('|')];
        const pnl = d.cells.find(x => x.basis === s.mode && x.vol === s.vol && x.model === model && x.sigma === w
                                       && x.threshold === 0.05 && x.strategy === 'hold' && x.bucket === '全部');
        const x = sb.insertRow();
        [HNAME[h], MNAME[model], `${w}s`, k.ticks, k.brier ?? '—', k.brier_market ?? '—',
         k.brier == null ? '—' : (k.brier - k.brier_market).toFixed(4)].forEach(v => cell(x, v));
        cell(x, money(pnl && pnl.trades ? pnl.net_pnl : null), pnl && pnl.trades ? sign(pnl.net_pnl) : '');
      }

      // edge backtests with trigger and outcome detail
      for (const th of data.thresholds) {
        edge.append(el('h3', `${HNAME[h]}盘 · 优势 > ${Math.round(th * 100)}¢ · ${MNAME[s.model]} · ${BNAME[s.mode]} · ${VNAME[s.vol]} · σ ${s.sigma}s`));
        const [w, b] = table(TRADE_HEAD);
        for (const x0 of d.cells.filter(x => match(x, s, th))) {
          const x = b.insertRow(); cell(x, x0.bucket); cell(x, SNAME[x0.strategy]); cell(x, x0.rounds); statCells(x, x0);
        }
        edge.append(w);
        const det = d.details.find(x => match(x, s, th));
        const t = det.trigger;
        edge.append(el('p', t.trades
          ? `触发 ${t.trades} 次；开盘后触发时间 P10／中位／P90 = ${t.elapsed_p10}s／${t.elapsed_median}s／${t.elapsed_p90}s；触发时卖一挂量中位 ${t.ask_size_median} 份，价差中位 $${t.spread_median}（Up 卖一 + Down 卖一 − 1），优势中位 ${money(t.edge_median)}。`
          : '该组合没有触发。', 'study-hint'));
        const [ow, ob] = table(['入场侧最终', '交易', '持有 PnL', '锁定 PnL（总价≤阈值）', '锁定 PnL（利润≥10%）', '已锁定（阈值／10%）']);
        for (const [label, name] of [['赢（入场侧结算为赢）', 'win'], ['输（入场侧结算为输）', 'lose']]) {
          const o = det.outcome[name], x = ob.insertRow();
          cell(x, label); cell(x, o.trades); cell(x, money(o.hold), sign(o.hold)); cell(x, money(o.lock), sign(o.lock));
          cell(x, money(o.lock10), sign(o.lock10)); cell(x, `${o.lock_locked}／${o.lock10_locked}`);
        }
        edge.append(ow);
      }

      // comparison with the fixed-price rule: same rounds, both models
      const rows = [['便宜侧 ≤2¢（无持续要求）', d.cheap]];
      for (const model of data.models) for (const th of data.thresholds)
        rows.push([`优势 > ${Math.round(th * 100)}¢ · ${MNAME[model]}`, d.cells.filter(x => match(x, {...s, model}, th))]);
      for (const [name, cells] of rows) for (const st of data.strategies) {
        const x0 = cells.find(x => x.bucket === '全部' && x.strategy === st);
        const x = cmp.insertRow(); cell(x, HNAME[h]); cell(x, name); cell(x, SNAME[st]); cell(x, x0.rounds); statCells(x, x0);
      }
    }
    renderLog();
    updateHeroCharts();
  }

  async function renderLog() {
    const s = sel(), th = $('log-th').value, box = $('trade-log');
    box.replaceChildren(el('p', '正在读取触发记录…', 'study-hint'));
    const params = h => new URLSearchParams({horizon: h, basis: s.mode, vol: s.vol, model: s.model, sigma: s.sigma,
                                             threshold: th, lock_threshold: $('lock').value});
    const out = [];
    for (const h of Object.keys(data.horizons)) {
      try {
        const r = await fetch(`/api/strategy/fair-value/trades?${params(h)}`, {cache: 'no-store'});
        if (!r.ok) throw new Error(`HTTP ${r.status}`);
        const trades = await r.json();
        out.push(el('h3', `${HNAME[h]}盘 · ${trades.length} 笔`));
        const [w, b] = table(['市场开始 (UTC)', '侧', '开盘后 s', '剩余 s', '卖价', '卖一挂量', '价差', '模型概率（该侧）', '优势', '结算', '持有', '锁定', '锁定10%']);
        for (const t of trades) {
          const x = b.insertRow();
          cell(x, new Date(t.period_start * 1000).toISOString().slice(5, 16).replace('T', ' ')); cell(x, t.side === 'up' ? 'Up' : 'Down');
          cell(x, t.elapsed); cell(x, t.remaining); cell(x, t.ask); cell(x, t.ask_size); cell(x, t.spread ?? '—');
          cell(x, t.model_prob); cell(x, money(t.edge)); cell(x, t.won ? '赢' : '输', t.won ? 'compare-positive' : 'compare-negative');
          cell(x, money(t.hold_pnl), sign(t.hold_pnl));
          cell(x, money(t.lock_pnl) + (t.lock_locked ? ' 🔒' : ''), sign(t.lock_pnl));
          cell(x, money(t.lock10_pnl) + (t.lock10_locked ? ' 🔒' : ''), sign(t.lock10_pnl));
        }
        out.push(w);
      } catch (error) { out.push(el('p', `读取失败：${error.message}`, 'study-hint')); }
    }
    box.replaceChildren(...out);
  }

  async function run() {
    $('fv-status').textContent = '正在计算（首次会回填 K 与结算结果，约需 20 秒）…';
    try {
      const response = await fetch(`/api/strategy/fair-value?lock_threshold=${$('lock').value}`, {cache: 'no-store'});
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      data = await response.json();
      render();
      const e = Object.values(data.horizons).reduce((n, d) => n + d.rounds.eligible, 0);
      $('fv-status').textContent = e ? '结果仅供研究，样本小时不可靠。' : '暂无合格轮次，正在积累数据。';
    } catch (error) { $('fv-status').textContent = `计算失败：${error.message}`; }
  }
  $('run-fv').addEventListener('click', run);
  ['sigma', 'basis', 'vol', 'model'].forEach(id => $(id).addEventListener('change', () => data && render()));
  $('chart-h').addEventListener('change', () => data && updateHeroCharts());
  initCharts();
  $('log-th').addEventListener('change', () => data && renderLog());
  run();
});
