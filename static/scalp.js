document.addEventListener('DOMContentLoaded', () => {
  const body = document.getElementById('scalp-results');
  const status = document.getElementById('scalp-status');
  const warning = document.getElementById('scalp-warning');
  const quotes = document.getElementById('scalp-quotes');
  const showAll = document.getElementById('show-all');
  const money = value => value == null ? '—' : `$${Number(value).toFixed(3)}`;
  // Fixed comparison examples; show the complete parameter grid on request.
  const presets = [
    {entry_cap: 0.10, volatility_bucket: '0.05–0.10%', take_profit: '2¢', stop_loss: '无', time_exit: '结算', exit_method: '卖买一'},
    {entry_cap: 0.20, volatility_bucket: '0.10–0.20%', take_profit: '5¢', stop_loss: '5¢', time_exit: '结算', exit_method: '买对侧锁定'},
    {entry_cap: 0.40, volatility_bucket: '≥0.20%', take_profit: '10¢', stop_loss: '10¢', time_exit: '收盘前30秒', exit_method: '择优'}
  ];
  let latest = null;
  function render(data) {
    const selected = showAll.checked ? data.cells : presets.map(p => data.cells.find(c =>
      c.entry_cap === p.entry_cap && c.volatility_bucket === p.volatility_bucket &&
      c.take_profit === p.take_profit && c.stop_loss === p.stop_loss &&
      c.time_exit === p.time_exit && c.exit_method === p.exit_method)).filter(Boolean);
    body.replaceChildren();
    for (const cell of selected) {
      const row = body.insertRow();
      const values = [`${Math.round(cell.entry_cap * 100)}¢`, cell.volatility_bucket,
        cell.take_profit, cell.stop_loss, cell.time_exit, cell.exit_method,
        `${cell.sample_size}／${cell.signals}`, cell.trades,
        cell.win_rate == null ? '—' : `${cell.win_rate}%`,
        cell.breakeven_win_rate == null ? '—' : `${cell.breakeven_win_rate}%`,
        money(cell.avg_win), money(cell.avg_loss), cell.trades ? money(cell.net_pnl) : '—',
        cell.trades ? money(cell.max_drawdown) : '—', `${cell.partial_exits}／${cell.pending}`];
      values.forEach((value, index) => {
        const td = row.insertCell(); td.textContent = value;
        if (index === 12 && cell.trades) td.classList.add(cell.net_pnl >= 0 ? 'compare-positive' : 'compare-negative');
      });
    }
    const maxTrades = Math.max(0, ...data.cells.map(c => c.trades));
    warning.textContent = maxTrades < 30 ? `⚠ 每格最多只有 ${maxTrades} 笔已完成交易，少于 30 笔；胜率、盈亏和回撤都不稳定。` : '';
    status.textContent = `合格轮次 ${data.eligible_rounds}；已有买一记录的完整轮次 ${data.new_bid_rounds}；显示 ${selected.length}/${data.cells.length} 个组合。`;
    quotes.replaceChildren();
    const checks = selected.flatMap(c => c.quote_checks || []).slice(0, 6);
    if (!checks.length) quotes.textContent = '当前展示的组合尚无退出报价样本。';
    for (const q of checks) {
      const line = document.createElement('p');
      line.textContent = `轮次 ${new Date(q.period_start * 1000).toLocaleString()} · 卖买一净值/份 ${money(q.sell_net_per_share)}（买一 ${money(q.sell_bid)}） · 买对侧锁定净值/份 ${money(q.lock_net_per_share)}（对侧卖一 ${money(q.opposite_ask)}） · 选用 ${q.chosen} · 退出 ${q.exited_shares} 份 · 剩余结算 ${q.remaining_shares} 份`;
      quotes.append(line);
    }
  }
  async function run() {
    status.textContent = '正在回放…';
    const params = new URLSearchParams({early_seconds: document.getElementById('early').value,
      volatility_seconds: document.getElementById('vol-window').value,
      time_exit_seconds: document.getElementById('time-exit').value});
    try {
      const response = await fetch(`/api/strategy/cheap-side-early-entry/scalp?${params}`, {cache: 'no-store'});
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      latest = await response.json();
      render(latest);
    } catch (error) {
      body.replaceChildren();
      status.textContent = `回放失败：${error.message}`;
    }
  }
  document.getElementById('run-scalp').addEventListener('click', run);
  showAll.addEventListener('change', () => { if (latest) render(latest); });
  run();
});
