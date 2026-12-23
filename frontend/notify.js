/**
 * VideoNotes AI — "tell me when it's done" in the browser.
 *
 * A system notification when a video finishes or fails while a VideoNotes
 * tab is open but not in front. It is opt-in: the browser asks for
 * permission only after a click on "Notify me", and the choice is kept for
 * later videos. (For a closed tab, the processing screen offers email.)
 */
(function () {
  'use strict';

  const KEY = 'vn_notify';
  const supported = 'Notification' in window;

  async function display(title, options) {
    try {
      const n = new Notification(title, options);
      n.onclick = () => { window.focus(); location.href = options.data.url; n.close(); };
    } catch (e) {
      // Android Chrome only shows notifications through the service worker.
      const reg = await navigator.serviceWorker?.getRegistration?.();
      if (reg) await reg.showNotification(title, options);
    }
  }

  window.VNNotify = {
    supported,
    get on() { return supported && Notification.permission === 'granted' && localStorage.getItem(KEY) === '1'; },
    get blocked() { return supported && Notification.permission === 'denied'; },

    async enable() {
      if (!supported) return false;
      let permission = Notification.permission;
      if (permission === 'default') permission = await Notification.requestPermission();
      if (permission !== 'granted') return false;
      localStorage.setItem(KEY, '1');
      return true;
    },

    disable() { localStorage.removeItem(KEY); },

    /** Shown only when the page is in the background: in front, it shows the result itself. */
    show(title, body, jobId) {
      if (!this.on || !document.hidden) return;
      const url = jobId ? `/app?job=${encodeURIComponent(jobId)}` : '/history';
      display(title, { body: String(body || '').slice(0, 180), tag: `vn-${jobId || 'job'}`, data: { url } });
    },

    /** A toggle button that keeps its own label in step with the setting. */
    bindToggle(button) {
      if (!button) return;
      if (!supported) { button.classList.add('hidden'); return; }
      const paint = () => {
        const on = this.on;
        button.setAttribute('aria-pressed', String(on));
        button.disabled = this.blocked;
        button.textContent = this.blocked ? '🔕 Notifications blocked' : on ? '🔔 Notifying you' : '🔔 Notify me';
        button.title = this.blocked ? 'Allow notifications for this site in your browser settings.'
          : on ? 'A notification appears when a video finishes while this tab is in the background. Click to stop.'
            : 'Get a notification when a video finishes while this tab is in the background.';
      };
      button.addEventListener('click', async () => {
        if (this.on) this.disable(); else await this.enable();
        paint();
      });
      paint();
    },
  };
})();
