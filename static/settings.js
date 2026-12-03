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
      status.textContent = '已保存。重新打开策略研究页后生效。';
    } catch { status.textContent = '保存失败，请检查数值后重试。'; }
  });
});
