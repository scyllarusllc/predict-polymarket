document.addEventListener('DOMContentLoaded', async () => {
  const status = document.getElementById('sandwich-status');
  const daily = document.getElementById('sandwich-daily');
  const pairs = document.getElementById('sandwich-pairs');
  const flags = document.getElementById('sandwich-flags');
  const fmt = (n, digits = 2) => Number(n).toFixed(digits);
  const add = (body, values) => {const row = body.insertRow(); values.forEach(v => {const c = row.insertCell();c.textContent = v;});};
  try {
    const response = await fetch('/api/strategy/sandwich-arbitrage', {cache: 'no-store'});
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const data = await response.json();
    status.textContent = `候选 ${data.checked_pairs} 对；规则核验通过 ${data.verified_pairs} 对；标记 ${data.flags.length} 对。小时盘从新增采样后开始积累。`;
    daily.replaceChildren();
    for (const d of data.daily) add(daily, [d.date,d.riskless_ticks,d.positive_ev_ticks,d.opportunities,d.duration_seconds,fmt(d.best_fillable_sets,1),`$${fmt(d.best_net_profit,3)}`]);
    if (!data.daily.length) add(daily,['尚无符合条件的机会','—','—','—','—','—','—']);
    pairs.replaceChildren();
    for (const p of data.pairs) {
      const best = p.episodes.reduce((a,e) => !a || e.best.net_profit_fillable > a.net_profit_fillable ? e.best : a,null);
      add(pairs,[p.pair,new Date(p.end*1000).toLocaleString(),`$${fmt(p.k_low)} / $${fmt(p.k_high)}`,p.samples,
        `${p.riskless_ticks} / ${p.positive_ev_ticks}`,p.episodes.length,
        p.episodes.length ? Math.max(...p.episodes.map(e=>e.duration_seconds))+' s' : '—',
        best ? `$${fmt(best.cost_per_set,3)} / ${fmt(best.fillable_sets,1)} / $${fmt(best.net_profit_fillable,3)}` : '—']);
    }
    if (!data.pairs.length) add(pairs,['尚无已核验的对齐盘','—','—','—','—','—','—','—']);
    flags.replaceChildren();
    for (const f of data.flags) {
      const p=document.createElement('p');
      const q=f.raw_best;
      const legs=q ? ` · 原始最低成本 $${fmt(q.cost_per_set,5)}（${f.suspect?'SUSPECT，已排除':'已排除'}）：低K ${q.low_leg.market_id} 买${q.low_leg.side} 卖一 $${fmt(q.low_leg.ask,3)} / 观察 ${new Date(q.low_leg.observed_ms).toLocaleString()} / 盘口 ${new Date(q.low_leg.book_ms).toLocaleString()}；高K ${q.high_leg.market_id} 买${q.high_leg.side} 卖一 $${fmt(q.high_leg.ask,3)} / 观察 ${new Date(q.high_leg.observed_ms).toLocaleString()} / 盘口 ${new Date(q.high_leg.book_ms).toLocaleString()}` : '';
      p.textContent=`${f.pair} · ${new Date(f.end*1000).toLocaleString()} · ${f.reason} · ${f.short_slug||''} K=${f.short_k??'—'}；${f.long_slug||''} K=${f.long_k??'—'} · 同来源 ${f.same_source?'是':'否'} / 同结束 ${f.same_end?'是':'否'} / 同规则文字 ${f.same_rule_text?'是':'否'}${legs}`;
      flags.append(p);
    }
    if (!data.flags.length) flags.textContent='目前没有规则不符的候选对。';
  } catch(error) {status.textContent=`扫描失败：${error.message}`;}
});
