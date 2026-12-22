/**
 * VideoNotes AI — exam mode: closed-book practice exams, graded on the
 * server, with per-topic mastery and weak-topic practice.
 *
 * App page: the 📝 Exam toolbar button (or /app?job=…&tab=exam) opens it.
 * History page: ExamMode.mountWeakTopics(el) lists weak topics everywhere.
 * Borrows app.js globals only when present: state, toast, seekVideo.
 */
(function () {
  'use strict';

  const COUNTS = [5, 10, 15, 20];
  const LEVEL_LABEL = { weak: 'Needs work', fair: 'Getting there', strong: 'Strong', new: 'Not enough answers' };
  const MODE_LABEL = { all: 'Exam', weak: 'Weak-topic practice' };

  // ─── Small helpers ───────────────────────────────────────
  const q = (sel, root) => (root || document).querySelector(sel);
  const appState = () => (typeof state !== 'undefined' ? state : null);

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

  function clock(sec) {
    sec = Math.max(0, Math.round(sec));
    const m = Math.floor(sec / 60), s = String(sec % 60).padStart(2, '0');
    return `${m}:${s}`;
  }
  function duration(sec) {
    sec = Math.max(0, Math.round(sec));
    const m = Math.floor(sec / 60), s = sec % 60;
    return m ? `${m}m ${s}s` : `${s}s`;
  }
  const when = (ts) => new Date(ts * 1000).toLocaleString(undefined, { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' });
  const pct = (x) => `${Math.round(x * 100)}%`;

  function seekButton(seconds, label) {
    if (seconds == null || typeof window.seekVideo !== 'function') return null;
    return node('button', {
      class: 'exam-chip exam-seek', type: 'button', title: 'Rewatch this part of the video',
      text: `▸ ${label || 'Rewatch'} ${clock(seconds)}`,
      on: { click: () => { leaveClosedBook(); window.seekVideo(seconds); } },
    });
  }

  // ═══════════════════════════════════════════════════════
  //  State
  // ═══════════════════════════════════════════════════════
  const ex = {
    jobId: null,
    screen: 'closed',     // closed | overview | exam | results
    overview: null,
    attempt: null,        // the attempt being taken
    answers: {},          // qid -> option index
    index: 0,
    deadline: null,       // client-clock seconds, timed exams only
    timer: null,
    submitting: false,
    count: 10,
    timed: false,
    reviewWrongOnly: false,
  };

  const root = () => q('#exam-root');
  const saveKey = () => `vn_exam_${ex.jobId}_${ex.attempt?.attempt_id}`;

  function persist() {
    try { localStorage.setItem(saveKey(), JSON.stringify({ answers: ex.answers, index: ex.index })); } catch (e) { /* best-effort */ }
  }
  function restore() {
    try {
      const saved = JSON.parse(localStorage.getItem(saveKey()) || 'null');
      if (saved && typeof saved.answers === 'object') {
        ex.answers = saved.answers;
        ex.index = Math.min(Number(saved.index) || 0, ex.attempt.questions.length - 1);
      }
    } catch (e) { /* corrupt: start clean */ }
  }

  // Closed book: while an exam runs, the notes, video and chat are hidden.
  function enterClosedBook() {
    document.body.classList.add('exam-active');
    q('#exam-section')?.scrollIntoView({ block: 'start' });
  }
  function leaveClosedBook() {
    document.body.classList.remove('exam-active');
  }

  function stopTimer() {
    clearInterval(ex.timer);
    ex.timer = null;
  }

  // ═══════════════════════════════════════════════════════
  //  Overview
  // ═══════════════════════════════════════════════════════
  async function open() {
    const s = appState();
    if (!s || !s.jobId) return;
    ex.jobId = s.jobId;
    q('#exam-section')?.classList.remove('hidden');
    await showOverview();
    q('#exam-section')?.scrollIntoView({ behavior: 'smooth', block: 'start' });
  }

  async function showOverview() {
    stopTimer();
    leaveClosedBook();
    ex.screen = 'overview';
    const host = root();
    host.textContent = '';
    host.append(node('p', { class: 'exam-muted', text: 'Loading…' }));
    let res;
    try { res = await api(`/api/exam/${encodeURIComponent(ex.jobId)}`); } catch (e) { res = null; }
    if (!res || !res.ok) {
      host.textContent = '';
      host.append(header(), node('p', { class: 'exam-muted', text: 'Could not load exam mode. Try again.' }));
      return;
    }
    ex.overview = await res.json();
    renderOverview();
  }

  function header(extra) {
    return node('div', { class: 'exam-head' }, [
      node('div', {}, [
        node('h3', { class: 'exam-title', text: '📝 Exam mode' }),
        node('p', { class: 'exam-muted', text: 'Closed-book practice: the notes and video hide while you answer. Your topics are tracked so you know what to revise.' }),
      ]),
      extra || node('button', {
        class: 'toolbar-btn exam-close', type: 'button', 'aria-label': 'Close exam mode', text: '✕',
        on: { click: close },
      }),
    ]);
  }

  function renderOverview() {
    const o = ex.overview;
    const host = root();
    host.textContent = '';
    host.append(header());

    if (o.in_progress) {
      const ip = o.in_progress;
      host.append(node('div', { class: 'exam-banner', role: 'status' }, [
        node('p', { text: `You have an unfinished ${MODE_LABEL[ip.mode].toLowerCase()} (${ip.total} questions, started ${when(ip.started_at)}). Starting a new one replaces it.` }),
        node('button', { class: 'toolbar-btn active', type: 'button', id: 'exam-resume', text: 'Resume', on: { click: () => resume(ip.id) } }),
      ]));
    }

    // Topics
    const topics = o.topics || [];
    const topicBox = node('section', { class: 'exam-block', 'aria-labelledby': 'exam-topics-h' }, [
      node('h4', { class: 'exam-h', id: 'exam-topics-h', text: 'Your topics' }),
    ]);
    if (!topics.length) {
      topicBox.append(node('p', { class: 'exam-muted', text: 'Take your first exam to see which topics you know and which need work.' }));
    } else {
      const list = node('ul', { class: 'exam-topics', id: 'exam-topics' });
      topics.forEach((t) => list.append(topicRow(t)));
      topicBox.append(list);
    }
    host.append(topicBox);

    // Start
    const weakQs = o.bank ? o.bank.weak_questions : 0;
    const hasWeak = topics.some((t) => t.level === 'weak');
    const counts = node('div', { class: 'exam-seg', role: 'radiogroup', 'aria-label': 'Number of questions' },
      COUNTS.map((n) => node('label', { class: 'exam-seg-item' }, [
        node('input', {
          type: 'radio', name: 'exam-count', value: String(n), checked: ex.count === n,
          on: { change: () => { ex.count = n; } },
        }),
        node('span', { text: String(n) }),
      ])));
    const timed = node('label', { class: 'exam-check' }, [
      node('input', { type: 'checkbox', id: 'exam-timed', checked: ex.timed, on: { change: (e) => { ex.timed = e.target.checked; } } }),
      node('span', { text: 'Timed — 1 minute per question' }),
    ]);
    let weakTitle = 'Practise only the topics you got wrong';
    if (!hasWeak) weakTitle = 'No weak topics yet: take an exam first';
    else if (!weakQs) weakTitle = 'Your weak topics came from older questions: take a regular exam first';
    host.append(node('section', { class: 'exam-block' }, [
      node('h4', { class: 'exam-h', text: 'Start' }),
      node('div', { class: 'exam-start-row' }, [node('span', { class: 'exam-label', text: 'Questions' }), counts, timed]),
      node('div', { class: 'exam-actions' }, [
        node('button', { class: 'toolbar-btn active', type: 'button', id: 'exam-start', text: 'Start exam', on: { click: () => begin('all', false) } }),
        node('button', {
          class: 'toolbar-btn', type: 'button', id: 'exam-weak', disabled: !(hasWeak && weakQs) || null, title: weakTitle,
          text: hasWeak && weakQs ? `🎯 Practise weak topics · ${weakQs}` : '🎯 Practise weak topics',
          on: { click: () => begin('weak', false) },
        }),
        o.bank ? node('button', {
          class: 'auth-link exam-fresh', type: 'button', id: 'exam-fresh',
          title: 'Questions are written once per video. This asks the AI for a new set.',
          text: '↻ New questions', on: { click: () => begin('all', true) },
        }) : null,
      ]),
      node('p', { class: 'exam-muted exam-small', text: o.bank
        ? `${o.bank.size} questions in this video's bank. Ones you got wrong come back first.`
        : 'The first exam asks the AI to write questions from your notes. That takes a few seconds.' }),
    ]));

    // History
    if (o.attempts?.length) {
      const list = node('ol', { class: 'exam-history', id: 'exam-history' });
      o.attempts.forEach((a) => list.append(node('li', { class: 'exam-hist-row' }, [
        node('div', { class: 'exam-hist-bar', 'aria-hidden': 'true' }, [node('span', { style: `width:${a.percent}%`, class: scoreClass(a.percent) })]),
        node('span', { class: 'exam-hist-score', text: `${a.percent}%` }),
        node('span', { class: 'exam-muted', text: `${a.correct}/${a.total} · ${duration(a.duration)} · ${when(a.submitted_at)}${a.mode === 'weak' ? ' · weak topics' : ''}` }),
        node('button', { class: 'auth-link', type: 'button', text: 'Review', on: { click: () => review(a.id) } }),
      ])));
      host.append(node('section', { class: 'exam-block' }, [node('h4', { class: 'exam-h', text: 'Past attempts' }), list]));
    }
  }

  const scoreClass = (p) => (p >= 80 ? 'good' : p >= 60 ? 'fair' : 'poor');
  // Same bands as the server's topic levels (60% / 80%), for one attempt.
  const band = (correct, total) => ({ good: 'strong', fair: 'fair', poor: 'weak' })[scoreClass((100 * correct) / total)];

  function topicRow(t) {
    return node('li', { class: `exam-topic level-${t.level}` }, [
      node('div', { class: 'exam-topic-main' }, [
        node('span', { class: 'exam-topic-name', text: t.topic }),
        node('span', { class: `exam-level level-${t.level}`, text: LEVEL_LABEL[t.level] }),
      ]),
      node('div', { class: 'exam-meter', role: 'img', 'aria-label': `${t.correct} of ${t.answered} correct` }, [
        node('span', { style: `width:${Math.round(t.accuracy * 100)}%` }),
      ]),
      node('span', { class: 'exam-topic-score', text: `${t.correct}/${t.answered} · ${pct(t.accuracy)}` }),
      seekButton(t.seconds),
    ]);
  }

  // ═══════════════════════════════════════════════════════
  //  Taking an exam
  // ═══════════════════════════════════════════════════════
  async function begin(mode, fresh) {
    if (ex.overview?.in_progress && !confirm('Replace your unfinished exam with a new one?')) return;
    const btns = root().querySelectorAll('button');
    btns.forEach((b) => { b.disabled = true; });
    const startBtn = q('#exam-start');
    if (startBtn) startBtn.textContent = fresh || !ex.overview?.bank ? 'Writing questions…' : 'Starting…';
    let res;
    try {
      res = await api(`/api/exam/${encodeURIComponent(ex.jobId)}/start`, 'POST', {
        count: mode === 'weak' ? 20 : ex.count, mode, timed: ex.timed, fresh,
      });
    } catch (e) { res = null; }
    if (!res || !res.ok) {
      notify(res ? await detail(res) : 'Could not reach the server', 'error');
      showOverview();
      return;
    }
    takeAttempt(await res.json());
  }

  async function resume(attemptId) {
    const res = await api(`/api/exam/${encodeURIComponent(ex.jobId)}/attempts/${attemptId}`);
    if (!res.ok) { notify(await detail(res), 'error'); showOverview(); return; }
    const data = await res.json();
    if (data.status === 'submitted') showResults(data);
    else takeAttempt(data, true);
  }

  function takeAttempt(attempt, resuming) {
    ex.attempt = attempt;
    ex.answers = {};
    ex.index = 0;
    ex.screen = 'exam';
    if (resuming) restore();
    ex.deadline = null;
    if (attempt.time_limit) {
      const used = attempt.server_time - attempt.started_at;
      ex.deadline = Date.now() / 1000 + (attempt.time_limit - used);
    }
    enterClosedBook();
    renderQuestion();
    stopTimer();
    if (ex.deadline) {
      ex.timer = setInterval(tick, 500);
      tick();
    }
  }

  function tick() {
    const el = q('#exam-timer');
    const left = ex.deadline - Date.now() / 1000;
    if (el) {
      el.textContent = `⏱ ${clock(left)}`;
      el.classList.toggle('is-low', left <= 60);
    }
    if (left <= 0 && !ex.submitting) {
      stopTimer();
      notify("Time's up: your answers were submitted", 'info');
      submit(true);
    }
  }

  function renderQuestion() {
    const a = ex.attempt;
    const item = a.questions[ex.index];
    const total = a.questions.length;
    const answered = Object.keys(ex.answers).length;
    const last = ex.index === total - 1;
    const host = root();
    host.textContent = '';

    const options = node('div', { class: 'exam-options', role: 'radiogroup', 'aria-labelledby': 'exam-q-text' },
      item.options.map((text, i) => {
        const id = `exam-opt-${i}`;
        const input = node('input', {
          type: 'radio', name: 'exam-option', id, value: String(i), checked: ex.answers[item.qid] === i,
          on: { change: () => choose(i) },
        });
        return node('label', { class: 'exam-option' + (ex.answers[item.qid] === i ? ' is-chosen' : ''), for: id }, [
          input,
          node('span', { class: 'exam-key', text: String.fromCharCode(65 + i), 'aria-hidden': 'true' }),
          node('span', { class: 'exam-option-text', text }),
        ]);
      }));

    const dots = node('div', { class: 'exam-dots', role: 'group', 'aria-label': 'Jump to question' },
      a.questions.map((qq, i) => node('button', {
        type: 'button',
        class: 'exam-dot' + (i === ex.index ? ' is-current' : '') + (qq.qid in ex.answers ? ' is-answered' : ''),
        'aria-label': `Question ${i + 1}${qq.qid in ex.answers ? ', answered' : ''}`,
        'aria-current': i === ex.index ? 'step' : null,
        text: String(i + 1),
        on: { click: () => go(i) },
      })));

    host.append(
      node('div', { class: 'exam-topbar' }, [
        node('span', { class: 'exam-progress-text', id: 'exam-progress', text: `Question ${ex.index + 1} of ${total} · ${answered} answered` }),
        ex.deadline ? node('span', { class: 'exam-timer', id: 'exam-timer', role: 'timer', 'aria-live': 'off' }) : null,
        node('button', { class: 'auth-link', type: 'button', id: 'exam-leave', text: 'Leave', title: 'Your answers are kept: resume from Exam mode', on: { click: leave } }),
      ]),
      node('div', { class: 'exam-progress', 'aria-hidden': 'true' }, [node('span', { style: `width:${(answered / total) * 100}%` })]),
      node('h3', { class: 'exam-question', id: 'exam-q-text', tabindex: '-1', text: item.question }),
      options,
      node('p', { class: 'exam-muted exam-small exam-keys-hint', text: 'Keys: A–D or 1–4 to answer · ← → for the previous or next question · Enter for next' }),
      node('div', { class: 'exam-nav' }, [
        node('button', { class: 'toolbar-btn', type: 'button', id: 'exam-prev', disabled: ex.index === 0, text: '← Previous', on: { click: () => go(ex.index - 1) } }),
        dots,
        last
          ? node('button', { class: 'toolbar-btn active', type: 'button', id: 'exam-submit', text: 'Submit exam', on: { click: () => submit(false) } })
          : node('button', { class: 'toolbar-btn active', type: 'button', id: 'exam-next', text: 'Next →', on: { click: () => go(ex.index + 1) } }),
      ]),
      last ? null : node('div', { class: 'exam-submit-early' }, [
        node('button', { class: 'auth-link', type: 'button', text: 'Submit now', on: { click: () => submit(false) } }),
      ]),
    );
    if (ex.deadline) tick();
  }

  function choose(i) {
    const item = ex.attempt.questions[ex.index];
    ex.answers[item.qid] = i;
    persist();
    renderQuestion();
    q(`#exam-opt-${i}`)?.focus();
  }

  function go(i) {
    if (i < 0 || i >= ex.attempt.questions.length) return;
    ex.index = i;
    persist();
    renderQuestion();
    q('#exam-q-text')?.focus();
  }

  function leave() {
    stopTimer();
    persist();
    showOverview();
  }

  async function submit(auto) {
    if (ex.submitting) return;
    const total = ex.attempt.questions.length;
    const missing = total - Object.keys(ex.answers).length;
    if (!auto && missing > 0 && !confirm(`${missing} question${missing === 1 ? ' is' : 's are'} unanswered and will count as wrong. Submit anyway?`)) return;
    ex.submitting = true;
    stopTimer();
    const btn = q('#exam-submit');
    if (btn) { btn.disabled = true; btn.textContent = 'Submitting…'; }
    const id = ex.attempt.attempt_id;
    try {
      let res = await api(`/api/exam/${encodeURIComponent(ex.jobId)}/attempts/${id}/submit`, 'POST', { answers: ex.answers });
      if (res.status === 409) res = await api(`/api/exam/${encodeURIComponent(ex.jobId)}/attempts/${id}`); // another tab won
      if (!res.ok) {
        notify(await detail(res), 'error');
        if (btn) { btn.disabled = false; btn.textContent = 'Submit exam'; }
        return;
      }
      try { localStorage.removeItem(saveKey()); } catch (e) { /* ignore */ }
      showResults(await res.json());
    } catch (e) {
      notify('Could not reach the server. Your answers are kept: submit again when you are back online.', 'error');
      if (btn) { btn.disabled = false; btn.textContent = 'Submit exam'; }
    } finally {
      ex.submitting = false;
    }
  }

  // Keyboard while answering. Ignored when focus is in a text field.
  document.addEventListener('keydown', (e) => {
    if (ex.screen !== 'exam' || e.ctrlKey || e.metaKey || e.altKey) return;
    if (e.target.matches?.('input[type="text"], textarea, select, [contenteditable]')) return;
    const item = ex.attempt.questions[ex.index];
    const key = e.key.toUpperCase();
    let pick = null;
    if (/^[1-6]$/.test(key)) pick = Number(key) - 1;
    else if (/^[A-F]$/.test(key)) pick = key.charCodeAt(0) - 65;
    if (pick != null && pick < item.options.length) { e.preventDefault(); choose(pick); return; }
    // On a focused radio the browser would use ← → to change the answer;
    // here they always move between questions (↑ ↓ still pick options).
    if (e.key === 'ArrowRight') { e.preventDefault(); go(ex.index + 1); }
    else if (e.key === 'ArrowLeft') { e.preventDefault(); go(ex.index - 1); }
    else if (e.key === 'Enter' && !e.target.matches?.('button, a')) {
      e.preventDefault();
      if (ex.index === ex.attempt.questions.length - 1) submit(false); else go(ex.index + 1);
    }
  });

  // ═══════════════════════════════════════════════════════
  //  Results
  // ═══════════════════════════════════════════════════════
  async function review(attemptId) {
    const res = await api(`/api/exam/${encodeURIComponent(ex.jobId)}/attempts/${attemptId}`);
    if (!res.ok) { notify(await detail(res), 'error'); return; }
    showResults(await res.json());
  }

  function showResults(r) {
    stopTimer();
    leaveClosedBook();
    ex.screen = 'results';
    ex.reviewWrongOnly = false;
    if (ex.overview) ex.overview.in_progress = null; // this attempt is finished now
    ex.results = r;
    renderResults();
    q('#exam-section')?.scrollIntoView({ block: 'start' });
  }

  function renderResults() {
    const r = ex.results;
    const host = root();
    host.textContent = '';
    const wrong = r.questions.filter((x) => !x.correct).length;
    const weakNow = (r.topic_stats || []).some((t) => t.level === 'weak');

    host.append(
      header(node('button', { class: 'toolbar-btn', type: 'button', text: '← Exam mode', on: { click: showOverview } })),
      node('div', { class: 'exam-score' }, [
        node('div', { class: `exam-score-ring ${scoreClass(r.percent)}`, style: `--p:${r.percent}`, role: 'img', 'aria-label': `Score ${r.percent} percent` }, [
          node('span', { class: 'exam-score-num', id: 'exam-score', text: `${r.percent}%` }),
        ]),
        node('div', { class: 'exam-score-text' }, [
          node('p', { class: 'exam-score-main', text: `${r.correct} of ${r.total} correct` }),
          node('p', { class: 'exam-muted', text: `${MODE_LABEL[r.mode]} · ${duration(r.duration)}${r.time_limit ? ` of ${duration(r.time_limit)}` : ''} · ${when(r.submitted_at)}` }),
          r.overtime ? node('p', { class: 'exam-overtime', text: 'Submitted after the time ran out.' }) : null,
        ]),
      ]),
      node('section', { class: 'exam-block' }, [
        node('h4', { class: 'exam-h', text: 'By topic, this attempt' }),
        node('ul', { class: 'exam-topics compact' }, r.topics.map((t) => node('li', { class: `exam-topic level-${band(t.correct, t.total)}` }, [
          node('div', { class: 'exam-topic-main' }, [node('span', { class: 'exam-topic-name', text: t.topic })]),
          node('div', { class: 'exam-meter' }, [node('span', { style: `width:${Math.round((t.correct / t.total) * 100)}%` })]),
          node('span', { class: 'exam-topic-score', text: `${t.correct}/${t.total}` }),
        ]))),
      ]),
      node('div', { class: 'exam-actions' }, [
        weakNow ? node('button', { class: 'toolbar-btn active', type: 'button', id: 'exam-practise-weak', text: '🎯 Practise weak topics', on: { click: () => begin('weak', false) } }) : null,
        node('button', { class: 'toolbar-btn' + (weakNow ? '' : ' active'), type: 'button', id: 'exam-again', text: 'New exam', on: { click: () => begin('all', false) } }),
      ]),
    );

    const filter = node('div', { class: 'exam-review-head' }, [
      node('h4', { class: 'exam-h', text: 'Review' }),
      wrong ? node('label', { class: 'exam-check' }, [
        node('input', { type: 'checkbox', id: 'exam-wrong-only', checked: ex.reviewWrongOnly, on: { change: (e) => { ex.reviewWrongOnly = e.target.checked; renderReviewList(); } } }),
        node('span', { text: `Only the ${wrong} I got wrong` }),
      ]) : null,
    ]);
    host.append(node('section', { class: 'exam-block' }, [filter, node('ol', { class: 'exam-review', id: 'exam-review' })]));
    renderReviewList();
  }

  function renderReviewList() {
    const list = q('#exam-review');
    list.textContent = '';
    ex.results.questions.forEach((item, n) => {
      if (ex.reviewWrongOnly && item.correct) return;
      const verdict = item.correct ? 'correct' : item.chosen == null ? 'skipped' : 'wrong';
      list.append(node('li', { class: `exam-review-item is-${verdict}`, value: String(n + 1) }, [
        node('div', { class: 'exam-review-top' }, [
          node('p', { class: 'exam-review-q', text: item.question }),
          node('span', { class: `exam-verdict is-${verdict}`, text: { correct: '✓ Correct', wrong: '✗ Wrong', skipped: '— Skipped' }[verdict] }),
        ]),
        node('ul', { class: 'exam-review-opts' }, item.options.map((opt, i) => {
          const isAnswer = i === item.answer, isChosen = i === item.chosen;
          let tag = null;
          if (isAnswer) tag = isChosen ? 'Your answer' : 'Correct answer';
          else if (isChosen) tag = 'Your answer';
          return node('li', { class: 'exam-review-opt' + (isAnswer ? ' is-answer' : '') + (isChosen && !isAnswer ? ' is-miss' : '') }, [
            node('span', { class: 'exam-key', text: String.fromCharCode(65 + i) }),
            node('span', { text: opt }),
            tag ? node('span', { class: 'exam-opt-tag', text: tag }) : null,
          ]);
        })),
        item.explanation ? node('p', { class: 'exam-explain', text: item.explanation }) : null,
        node('div', { class: 'exam-review-meta' }, [
          node('span', { class: 'exam-chip', text: item.topic }),
          seekButton(item.seconds),
        ]),
      ]));
    });
  }

  function close() {
    stopTimer();
    leaveClosedBook();
    ex.screen = 'closed';
    q('#exam-section')?.classList.add('hidden');
  }

  // ═══════════════════════════════════════════════════════
  //  History page: weak topics across every video
  // ═══════════════════════════════════════════════════════
  async function mountWeakTopics(host) {
    let res;
    try { res = await api('/api/exam-topics'); } catch (e) { return; }
    if (!res.ok) return;
    const topics = (await res.json()).topics || [];
    host.textContent = '';
    if (!topics.length) { host.classList.add('hidden'); return; }
    host.classList.remove('hidden');
    host.append(
      node('div', { class: 'mytasks-head' }, [
        node('h3', { class: 'mytasks-title', text: '🎯 Weak topics' }),
        node('span', { class: 'mytasks-count', text: 'From your exams, weakest first' }),
      ]),
      node('ul', { class: 'exam-topics exam-weak-list' }, topics.slice(0, 12).map((t) => node('li', { class: 'exam-topic level-weak' }, [
        node('div', { class: 'exam-topic-main' }, [
          node('span', { class: 'exam-topic-name', text: t.topic }),
          node('span', { class: 'exam-muted exam-small', text: t.job_title }),
        ]),
        node('div', { class: 'exam-meter' }, [node('span', { style: `width:${Math.round(t.accuracy * 100)}%` })]),
        node('span', { class: 'exam-topic-score', text: `${t.correct}/${t.answered} · ${pct(t.accuracy)}` }),
        node('a', { class: 'exam-chip exam-practise-link', href: `/app?job=${encodeURIComponent(t.job_id)}&tab=exam`, text: 'Practise →' }),
      ]))),
    );
  }

  // ─── Entry points ────────────────────────────────────────
  let deepLinked = false;
  window.ExamMode = {
    open,
    mountWeakTopics,
    // Called by app.js after results render: a new video closes the old exam.
    onResults() {
      const s = appState();
      if (ex.screen !== 'closed' && s?.jobId !== ex.jobId) close();
      if (s?.jobId && !deepLinked && new URLSearchParams(location.search).get('tab') === 'exam') {
        deepLinked = true;
        open();
      }
    },
  };
  document.addEventListener('DOMContentLoaded', () => {
    q('#btn-exam')?.addEventListener('click', open);
  });
})();
