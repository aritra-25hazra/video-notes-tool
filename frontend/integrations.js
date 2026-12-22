/**
 * VideoNotes AI — export to Notion and to Google Docs (app page).
 *
 * Notion: the user connects once with an internal integration secret and a
 * page or database link. The server checks both with Notion, keeps the secret
 * encrypted and does the export, so the secret never comes back to the browser.
 *
 * Google Docs: shown only when the server has GOOGLE_CLIENT_ID. The browser
 * signs in with Google (drive.file scope: only files this app creates), takes
 * the HTML document the server builds and uploads it to Drive as a Google Doc.
 * The Google token stays in this page's memory and never reaches our server.
 *
 * Borrows app.js globals when present: state, toast, openModal, closeModal.
 */
(function () {
  'use strict';

  const GIS_SRC = 'https://accounts.google.com/gsi/client';
  const DRIVE_SCOPE = 'https://www.googleapis.com/auth/drive.file';
  const DRIVE_UPLOAD = 'https://www.googleapis.com/upload/drive/v3/files?uploadType=multipart&fields=id,name,webViewLink';
  const NOTION_SETUP = 'https://www.notion.so/profile/integrations';

  let status = null;           // GET /api/integrations
  let editing = false;         // Notion: showing the form while connected
  let exported = {};           // job id -> Notion page URL, this session only
  let gisLoading = null;       // Promise for the Google script
  let googleToken = null;      // { value, expires } in memory only
  let docsBusy = false;

  // ─── Small helpers ───────────────────────────────────────
  const q = (sel, root) => (root || document).querySelector(sel);
  const jobId = () => (typeof state !== 'undefined' && state ? state.jobId : null);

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

  const notify = (msg, type) => { if (typeof window.toast === 'function') window.toast(msg, type); };
  const show = (id) => (typeof window.openModal === 'function' ? window.openModal(id) : q(`#${id}`)?.classList.remove('hidden'));
  const hide = (id) => (typeof window.closeModal === 'function' ? window.closeModal(id) : q(`#${id}`)?.classList.add('hidden'));
  const isOpen = (id) => q(`#${id}`) && !q(`#${id}`).classList.contains('hidden');

  function external(href, text) {
    return node('a', { href, target: '_blank', rel: 'noopener noreferrer', text });
  }

  // Only plain https links from the server or Google become hrefs.
  function httpsUrl(value) {
    try {
      const u = new URL(String(value || ''));
      return u.protocol === 'https:' ? u.href : null;
    } catch (e) { return null; }
  }

  async function detail(res) {
    try {
      const d = await res.json();
      if (typeof d.detail === 'string') return d.detail;
      if (Array.isArray(d.detail)) return d.detail[0]?.msg || 'Invalid input';
    } catch (e) { /* not JSON */ }
    return `Request failed (${res.status})`;
  }

  function api(path, method, body) {
    const opts = { method: method || 'GET' };
    if (body !== undefined) {
      opts.headers = { 'Content-Type': 'application/json' };
      opts.body = JSON.stringify(body);
    }
    return fetch(path, opts);
  }

  async function loadStatus() {
    const res = await api('/api/integrations');
    if (!res.ok) throw new Error(await detail(res));
    status = await res.json();
    return status;
  }

  function working(text) {
    return node('div', { class: 'int-working', role: 'status' }, [node('span', { class: 'int-spinner' }), node('span', { text })]);
  }

  // ─── Notion ──────────────────────────────────────────────
  const notionBody = () => q('#notion-body');

  async function openNotion() {
    if (!jobId()) { notify('Process a video first', 'error'); return; }
    editing = false;
    const body = notionBody();
    body.replaceChildren(working('Checking your Notion connection…'));
    show('notion-modal');
    try {
      await loadStatus();
      renderNotion();
    } catch (err) {
      body.replaceChildren(node('div', { class: 'int-body' }, [node('div', { class: 'int-alert', role: 'alert', text: err.message })]));
    }
  }

  function renderNotion() {
    const n = status?.notion || { connected: false };
    const view = n.connected && n.usable && !editing ? connectedView(n) : connectForm(n);
    notionBody().replaceChildren(view);
    const first = q('input, .process-btn', view);
    if (first) first.focus();
  }

  function connectForm(n) {
    const keepSecret = n.connected && n.usable; // changing only the page
    const errorBox = node('div', { class: 'int-alert hidden', role: 'alert' });
    const token = node('input', {
      id: 'notion-token', type: 'password', autocomplete: 'off', spellcheck: 'false',
      placeholder: keepSecret ? 'Leave blank to keep the saved secret' : 'ntn_…',
    });
    const parent = node('input', {
      id: 'notion-parent', type: 'url', autocomplete: 'off', spellcheck: 'false',
      placeholder: 'https://www.notion.so/My-notes-…', value: n.connected ? (n.parent?.url || '') : '',
    });
    const submit = node('button', { class: 'process-btn grow', type: 'submit', text: n.connected ? 'Save' : 'Connect Notion' });

    const form = node('form', { class: 'int-body', novalidate: true, on: { submit: async (e) => {
      e.preventDefault();
      errorBox.classList.add('hidden');
      if (!keepSecret && !token.value.trim()) { fail('Paste your integration secret.', token); return; }
      if (!parent.value.trim()) { fail('Paste the link of a Notion page or database.', parent); return; }
      submit.disabled = true; submit.textContent = 'Checking with Notion…';
      try {
        const res = await api('/api/integrations/notion', 'PUT', { token: token.value.trim() || null, parent: parent.value.trim() });
        if (!res.ok) throw new Error(await detail(res));
        status = { ...(status || {}), notion: await res.json() };
        token.value = '';
        editing = false;
        notify('Notion connected', 'success');
        renderNotion();
      } catch (err) {
        fail(err.message);
        submit.disabled = false; submit.textContent = n.connected ? 'Save' : 'Connect Notion';
      }
    } } }, [
      n.connected && !n.usable
        ? node('div', { class: 'int-alert warn', role: 'alert', text: 'The saved Notion secret can no longer be read because the server key changed. Paste it again to keep exporting.' })
        : null,
      keepSecret ? null : node('ol', { class: 'int-steps' }, [
        node('li', {}, ['Create an internal integration at ', external(NOTION_SETUP, 'notion.so/profile/integrations'), ' and copy its ', node('strong', { text: 'Internal Integration Secret' }), '.']),
        node('li', {}, ['Open the Notion page or database for your notes, click ', node('strong', { text: '••• → Connections' }), ' and add the integration.']),
        node('li', {}, ['Copy that page\'s link (', node('strong', { text: 'Share → Copy link' }), ') and paste it below.']),
      ]),
      node('div', { class: 'int-field' }, [node('label', { for: 'notion-token', text: 'Integration secret' }), token]),
      node('div', { class: 'int-field' }, [node('label', { for: 'notion-parent', text: 'Page or database link' }), parent]),
      errorBox,
      node('div', { class: 'int-actions' }, [
        submit,
        editing ? node('button', { class: 'toolbar-btn', type: 'button', text: 'Cancel', on: { click: () => { editing = false; renderNotion(); } } }) : null,
      ]),
      node('p', { class: 'int-small', text: 'The secret is stored encrypted on the VideoNotes server and is never sent back to your browser. Disconnect any time.' }),
    ]);

    function fail(msg, field) {
      errorBox.textContent = msg;
      errorBox.classList.remove('hidden');
      if (field) field.focus();
    }
    return form;
  }

  function connectedView(n) {
    const job = jobId();
    const p = n.parent || {};
    const parentUrl = httpsUrl(p.url);
    const done = node('div', { class: 'hidden' });
    const errorBox = node('div', { class: 'int-alert hidden', role: 'alert' });
    const go = node('button', { class: 'process-btn grow', type: 'button', text: exported[job] ? '📤 Export again' : '📤 Export these notes', on: { click: exportNow } });

    function showDone(url) {
      const href = httpsUrl(url);
      done.className = 'int-done';
      done.replaceChildren(node('span', { text: '✓ Exported to Notion' }), href ? external(href, 'Open in Notion ↗') : null);
    }
    if (exported[job]) showDone(exported[job]);

    async function exportNow() {
      errorBox.classList.add('hidden');
      go.disabled = true; go.textContent = 'Exporting…';
      try {
        const res = await api(`/api/notion/export/${encodeURIComponent(job)}`, 'POST');
        if (!res.ok) throw new Error(await detail(res));
        const { url } = await res.json();
        exported[job] = url;
        showDone(url);
        notify('Exported to Notion ✨', 'success');
        go.textContent = '📤 Export again';
        q('a', done)?.focus();
      } catch (err) {
        errorBox.textContent = err.message;
        errorBox.classList.remove('hidden');
        go.textContent = exported[job] ? '📤 Export again' : '📤 Export these notes';
      } finally {
        go.disabled = false;
      }
    }

    async function disconnect() {
      if (!confirm('Disconnect Notion? The saved secret is deleted from VideoNotes. Pages you already exported stay in Notion.')) return;
      const res = await api('/api/integrations/notion', 'DELETE');
      if (!res.ok) { notify(await detail(res), 'error'); return; }
      status = { ...(status || {}), notion: { connected: false } };
      exported = {};
      notify('Notion disconnected', 'info');
      renderNotion();
    }

    return node('div', { class: 'int-body' }, [
      node('dl', { class: 'int-status' }, [
        node('dt', { text: 'Workspace' }),
        node('dd', {}, [n.workspace || 'Notion', n.bot ? node('span', { class: 'int-small', text: `as ${n.bot}` }) : null]),
        node('dt', { text: 'New pages go to' }),
        node('dd', {}, [
          parentUrl ? external(parentUrl, p.title || 'Untitled') : (p.title || 'Untitled'),
          node('span', { class: 'int-small', text: p.type === 'database' ? 'database' : 'page' }),
        ]),
      ]),
      node('p', { class: 'int-muted', text: 'Creates a new page with the notes, key moments, tasks and your pinned notes.' }),
      errorBox,
      done,
      node('div', { class: 'int-actions' }, [go]),
      node('div', { class: 'int-actions' }, [
        node('button', { class: 'toolbar-btn', type: 'button', text: 'Change page', on: { click: () => { editing = true; renderNotion(); } } }),
        node('button', { class: 'toolbar-btn', type: 'button', text: 'Disconnect', on: { click: disconnect } }),
      ]),
    ]);
  }

  // ─── Google Docs ─────────────────────────────────────────
  const docsBody = () => q('#gdocs-body');
  const gis = () => window.google?.accounts?.oauth2;

  function loadGis() {
    if (gis()) return Promise.resolve();
    if (!gisLoading) {
      gisLoading = new Promise((resolve, reject) => {
        const s = node('script', { src: GIS_SRC, async: true });
        s.onload = () => (gis() ? resolve() : reject(new Error('Google sign-in did not start.')));
        s.onerror = () => { gisLoading = null; s.remove(); reject(new Error('Could not load Google sign-in. Check your connection or ad blocker.')); };
        document.head.appendChild(s);
      });
    }
    return gisLoading;
  }

  // Must run inside the click handler, or the browser blocks Google's popup.
  function googleAccess() {
    if (googleToken && googleToken.expires > Date.now() + 60000) return Promise.resolve(googleToken.value);
    if (!gis()) {
      loadGis().catch(() => {});
      return Promise.reject(new Error('Google sign-in is still loading. Try again in a moment.'));
    }
    return new Promise((resolve, reject) => {
      const client = gis().initTokenClient({
        client_id: status.google.client_id,
        scope: DRIVE_SCOPE,
        callback: (resp) => {
          if (resp.error) { reject(new Error(resp.error_description || 'Google sign-in failed.')); return; }
          if (!gis().hasGrantedAllScopes(resp, DRIVE_SCOPE)) {
            reject(new Error('VideoNotes needs permission to create files in your Google Drive. Try again and allow it.'));
            return;
          }
          googleToken = { value: resp.access_token, expires: Date.now() + (Number(resp.expires_in) || 3600) * 1000 };
          resolve(googleToken.value);
        },
        error_callback: (err) => {
          const type = err && err.type;
          reject(new Error(type === 'popup_closed' ? 'Google sign-in was closed before it finished.'
            : type === 'popup_failed_to_open' ? 'Your browser blocked the Google sign-in window. Allow pop-ups and try again.'
            : 'Google sign-in failed.'));
        },
      });
      client.requestAccessToken();
    });
  }

  function randomBoundary() {
    const bytes = new Uint8Array(16);
    crypto.getRandomValues(bytes);
    return 'vn-' + Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
  }

  async function uploadDoc(token, title, html) {
    const boundary = randomBoundary();
    const meta = { name: title, mimeType: 'application/vnd.google-apps.document' };
    const body = `--${boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n${JSON.stringify(meta)}\r\n`
      + `--${boundary}\r\nContent-Type: text/html; charset=UTF-8\r\n\r\n${html}\r\n--${boundary}--`;
    const res = await fetch(DRIVE_UPLOAD, {
      method: 'POST',
      headers: { Authorization: `Bearer ${token}`, 'Content-Type': `multipart/related; boundary=${boundary}` },
      body,
    });
    if (res.status === 401) { googleToken = null; throw new Error('Your Google sign-in expired. Try again.'); }
    if (!res.ok) {
      let msg = '';
      try { msg = (await res.json())?.error?.message || ''; } catch (e) { /* not JSON */ }
      msg = msg.trim().replace(/\.+$/, '');
      throw new Error(`Google Drive refused the upload${msg ? ': ' + msg : ` (${res.status})`}.`);
    }
    return res.json();
  }

  async function fetchDoc(job) {
    const res = await api(`/api/export/${encodeURIComponent(job)}/doc`);
    if (!res.ok) throw new Error(await detail(res));
    return res.json();
  }

  function saveToDocs() {
    const job = jobId();
    if (!job) { notify('Process a video first', 'error'); return; }
    if (docsBusy) { show('gdocs-modal'); return; }
    docsBusy = true;
    const body = docsBody();
    body.replaceChildren(working(googleToken ? 'Creating the document…' : 'Waiting for Google sign-in…'));
    show('gdocs-modal');

    const doc = fetchDoc(job);
    const access = googleAccess(); // started now, inside the click
    Promise.all([access, doc])
      .then(([token, d]) => {
        body.replaceChildren(working('Creating the document…'));
        return uploadDoc(token, d.title, d.html);
      })
      .then((file) => {
        const href = httpsUrl(file.webViewLink) || (file.id ? `https://docs.google.com/document/d/${encodeURIComponent(file.id)}/edit` : null);
        body.replaceChildren(node('div', { class: 'int-body' }, [
          node('div', { class: 'int-done' }, [node('span', { text: '✓ Saved to Google Drive' }), href ? external(href, 'Open in Google Docs ↗') : null]),
          node('p', { class: 'int-muted' }, ['“', file.name || 'Video notes', '” has the notes, key moments, tasks and your pinned notes.']),
          node('p', { class: 'int-small', text: 'VideoNotes can only see the files it creates in your Drive, nothing else.' }),
        ]));
        q('a', body)?.focus();
        notify('Saved to Google Docs ✨', 'success');
      })
      .catch((err) => {
        body.replaceChildren(node('div', { class: 'int-body' }, [
          node('div', { class: 'int-alert', role: 'alert', text: err.message }),
          node('div', { class: 'int-actions' }, [node('button', { class: 'process-btn', type: 'button', text: 'Try again', on: { click: saveToDocs } })]),
        ]));
        q('.process-btn', body)?.focus();
      })
      .finally(() => { docsBusy = false; });
  }

  // ─── Boot ────────────────────────────────────────────────
  async function init() {
    // The old browser-only export kept the Notion secret here in plain text.
    localStorage.removeItem('vn_notion');
    if (window.VNAuth?.isSharePage) return;
    q('#btn-notion')?.addEventListener('click', openNotion);
    q('#btn-gdocs')?.addEventListener('click', saveToDocs);
    document.addEventListener('keydown', (e) => {
      if (e.key !== 'Escape') return;
      ['notion-modal', 'gdocs-modal'].forEach((id) => { if (isOpen(id)) hide(id); });
    });
    await Promise.resolve(window.VNAuth?.ready);
    try {
      await loadStatus();
    } catch (err) {
      return; // the toolbar works without it; the Notion modal retries
    }
    if (status.google?.configured && status.google.client_id) {
      q('#btn-gdocs')?.classList.remove('hidden');
      loadGis().catch(() => {}); // ready before the first click
    }
  }

  window.VNIntegrations = { openNotion, saveToDocs };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init, { once: true });
  else init();
})();
