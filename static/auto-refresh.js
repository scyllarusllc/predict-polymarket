(() => {
  const meta = document.querySelector('meta[name="ui-version"]');
  if (!meta) return;
  const loadedVersion = meta.content;
  const toast = document.getElementById('update-toast');
  const message = document.getElementById('update-message');
  let checking = false;
  let updateReady = false;
  const protectedForm = '[data-refresh-protected]';

  document.addEventListener('input', event => {
    const form = event.target.closest(protectedForm);
    if (form) form.dataset.refreshDirty = 'true';
  });
  document.addEventListener('reset', event => {
    if (event.target.matches(protectedForm)) delete event.target.dataset.refreshDirty;
  });

  function canReload() {
    return !document.querySelector('[data-refresh-protected][data-refresh-dirty], [data-refresh-busy], dialog[open]');
  }

  function scheduleReload() {
    toast.hidden = false;
    requestAnimationFrame(() => toast.classList.add('visible'));
    let remaining = 10;
    function tick() {
      if (!canReload()) {
        message.textContent = '页面已更新，当前操作完成后会刷新';
        return;
      }
      if (remaining === 0) {
        clearInterval(timer);
        window.location.reload();
        return;
      }
      message.textContent = `页面已更新，${remaining} 秒后刷新`;
      remaining -= 1;
    }
    const timer = setInterval(tick, 1000);
    tick();
  }

  async function check() {
    if (checking || updateReady) return;
    checking = true;
    try {
      const response = await fetch('/api/ui-version', {cache: 'no-store'});
      if (!response.ok) return;
      const {version} = await response.json();
      if (!version || version === loadedVersion) return;
      updateReady = true;
      scheduleReload();
    } catch {
      // Keep the current page during a temporary server restart.
    } finally {
      checking = false;
    }
  }
  setInterval(check, 10000);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) check(); });
})();
