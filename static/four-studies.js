document.addEventListener('DOMContentLoaded', () => {
  const byId = id => document.getElementById(id);
  const money = n => n == null ? '—' : `$${Number(n).toFixed(4)}`;
  const paragraph = (parent, value) => {const p=document.createElement('p');p.textContent=value;parent.append(p);};
  if (byId('maker-rows')) {
    fetch('/api/strategy/two-sided-maker', {cache:'no-store'}).then(r => {if(!r.ok) throw Error(`HTTP ${r.status}`);return r.json();}).then(d => {
      byId('maker-status').textContent = `已记录 ${d.observed_rounds} 轮；开盘报价已穿价或缺失、无法视为挂单 ${d.crossed_at_placement_or_missing_open} 轮；后续卖一穿价 ${d.crossing_rounds} 轮（双侧 ${d.both_crossed}，单侧 ${d.one_crossed}）；已结算纸上盈亏合计 ${money(d.settled_paper_pnl_per_share)}。${d.warning}`;
      const body=byId('maker-rows');body.replaceChildren();
      for(const e of d.events){const tr=body.insertRow();[SiteTime.format(e.period_start * 1000),e.status,e.crossed_sides,e.winner||'待结算',money(e.pnl_per_share)].forEach(v=>{const td=tr.insertCell();td.textContent=v;});}
      if(!d.events.length){const tr=body.insertRow();const td=tr.insertCell();td.colSpan=5;td.textContent='暂未观察到穿价。';}
    }).catch(e=>{byId('maker-status').textContent=`读取失败：${e.message}`;});
  }
  if(byId('strike-run')) byId('strike-run').addEventListener('click', async () => {
    const params=new URLSearchParams({low_id:byId('strike-low-id').value,high_id:byId('strike-high-id').value,k_low:byId('strike-low-k').value,k_high:byId('strike-high-k').value});
    const out=byId('strike-results');out.replaceChildren();byId('strike-status').textContent='正在核对…';
    try {const r=await fetch(`/api/strategy/strike-ladder?${params}`);const d=await r.json();if(!r.ok)throw Error(d.detail||`HTTP ${r.status}`);
      byId('strike-status').textContent=d.mismatch.length?`规则不匹配：${d.mismatch.join('；')}`:'来源及结束时间一致；仍须人工核对具体门槛文字。';
      for(const m of [d.low,d.high]){paragraph(out,`${m.question} · ${SiteTime.source(m.end_date)} · ${m.resolution_source}`);paragraph(out,m.description||'无规则全文');}
      paragraph(out,`两腿含费用假设的卖一成本：${money(d.cost_per_set)}；可买组数：${d.fillable_sets??'—'}；最低兑付 $1 下的纸上价差：${money(d.paper_margin_per_set)}／组。`);
    }catch(e){byId('strike-status').textContent=`读取失败：${e.message}`;}
  });
  if(byId('trad-run')) byId('trad-run').addEventListener('click', () => {
    const p=Number(byId('trad-poly').value),ref=Number(byId('trad-ref').value),ask=Number(byId('trad-ask').value),fee=Number(byId('trad-fee').value),when=byId('trad-time').value;
    if(!byId('trad-event').value.trim()||!when||[p,ref,ask,fee].some(x=>!Number.isFinite(x)||x<0||x>100)||!byId('trad-poly').value||!byId('trad-ref').value||!byId('trad-ask').value){byId('trad-status').textContent='请填写事件、有效概率、卖一价及传统市场报价时间。';return;}
    const gap=ref-p,ev=ref-ask-fee;
    byId('trad-status').textContent=`${byId('trad-event').value.trim()} · 概率差 ${gap>=0?'+':''}${gap.toFixed(1)} 个百分点；若传统市场估计可直接代表同一事件，按当前卖一买入的参考期望差为 ${ev>=0?'+':''}${ev.toFixed(1)}¢／份。来源报价时间：${when.replace('T', ' ')}（${SiteTime.zone}）。这是手工情景，不是套利证明。`;
  });
  if(byId('rules-run')) byId('rules-run').addEventListener('click', async () => {
    const ids=[byId('rules-a').value.trim(),byId('rules-b').value.trim()].filter(Boolean),out=byId('rules-results');out.replaceChildren();
    if(!ids.length){byId('rules-status').textContent='请先输入市场 ID。';return;}
    byId('rules-status').textContent='正在读取官方市场规则…';
    try {const markets=await Promise.all(ids.map(async id=>{const r=await fetch(`/api/strategy/rules-arbitrage/market?market_id=${encodeURIComponent(id)}`);const d=await r.json();if(!r.ok)throw Error(d.detail||`HTTP ${r.status}`);return d;}));
      for(const m of markets){const panel=document.createElement('section');panel.className='panel';const h=document.createElement('h2');h.textContent=m.question||`市场 ${m.id}`;panel.append(h);paragraph(panel,`结束：${m.end_date ? SiteTime.source(m.end_date) : '未提供'}`);paragraph(panel,`结算来源：${m.resolution_source||'未提供'}`);const pre=document.createElement('p');pre.style.whiteSpace='pre-wrap';pre.textContent=m.description||'未提供规则全文';panel.append(pre);const a=document.createElement('a');a.href=m.url;a.target='_blank';a.rel='noopener noreferrer';a.textContent='打开 Polymarket 原市场 ↗';panel.append(a);out.append(panel);}
      byId('rules-status').textContent=markets.length===2&&markets[0].description!==markets[1].description?'两份规则文字不同，请逐条核对。':'规则已载入；请人工核对触发词、来源与时区。';
    }catch(e){byId('rules-status').textContent=`读取失败：${e.message}`;}
  });
});
