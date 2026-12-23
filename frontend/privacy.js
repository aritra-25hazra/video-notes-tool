/**
 * VideoNotes AI — Privacy & data: see what is stored, delete all of it, and
 * optionally the account.
 *
 * Opened from the account menu (auth.js) or the History page's footer button
 * (#privacy-open, which also covers single-user mode where there is no menu).
 * Deleting asks for the account password, or for "DELETE" typed out when
 * accounts are off.
 */
(function () {
  'use strict';

  const STAT_LABELS = [
    ['videos', 'videos'], ['processing', 'still processing'], ['tasks', 'tasks'],
    ['pinned_notes', 'pinned notes'], ['exams', 'finished exams'], ['study_cards', 'study cards'],
    ['share_links', 'share links'],
  ];
  // Browser copies tied to videos: unsaved note drafts and exams in progress.
  const LOCAL_PREFIXES = ['vn_notes_draft_', 'vn_exam_', 'vn_notion'];

  let modal = null;
  let lastFocus = null;
  let leaveTo = null; // after deleting, closing reloads: the page shows data that is gone

  // ─── Helpers ─────────────────────────────────────────────
  function node(tag, attrs, children) {
    const n = document.createElement(tag);
    Object.entries(attrs || {}).forEach(([k, v]) => {
      if (v == null || v === false) return;
      if (k === 'text') n.textContent = v;
      else if (k === 'on') Object.entries(v).forEach(([evt, fn]) => n.addEventListener(evt, fn));
      else n.setAttribute(k, v === true ? '' : v);
    });
    (children || []).forEach((c) => c && n.appendChild(typeof c === 'string' ? document.createTextNode(c) : c));
    return n;
  }

  const plural = (n, word) => `${n} ${n === 1 ? word.replace(/s$/, '') : word}`;

  async function detail(res) {
    try {
      const d = await res.json();
      if (typeof d.detail === 'string') return d.detail;
    } catch (e) { /* not JSON */ }
    return `Request failed (${res.status})`;
  }

  function working(text) {
    return node('div', { class: 'pv-working', role: 'status' }, [node('span', { class: 'pv-spinner' }), node('span', { text })]);
  }

  const body = () => modal.querySelector('#privacy-body');

  // ─── Modal ───────────────────────────────────────────────
  function build() {
    modal = node('div', { class: 'modal-overlay hidden', id: 'privacy-modal', role: 'dialog', 'aria-modal': 'true', 'aria-labelledby': 'privacy-title' }, [
      node('div', { class: 'modal-card glass-card pv-card' }, [
        node('div', { class: 'modal-header' }, [
          node('h3', { id: 'privacy-title', text: '🔒 Privacy & data' }),
          node('button', { class: 'modal-close', type: 'button', 'aria-label': 'Close', text: '✕', on: { click: () => close() } }),
        ]),
        node('div', { id: 'privacy-body' }),
      ]),
    ]);
    modal.addEventListener('click', (e) => { if (e.target === modal) close(); });
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && modal && !modal.classList.contains('hidden')) close();
    });
    document.body.appendChild(modal);
  }

  function close() {
    if (!modal || modal.dataset.locked) return; // mid-delete
    if (leaveTo) { location.href = leaveTo; return; }
    modal.classList.add('hidden');
    if (lastFocus && document.contains(lastFocus)) lastFocus.focus();
  }

  async function open() {
    document.getElementById('account-menu')?.classList.add('hidden');
    if (!modal) build();
    lastFocus = document.activeElement;
    body().replaceChildren(working('Looking up what is stored…'));
    modal.classList.remove('hidden');
    try {
      const res = await fetch('/api/account/data');
      if (!res.ok) throw new Error(await detail(res));
      render(await res.json());
    } catch (err) {
      body().replaceChildren(node('div', { class: 'pv-body' }, [node('div', { class: 'pv-alert', role: 'alert', text: err.message })]));
    }
  }

  function render(data) {
    const c = data.counts || {};
    const account = data.account; // null in single-user mode
    const stats = STAT_LABELS
      .filter(([key]) => key !== 'processing' || c.processing)
      .map(([key, label]) => node('li', { class: c[key] ? '' : 'zero' }, [node('strong', { text: String(c[key] || 0) }), node('span', { text: label })]));
    const extras = [];
    if (data.notion_connected) extras.push('your Notion connection');
    if (account && account.api_keys) extras.push(plural(account.api_keys, 'API keys') + ' (deleted only with the account)');

    // ─── Confirmation controls ───
    const errorBox = node('div', { class: 'pv-alert hidden', role: 'alert' });
    const withAccount = node('input', { type: 'checkbox', id: 'privacy-account', disabled: account && !account.can_delete });
    const confirmInput = account
      ? node('input', { id: 'privacy-confirm', type: 'password', autocomplete: 'current-password' })
      : node('input', { id: 'privacy-confirm', type: 'text', autocomplete: 'off', spellcheck: 'false', placeholder: 'DELETE' });
    const go = node('button', { class: 'pv-delete', type: 'submit', disabled: true, text: 'Delete all my data' });

    const ready = () => (account ? confirmInput.value.length > 0 : confirmInput.value.trim() === 'DELETE');
    const sync = () => {
      go.disabled = !ready();
      go.textContent = withAccount.checked ? 'Delete my data and account' : 'Delete all my data';
    };
    confirmInput.addEventListener('input', sync);
    withAccount.addEventListener('change', sync);

    const form = node('form', { class: 'pv-danger', novalidate: true, on: { submit: async (e) => {
      e.preventDefault();
      if (!ready()) return;
      errorBox.classList.add('hidden');
      go.disabled = true; go.textContent = 'Deleting…';
      modal.dataset.locked = '1';
      try {
        const res = await fetch('/api/account/erase', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(account
            ? { password: confirmInput.value, delete_account: withAccount.checked }
            : { confirm: confirmInput.value.trim() }),
        });
        if (!res.ok) throw new Error(await detail(res));
        finished(await res.json());
      } catch (err) {
        delete modal.dataset.locked;
        errorBox.textContent = err.message;
        errorBox.classList.remove('hidden');
        confirmInput.select();
        confirmInput.focus();
        sync();
      }
    } } }, [
      node('h4', { text: 'Delete all my data' }),
      node('p', { class: 'pv-muted', text: 'Removes everything above from this server: videos and their notes, transcripts, uploaded files, audio recaps, highlight reels and chat search data, plus tasks, pinned notes, exam history, study cards and share links (they stop working). Notion is disconnected and open live recordings are closed. This can\'t be undone.' }),
      node('p', { class: 'pv-small', text: 'Copies you already exported (PDF, Markdown, Notion pages, Google Docs, calendar files) are not touched.' }),
      account ? node('label', { class: 'pv-check' + (account.can_delete ? '' : ' disabled'), for: 'privacy-account' }, [
        withAccount,
        node('span', {}, [
          'Also delete my account',
          node('small', { class: 'pv-small', text: account.can_delete
            ? `Removes the sign-in “${account.username}” and its API keys, and signs you out everywhere.`
            : account.reason }),
        ]),
      ]) : null,
      node('div', { class: 'pv-field' }, [
        node('label', { for: 'privacy-confirm', text: account ? 'Your password, to confirm' : 'Type DELETE to confirm' }),
        confirmInput,
      ]),
      errorBox,
      go,
    ]);

    body().replaceChildren(node('div', { class: 'pv-body' }, [
      node('p', { class: 'pv-muted', text: account
        ? `Stored on this server for ${account.username}:`
        : 'Stored on this server. Accounts are off (single-user mode), so this is everything on it:' }),
      node('ul', { class: 'pv-stats' }, stats),
      extras.length ? node('p', { class: 'pv-small', text: 'Also: ' + extras.join(' and ') + '.' }) : null,
      form,
    ]));
    confirmInput.focus({ preventScroll: true }); // the summary stays in view on small screens
  }

  function clearBrowserCopies() {
    Object.keys(localStorage)
      .filter((k) => LOCAL_PREFIXES.some((p) => k.startsWith(p)))
      .forEach((k) => localStorage.removeItem(k));
  }

  function finished(result) {
    clearBrowserCopies();
    const n = (result.deleted && result.deleted.videos) || 0;
    const gone = result.account_deleted;
    leaveTo = gone ? '/app' : (location.pathname.startsWith('/history') ? '/history' : '/app');
    const done = node('button', { class: 'process-btn', type: 'button', text: gone ? 'Close' : 'Done', on: { click: () => close() } });
    body().replaceChildren(node('div', { class: 'pv-body' }, [
      node('div', { class: 'pv-done', role: 'status' }, [
        node('strong', { text: gone ? 'Your account and all its data are deleted.' : 'All your data is deleted.' }),
        node('div', { class: 'pv-small', text: `${plural(n, 'videos')} and everything made from them${gone ? '. You are signed out.' : '. Your account is still here.'}` }),
      ]),
      done,
    ]));
    delete modal.dataset.locked;
    done.focus();
  }

  // ─── History page entry point ────────────────────────────
  function init() {
    document.getElementById('privacy-open')?.addEventListener('click', open);
  }

  window.VNPrivacy = { open };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init, { once: true });
  else init();
})();
