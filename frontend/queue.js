/**
 * VideoNotes AI — "In progress" on the History page.
 *
 * Lists the caller's videos that are waiting, processing or failed (they
 * survive a server restart), with Cancel and Try again. Refreshes every few
 * seconds while something is moving, and reloads the history grid when a
 * video finishes.
 */
(function () {
  'use strict';

  const POLL_MS = 3000;       // while something is waiting or processing
  const IDLE_POLL_MS = 10000; // only failed ones left: they can be retried elsewhere
  let panel = null;
  let timer = null;
  let listed = new Map();  // id -> job, as shown at the last refresh
  const removed = new Set(); // cancelled or removed from this page: gone, not finished

  function el(tag, attrs, children) {
    const node = document.createElement(tag);
    Object.entries(attrs || {}).forEach(([k, v]) => {
      if (k === 'text') node.textContent = v;
      else if (k === 'on') Object.entries(v).forEach(([evt, fn]) => node.addEventListener(evt, fn));
      else node.setAttribute(k, v);
    });
    (children || []).forEach(c => c && node.appendChild(c));
    return node;
  }

  function note(msg, type) {
    if (typeof window.toast === 'function') window.toast(msg, type);
  }

  async function act(job, action) {
    if (action === 'cancel') {
      const what = job.stage === 'failed' ? 'Remove this failed video and its upload?' : 'Cancel this video? What was uploaded or processed so far is deleted.';
      if (!confirm(what)) return;
    }
    try {
      const res = await fetch(`/api/jobs/${encodeURIComponent(job.job_id)}/${action}`, { method: 'POST' });
      if (!res.ok) {
        let detail = '';
        try { detail = (await res.json()).detail; } catch (e) { /* not JSON */ }
        throw new Error(typeof detail === 'string' && detail ? detail : `Request failed (${res.status})`);
      }
      if (action === 'cancel') removed.add(job.job_id);
      note(action === 'retry' ? 'Trying again.' : (job.stage === 'failed' ? 'Removed.' : 'Cancelled.'), 'info');
    } catch (err) {
      note(err.message, 'error');
    }
    refresh();
  }

  function item(job) {
    const failed = job.stage === 'failed';
    const waiting = job.stage === 'queued';
    const pct = Math.max(0, Math.min(100, job.progress || 0));
    const actions = el('div', { class: 'queue-actions' }, [
      failed && job.can_retry ? el('button', { type: 'button', class: 'job-action', text: '↻ Try again', on: { click: () => act(job, 'retry') } }) : null,
      el('button', { type: 'button', class: 'job-action danger', text: failed ? 'Remove' : 'Cancel', on: { click: () => act(job, 'cancel') } }),
    ]);
    return el('li', { class: 'queue-item' + (failed ? ' failed' : '') }, [
      el('div', { class: 'queue-main' }, [
        el('a', { class: 'queue-label', href: `/app?job=${encodeURIComponent(job.job_id)}`, text: job.label || 'Video', title: job.label || '' }),
        el('div', { class: 'queue-msg', text: failed ? (job.error || 'Processing failed.') + (job.can_retry ? '' : ' Upload it again to retry.') : job.message || (waiting ? 'Waiting…' : 'Processing…') }),
        failed ? null : el('div', { class: 'queue-bar', role: 'progressbar', 'aria-valuenow': String(pct), 'aria-valuemin': '0', 'aria-valuemax': '100' }, [
          el('div', { class: 'queue-bar-fill' + (waiting ? ' waiting' : ''), style: `width:${waiting ? 100 : pct}%` }),
        ]),
      ]),
      actions,
    ]);
  }

  function render(jobs) {
    panel.textContent = '';
    if (!jobs.length) { panel.classList.add('hidden'); return; }
    const active = jobs.filter(j => j.stage !== 'failed').length;
    const failed = jobs.length - active;
    const count = [active && `${active} processing or waiting`, failed && `${failed} failed`].filter(Boolean).join(' · ');
    const toggle = active && window.VNNotify?.supported
      ? el('button', { type: 'button', class: 'job-action queue-notify' }) : null;
    panel.appendChild(el('div', { class: 'mytasks-head' }, [
      el('h3', { class: 'mytasks-title', text: '⏳ In progress' }),
      el('span', { class: 'mytasks-count', text: count }),
      toggle,
    ]));
    if (toggle) window.VNNotify.bindToggle(toggle);
    panel.appendChild(el('ul', { class: 'queue-list' }, jobs.map(item)));
    panel.classList.remove('hidden');
  }

  async function notifyIfDone(id, job) {
    if (!window.VNNotify?.on) return;
    try {
      const res = await fetch(`/api/status-poll/${encodeURIComponent(id)}`);
      if (res.ok && (await res.json()).stage === 'completed') {
        window.VNNotify.show('Your notes are ready', job?.label || '', id);
      }
    } catch (e) { /* no notification */ }
  }

  async function refresh() {
    clearTimeout(timer);
    let data;
    try {
      const res = await fetch('/api/queue');
      if (!res.ok) return;
      data = await res.json();
    } catch (e) {
      timer = setTimeout(refresh, POLL_MS * 3);
      return;
    }
    const ids = new Set(data.jobs.map(j => j.job_id));
    const active = data.jobs.some(j => j.stage !== 'failed');
    // Gone since last time and not removed here: finished (or cancelled in another tab).
    const finished = [...listed.keys()].filter(id => !ids.has(id) && !removed.has(id));
    data.jobs.forEach(job => {
      const before = listed.get(job.job_id);
      if (before && before.stage !== 'failed' && job.stage === 'failed') {
        window.VNNotify?.show('Processing failed', `${job.label}: ${job.error || ''}`, job.job_id);
      }
    });
    finished.forEach(id => notifyIfDone(id, listed.get(id)));
    listed = new Map(data.jobs.map(j => [j.job_id, j]));
    render(data.jobs);
    if (finished.length) {
      if (typeof window.loadHistory === 'function') window.loadHistory();
      document.dispatchEvent(new CustomEvent('vn:jobs-finished', { detail: { ids: finished } }));
    }
    if (active) timer = setTimeout(refresh, POLL_MS);
    else if (data.jobs.length) timer = setTimeout(refresh, IDLE_POLL_MS);
  }

  function start() {
    panel = document.getElementById('queue-panel');
    if (!panel) return;
    Promise.resolve(window.VNAuth?.ready).then(refresh);
    window.VNQueue = { refresh };
    // A video started or retried in another tab shows up on return.
    document.addEventListener('visibilitychange', () => { if (!document.hidden) refresh(); });
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start);
  else start();
})();
