/**
 * VideoNotes AI — action items as tasks: status, owner, due date, exports,
 * plus the "My tasks" list across every video (history page).
 *
 * Works on both pages, so it only borrows app.js globals when they exist:
 * state, seekVideo, toast. app.js calls TasksPanel.onResults(data) at the end
 * of renderResults(). On a shared page state.jobId is null, so app.js's
 * read-only action list stays.
 */
(function () {
  'use strict';

  const STATUS = { open: 'To do', in_progress: 'In progress', done: 'Done' };
  const PRIORITIES = ['high', 'medium', 'low'];
  const FILTERS = [['all', 'All'], ['open', 'To do'], ['in_progress', 'In progress'], ['done', 'Done']];

  // ─── Small helpers ───────────────────────────────────────
  const q = (sel, root) => (root || document).querySelector(sel);
  const appState = () => (typeof state !== 'undefined' ? state : null);

  function node(tag, attrs, children) {
    const n = document.createElement(tag);
    Object.entries(attrs || {}).forEach(([k, v]) => {
      if (v == null || v === false) return;
      if (k === 'text') n.textContent = v;
      else if (k === 'value') n.value = v;
      else if (k === 'on') Object.entries(v).forEach(([evt, fn]) => n.addEventListener(evt, fn));
      else n.setAttribute(k, v === true ? '' : v);
    });
    (children || []).forEach((c) => c && n.appendChild(c));
    return n;
  }

  function notify(msg, type) {
    if (typeof window.toast === 'function') window.toast(msg, type);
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

  function isoDay(d) {
    return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
  }
  function addDays(iso, n) {
    const [y, m, d] = iso.split('-').map(Number);
    return isoDay(new Date(y, m - 1, d + n));
  }
  const today = () => isoDay(new Date());

  function fmtTime(sec) {
    sec = Math.max(0, Math.floor(Number(sec) || 0));
    const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = String(sec % 60).padStart(2, '0');
    return h ? `${h}:${String(m).padStart(2, '0')}:${s}` : `${m}:${s}`;
  }

  function fmtDue(iso) {
    const [y, m, d] = iso.split('-').map(Number);
    const date = new Date(y, m - 1, d);
    const opts = { day: 'numeric', month: 'short' };
    if (y !== new Date().getFullYear()) opts.year = 'numeric';
    return date.toLocaleDateString(undefined, opts);
  }

  // 'overdue' | 'today' | 'soon' (within a week) | '' — open tasks only.
  function dueState(t) {
    if (!t.due_date || t.status === 'done') return '';
    const now = today();
    if (t.due_date < now) return 'overdue';
    if (t.due_date === now) return 'today';
    return t.due_date <= addDays(now, 7) ? 'soon' : '';
  }

  // A prefilled "new event" page: works with no Google sign-in setup here.
  function googleCalendarUrl(t, videoTitle, videoId) {
    const start = t.due_date.replace(/-/g, '');
    const end = addDays(t.due_date, 1).replace(/-/g, '');
    const lines = [`From "${videoTitle}"${t.seconds != null ? ` at ${fmtTime(t.seconds)}` : ''}`];
    if (t.assignee) lines.push(`Assigned to: ${t.assignee}`);
    if (videoId) lines.push(`Watch: https://www.youtube.com/watch?v=${videoId}${t.seconds ? `&t=${Math.floor(t.seconds)}s` : ''}`);
    const params = new URLSearchParams({ action: 'TEMPLATE', text: t.text, dates: `${start}/${end}`, details: lines.join('\n') });
    return `https://calendar.google.com/calendar/render?${params}`;
  }

  // Ctrl/⌘+Enter starts processing and Ctrl/⌘+S opens sharing (app.js,
  // document level): keep those away from someone typing a task.
  function shieldShortcuts(root) {
    root.addEventListener('keydown', (e) => {
      if ((e.ctrlKey || e.metaKey) && e.target.matches('input, select, textarea')) e.stopPropagation();
    });
  }

  // ═══════════════════════════════════════════════════════
  //  One task row, shared by the video panel and My tasks
  // ═══════════════════════════════════════════════════════
  // view: { tasks, afterChange(task, changes), afterDelete(task), videoTitle(t), videoId(t),
  //         showVideo, canSeek, animate (fade rows in: first render only, never on edits) }

  async function update(view, t, changes) {
    let res;
    try {
      res = await api(`/api/tasks/${encodeURIComponent(t.job_id)}/${t.id}`, 'PATCH', changes);
    } catch (e) {
      notify('Could not reach the server. Your change was not saved.', 'error');
      view.afterChange(t, {});
      return;
    }
    if (!res.ok) {
      notify(await detail(res), 'error');
      view.afterChange(t, {}); // redraw: put the old value back on screen
      return;
    }
    const fresh = { ...t, ...(await res.json()) }; // keep job_title on My tasks
    view.tasks = view.tasks.map((x) => (x.id === fresh.id ? fresh : x));
    view.afterChange(fresh, changes);
  }

  async function remove(view, t) {
    if (!confirm(`Delete the task "${t.text.slice(0, 80)}"?`)) return;
    const res = await api(`/api/tasks/${encodeURIComponent(t.job_id)}/${t.id}`, 'DELETE');
    if (!res.ok && res.status !== 404) { notify(await detail(res), 'error'); return; }
    view.tasks = view.tasks.filter((x) => x.id !== t.id);
    view.afterDelete(t);
  }

  function editText(view, row, t) {
    const holder = q('.task-text', row);
    const input = node('input', {
      class: 'task-field task-text-input', type: 'text', maxlength: '1000',
      'aria-label': 'Task', 'data-field': 'text', value: t.text,
    });
    let finished = false;
    const finish = (save) => {
      if (finished) return;
      finished = true;
      const text = input.value.trim();
      if (save && text && text !== t.text) update(view, t, { text });
      else view.afterChange(t, {});
    };
    input.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') { e.preventDefault(); finish(true); }
      if (e.key === 'Escape') { e.stopPropagation(); finish(false); }
    });
    input.addEventListener('blur', () => finish(true));
    holder.replaceWith(input);
    input.focus();
    input.select();
  }

  function taskRow(view, t) {
    const done = t.status === 'done';
    const due = dueState(t);
    const row = node('div', {
      class: `action-item task-row priority-${PRIORITIES.includes(t.priority) ? t.priority : 'medium'}${done ? ' is-done' : ''}${view.animate ? ' task-enter' : ''}`,
      role: 'listitem', 'data-id': String(t.id),
    });

    const check = node('button', {
      class: 'action-checkbox' + (done ? ' checked' : ''), type: 'button', role: 'checkbox',
      'aria-checked': String(done), 'data-field': 'done',
      'aria-label': `Done: ${t.text.slice(0, 80)}`,
      on: { click: () => update(view, t, { status: done ? 'open' : 'done' }) },
    });

    const status = node('select', {
      class: `task-field task-status status-${t.status}`, 'aria-label': 'Status', 'data-field': 'status',
      on: { change: (e) => update(view, t, { status: e.target.value }) },
    }, Object.entries(STATUS).map(([v, label]) => node('option', { value: v, text: label, selected: v === t.status })));

    const priority = node('select', {
      class: `task-field task-priority importance-${t.priority}`, 'aria-label': 'Priority', 'data-field': 'priority',
      on: { change: (e) => update(view, t, { priority: e.target.value }) },
    }, PRIORITIES.map((p) => node('option', { value: p, text: p, selected: p === t.priority })));

    const assignee = node('input', {
      class: 'task-field task-assignee', type: 'text', maxlength: '80', list: 'task-people',
      placeholder: 'Assign…', 'aria-label': 'Assigned to', 'data-field': 'assignee', value: t.assignee || '',
      on: {
        change: (e) => update(view, t, { assignee: e.target.value.trim() || null }),
        keydown: (e) => { if (e.key === 'Enter') { e.preventDefault(); e.target.blur(); } },
      },
    });

    const dueInput = node('input', {
      class: 'task-field task-due-input', type: 'date', 'aria-label': 'Due date', 'data-field': 'due_date',
      value: t.due_date || '',
      on: { change: (e) => update(view, t, { due_date: e.target.value || null }) },
    });
    const dueLabel = { overdue: 'Overdue', today: 'Due today', soon: '' }[due] || '';

    const seek = t.seconds != null && view.canSeek && typeof window.seekVideo === 'function'
      ? node('button', {
        class: 'task-chip task-seek', type: 'button', title: `Play from ${fmtTime(t.seconds)}`, 'data-field': 'seek',
        text: `▸ ${fmtTime(t.seconds)}`, on: { click: () => window.seekVideo(t.seconds) },
      })
      : (t.seconds != null ? node('span', { class: 'task-chip', text: fmtTime(t.seconds) }) : null);

    const gcal = t.due_date && !done
      ? node('a', {
        class: 'task-chip task-gcal', href: googleCalendarUrl(t, view.videoTitle(t), view.videoId(t)),
        target: '_blank', rel: 'noopener noreferrer', title: 'Add to Google Calendar', text: '＋ Google Calendar',
        'data-field': 'gcal',
      })
      : null;

    const video = view.showVideo
      ? node('a', {
        class: 'task-chip task-video', href: `/app?job=${encodeURIComponent(t.job_id)}&tab=tasks`,
        title: 'Open this video', text: `🎬 ${t.job_title || 'Video'}`,
      })
      : null;

    row.append(
      check,
      node('div', { class: 'action-details task-details' }, [
        node('div', {
          class: 'action-task-text task-text' + (done ? ' completed' : ''), text: t.text,
          title: 'Double-click to edit', on: { dblclick: () => editText(view, row, t) },
        }),
        node('div', { class: 'action-meta task-meta' }, [
          node('span', { class: 'action-tag', text: t.category || 'todo' }),
          priority,
          seek,
          video,
          status,
          assignee,
          node('label', { class: 'task-due' + (due ? ` due-${due}` : '') }, [
            node('span', { class: 'task-due-label', text: dueLabel || 'Due' }),
            dueInput,
          ]),
          gcal,
        ]),
      ]),
      node('div', { class: 'task-tools' }, [
        node('button', { class: 'auth-link', type: 'button', text: 'Edit', 'aria-label': 'Edit task text', 'data-field': 'edit', on: { click: () => editText(view, row, t) } }),
        node('button', { class: 'auth-link ann-delete', type: 'button', text: 'Delete', 'aria-label': 'Delete task', 'data-field': 'delete', on: { click: () => remove(view, t) } }),
      ]),
    );
    return row;
  }

  // Redraw one row in place, keeping focus where it was (e.g. Tab from the
  // owner box into the date box while the save is in flight).
  function replaceRow(view, list, t) {
    const old = q(`[data-id="${t.id}"]`, list);
    if (!old) return false;
    const focused = old.contains(document.activeElement) ? document.activeElement.dataset.field : null;
    const fresh = taskRow(view, t);
    old.replaceWith(fresh);
    if (focused) (q(`[data-field="${focused}"]`, fresh) || q('[data-field="due_date"]', fresh))?.focus();
    return true;
  }

  function syncPeople(tasks) {
    let list = q('#task-people');
    if (!list) { list = node('datalist', { id: 'task-people' }); document.body.append(list); }
    const names = [...new Set(tasks.map((t) => t.assignee).filter(Boolean))].sort();
    list.textContent = '';
    names.forEach((n) => list.append(node('option', { value: n })));
  }

  // ═══════════════════════════════════════════════════════
  //  The Tasks tab of one video
  // ═══════════════════════════════════════════════════════
  const panel = {
    jobId: null,
    tasks: [],
    filter: 'all',
    title: '',
    canSeek: true,
    showVideo: false,
    videoTitle() { return panel.title; },
    videoId() { return appState()?.videoId || null; },
    afterChange(t, changes) {
      if ('status' in changes && panel.filter !== 'all') renderPanelList();
      else if (!replaceRow(panel, q('#actions-list'), t)) renderPanelList();
      renderPanelBar();
    },
    afterDelete() { renderPanelList(); renderPanelBar(); },
  };

  function renderPanelShell() {
    const host = q('#tasks-toolbar');
    if (!host) return;
    host.textContent = '';
    host.classList.remove('hidden');
    const input = node('input', {
      class: 'task-field task-add-input', id: 'task-add-input', type: 'text', maxlength: '1000',
      placeholder: 'Add a task…', 'aria-label': 'New task',
    });
    host.append(
      node('div', { class: 'tasks-bar', id: 'tasks-bar' }),
      node('form', { class: 'task-add', on: { submit: (e) => { e.preventDefault(); addTask(input); } } }, [
        input,
        node('button', { class: 'toolbar-btn active', type: 'submit', id: 'task-add-btn', text: 'Add' }),
      ]),
    );
    if (!host.dataset.shielded) { shieldShortcuts(host); host.dataset.shielded = '1'; }
    const list = q('#actions-list');
    if (list && !list.dataset.shielded) { shieldShortcuts(list); list.dataset.shielded = '1'; }
  }

  function renderPanelBar() {
    const bar = q('#tasks-bar');
    if (!bar) return;
    const counts = { all: panel.tasks.length, open: 0, in_progress: 0, done: 0 };
    panel.tasks.forEach((t) => { counts[t.status] = (counts[t.status] || 0) + 1; });
    const count = q('#act-count');
    if (count) count.textContent = counts.open + counts.in_progress;

    const base = `/api/tasks/${encodeURIComponent(panel.jobId)}/export`;
    const dated = panel.tasks.filter((t) => t.due_date && t.status !== 'done').length;
    bar.textContent = '';
    bar.append(
      node('div', { class: 'task-filters', role: 'group', 'aria-label': 'Show' }, FILTERS.map(([key, label]) => node('button', {
        class: 'task-filter' + (panel.filter === key ? ' active' : ''), type: 'button',
        'aria-pressed': String(panel.filter === key), 'data-filter': key,
        on: { click: () => { panel.filter = key; renderPanelBar(); renderPanelList(); } },
      }, [node('span', { text: label }), node('span', { class: 'count', text: String(counts[key]) })]))),
      node('div', { class: 'notes-actions' }, [
        dated
          ? node('a', {
            class: 'toolbar-btn', id: 'tasks-ics', href: `${base}?format=ics`, download: true,
            title: `${dated} open task${dated === 1 ? '' : 's'} with a due date, for Google, Apple or Outlook Calendar`,
            text: '📅 Calendar (.ics)',
          })
          : node('button', {
            class: 'toolbar-btn', id: 'tasks-ics', type: 'button', disabled: true,
            title: 'Give a task a due date first', text: '📅 Calendar (.ics)',
          }),
        node('a', {
          class: 'toolbar-btn', id: 'tasks-csv', href: `${base}?format=csv`, download: true,
          title: 'For Google Sheets or Excel, or to import into Todoist, Notion or Trello', text: '⬇ CSV',
        }),
      ]),
    );
    syncPeople(panel.tasks);
  }

  function renderPanelList() {
    const list = q('#actions-list');
    if (!list) return;
    list.textContent = '';
    list.setAttribute('role', 'list');
    const shown = panel.tasks.filter((t) => panel.filter === 'all' || t.status === panel.filter);
    if (!shown.length) {
      list.append(node('div', { class: 'empty-state' }, [node('p', {
        text: panel.tasks.length ? `No tasks are ${STATUS[panel.filter].toLowerCase()}.` : 'No tasks yet. Add one above.',
      })]));
      return;
    }
    shown.forEach((t) => list.append(taskRow(panel, t)));
  }

  async function loadPanel(jobId) {
    let res;
    try { res = await api(`/api/tasks/${encodeURIComponent(jobId)}`); } catch (e) { return; }
    if (!res.ok || panel.jobId !== jobId) return; // keep the read-only AI list
    panel.tasks = (await res.json()).tasks || [];
    renderPanelBar();
    panel.animate = true;
    renderPanelList();
    panel.animate = false;
  }

  async function addTask(input) {
    const text = input.value.trim();
    if (!text) { input.focus(); return; }
    const btn = q('#task-add-btn');
    btn.disabled = true;
    try {
      const res = await api(`/api/tasks/${encodeURIComponent(panel.jobId)}`, 'POST', { text });
      if (!res.ok) { notify(await detail(res), 'error'); return; }
      panel.tasks.push(await res.json());
      input.value = '';
      if (panel.filter !== 'all' && panel.filter !== 'open') panel.filter = 'all';
      renderPanelBar();
      renderPanelList();
      input.focus();
    } catch (e) {
      notify('Could not reach the server', 'error');
    } finally {
      btn.disabled = false;
    }
  }

  // ═══════════════════════════════════════════════════════
  //  My tasks: every open task across the user's videos
  // ═══════════════════════════════════════════════════════
  const BUCKETS = [
    ['overdue', 'Overdue'], ['today', 'Today'], ['week', 'Next 7 days'],
    ['later', 'Later'], ['nodate', 'No due date'], ['done', 'Done'],
  ];

  function bucketOf(t) {
    if (t.status === 'done') return 'done';
    if (!t.due_date) return 'nodate';
    const now = today();
    if (t.due_date < now) return 'overdue';
    if (t.due_date === now) return 'today';
    return t.due_date <= addDays(now, 7) ? 'week' : 'later';
  }

  function mountMyTasks(host) {
    const mine = {
      tasks: [],
      showDone: false,
      seq: 0,
      canSeek: false,
      showVideo: true,
      videoTitle: (t) => t.job_title || 'Video',
      videoId: () => null,
      afterChange: () => render(),
      afterDelete: () => render(),
    };
    shieldShortcuts(host);

    const count = node('span', { class: 'mytasks-count', id: 'mytasks-count', text: 'Loading…' });
    const toggle = node('input', {
      type: 'checkbox', id: 'mytasks-done',
      on: { change: (e) => { mine.showDone = e.target.checked; load(); } },
    });
    const body = node('div', { class: 'mytasks-body', id: 'mytasks-body' });
    host.textContent = '';
    host.append(
      node('div', { class: 'mytasks-head' }, [
        node('h3', { class: 'mytasks-title', text: '✅ My tasks' }),
        count,
        node('label', { class: 'mytasks-toggle', for: 'mytasks-done' }, [toggle, node('span', { text: 'Show done' })]),
      ]),
      body,
    );

    function render() {
      const open = mine.tasks.filter((t) => t.status !== 'done');
      const overdue = open.filter((t) => bucketOf(t) === 'overdue').length;
      count.textContent = `${open.length} open` + (overdue ? ` · ${overdue} overdue` : '');
      count.classList.toggle('has-overdue', overdue > 0);
      syncPeople(mine.tasks);
      body.textContent = '';
      if (!mine.tasks.length) {
        body.append(node('p', { class: 'mytasks-empty', text: 'Nothing to do. Action items from your videos show up here as tasks.' }));
        return;
      }
      BUCKETS.forEach(([key, label]) => {
        const items = mine.tasks.filter((t) => bucketOf(t) === key);
        if (!items.length) return;
        const list = node('div', { class: 'actions-list mytasks-list', role: 'list' });
        items.forEach((t) => list.append(taskRow(mine, t)));
        body.append(node('section', { class: `mytasks-group group-${key}` }, [
          node('h4', { class: 'mytasks-group-title' }, [node('span', { text: label }), node('span', { class: 'count', text: String(items.length) })]),
          list,
        ]));
      });
    }

    // Tasks finished here stay on screen in "Done" (so a misclick can be
    // undone) until the next load; "Show done" loads every finished task.
    async function load() {
      const seq = ++mine.seq;
      try {
        const res = await api(`/api/tasks${mine.showDone ? '?include_done=true' : ''}`);
        if (!res.ok) throw new Error(String(res.status));
        const tasks = (await res.json()).tasks || [];
        if (seq !== mine.seq) return; // a newer load (toggle clicked again) wins
        mine.tasks = tasks;
        mine.animate = true;
        render();
        mine.animate = false;
      } catch (e) {
        count.textContent = 'Could not load tasks';
      }
    }
    load();
    return { reload: load };
  }

  // ─── Entry points ────────────────────────────────────────
  let deepLinked = false;
  window.TasksPanel = {
    onResults(data) {
      const s = appState();
      if (!s || !s.jobId || !data) {
        q('#tasks-toolbar')?.classList.add('hidden');
        return;
      }
      panel.jobId = s.jobId;
      panel.title = data.title || 'Video';
      panel.filter = 'all';
      panel.tasks = [];
      renderPanelShell();
      loadPanel(s.jobId);
      // /app?job=…&tab=tasks (links from My tasks) opens this tab once.
      if (!deepLinked && new URLSearchParams(location.search).get('tab') === 'tasks') {
        deepLinked = true;
        q('#rtab-actions')?.click();
      }
    },
    mountMyTasks,
  };
})();
