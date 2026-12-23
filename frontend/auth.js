/**
 * VideoNotes AI — accounts in the browser.
 *
 * Load this before app.js. The session lives in an HttpOnly cookie that the
 * server sets, so this file never sees or stores the token: it only asks
 * /api/auth/me who is signed in, shows the sign-in screen when nobody is,
 * and reopens it whenever any API call answers 401 (an expired session).
 */
(function () {
  'use strict';

  const realFetch = window.fetch.bind(window);
  const isSharePage = location.pathname.startsWith('/share/');

  const VNAuth = {
    user: null,
    authDisabled: false,
    isSharePage,
    shareToken: isSharePage ? decodeURIComponent(location.pathname.split('/')[2] || '') : null,
  };
  window.VNAuth = VNAuth;

  // Any API call that comes back 401 means the session ended: ask to sign in.
  // Auth routes are skipped; they report their own errors in the form.
  window.fetch = async function (input, init) {
    const res = await realFetch(input, init);
    if (res.status === 401 && !isSharePage) {
      const url = typeof input === 'string' ? input : (input && input.url) || '';
      const path = url.startsWith('http') ? new URL(url).pathname : url;
      if (path.startsWith('/api/') && !path.startsWith('/api/auth/')) showLogin('Your session ended. Please sign in again.');
    }
    return res;
  };

  function el(tag, attrs, children) {
    const node = document.createElement(tag);
    Object.entries(attrs || {}).forEach(([k, v]) => {
      if (k === 'text') node.textContent = v;
      else if (k === 'on') Object.entries(v).forEach(([evt, fn]) => node.addEventListener(evt, fn));
      else node.setAttribute(k, v);
    });
    (children || []).forEach((c) => node.appendChild(c));
    return node;
  }

  async function errorText(res) {
    try {
      const data = await res.json();
      if (typeof data.detail === 'string') return data.detail;
      if (Array.isArray(data.detail)) return 'Please fill in every field.';
    } catch (e) { /* not JSON */ }
    return `Something went wrong (${res.status})`;
  }

  // ─── Sign-in screen ──────────────────────────────────────
  let overlay = null;
  let mode = 'login';

  function buildLogin() {
    overlay = el('div', { class: 'auth-overlay hidden', id: 'auth-overlay', role: 'dialog', 'aria-modal': 'true', 'aria-labelledby': 'auth-title' });
    overlay.innerHTML = `
      <form class="auth-card glass-card" id="auth-form" novalidate>
        <div class="auth-logo" aria-hidden="true">🎬</div>
        <h2 class="auth-title" id="auth-title">Sign in to VideoNotes AI</h2>
        <p class="auth-sub" id="auth-sub">Your notes, decks and history are private to your account.</p>
        <p class="auth-notice hidden" id="auth-notice"></p>
        <label class="auth-label" for="auth-username">Username</label>
        <input class="auth-input" id="auth-username" name="username" autocomplete="username" required minlength="3" maxlength="32">
        <label class="auth-label" for="auth-password">Password</label>
        <input class="auth-input" id="auth-password" name="password" type="password" autocomplete="current-password" required minlength="8">
        <p class="auth-hint hidden" id="auth-pw-hint">At least 8 characters.</p>
        <p class="auth-error hidden" id="auth-error" role="alert"></p>
        <button class="process-btn auth-submit" id="auth-submit" type="submit">Sign in</button>
        <p class="auth-switch"><span id="auth-switch-text">New here?</span>
          <button type="button" class="auth-link" id="auth-switch">Create an account</button></p>
      </form>`;
    document.body.appendChild(overlay);
    overlay.querySelector('#auth-form').addEventListener('submit', submit);
    overlay.querySelector('#auth-switch').addEventListener('click', () => setMode(mode === 'login' ? 'register' : 'login'));
  }

  function setMode(next) {
    mode = next;
    const reg = mode === 'register';
    overlay.querySelector('#auth-title').textContent = reg ? 'Create your account' : 'Sign in to VideoNotes AI';
    overlay.querySelector('#auth-submit').textContent = reg ? 'Create account' : 'Sign in';
    overlay.querySelector('#auth-switch-text').textContent = reg ? 'Already have an account?' : 'New here?';
    overlay.querySelector('#auth-switch').textContent = reg ? 'Sign in' : 'Create an account';
    overlay.querySelector('#auth-password').setAttribute('autocomplete', reg ? 'new-password' : 'current-password');
    overlay.querySelector('#auth-pw-hint').classList.toggle('hidden', !reg);
    setError('');
  }

  function setError(msg) {
    const box = overlay.querySelector('#auth-error');
    box.textContent = msg;
    box.classList.toggle('hidden', !msg);
  }

  async function submit(e) {
    e.preventDefault();
    const btn = overlay.querySelector('#auth-submit');
    const fd = new FormData();
    fd.append('username', overlay.querySelector('#auth-username').value.trim());
    fd.append('password', overlay.querySelector('#auth-password').value);
    btn.disabled = true;
    setError('');
    try {
      const res = await realFetch(`/api/auth/${mode}`, { method: 'POST', body: fd });
      if (!res.ok) { setError(await errorText(res)); return; }
      // Start clean so every panel loads as the new user.
      location.reload();
    } catch (err) {
      setError('Could not reach the server. Is it running?');
    } finally {
      btn.disabled = false;
    }
  }

  function showLogin(notice) {
    if (!overlay) buildLogin();
    const n = overlay.querySelector('#auth-notice');
    n.textContent = notice || '';
    n.classList.toggle('hidden', !notice);
    overlay.classList.remove('hidden');
    document.body.classList.add('auth-locked');
    setTimeout(() => overlay.querySelector('#auth-username').focus(), 50);
  }
  VNAuth.showLogin = showLogin;

  // ─── Account menu ────────────────────────────────────────
  function renderAccount() {
    const actions = document.querySelector('.nav-actions');
    if (!actions || document.getElementById('account-btn')) return;
    const wrap = el('div', { class: 'account-wrap' });
    const btn = el('button', { class: 'account-btn', id: 'account-btn', type: 'button', 'aria-haspopup': 'menu', 'aria-expanded': 'false', title: 'Account' });
    btn.appendChild(el('span', { class: 'account-avatar', 'aria-hidden': 'true', text: (VNAuth.user.username[0] || '?').toUpperCase() }));
    btn.appendChild(el('span', { class: 'account-name', text: VNAuth.user.username }));

    const menu = el('div', { class: 'account-menu hidden', role: 'menu', id: 'account-menu' }, [
      el('div', { class: 'account-menu-head' }, [
        el('strong', { text: VNAuth.user.username }),
        el('span', { class: 'account-role', text: VNAuth.user.role === 'admin' ? 'Admin' : 'Member' }),
      ]),
      el('button', { class: 'account-item', role: 'menuitem', type: 'button', text: 'Extension & API keys', on: { click: openKeys } }),
      el('button', { class: 'account-item', role: 'menuitem', type: 'button', text: 'Privacy & data', on: { click: () => window.VNPrivacy?.open() } }),
      el('button', { class: 'account-item', role: 'menuitem', type: 'button', text: 'Sign out', on: { click: logout } }),
      el('button', { class: 'account-item', role: 'menuitem', type: 'button', text: 'Sign out everywhere', on: { click: logoutEverywhere } }),
    ]);

    btn.addEventListener('click', (e) => {
      e.stopPropagation();
      const open = menu.classList.toggle('hidden') === false;
      btn.setAttribute('aria-expanded', String(open));
    });
    document.addEventListener('click', () => { menu.classList.add('hidden'); btn.setAttribute('aria-expanded', 'false'); });
    menu.addEventListener('click', (e) => e.stopPropagation());

    wrap.appendChild(btn);
    wrap.appendChild(menu);
    actions.appendChild(wrap);
  }

  async function logout() {
    await realFetch('/api/auth/logout', { method: 'POST' });
    location.href = '/app';
  }

  // Ends every browser session of the account (a lost laptop, a shared PC).
  // API keys are separate: they are revoked in "Extension & API keys".
  async function logoutEverywhere() {
    document.getElementById('account-menu')?.classList.add('hidden');
    if (!confirm('Sign out on every device and browser, this one included? API keys keep working.')) return;
    const res = await realFetch('/api/auth/logout-all', { method: 'POST' });
    if (!res.ok && res.status !== 401) { alert('Could not sign out everywhere. Try again.'); return; }
    location.href = '/app';
  }

  // ─── API keys (browser extension) ────────────────────────
  let keysModal = null;

  function buildKeysModal() {
    keysModal = el('div', { class: 'modal-overlay hidden', id: 'keys-modal' });
    keysModal.innerHTML = `
      <div class="modal-card glass-card">
        <div class="modal-header">
          <h3>Extension &amp; API keys</h3>
          <button class="modal-close" type="button" data-close aria-label="Close">✕</button>
        </div>
        <p class="auth-sub" style="text-align:left">Paste a key into the browser extension's settings so it can send videos to your account. Each key is shown once.</p>
        <div class="keys-new hidden" id="keys-new">
          <p class="auth-label">Your new key — copy it now</p>
          <div class="share-link-row">
            <input class="auth-input keys-value" id="keys-value" readonly>
            <button class="export-btn" type="button" id="keys-copy">Copy</button>
          </div>
        </div>
        <ul class="keys-list" id="keys-list"></ul>
        <button class="process-btn auth-submit" type="button" id="keys-create">Create a key</button>
      </div>`;
    document.body.appendChild(keysModal);
    keysModal.querySelector('[data-close]').addEventListener('click', () => keysModal.classList.add('hidden'));
    keysModal.addEventListener('click', (e) => { if (e.target === keysModal) keysModal.classList.add('hidden'); });
    keysModal.querySelector('#keys-create').addEventListener('click', createKey);
    keysModal.querySelector('#keys-copy').addEventListener('click', async () => {
      const input = keysModal.querySelector('#keys-value');
      try { await navigator.clipboard.writeText(input.value); } catch (e) { input.select(); document.execCommand('copy'); }
      keysModal.querySelector('#keys-copy').textContent = 'Copied';
    });
  }

  async function openKeys() {
    document.getElementById('account-menu')?.classList.add('hidden');
    if (!keysModal) buildKeysModal();
    keysModal.querySelector('#keys-new').classList.add('hidden');
    keysModal.classList.remove('hidden');
    await loadKeys();
  }

  async function loadKeys() {
    const list = keysModal.querySelector('#keys-list');
    list.textContent = '';
    const res = await realFetch('/api/auth/api-keys');
    if (!res.ok) { list.appendChild(el('li', { class: 'keys-empty', text: 'Could not load keys.' })); return; }
    const { keys } = await res.json();
    if (!keys.length) { list.appendChild(el('li', { class: 'keys-empty', text: 'No keys yet.' })); return; }
    keys.forEach((k) => {
      const used = k.last_used ? `last used ${new Date(k.last_used * 1000).toLocaleDateString()}` : 'never used';
      list.appendChild(el('li', { class: 'keys-row' }, [
        el('div', {}, [
          el('div', { class: 'keys-name', text: k.name }),
          el('div', { class: 'keys-meta', text: `Created ${new Date(k.created_at * 1000).toLocaleDateString()} · ${used}` }),
        ]),
        el('button', { class: 'auth-link keys-revoke', type: 'button', text: 'Revoke', on: { click: () => revokeKey(k.id, k.name) } }),
      ]));
    });
  }

  async function createKey() {
    const fd = new FormData();
    fd.append('name', 'Browser extension');
    const res = await realFetch('/api/auth/api-keys', { method: 'POST', body: fd });
    if (!res.ok) return;
    const key = await res.json();
    keysModal.querySelector('#keys-value').value = key.key;
    keysModal.querySelector('#keys-copy').textContent = 'Copy';
    keysModal.querySelector('#keys-new').classList.remove('hidden');
    await loadKeys();
  }

  async function revokeKey(id, name) {
    if (!confirm(`Revoke "${name}"? Anything using it will stop working.`)) return;
    await realFetch(`/api/auth/api-keys/${id}`, { method: 'DELETE' });
    await loadKeys();
  }

  // ─── Boot ────────────────────────────────────────────────
  // Other scripts await this before their first API call.
  VNAuth.ready = (async () => {
    if (isSharePage) return null;
    try {
      const res = await realFetch('/api/auth/me');
      if (res.status === 401) {
        if (document.readyState === 'loading') await new Promise((r) => document.addEventListener('DOMContentLoaded', r, { once: true }));
        showLogin();
        return new Promise(() => {}); // never resolves: the page reloads after sign-in
      }
      const data = await res.json();
      VNAuth.authDisabled = !!data.auth_disabled;
      VNAuth.user = data.user;
      if (!VNAuth.authDisabled) {
        if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', renderAccount, { once: true });
        else renderAccount();
      }
      return VNAuth.user;
    } catch (err) {
      return null; // server unreachable: let the page show its own errors
    }
  })();
})();
