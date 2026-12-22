/**
 * VideoNotes AI — editable notes and "My Notes" (notes pinned to a moment).
 *
 * Loaded after app.js and uses its globals: state, $, markdownToHtml,
 * renderNotes, seekVideo, toast. app.js calls NotesEditor.onResults(data)
 * at the end of renderResults(). On a shared (read-only) page state.jobId is
 * null, so nothing here switches on.
 */
(function () {
  'use strict';

  const ed = {
    jobId: null,
    version: 0,
    edited: false,
    editedAt: null,
    editing: false,
    dirty: false,
    saving: false,
    annotations: [],
    timeTouched: false,
  };

  // ─── Small helpers ───────────────────────────────────────
  const draftKey = () => `vn_notes_draft_${ed.jobId}`;

  function fmtTime(sec) {
    sec = Math.max(0, Math.floor(Number(sec) || 0));
    const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
    const ss = String(s).padStart(2, '0');
    return h ? `${h}:${String(m).padStart(2, '0')}:${ss}` : `${m}:${ss}`;
  }

  function relTime(ts) {
    if (!ts) return '';
    const diff = Date.now() / 1000 - ts;
    if (diff < 45) return 'just now';
    if (diff < 3600) return `${Math.round(diff / 60)} min ago`;
    if (diff < 86400) return `${Math.round(diff / 3600)} h ago`;
    return new Date(ts * 1000).toLocaleDateString();
  }

  function playerTime() {
    const p = state.player;
    if (p && typeof p.getCurrentTime === 'function') {
      const t = p.getCurrentTime();
      if (typeof t === 'number' && !isNaN(t)) return t;
    }
    return null;
  }

  function node(tag, attrs, children) {
    const n = document.createElement(tag);
    Object.entries(attrs || {}).forEach(([k, v]) => {
      if (v == null) return;
      if (k === 'text') n.textContent = v;
      else if (k === 'on') Object.entries(v).forEach(([evt, fn]) => n.addEventListener(evt, fn));
      else n.setAttribute(k, v);
    });
    (children || []).forEach((c) => c && n.appendChild(c));
    return n;
  }

  async function detail(res) {
    try {
      const d = await res.json();
      if (typeof d.detail === 'string') return d.detail;
      if (d.detail && d.detail.message) return d.detail.message;
      if (Array.isArray(d.detail)) return d.detail[0]?.msg || 'Invalid input';
    } catch (e) { /* not JSON */ }
    return `Request failed (${res.status})`;
  }

  // Ctrl/⌘+Enter elsewhere starts video processing (app.js); keep our
  // textareas' shortcuts from reaching that document-level handler.
  function guardKeys(textarea, handlers) {
    textarea.addEventListener('keydown', (e) => {
      const mod = e.ctrlKey || e.metaKey;
      if (mod && e.key === 'Enter') { e.preventDefault(); e.stopPropagation(); handlers.submit?.(); return; }
      if (mod && (e.key === 's' || e.key === 'S')) { e.preventDefault(); e.stopPropagation(); handlers.submit?.(); return; }
      if (e.key === 'Escape') { e.stopPropagation(); handlers.cancel?.(); }
    });
  }

  // ═══════════════════════════════════════════════════════
  //  Editable notes
  // ═══════════════════════════════════════════════════════
  function renderToolbar() {
    const bar = $('#notes-toolbar');
    if (!bar) return;
    bar.textContent = '';
    bar.classList.remove('hidden');

    if (ed.editing) {
      bar.append(
        node('span', { class: 'notes-status', text: 'Editing · Markdown · Ctrl/⌘+S saves · Esc cancels' }),
        node('div', { class: 'notes-actions' }, [
          node('button', { class: 'toolbar-btn', type: 'button', text: 'Cancel', on: { click: cancelEdit } }),
          node('button', { class: 'toolbar-btn active', type: 'button', id: 'notes-save', text: ed.saving ? 'Saving…' : 'Save', on: { click: save } }),
        ]),
      );
      return;
    }

    const status = ed.edited ? `Edited by you · saved ${relTime(ed.editedAt)}` : 'AI-generated';
    const actions = [
      node('button', { class: 'toolbar-btn', type: 'button', id: 'notes-edit', text: '✏️ Edit notes', on: { click: startEdit } }),
    ];
    if (ed.edited) {
      actions.unshift(node('button', { class: 'toolbar-btn', type: 'button', text: '↺ Restore AI version', on: { click: revert } }));
    }
    bar.append(
      node('span', { class: 'notes-status' + (ed.edited ? ' is-edited' : ''), text: status }),
      node('div', { class: 'notes-actions' }, actions),
    );
  }

  function startEdit() {
    const box = $('#notes-editor');
    const current = (state.results && state.results.notes) || '';
    let text = current;

    // A draft left by a crash or closed tab, made from this same version.
    try {
      const draft = JSON.parse(localStorage.getItem(draftKey()) || 'null');
      if (draft && draft.base_version === ed.version && draft.text !== current) {
        text = draft.text;
        toast('Restored your unsaved draft', 'info');
      } else if (draft) {
        localStorage.removeItem(draftKey());
      }
    } catch (e) { /* corrupt draft: ignore */ }

    ed.editing = true;
    ed.dirty = text !== current;
    box.textContent = '';
    const conflict = node('div', { class: 'notes-conflict hidden', id: 'notes-conflict', role: 'alert' });
    const area = node('textarea', {
      class: 'notes-textarea', id: 'notes-textarea', spellcheck: 'true',
      'aria-label': 'Edit notes (Markdown)',
    });
    area.value = text;
    const preview = node('div', { class: 'notes-preview notes-content', id: 'notes-preview', 'aria-live': 'polite' });
    preview.innerHTML = markdownToHtml(text);
    box.append(conflict, node('div', { class: 'notes-split' }, [
      node('div', { class: 'notes-pane' }, [node('div', { class: 'notes-pane-label', text: 'Write' }), area]),
      node('div', { class: 'notes-pane' }, [node('div', { class: 'notes-pane-label', text: 'Preview' }), preview]),
    ]));

    let timer = null;
    area.addEventListener('input', () => {
      ed.dirty = area.value !== ((state.results && state.results.notes) || '');
      preview.innerHTML = markdownToHtml(area.value);
      clearTimeout(timer);
      timer = setTimeout(() => {
        try {
          if (ed.dirty) localStorage.setItem(draftKey(), JSON.stringify({ text: area.value, base_version: ed.version }));
          else localStorage.removeItem(draftKey());
        } catch (e) { /* storage full or blocked: drafts are best-effort */ }
      }, 400);
    });
    guardKeys(area, { submit: save, cancel: cancelEdit });

    box.classList.remove('hidden');
    $('#notes-content').classList.add('hidden');
    renderToolbar();
    area.focus();
  }

  function stopEdit() {
    ed.editing = false;
    ed.dirty = false;
    $('#notes-editor').classList.add('hidden');
    $('#notes-editor').textContent = '';
    $('#notes-content').classList.remove('hidden');
    renderToolbar();
  }

  function cancelEdit() {
    if (ed.dirty && !confirm('Discard your changes to these notes?')) return;
    try { localStorage.removeItem(draftKey()); } catch (e) { /* ignore */ }
    stopEdit();
  }

  function applyState(s) {
    ed.version = s.notes_version;
    ed.edited = !!s.edited;
    ed.editedAt = s.notes_edited_at || null;
    if (state.results) state.results.notes = s.notes;
    renderNotes(s.notes);
  }

  async function save(force) {
    const area = $('#notes-textarea');
    if (!area || ed.saving) return;
    ed.saving = true;
    renderToolbar();
    try {
      const res = await fetch(`/api/notes/${ed.jobId}`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ notes: area.value, base_version: typeof force === 'number' ? force : ed.version }),
      });
      if (res.status === 409) {
        const d = (await res.json()).detail;
        showConflict(d);
        return;
      }
      if (!res.ok) { toast(await detail(res), 'error'); return; }
      applyState(await res.json());
      try { localStorage.removeItem(draftKey()); } catch (e) { /* ignore */ }
      ed.saving = false;
      stopEdit();
      toast('Notes saved', 'success');
    } catch (e) {
      toast('Could not reach the server. Your draft is kept in this browser.', 'error');
    } finally {
      ed.saving = false;
      if (ed.editing) renderToolbar();
    }
  }

  // Another tab saved first: let the user choose, never overwrite silently.
  function showConflict(theirs) {
    const box = $('#notes-conflict');
    box.textContent = '';
    box.append(
      node('p', { text: 'These notes were changed in another tab or window since you started editing.' }),
      node('div', { class: 'notes-actions' }, [
        node('button', {
          class: 'toolbar-btn', type: 'button', text: 'Load their version',
          on: { click: () => {
            if (!confirm('Replace your edits with the other version? Your changes will be lost.')) return;
            applyState(theirs);
            try { localStorage.removeItem(draftKey()); } catch (e) { /* ignore */ }
            stopEdit();
          } },
        }),
        node('button', {
          class: 'toolbar-btn active', type: 'button', text: 'Keep mine and save',
          on: { click: () => { box.classList.add('hidden'); save(theirs.notes_version); } },
        }),
      ]),
    );
    box.classList.remove('hidden');
  }

  async function revert() {
    if (!confirm('Restore the AI-generated notes? Your edits will be replaced.')) return;
    const res = await fetch(`/api/notes/${ed.jobId}/revert`, { method: 'POST' });
    if (!res.ok) { toast(await detail(res), 'error'); return; }
    applyState(await res.json());
    renderToolbar();
    toast('AI version restored', 'success');
  }

  window.addEventListener('beforeunload', (e) => {
    if (ed.editing && ed.dirty) { e.preventDefault(); e.returnValue = ''; }
  });

  // ═══════════════════════════════════════════════════════
  //  My Notes — personal notes pinned to a moment
  // ═══════════════════════════════════════════════════════
  function renderMyNotes() {
    const host = $('#mynotes-content');
    if (!host) return;
    host.textContent = '';
    const hasPlayer = !!state.videoId;

    const time = node('input', {
      class: 'ann-time', id: 'ann-time', type: 'text', inputmode: 'numeric',
      placeholder: '0:00', 'aria-label': 'Moment in the video (m:ss)', value: '0:00',
    });
    time.addEventListener('input', () => { ed.timeTouched = true; });
    const text = node('textarea', {
      class: 'ann-text', id: 'ann-text', rows: '2', maxlength: '5000',
      placeholder: 'Write a note about this moment…', 'aria-label': 'Note',
    });
    text.addEventListener('focus', syncTimeFromPlayer);
    guardKeys(text, { submit: addAnnotation });

    host.append(
      node('form', { class: 'ann-form', on: { submit: (e) => { e.preventDefault(); addAnnotation(); } } }, [
        node('div', { class: 'ann-time-group' }, [
          node('label', { class: 'ann-label', for: 'ann-time', text: 'At' }),
          time,
          hasPlayer ? node('button', {
            class: 'toolbar-btn ann-now', type: 'button', title: "Use the player's current time", text: '⏱ Now',
            on: { click: () => { ed.timeTouched = false; syncTimeFromPlayer(); text.focus(); } },
          }) : null,
        ]),
        text,
        node('div', { class: 'ann-form-foot' }, [
          node('span', { class: 'ann-hint', text: hasPlayer ? 'Time follows the video until you change it · Ctrl/⌘+Enter to pin' : 'Type the time (m:ss) · Ctrl/⌘+Enter to pin' }),
          node('button', { class: 'toolbar-btn active', type: 'submit', id: 'ann-add', text: '📌 Pin note' }),
        ]),
      ]),
      node('ul', { class: 'ann-list', id: 'ann-list', 'aria-label': 'Your notes' }),
    );
    renderAnnotationList();
  }

  function syncTimeFromPlayer() {
    const t = playerTime();
    const input = $('#ann-time');
    if (t != null && input && !ed.timeTouched) input.value = fmtTime(t);
  }

  function readTime(input) {
    const secs = parseTimeToSeconds(input.value.trim() || '0');
    if (secs == null || secs < 0) {
      toast('Write the time as m:ss, for example 4:05', 'error');
      input.focus();
      return null;
    }
    return secs;
  }

  function renderAnnotationList() {
    const list = $('#ann-list');
    const count = $('#ann-count');
    if (count) count.textContent = ed.annotations.length;
    if (!list) return;
    list.textContent = '';
    if (!ed.annotations.length) {
      list.append(node('li', { class: 'empty-state ann-empty' }, [
        node('span', { class: 'icon', text: '📌' }),
        node('p', { text: 'Pin your own thoughts to moments in the video. They are private to you and included in Markdown export.' }),
      ]));
      return;
    }
    ed.annotations.forEach((a) => list.append(annotationRow(a)));
  }

  function annotationRow(a) {
    const li = node('li', { class: 'ann-item', 'data-id': String(a.id) });
    li.append(
      node('button', {
        class: 'ann-chip', type: 'button', title: `Play from ${fmtTime(a.seconds)}`,
        text: `▸ ${fmtTime(a.seconds)}`, on: { click: () => seekVideo(a.seconds) },
      }),
      node('p', { class: 'ann-body', text: a.text }),
      node('div', { class: 'ann-actions' }, [
        node('button', { class: 'auth-link', type: 'button', text: 'Edit', 'aria-label': `Edit note at ${fmtTime(a.seconds)}`, on: { click: () => editRow(li, a) } }),
        node('button', { class: 'auth-link ann-delete', type: 'button', text: 'Delete', 'aria-label': `Delete note at ${fmtTime(a.seconds)}`, on: { click: () => removeAnnotation(a) } }),
      ]),
    );
    return li;
  }

  function editRow(li, a) {
    const time = node('input', { class: 'ann-time', type: 'text', 'aria-label': 'Moment (m:ss)', value: fmtTime(a.seconds) });
    const text = node('textarea', { class: 'ann-text', rows: '3', maxlength: '5000', 'aria-label': 'Note' });
    text.value = a.text;
    const done = async () => {
      const secs = readTime(time);
      const body = text.value.trim();
      if (secs == null) return;
      if (!body) { toast('A note cannot be empty — use Delete instead', 'error'); return; }
      const res = await fetch(`/api/annotations/${ed.jobId}/${a.id}`, {
        method: 'PATCH', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ seconds: secs, text: body }),
      });
      if (!res.ok) { toast(await detail(res), 'error'); return; }
      const updated = await res.json();
      ed.annotations = ed.annotations.map((x) => (x.id === a.id ? updated : x)).sort((x, y) => x.seconds - y.seconds || x.id - y.id);
      renderAnnotationList();
    };
    guardKeys(text, { submit: done, cancel: renderAnnotationList });
    li.textContent = '';
    li.classList.add('is-editing');
    li.append(
      time, text,
      node('div', { class: 'ann-actions' }, [
        node('button', { class: 'auth-link', type: 'button', text: 'Cancel', on: { click: renderAnnotationList } }),
        node('button', { class: 'toolbar-btn active', type: 'button', text: 'Save', on: { click: done } }),
      ]),
    );
    text.focus();
  }

  async function addAnnotation() {
    const timeInput = $('#ann-time');
    const textInput = $('#ann-text');
    const body = textInput.value.trim();
    if (!body) { textInput.focus(); return; }
    const secs = readTime(timeInput);
    if (secs == null) return;
    const btn = $('#ann-add');
    btn.disabled = true;
    try {
      const res = await fetch(`/api/annotations/${ed.jobId}`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ seconds: secs, text: body }),
      });
      if (!res.ok) { toast(await detail(res), 'error'); return; }
      ed.annotations.push(await res.json());
      ed.annotations.sort((x, y) => x.seconds - y.seconds || x.id - y.id);
      textInput.value = '';
      ed.timeTouched = false;
      renderAnnotationList();
      textInput.focus();
    } finally {
      btn.disabled = false;
    }
  }

  async function removeAnnotation(a) {
    if (!confirm(`Delete your note at ${fmtTime(a.seconds)}?`)) return;
    const res = await fetch(`/api/annotations/${ed.jobId}/${a.id}`, { method: 'DELETE' });
    if (!res.ok && res.status !== 404) { toast(await detail(res), 'error'); return; }
    ed.annotations = ed.annotations.filter((x) => x.id !== a.id);
    renderAnnotationList();
  }

  async function loadAnnotations() {
    try {
      const res = await fetch(`/api/annotations/${ed.jobId}`);
      if (!res.ok) return;
      ed.annotations = (await res.json()).annotations || [];
      renderAnnotationList();
    } catch (e) { /* offline: tab stays empty */ }
  }

  // Keep the time box following the video while the tab is open.
  setInterval(() => {
    if ($('#panel-mynotes')?.classList.contains('active') && document.activeElement?.id !== 'ann-time') syncTimeFromPlayer();
  }, 1000);

  // ─── Entry point from app.js ─────────────────────────────
  window.NotesEditor = {
    onResults(data) {
      if (!state.jobId || !data) {
        $('#notes-toolbar')?.classList.add('hidden');
        return;
      }
      if (ed.editing && ed.jobId === state.jobId) return; // a re-render must not eat open edits
      ed.jobId = state.jobId;
      ed.version = Number(data.notes_version || 0);
      ed.edited = 'notes_original' in data;
      ed.editedAt = data.notes_edited_at || null;
      ed.editing = false;
      ed.dirty = false;
      ed.annotations = [];
      ed.timeTouched = false;
      renderToolbar();
      renderMyNotes();
      loadAnnotations();
    },
  };
})();
