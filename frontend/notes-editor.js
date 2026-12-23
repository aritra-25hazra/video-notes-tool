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
        node('span', { class: 'notes-status', text: 'Editing · Markdown · ==text== highlights · Ctrl/⌘+S saves · Esc cancels' }),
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
  //  Highlighter — select text in the notes, mark it ==like this==
  // ═══════════════════════════════════════════════════════
  // The rendered notes are made from Markdown, so a selection has to be
  // found again in the source. Every step checks itself and refuses rather
  // than guess: a highlight in the wrong place is worse than none.
  const hl = { btn: null, range: null, remove: [], busy: false };
  const highlightRe = () => new RegExp(HIGHLIGHT_RE.source, 'g');
  const escRe = (s) => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');

  function hlButton() {
    if (hl.btn) return hl.btn;
    hl.btn = node('button', {
      class: 'hl-btn hidden', type: 'button', id: 'hl-btn',
      on: {
        // Keep the selection: a plain click would clear it first.
        mousedown: (e) => e.preventDefault(),
        click: applyHighlight,
      },
    });
    document.body.appendChild(hl.btn);
    return hl.btn;
  }

  function hideHlButton() {
    if (hl.btn) hl.btn.classList.add('hidden');
    hl.range = null;
  }

  function onSelection() {
    if (hl.busy) return;
    const host = $('#notes-content');
    const sel = window.getSelection();
    if (!host || !sel || sel.isCollapsed || !sel.rangeCount || ed.editing || !ed.jobId
        || ed.jobId !== state.jobId || host.classList.contains('hidden')) { hideHlButton(); return; }
    const range = sel.getRangeAt(0);
    if (!host.contains(range.commonAncestorContainer) || !range.toString().trim()) { hideHlButton(); return; }

    hl.range = range.cloneRange();
    hl.remove = [...host.querySelectorAll('mark')].filter((m) => range.intersectsNode(m));
    const btn = hlButton();
    btn.textContent = hl.remove.length ? '✕ Remove highlight' : '🖍 Highlight';
    btn.classList.remove('hidden');

    const rect = range.getBoundingClientRect();
    const w = btn.offsetWidth;
    const left = Math.min(Math.max(8, rect.left + rect.width / 2 - w / 2), document.documentElement.clientWidth - w - 8);
    btn.style.left = `${left + window.scrollX}px`;
    btn.style.top = `${rect.bottom + window.scrollY + 8}px`;
  }

  // Where the selection is in the source, or a reason it can't be placed.
  function locateSelection(source, host, range) {
    const raw = range.toString();
    const needle = raw.trim();
    if (!needle) return { error: 'Select some text first.' };
    if (/[\n\r]/.test(window.getSelection().toString().trim()) || needle.length > 2000) {
      return { error: 'Select text within one line or bullet.' };
    }
    if (needle.includes('==') || needle.startsWith('=') || needle.endsWith('=')) {
      return { error: 'Leave out the "=" signs when you select.' };
    }

    const before = document.createRange();
    before.setStart(host, 0);
    before.setEnd(range.startContainer, range.startOffset);
    const start = before.toString().length + (raw.length - raw.trimStart().length);

    // The k-th time this text appears on screen is the k-th time it appears
    // in the source: true only when both counts agree.
    const shown = host.textContent;
    let k = -1, n = 0;
    for (let i = shown.indexOf(needle); i !== -1; i = shown.indexOf(needle, i + needle.length)) {
      if (i === start) k = n;
      n++;
    }
    const pattern = new RegExp([...needle].map(escRe).join('\\**'), 'g');
    const found = [...source.matchAll(pattern)];
    if (k < 0 || found.length !== n) return { error: 'Select a little more text so it is unique in the notes.' };

    // Don't cut **bold** or *italic* markers in half: take the whole marker.
    let s = found[k].index, e = s + found[k][0].length;
    const balanced = (a, b) => {
      const slice = source.slice(a, b);
      const doubles = (slice.match(/\*\*/g) || []).length;
      const singles = (slice.replace(/\*\*/g, '').match(/\*/g) || []).length;
      return doubles % 2 === 0 && singles % 2 === 0;
    };
    const starsBefore = (source.slice(0, s).match(/\**$/) || [''])[0].length;
    const starsAfter = (source.slice(e).match(/^\**/) || [''])[0].length;
    const fit = [[s, e], [s - starsBefore, e], [s, e + starsAfter], [s - starsBefore, e + starsAfter]]
      .find(([a, b]) => balanced(a, b));
    if (!fit) return { error: 'Select the whole bold part, or text inside it.' };
    [s, e] = fit;
    if (source[s - 1] === '=' || source[e] === '=') return { error: 'Leave out the "=" signs when you select.' };
    return { start: s, end: e };
  }

  function sameText(a, b) {
    const box = (md) => { const d = document.createElement('div'); d.innerHTML = markdownToHtml(md); return d; };
    const x = box(a), y = box(b);
    return { same: x.textContent === y.textContent, marks: [x, y].map((d) => d.querySelectorAll('mark').length) };
  }

  function withHighlight(source, host, range) {
    const at = locateSelection(source, host, range);
    if (at.error) return at;
    const next = `${source.slice(0, at.start)}==${source.slice(at.start, at.end)}==${source.slice(at.end)}`;
    const check = sameText(source, next);
    if (!check.same || check.marks[1] !== check.marks[0] + 1) return { error: 'This part of the notes can’t be highlighted.' };
    return { notes: next };
  }

  function withoutHighlights(source, host, marks) {
    const all = [...host.querySelectorAll('mark')];
    const found = [...source.matchAll(highlightRe())];
    if (found.length !== all.length) return { error: 'Couldn’t match the highlights to the notes. Use ✏️ Edit notes instead.' };
    let next = source;
    marks.map((m) => all.indexOf(m)).sort((a, b) => b - a).forEach((i) => {
      const m = found[i];
      next = next.slice(0, m.index) + m[1] + next.slice(m.index + m[0].length);
    });
    const check = sameText(source, next);
    if (!check.same || check.marks[1] !== check.marks[0] - marks.length) return { error: 'Couldn’t remove that highlight. Use ✏️ Edit notes instead.' };
    return { notes: next };
  }

  async function applyHighlight() {
    // A click right after the selection moved beats the debounce: read it now.
    // (A tap may clear the selection on touch screens; then keep the saved one.)
    const sel = window.getSelection();
    if (sel && !sel.isCollapsed) { clearTimeout(selTimer); onSelection(); }
    const host = $('#notes-content');
    const range = hl.range;
    const source = (state.results && state.results.notes) || '';
    if (!range || !host || hl.busy || ed.editing) return;
    const change = hl.remove.length ? withoutHighlights(source, host, hl.remove) : withHighlight(source, host, range);
    if (change.error) { toast(change.error, 'info'); return; }

    hl.busy = true;
    hideHlButton();
    try {
      const res = await fetch(`/api/notes/${ed.jobId}`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ notes: change.notes, base_version: ed.version }),
      });
      if (res.status === 409) {
        applyState((await res.json()).detail);
        renderToolbar();
        toast('These notes changed in another tab. Showing the latest — try again.', 'info');
        return;
      }
      if (!res.ok) { toast(await detail(res), 'error'); return; }
      applyState(await res.json());
      renderToolbar();
      window.getSelection()?.removeAllRanges();
    } catch (e) {
      toast('Could not reach the server. The highlight was not saved.', 'error');
    } finally {
      hl.busy = false;
    }
  }

  let selTimer = null;
  document.addEventListener('selectionchange', () => {
    clearTimeout(selTimer);
    selTimer = setTimeout(onSelection, 120);
  });
  // The button sits in page coordinates: hide it when something else scrolls.
  document.addEventListener('scroll', (e) => { if (e.target !== document) hideHlButton(); }, true);
  window.addEventListener('resize', hideHlButton);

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
