document.addEventListener('DOMContentLoaded', async () => {
  const status = document.getElementById('translation-status');
  if (!status) return;
  const detail = document.getElementById('market-translation');
  if (detail) {
    try {
      const response = await fetch(`/api/translations/market/${detail.dataset.marketId}`);
      if (!response.ok) throw new Error('Translation unavailable');
      const data = await response.json();
      if (!data.question) throw new Error('Translation unavailable');
      document.getElementById('translated-question').textContent = data.question;
      document.getElementById('original-question').hidden = false;
      const translatedDescription = document.getElementById('translated-description');
      if (translatedDescription && data.description) {
        translatedDescription.textContent = data.description;
        document.getElementById('original-description').hidden = false;
      }
      status.textContent = 'AI 简体中文翻译 · 请以英文原文及官方结算规则为准';
    } catch {
      status.textContent = '翻译暂时不可用，现显示英文原文。';
    }
    return;
  }
  const rows = [...document.querySelectorAll('[data-market-id]')];
  let translatedCount = 0;
  for (let start = 0; start < rows.length; start += 20) {
    const batch = rows.slice(start, start + 20);
    try {
      const response = await fetch('/api/translations', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({ids: batch.map(row => row.dataset.marketId), category: status.dataset.category || "hot"})
      });
      if (!response.ok) throw new Error('Translation unavailable');
      const data = await response.json();
      for (const row of batch) {
        const text = data.translations[row.dataset.marketId];
        if (!text) continue;
        row.querySelector('.question-text').textContent = text;
        row.querySelector('.question-original').hidden = false;
        translatedCount++;
      }
      status.textContent = `AI 简体中文翻译：已完成 ${translatedCount}/${rows.length} 条；英文原文保留在标题下方。`;
    } catch {
      status.textContent = `已翻译 ${translatedCount} 条；其余暂时显示英文原文。`;
      break;
    }
  }
  if (!rows.length) status.textContent = '';
});
