document.addEventListener('DOMContentLoaded', () => {
  const form = document.getElementById('settings-form');
  const status = document.getElementById('settings-status');
  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (!form.reportValidity()) return;
    const fields = new FormData(form);
    const values = Object.fromEntries([...fields].map(([key, value]) => [key, key === 'timezone' ? value : Number(value)]));
    status.textContent = '正在保存…';
    try {
      const response = await fetch('/api/settings', {method: 'PUT', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(values)});
      if (!response.ok) throw new Error('save failed');
      const saved = await response.json();
      try {
        localStorage.setItem('predict-site-timezone', saved.timezone);
        if (saved.fireworks_seconds != null) localStorage.setItem('predict-fireworks-seconds', saved.fireworks_seconds);
      } catch { /* Display settings still apply on reload. */ }
      status.textContent = '已保存。';
    } catch { status.textContent = '保存失败，请检查数值后重试。'; }
  });
});
