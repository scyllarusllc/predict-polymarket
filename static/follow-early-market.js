document.addEventListener('DOMContentLoaded', async () => {
  const status = document.getElementById('follow-status');
  const body = document.getElementById('follow-results');
  const warning = document.getElementById('follow-warning');
  const recent = document.getElementById('follow-recent');
  const money = n => n == null ? '—' : `$${Number(n).toFixed(4)}`;
  try {
    const response = await fetch('/api/strategy/follow-early-market', {cache: 'no-store'});
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const data = await response.json();
    status.textContent = `登记于 ${new Date(data.registered_ms).toLocaleString()}；登记后已记录 ${data.observed_post_registration_rounds} 轮。`;
    body.replaceChildren();
    for (const [label, item] of [['市场热门侧', data.baseline], ['模型低估热门侧 >5¢', data.reverse_model]]) {
      const row = body.insertRow();
      [label, item.signals, item.trades, item.win_rate == null ? '—' : `${item.win_rate}%`,
       money(item.avg_entry_price), money(item.net_pnl),
       item.bootstrap_90_ci_net_pnl ? `${money(item.bootstrap_90_ci_net_pnl[0])} ～ ${money(item.bootstrap_90_ci_net_pnl[1])}` : '—',
       item.stopped ? '已到 200 笔，停止纳入新交易' : `进行中；待结算 ${item.pending}`]
        .forEach(value => { const cell = row.insertCell(); cell.textContent = value; });
    }
    warning.textContent = data.baseline.trades < 200 ? `仍在收集：主规则 ${data.baseline.trades}/200 笔已结算交易；尚不能判断假说是否有效。` : '已达到预登记的 200 笔停止点。';
    recent.replaceChildren();
    for (const t of data.baseline.recent) {
      const line = document.createElement('p');
      line.textContent = `${new Date(t.observed_ms).toLocaleString()} · ${t.side.toUpperCase()} · 市场 ${Math.round(t.market_probability * 100)}% · 卖一 ${Math.round(t.ask * 100)}¢ · 投入 ${money(t.cost)} · 结算盈亏 ${money(t.pnl)}`;
      recent.append(line);
    }
    if (!data.baseline.recent.length) recent.textContent = '登记后尚无符合条件的已结算交易。';
  } catch (error) {
    status.textContent = `读取失败：${error.message}`;
  }
});
