(() => {
  const meta = document.querySelector('meta[name="ui-version"]');
  if (!meta) return;
  const loadedVersion = meta.content;
  let refreshing = false;
  async function check() {
    if (refreshing) return;
    try {
      const response = await fetch('/api/ui-version', {cache: 'no-store'});
      if (!response.ok) return;
      const {version} = await response.json();
      if (!version || version === loadedVersion) return;
      refreshing = true;
      const toast = document.getElementById('update-toast');
      toast.hidden = false;
      requestAnimationFrame(() => toast.classList.add('visible'));
      const countdown = document.getElementById('update-countdown');
      let seconds = 10;
      countdown.textContent = String(seconds);
      const timer = setInterval(() => {
        seconds -= 1;
        countdown.textContent = String(seconds);
        if (seconds <= 0) { clearInterval(timer); window.location.reload(); }
      }, 1000);
    } catch {
      // Keep the current page during a temporary server restart.
    }
  }
  setInterval(check, 10000);
})();
