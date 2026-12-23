/**
 * VideoNotes AI — Frontend Application Logic v5
 * Features: Toast system, onboarding tour, share links, email modal,
 * Notion export, note style selector, quotes tab, PDF fix, history nav,
 * dark/light persistence, full mobile support, keyboard shortcuts.
 */

// ─── State ──────────────────────────────────────────────
const state = {
  jobId: null,
  inputMode: 'url',
  language: 'en',
  noteStyle: 'standard',
  chatLanguage: 'en',
  pollInterval: null,
  results: null,
  recording: false,
  mediaRecorder: null,
  recordChunks: [],
  recordTimer: null,
  recordSeconds: 0,
  videoId: null,
  player: null,
  chatBusy: false,
  voiceRecorder: null,
  voiceChunks: [],
  voiceRecording: false,
  maxUploadMb: 500, // the server's default until /api/limits answers
};

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => document.querySelectorAll(sel);

// ─── Init ───────────────────────────────────────────────
document.addEventListener('DOMContentLoaded', () => {
  setupThemeToggle();
  setupInputTabs();
  setupLanguageToggle();
  setupNoteStyleSelector();
  setupFileUpload();
  setupProcessButton();
  setupNotify();
  setupResultTabs();
  setupChat();
  setupExport();
  setupToolbar();
  setupRecording();
  setupKeyboardShortcuts();
  // A share link is a read-only view for someone who may have no account.
  if (window.VNAuth?.isSharePage) {
    loadSharedResults(window.VNAuth.shareToken);
    return;
  }
  checkOnboarding();
  loadLimits();

  // Load existing job from URL if present
  const params = new URLSearchParams(window.location.search);
  const existingJob = params.get('job');
  if (existingJob) {
    state.jobId = existingJob;
    $('#input-section').classList.add('hidden');
    $('#processing-section').classList.remove('hidden');
    // Wait for the session check so a signed-out visit shows the sign-in
    // screen instead of a "failed to load" error behind it.
    Promise.resolve(window.VNAuth?.ready).then(openExistingJob);
  }
});

// ─── Shared (read-only) view ─────────────────────────────
// state.jobId stays null here on purpose: the quotes, mind map, slides and
// tone loaders all bail out without it, and they need an account anyway.
async function loadSharedResults(token) {
  $('#input-section')?.classList.add('hidden');
  try {
    const res = await fetch(`/api/share/${encodeURIComponent(token)}/result`);
    if (!res.ok) throw new Error('not found');
    const data = await res.json();
    state.results = data;
    renderResults(data);
    ['summary-section', 'results-section'].forEach(showSection);
    ['mynotes', 'quotes', 'mindmap', 'slides', 'emotion'].forEach((t) => $(`#rtab-${t}`)?.classList.add('hidden'));
    const banner = document.createElement('div');
    banner.className = 'share-banner';
    banner.innerHTML = 'You are viewing shared notes (read-only). <a href="/app">Make your own with VideoNotes AI →</a>';
    $('#app-nav')?.after(banner);
  } catch (err) {
    showError('This share link is invalid or has been removed.');
  }
}

// ─── Toast System ────────────────────────────────────────
function toast(msg, type = 'info', duration = 4000) {
  const icons = { success: '✅', error: '❌', info: 'ℹ️' };
  const container = $('#toast-container');
  if (!container) return;
  const el = document.createElement('div');
  el.className = `toast toast-${type}`;
  // Build with textContent so server/LLM error strings can't inject HTML
  el.innerHTML = `<span class="toast-icon">${icons[type]}</span><span class="toast-msg"></span><button class="toast-close" onclick="this.parentElement.remove()">✕</button>`;
  el.querySelector('.toast-msg').textContent = msg;
  container.appendChild(el);
  setTimeout(() => {
    el.classList.add('toast-out');
    setTimeout(() => el.remove(), 300);
  }, duration);
}

// ─── Onboarding Tour ─────────────────────────────────────
const TOUR_STEPS = [
  { icon: '🔗', title: 'Paste a YouTube URL', desc: 'Enter any YouTube video link in the URL field. You can also upload a local video file or even record live audio!' },
  { icon: '📝', title: 'Choose Note Style', desc: 'Select how you want your notes formatted — Standard, Meeting Recap, Academic, Executive Brief, or Key Insights.' },
  { icon: '⚡', title: 'Click Process Video', desc: 'Hit the Process button and watch the AI pipeline run — transcribing, generating notes, building the search index, and running analytics.' },
  { icon: '📊', title: 'Explore the Results', desc: 'Switch between Notes, Timestamps, Tasks, Quotes, Chapters, Analytics, and Concepts tabs to explore everything.' },
  { icon: '🔗', title: 'Export & Share', desc: 'Export as PDF, Markdown, Notion or Google Docs. Share a read-only link, email yourself the summary, or chat with the AI about any part of the video.' },
];
let tourStep = 0;

function checkOnboarding() {
  if (!localStorage.getItem('vn_tour_done')) {
    setTimeout(startTour, 800);
  }
}

function startTour() {
  tourStep = 0;
  showTourStep();
  $('#tour-overlay')?.classList.remove('hidden');
}

function showTourStep() {
  const step = TOUR_STEPS[tourStep];
  if (!step) return endTour();
  $('#tour-icon').textContent = step.icon;
  $('#tour-title').textContent = step.title;
  $('#tour-desc').textContent = step.desc;
  $('#tour-step-indicator').textContent = `Step ${tourStep + 1} of ${TOUR_STEPS.length}`;
  const nextBtn = $('#tour-next');
  if (nextBtn) nextBtn.textContent = tourStep === TOUR_STEPS.length - 1 ? '🎉 Get Started' : 'Next →';
}

function endTour() {
  $('#tour-overlay')?.classList.add('hidden');
  localStorage.setItem('vn_tour_done', '1');
}

document.addEventListener('click', (e) => {
  if (e.target.id === 'tour-next') { tourStep++; showTourStep(); }
  if (e.target.id === 'tour-skip') endTour();
});

// ─── Modal Helpers ───────────────────────────────────────
function openModal(id) { $(`#${id}`)?.classList.remove('hidden'); }
function closeModal(id) { $(`#${id}`)?.classList.add('hidden'); }
window.closeModal = closeModal;

// ─── Theme Toggle ────────────────────────────────────────
function setupThemeToggle() {
  const btn = $('#theme-toggle');
  if (!btn) return;
  const saved = localStorage.getItem('vn_theme') || 'dark';
  if (saved === 'light') {
    document.documentElement.setAttribute('data-theme', 'light');
    btn.textContent = '☀️';
  } else {
    document.documentElement.removeAttribute('data-theme');
    btn.textContent = '🌙';
  }
  btn.addEventListener('click', () => {
    const current = document.documentElement.getAttribute('data-theme');
    if (current === 'light') {
      document.documentElement.removeAttribute('data-theme');
      btn.textContent = '🌙';
      localStorage.setItem('vn_theme', 'dark');
    } else {
      document.documentElement.setAttribute('data-theme', 'light');
      btn.textContent = '☀️';
      localStorage.setItem('vn_theme', 'light');
    }
  });
}

// ─── Note Style Selector ─────────────────────────────────
function setupNoteStyleSelector() {
  $$('.style-btn').forEach(btn => {
    btn.addEventListener('click', () => {
      $$('.style-btn').forEach(b => b.classList.remove('active'));
      btn.classList.add('active');
      state.noteStyle = btn.dataset.style;
    });
  });
}

// ─── Input Tabs ──────────────────────────────────────────
function setupInputTabs() {
  $$('.input-tab').forEach(tab => {
    tab.addEventListener('click', () => {
      $$('.input-tab').forEach(t => t.classList.remove('active'));
      tab.classList.add('active');
      state.inputMode = tab.dataset.input;
      $('#url-input-area').classList.toggle('hidden', state.inputMode !== 'url');
      $('#upload-input-area').classList.toggle('hidden', state.inputMode !== 'upload');
      $('#record-input-area').classList.toggle('hidden', state.inputMode !== 'record');
    });
  });
}

// ─── Language Toggle ─────────────────────────────────────
function setupLanguageToggle() {
  // The 2-button toggle was replaced by #lang-select (see features.js).
  // Bail out cleanly when the old buttons are absent.
  if (!document.querySelector('.lang-btn')) return;
  $$('.lang-btn').forEach(btn => {
    btn.addEventListener('click', () => {
      $$('.lang-btn').forEach(b => b.classList.remove('active'));
      btn.classList.add('active');
      state.language = btn.dataset.lang;
    });
  });
}

// ─── File Upload ─────────────────────────────────────────
function setupFileUpload() {
  const dropZone = $('#upload-drop-zone');
  const fileInput = $('#file-input');
  if (!dropZone || !fileInput) return;
  ['dragenter', 'dragover'].forEach(e => dropZone.addEventListener(e, ev => { ev.preventDefault(); dropZone.classList.add('dragover'); }));
  ['dragleave', 'drop'].forEach(e => dropZone.addEventListener(e, ev => { ev.preventDefault(); dropZone.classList.remove('dragover'); }));
  dropZone.addEventListener('drop', ev => { const f = ev.dataTransfer.files; if (f.length) { fileInput.files = f; showPicked(f[0]); } });
  fileInput.addEventListener('change', () => { if (fileInput.files.length) showPicked(fileInput.files[0]); });
  function showPicked(file) {
    const el = $('#file-name');
    const big = uploadTooBig(file.size);
    el.textContent = `📎 ${file.name} · ${sizeLabel(file.size)}${big ? ` — over the ${state.maxUploadMb} MB limit` : ''}`;
    el.classList.toggle('too-big', big);
    el.classList.remove('hidden');
    if (big) toast(uploadLimitMessage(file.name, file.size), 'error');
  }
}

// ─── Upload limit ────────────────────────────────────────
// Checked here so a too-large file fails at once instead of after uploading;
// the server enforces the same limit.
async function loadLimits() {
  await Promise.resolve(window.VNAuth?.ready);
  try {
    const res = await fetch('/api/limits');
    if (res.ok) {
      const data = await res.json();
      state.maxUploadMb = data.max_upload_mb || state.maxUploadMb;
      state.emailEnabled = !!data.email;
      $('#notify-email-open')?.classList.toggle('hidden', !state.emailEnabled || !$('#notify-email-set')?.classList.contains('hidden'));
    }
  } catch (e) { /* keep the default */ }
  const hint = $('#upload-limit');
  if (hint) hint.textContent = `MP4, MOV, MKV, MP3, WAV, M4A (max ${state.maxUploadMb} MB)`;
}

function uploadTooBig(bytes) { return bytes > state.maxUploadMb * 1024 * 1024; }

function sizeLabel(bytes) {
  const mb = bytes / (1024 * 1024);
  if (mb >= 1024) return `${(mb / 1024).toFixed(1)} GB`;
  return mb >= 10 ? `${Math.round(mb)} MB` : `${Math.max(mb, 0.1).toFixed(1)} MB`;
}

function uploadLimitMessage(name, bytes) {
  return `${name} is ${sizeLabel(bytes)}. The upload limit is ${state.maxUploadMb} MB.`;
}

// ─── Live Recording ──────────────────────────────────────
function setupRecording() {
  const btn = $('#record-btn');
  if (!btn) return;
  btn.addEventListener('click', toggleRecording);
}

async function toggleRecording() {
  const btn = $('#record-btn');
  if (state.recording) {
    state.mediaRecorder.stop();
    state.recording = false;
    btn.classList.remove('recording');
    btn.textContent = '🔴 Start Recording';
    clearInterval(state.recordTimer);
    $('#record-status').textContent = 'Recording saved. Click Process to analyze.';
    $('#record-timer').classList.add('hidden');
  } else {
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      state.mediaRecorder = new MediaRecorder(stream);
      state.recordChunks = [];
      state.mediaRecorder.ondataavailable = e => state.recordChunks.push(e.data);
      state.mediaRecorder.onstop = () => { stream.getTracks().forEach(t => t.stop()); };
      state.mediaRecorder.start();
      state.recording = true;
      btn.classList.add('recording');
      btn.textContent = '⏹️ Stop Recording';
      state.recordSeconds = 0;
      $('#record-timer').classList.remove('hidden');
      state.recordTimer = setInterval(() => {
        state.recordSeconds++;
        const m = Math.floor(state.recordSeconds / 60).toString().padStart(2, '0');
        const s = (state.recordSeconds % 60).toString().padStart(2, '0');
        $('#record-timer').textContent = `${m}:${s}`;
      }, 1000);
      $('#record-status').textContent = 'Recording in progress...';
    } catch (err) {
      toast('Microphone access denied: ' + err.message, 'error');
    }
  }
}

// ─── Process Button ──────────────────────────────────────
function setupProcessButton() {
  $('#process-btn').addEventListener('click', startProcessing);
  $('#cancel-job')?.addEventListener('click', cancelJob);
  $('#retry-job')?.addEventListener('click', retryJob);
}

// A job in the URL may still be waiting or processing (a reload, or a link
// from History): follow its progress instead of asking for results too early.
async function openExistingJob() {
  try {
    const res = await fetch(`/api/status-poll/${state.jobId}`);
    if (res.ok) {
      const status = await res.json();
      if (status.stage === 'failed') { showFailure(status); return; }
      if (status.stage !== 'completed') { startPolling(); return; }
    }
  } catch (e) { /* not in the queue: a saved video */ }
  loadResults();
}

// ─── "Tell me when it's done" ─────────────────────────────
const BASE_TITLE = document.title;

function setupNotify() {
  window.VNNotify?.bindToggle($('#notify-browser'));
  $('#notify-email-open')?.addEventListener('click', () => {
    $('#notify-email-open').classList.add('hidden');
    $('#notify-email-form').classList.remove('hidden');
    const input = $('#notify-email');
    input.value = localStorage.getItem('vn_notify_email') || '';
    input.focus();
  });
  $('#notify-email-form')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const email = $('#notify-email').value.trim();
    const btn = e.target.querySelector('button');
    btn.disabled = true;
    try {
      const fd = new FormData();
      fd.append('email', email);
      const res = await fetch(`/api/jobs/${state.jobId}/notify`, { method: 'POST', body: fd });
      if (!res.ok) {
        let detail = '';
        try { detail = (await res.json()).detail; } catch (_) { /* not JSON */ }
        throw new Error(typeof detail === 'string' && detail ? detail : `Could not save (${res.status})`);
      }
      localStorage.setItem('vn_notify_email', email);
      showEmailNotice(true, email);
    } catch (err) {
      toast(err.message, 'error');
    } finally {
      btn.disabled = false;
    }
  });
  $('#notify-email-undo')?.addEventListener('click', async () => {
    await fetch(`/api/jobs/${state.jobId}/notify`, { method: 'DELETE' }).catch(() => {});
    showEmailNotice(false);
  });
}

function showEmailNotice(on, email) {
  $('#notify-email-form')?.classList.add('hidden');
  $('#notify-email-set')?.classList.toggle('hidden', !on);
  $('#notify-email-open')?.classList.toggle('hidden', on || !state.emailEnabled);
  if (on) $('#notify-email-text').textContent = `✉️ We'll email ${email || 'you'} when it's ready.`;
}

function jobEnded() { document.title = BASE_TITLE; }

async function jobRequest(action) {
  const res = await fetch(`/api/jobs/${state.jobId}/${action}`, { method: 'POST' });
  if (res.ok) return res;
  let detail = '';
  try { detail = (await res.json()).detail; } catch (e) { /* not JSON */ }
  const err = new Error(typeof detail === 'string' && detail ? detail : `Request failed (${res.status})`);
  err.status = res.status;
  throw err;
}

async function cancelJob() {
  if (!state.jobId || !confirm('Cancel this video? What was uploaded or processed so far is deleted.')) return;
  const btn = $('#cancel-job');
  btn.disabled = true;
  try {
    await jobRequest('cancel').catch(err => { if (err.status !== 404) throw err; });
    clearInterval(state.pollInterval);
    jobEnded();
    state.jobId = null;
    ['processing-section', 'error-section'].forEach(hideSection);
    $('#input-section').classList.remove('hidden');
    resetButton();
    history.replaceState(null, '', location.pathname);
    toast('Cancelled. Nothing was kept.', 'info');
  } catch (err) {
    toast(err.message, 'error');
  } finally {
    btn.disabled = false;
  }
}

async function retryJob() {
  const btn = $('#retry-job');
  btn.disabled = true;
  try {
    await jobRequest('retry');
    hideSection('error-section');
    $('#process-btn').disabled = true;
    startPolling();
  } catch (err) {
    toast(err.message, 'error');
  } finally {
    btn.disabled = false;
  }
}

async function startProcessing() {
  const btn = $('#process-btn');
  const formData = new FormData();
  formData.append('language', state.language);
  formData.append('note_style', state.noteStyle);

  if (state.inputMode === 'url') {
    const url = $('#video-url').value.trim();
    if (!url) { toast('Please enter a YouTube URL', 'error'); return; }
    formData.append('url', url);
  } else if (state.inputMode === 'upload') {
    const file = $('#file-input').files[0];
    if (!file) { toast('Please select a file', 'error'); return; }
    if (uploadTooBig(file.size)) { toast(uploadLimitMessage(file.name, file.size), 'error'); return; }
    formData.append('file', file);
  } else if (state.inputMode === 'record') {
    if (!state.recordChunks.length) { toast('Please record something first', 'error'); return; }
    const blob = new Blob(state.recordChunks, { type: 'audio/webm' });
    if (uploadTooBig(blob.size)) { toast(uploadLimitMessage('The recording', blob.size), 'error'); return; }
    formData.append('file', blob, 'recording.webm');
  }

  btn.disabled = true;
  $('#btn-text').textContent = 'Processing...';
  $('#btn-spinner').classList.remove('hidden');
  showEmailNotice(false);
  showSection('processing-section');
  ['error-section', 'results-section', 'chat-section', 'summary-section', 'toolbar-section', 'quiz-section', 'coach-section', 'reading-section'].forEach(hideSection);

  try {
    const res = await fetch('/api/process', { method: 'POST', body: formData });
    if (!res.ok) {
      let detail = '';
      try { detail = (await res.json()).detail; } catch (e) { /* a proxy's HTML error page */ }
      if (!detail && res.status === 413) detail = `That file is larger than the ${state.maxUploadMb} MB upload limit.`;
      throw new Error(detail || `Processing failed (${res.status})`);
    }
    const data = await res.json();
    state.jobId = data.job_id;
    history.replaceState(null, '', `${location.pathname}?job=${encodeURIComponent(data.job_id)}`); // a reload keeps following it
    startPolling();
  } catch (err) {
    showError(err.message);
    resetButton();
  }
}

function resetButton() {
  $('#process-btn').disabled = false;
  $('#btn-text').textContent = '⚡ Process Video';
  $('#btn-spinner').classList.add('hidden');
}

// ─── Polling ─────────────────────────────────────────────
function startPolling() {
  showSection('processing-section');
  if (state.pollInterval) clearInterval(state.pollInterval);
  state.pollInterval = setInterval(pollStatus, 1500);
  pollStatus();
}

async function pollStatus() {
  try {
    const res = await fetch(`/api/status-poll/${state.jobId}`);
    if (res.status === 404) { clearInterval(state.pollInterval); jobEnded(); showError('This video was cancelled.'); resetButton(); return; }
    const status = await res.json();
    updateProgress(status);
    if (status.email_when_done && $('#notify-email-set')?.classList.contains('hidden')) {
      showEmailNotice(true, localStorage.getItem('vn_notify_email')); // after a reload
    }
    if (status.stage === 'completed') {
      clearInterval(state.pollInterval); jobEnded();
      await loadResults(); resetButton(); toast('Video processed successfully!', 'success');
      window.VNNotify?.show('Your notes are ready', state.results?.title || 'Open VideoNotes AI to read them.', state.jobId);
    } else if (status.stage === 'failed') {
      clearInterval(state.pollInterval); jobEnded();
      showFailure(status); resetButton(); toast('Processing failed', 'error');
      window.VNNotify?.show('Processing failed', status.message, state.jobId);
    }
  } catch (_) {}
}

function updateProgress(status) {
  const pct = Math.max(0, status.progress || 0);
  // Progress in the tab title, readable from any other tab.
  document.title = `${status.stage === 'queued' ? '(waiting)' : `(${pct}%)`} ${BASE_TITLE}`;
  $('#progress-bar').style.width = pct + '%';
  $('#progress-percent').textContent = pct + '%';
  $('#progress-label').textContent = status.message || 'Processing...';
  const stageOrder = ['downloading', 'extracting_audio', 'transcribing', 'generating_notes', 'indexing_rag', 'analyzing'];
  const currentIdx = stageOrder.indexOf(status.stage);
  $$('.stage-chip').forEach(chip => {
    const i = stageOrder.indexOf(chip.dataset.stage);
    chip.classList.remove('active', 'done');
    if (i < currentIdx) chip.classList.add('done');
    else if (i === currentIdx) chip.classList.add('active');
  });
}

// ─── Load Results ─────────────────────────────────────────
async function loadResults() {
  try {
    // Fresh jobs live in memory; older jobs (after a restart) come from the DB
    let res = await fetch(`/api/results/${state.jobId}`);
    if (!res.ok) res = await fetch(`/api/history/${state.jobId}`);
    if (!res.ok) throw new Error('not found');
    const data = await res.json();
    state.results = data;
    renderResults(data);
    hideSection('processing-section');
    ['summary-section', 'toolbar-section', 'results-section', 'chat-section'].forEach(showSection);
  } catch (err) {
    showError('Failed to load results');
  }
}

function renderResults(data) {
  setupVideoPlayer(data);
  $('#results-title').textContent = data.title || 'Results';
  $('#meta-lang').textContent = data.language === 'hi' ? '🇮🇳 Hindi' : '🌐 English';
  $('#sum-duration').textContent = data.duration || '--:--';
  $('#sum-words').textContent = data.word_count ? data.word_count.toLocaleString() : '--';
  const analytics = data.analytics || {};
  const content = data.content_analysis || {};
  if (analytics.speaking_pace) $('#sum-wpm').textContent = analytics.speaking_pace.average_wpm || '--';
  if (analytics.difficulty) $('#sum-difficulty').textContent = analytics.difficulty.level || '--';
  if (content.chapters) { $('#sum-chapters').textContent = content.chapters.length || '0'; $('#ch-count').textContent = content.chapters.length; }
  if (analytics.meeting_effectiveness) $('#sum-effectiveness').textContent = analytics.meeting_effectiveness.grade || '--';
  renderAutoTags(content.auto_tags || []);
  $('#ts-count').textContent = (data.timestamps || []).length;
  $('#act-count').textContent = (data.actions || []).length;
  $('#con-count').textContent = (content.concepts || []).length;
  renderNotes(data.notes);
  renderTimestamps(data.timestamps || []);
  renderActions(data.actions || []);
  renderChapters(content.chapters || []);
  renderAnalytics(analytics);
  renderConcepts(content.concepts || []);
  loadQuotes();
  if (typeof window.renderFeatureTabs === 'function') window.renderFeatureTabs(data);
  if (window.NotesEditor) window.NotesEditor.onResults(data);
  if (window.TasksPanel) window.TasksPanel.onResults(data);
  if (window.ExamMode) window.ExamMode.onResults(data);
}

// ─── Render Functions ─────────────────────────────────────
function renderAutoTags(tags) { $('#auto-tags-bar').innerHTML = tags.map(t => `<span class="auto-tag">#${t}</span>`).join(''); }

function renderNotes(notes) {
  if (!notes) { $('#notes-content').innerHTML = '<div class="empty-state"><span class="icon">📝</span><p>No notes generated</p></div>'; return; }
  $('#notes-content').innerHTML = markdownToHtml(notes);
}

function renderTimestamps(timestamps) {
  const c = $('#timestamps-list');
  if (!timestamps.length) { c.innerHTML = '<div class="empty-state"><p>No timestamps found</p></div>'; return; }
  c.innerHTML = timestamps.map(ts => {
    const secs = typeof ts.seconds === 'number' ? ts.seconds : parseTimeToSeconds(ts.time);
    return `<div class="timestamp-item seekable" onclick="seekVideo(${secs ?? 'null'})" title="Play from ${ts.time || ''}"><span class="timestamp-time">▸ ${ts.time || '--:--'}</span><span class="timestamp-text">${escapeHtml(ts.summary || '')}</span><span class="timestamp-importance importance-${ts.importance || 'medium'}">${ts.importance || 'medium'}</span></div>`;
  }).join('');
}

function renderActions(actions) {
  const c = $('#actions-list');
  if (!actions.length) { c.innerHTML = '<div class="empty-state"><p>No action items found</p></div>'; return; }
  // Read-only list (shared pages, and until tasks.js loads the real tasks).
  // Every field is model output, so all of it is escaped or whitelisted.
  const level = p => (['high', 'medium', 'low'].includes(p) ? p : 'medium');
  c.innerHTML = actions.filter(a => a && typeof a === 'object').map((a, i) => `<div class="action-item priority-${level(a.priority)}"><div class="action-checkbox" data-idx="${i}" onclick="toggleAction(this)"></div><div class="action-details"><div class="action-task-text" id="action-text-${i}">${escapeHtml(String(a.task || ''))}</div><div class="action-meta"><span class="action-tag">${escapeHtml(String(a.category || 'todo'))}</span><span class="timestamp-importance importance-${level(a.priority)}">${level(a.priority)}</span>${a.timestamp ? `<span class="timestamp-time" style="font-size:0.65rem">${escapeHtml(String(a.timestamp))}</span>` : ''}</div></div></div>`).join('');
}

function toggleAction(el) { el.classList.toggle('checked'); const t = $(`#action-text-${el.dataset.idx}`); if (t) t.classList.toggle('completed'); }

function renderChapters(chapters) {
  const c = $('#chapters-list');
  if (!chapters.length) { c.innerHTML = '<div class="empty-state"><p>No chapters detected</p></div>'; return; }
  c.innerHTML = chapters.map(ch => `<div class="chapter-item seekable" onclick="seekVideo(${parseTimeToSeconds(ch.start_time) ?? 'null'})" title="Play from ${ch.start_time}"><div class="chapter-number">${ch.chapter_number}</div><div class="chapter-details"><div class="chapter-title">${escapeHtml(ch.title)}</div><div class="chapter-meta"><span>▸ ${ch.start_time} — ${ch.end_time}</span><span>${ch.word_count} words</span><span>${ch.segment_count} segments</span></div></div></div>`).join('');
}

function renderAnalytics(analytics) {
  const grid = $('#analytics-grid');
  let html = '';
  if (analytics.meeting_effectiveness) {
    const me = analytics.meeting_effectiveness;
    html += `<div class="analytics-card"><div class="analytics-card-header"><span class="icon">🏆</span><h4>Meeting Effectiveness</h4></div><div class="score-ring grade-${(me.grade||'c').toLowerCase()}">${me.grade}</div><div class="analytics-stat"><span class="stat-label">Score</span><span class="stat-value">${me.score}/100</span></div>${Object.entries(me.criteria||{}).map(([k,v])=>`<div class="analytics-stat"><span class="stat-label">${k.replace('_',' ')}</span><span class="stat-value">${v.score}/${v.max}</span></div>`).join('')}<div style="margin-top:var(--space-md)">${(me.suggestions||[]).map(s=>`<div class="suggestion-item">${escapeHtml(s)}</div>`).join('')}</div></div>`;
  }
  if (analytics.speaking_pace) {
    const sp = analytics.speaking_pace;
    html += `<div class="analytics-card"><div class="analytics-card-header"><span class="icon">🎙️</span><h4>Speaking Pace</h4></div><div class="analytics-stat"><span class="stat-label">Average WPM</span><span class="stat-value">${sp.average_wpm}</span></div><div class="analytics-stat"><span class="stat-label">Pace</span><span class="stat-value">${sp.pace_label||'--'}</span></div>${sp.fastest_segment?`<div class="analytics-stat"><span class="stat-label">Fastest</span><span class="stat-value bad">${sp.fastest_segment.wpm} WPM</span></div>`:''}${sp.slowest_segment?`<div class="analytics-stat"><span class="stat-label">Slowest</span><span class="stat-value good">${sp.slowest_segment.wpm} WPM</span></div>`:''}${sp.pace_timeline?.length?`<div style="margin-top:var(--space-sm)"><span class="stat-label">Pace Over Time</span></div><div class="pace-chart">${sp.pace_timeline.map(p=>`<div class="pace-bar" style="height:${Math.max(4,(p.wpm/250)*60)}px" title="${p.wpm} WPM"></div>`).join('')}</div>`:''}</div>`;
  }
  if (analytics.filler_words) {
    const fw = analytics.filler_words;
    const maxC = Math.max(1, ...Object.values(fw.fillers || {}));
    html += `<div class="analytics-card"><div class="analytics-card-header"><span class="icon">🔇</span><h4>Filler Words</h4></div><div class="analytics-stat"><span class="stat-label">Total</span><span class="stat-value ${fw.total_fillers>20?'bad':'good'}">${fw.total_fillers}</span></div><div class="analytics-stat"><span class="stat-label">Per Minute</span><span class="stat-value">${fw.filler_rate}</span></div><div class="analytics-stat"><span class="stat-label">Rating</span><span class="stat-value">${fw.filler_rate_label}</span></div><div style="margin-top:var(--space-md)">${Object.entries(fw.fillers||{}).slice(0,8).map(([w,c])=>`<div class="filler-bar-row"><span class="filler-word">${w}</span><div class="filler-bar" style="width:${(c/maxC)*150}px"></div><span class="filler-count">${c}</span></div>`).join('')}</div></div>`;
  }
  if (analytics.difficulty) {
    const df = analytics.difficulty;
    html += `<div class="analytics-card"><div class="analytics-card-header"><span class="icon">📊</span><h4>Difficulty Score</h4></div><div class="analytics-stat"><span class="stat-label">Level</span><span class="stat-value">${df.level}</span></div><div class="analytics-stat"><span class="stat-label">Score</span><span class="stat-value">${df.score}/10</span></div><div class="analytics-stat"><span class="stat-label">Words/Sentence</span><span class="stat-value">${df.avg_words_per_sentence}</span></div><div class="analytics-stat"><span class="stat-label">Unique Ratio</span><span class="stat-value">${(df.unique_word_ratio*100).toFixed(1)}%</span></div></div>`;
  }
  if (analytics.questions?.total_questions > 0) {
    const qq = analytics.questions;
    html += `<div class="analytics-card"><div class="analytics-card-header"><span class="icon">❓</span><h4>Questions (${qq.total_questions})</h4></div>${qq.questions.slice(0,10).map(q=>`<div class="question-item"><span class="q-time">${q.time}</span><span>${escapeHtml(q.text)}</span></div>`).join('')}</div>`;
  }
  grid.innerHTML = html || '<div class="empty-state"><p>No analytics available</p></div>';
}

function renderConcepts(concepts) {
  const g = $('#concepts-grid');
  if (!concepts.length) { g.innerHTML = '<div class="empty-state"><p>No concepts detected</p></div>'; return; }
  g.innerHTML = concepts.map(c => `<div class="concept-card"><div class="concept-name">${escapeHtml(c.concept)} <span style="color:var(--text-muted);font-size:0.75rem">(${c.count}×)</span></div><div class="concept-context">"${escapeHtml(c.context)}"</div><div style="display:flex;justify-content:space-between;align-items:center"><a href="${c.wikipedia_url}" target="_blank" class="concept-link">📖 Wikipedia →</a><span style="font-size:0.7rem;color:var(--text-muted)">@ ${c.time}</span></div></div>`).join('');
}

// ─── Key Quotes ──────────────────────────────────────────
async function loadQuotes() {
  if (!state.jobId) return;
  try {
    const res = await fetch(`/api/quotes/${state.jobId}`);
    if (!res.ok) return;
    const data = await res.json();
    renderQuotes(data.quotes || []);
  } catch (_) {}
}

function renderQuotes(quotes) {
  const c = $('#quotes-list');
  if (!c) return;
  if (!quotes.length) { c.innerHTML = '<div class="empty-state"><span class="icon">💬</span><p>No key quotes extracted</p></div>'; $('#qt-count').textContent = '0'; return; }
  $('#qt-count').textContent = quotes.length;
  c.innerHTML = quotes.map((q, i) => `
    <div class="quote-card">
      <div class="quote-text">${escapeHtml(q.text || q)}</div>
      <div class="quote-meta">
        <span class="timestamp-time">${q.time || ''}</span>
        <button class="quote-copy-btn" onclick="copyQuote(${i})">📋 Copy</button>
      </div>
    </div>`).join('');
  window._quotes = quotes;
}

function copyQuote(i) {
  const q = window._quotes?.[i];
  if (!q) return;
  navigator.clipboard.writeText(q.text || q).then(() => toast('Quote copied!', 'success'));
}
window.copyQuote = copyQuote;

// ─── Result Tabs ─────────────────────────────────────────
function setupResultTabs() {
  document.addEventListener('click', e => {
    if (e.target.closest('.result-tab')) {
      const tab = e.target.closest('.result-tab'); const tabName = tab.dataset.tab;
      $$('.result-tab').forEach(t => t.classList.remove('active'));
      $$('.tab-panel').forEach(p => p.classList.remove('active'));
      tab.classList.add('active');
      $(`#panel-${tabName}`)?.classList.add('active');
    }
  });
}

// ─── Toolbar Buttons ──────────────────────────────────────
function setupToolbar() {
  $('#btn-pdf')?.addEventListener('click', exportPDF);
  $('#btn-share')?.addEventListener('click', openShareModal);
  $('#btn-email')?.addEventListener('click', () => openModal('email-modal'));
  $('#email-input')?.addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); sendEmail(); } });
  $('#btn-recap')?.addEventListener('click', generateAudioRecap);
  $('#btn-srt')?.addEventListener('click', downloadSRT);
  $('#btn-quiz')?.addEventListener('click', loadQuiz);
  $('#btn-coach')?.addEventListener('click', loadCoach);
  $('#btn-reading')?.addEventListener('click', loadReadingList);
  $('#btn-followup')?.addEventListener('click', loadFollowUp);
  $('#btn-anki-export')?.addEventListener('click', exportAnki);
  $('#btn-anki-export2')?.addEventListener('click', exportAnki);
  $('#btn-quiz-new')?.addEventListener('click', () => loadQuiz(true));
}

// ─── PDF Export (Fixed) ───────────────────────────────────
// The export HTML is escaped on the server. It goes into this page's own
// document, so scripts, event handlers and script URLs are stripped here too.
function inertHtml(html) {
  const doc = new DOMParser().parseFromString(html, 'text/html'); // inert: runs and loads nothing
  doc.querySelectorAll('script, iframe, frame, object, embed, link, meta, base, form, svg, math').forEach(n => n.remove());
  doc.querySelectorAll('*').forEach(n => {
    for (const attr of [...n.attributes]) {
      if (/^on/i.test(attr.name) || /^\s*(javascript|vbscript|data):/i.test(attr.value)) n.removeAttribute(attr.name);
    }
  });
  return [...doc.head.querySelectorAll('style')].map(s => s.outerHTML).join('') + doc.body.innerHTML;
}

async function exportPDF() {
  if (!state.jobId) return;
  const btn = $('#btn-pdf');
  btnLabel(btn, 'Generating...');
  try {
    const res = await fetch(`/api/export/pdf/${state.jobId}`);
    if (!res.ok) throw new Error('Export endpoint failed');
    const data = await res.json();
    const el = document.createElement('div');
    el.innerHTML = inertHtml(data.html);
    el.style.cssText = 'position:absolute;left:-9999px;top:-9999px;width:800px';
    document.body.appendChild(el);

    const tryPDF = () => new Promise((resolve, reject) => {
      if (typeof html2pdf === 'undefined') { reject(new Error('html2pdf not loaded')); return; }
      html2pdf().from(el).set({
        margin: [12, 12, 12, 12],
        filename: `${(data.title || 'videonotes').replace(/[^a-z0-9]/gi, '_')}.pdf`,
        image: { type: 'jpeg', quality: 0.95 },
        html2canvas: { scale: 2, useCORS: true, letterRendering: true },
        jsPDF: { unit: 'mm', format: 'a4', orientation: 'portrait' }
      }).save().then(resolve).catch(reject);
    });

    // Retry up to 3 times if html2pdf isn't ready yet
    for (let i = 0; i < 3; i++) {
      try { await tryPDF(); break; }
      catch (e) {
        if (i === 2) {
          // Final fallback: download HTML file
          const blob = new Blob([data.html], { type: 'text/html' });
          const a = document.createElement('a'); a.href = URL.createObjectURL(blob);
          a.download = `${data.title || 'notes'}.html`; a.click();
          toast('PDF library not available — downloaded as HTML instead', 'info');
        } else { await new Promise(r => setTimeout(r, 500 * (i + 1))); }
      }
    }
    document.body.removeChild(el);
    btnLabel(btn, 'Downloaded!');
    toast('PDF exported successfully!', 'success');
  } catch (err) {
    toast('PDF export failed: ' + err.message, 'error');
  }
  setTimeout(() => btnLabel(btn, 'PDF Export'), 2000);
}

// ─── Share Link ───────────────────────────────────────────
async function openShareModal() {
  if (!state.jobId) { toast('Process a video first', 'error'); return; }
  openModal('share-modal');
  const input = $('#share-link-input');
  input.value = 'Generating...';
  try {
    const res = await fetch(`/api/share/${state.jobId}`, { method: 'POST' });
    const data = await res.json();
    const url = `${window.location.origin}/share/${data.token}`;
    input.value = url;
  } catch {
    input.value = 'Error generating link';
  }
}

async function copyShareLink() {
  const val = $('#share-link-input').value;
  if (!val || val === 'Generating...') return;
  await navigator.clipboard.writeText(val);
  const btn = $('#copy-share-link-btn');
  btn.textContent = '✅ Copied!';
  setTimeout(() => btn.textContent = '📋 Copy', 2000);
  toast('Share link copied to clipboard!', 'success');
}
window.copyShareLink = copyShareLink;

// ─── Email ────────────────────────────────────────────────
async function sendEmail() {
  if (!state.jobId) return;
  const input = $('#email-input');
  const btn = $('#email-send');
  const email = input.value.trim();
  if (!email || !input.checkValidity()) {
    toast('Enter one valid email address', 'error');
    input.focus();
    return;
  }
  if (btn?.disabled) return; // already sending
  const label = btn?.textContent;
  if (btn) { btn.disabled = true; btn.textContent = 'Sending…'; }
  try {
    const fd = new FormData();
    fd.append('to_email', email);
    const res = await fetch(`/api/export/email/${state.jobId}`, { method: 'POST', body: fd });
    let data = {};
    try { data = await res.json(); } catch (e) { /* a proxy's HTML error page */ }
    if (!res.ok || !data.sent) {
      throw new Error(typeof data.detail === 'string' ? data.detail : `Email failed (${res.status})`);
    }
    toast('Notes sent to ' + email, 'success');
    closeModal('email-modal');
  } catch (err) {
    toast(err.message, 'error');
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = label; }
  }
}
window.sendEmail = sendEmail;

// ─── Audio Recap (neural TTS) ─────────────────────────────
async function generateAudioRecap() {
  if (!state.jobId) return;
  const btn = $('#btn-recap');
  const status = $('#recap-status');
  const audio = $('#recap-audio');
  const dl = $('#recap-download');

  showSection('recap-section');
  $('#recap-section')?.scrollIntoView({ behavior: 'smooth', block: 'center' });

  // Already generated for this job? Just play it.
  if (audio.dataset.jobId === state.jobId && audio.src) { audio.play(); return; }

  btn.disabled = true;
  btnLabel(btn, 'Generating...');
  status.textContent = 'Writing the recap script and synthesizing the voice — this takes a few seconds...';
  audio.classList.add('hidden');
  dl.classList.add('hidden');

  try {
    const res = await fetch(`/api/podcast/${state.jobId}`, { method: 'POST' });
    if (!res.ok) { const err = await res.json(); throw new Error(err.detail || 'Recap generation failed'); }
    const data = await res.json();
    const src = `${data.audio_url}?t=${Date.now()}`;
    audio.src = src;
    audio.dataset.jobId = state.jobId;
    audio.classList.remove('hidden');
    dl.href = data.audio_url;
    dl.classList.remove('hidden');
    status.textContent = 'Your spoken recap is ready. Perfect for revising on the go.';
    audio.play().catch(() => {});
    toast('Audio recap ready!', 'success');
  } catch (err) {
    status.textContent = 'Recap failed: ' + err.message;
    toast('Audio recap failed — falling back to browser voice', 'error');
    fallbackBrowserTTS();
  }
  btn.disabled = false;
  btnLabel(btn, 'Audio Recap');
}

function fallbackBrowserTTS() {
  const text = (state.results?.notes || '').replace(HIGHLIGHT_RE, '$1');  // never read "==" aloud
  if (!text || !window.speechSynthesis) return;
  if (speechSynthesis.speaking) { speechSynthesis.cancel(); return; }
  const u = new SpeechSynthesisUtterance(text.substring(0, 5000));
  u.rate = 1; u.pitch = 1;
  speechSynthesis.speak(u);
}

// ─── SRT Download ─────────────────────────────────────────
async function downloadSRT() {
  if (!state.jobId) return;
  try {
    const res = await fetch(`/api/subtitles/${state.jobId}?format=srt`);
    const data = await res.json();
    const blob = new Blob([data.content], { type: 'text/plain' });
    const a = document.createElement('a'); a.href = URL.createObjectURL(blob); a.download = data.filename; a.click();
    toast('Subtitles downloaded!', 'success');
  } catch (err) { toast('SRT download failed', 'error'); }
}

// ─── Quiz ──────────────────────────────────────────────────
// The server keeps one quiz per job; "New questions" asks for a fresh set.
async function loadQuiz(regenerate) {
  if (!state.jobId) return;
  const fresh = regenerate === true; // click handlers pass an Event: ignore it
  const btn = $('#btn-quiz');
  btnLabel(btn, 'Generating...');
  const newBtn = $('#btn-quiz-new');
  if (newBtn) newBtn.disabled = true;
  try {
    const res = await fetch(`/api/quiz/${state.jobId}${fresh ? '?regenerate=true' : ''}`);
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || 'Quiz generation failed');
    showSection('quiz-section');
    let html = '';
    if (data.questions?.length) {
      html += '<h4 style="margin-bottom:var(--space-md);color:var(--text-primary)">📋 Questions</h4>';
      data.questions.forEach((q, i) => {
        html += `<div class="analytics-card" style="margin-bottom:var(--space-md)"><div class="analytics-card-header"><span class="icon">❓</span><h4>Q${i+1}: ${escapeHtml(q.question)}</h4></div>${(q.options||[]).map(o=>`<div class="analytics-stat"><span class="stat-label">${escapeHtml(o)}</span></div>`).join('')}<div class="analytics-stat"><span class="stat-label">Answer</span><span class="stat-value good">${escapeHtml(q.correct_answer)}</span></div>${q.explanation?`<div style="margin-top:var(--space-sm);font-size:0.8rem;color:var(--text-muted)">${escapeHtml(q.explanation)}</div>`:''}</div>`;
      });
    }
    if (data.flashcards?.length) {
      html += '<h4 style="margin:var(--space-lg) 0 var(--space-md);color:var(--text-primary)">🃏 Flashcards</h4>';
      data.flashcards.forEach(f => {
        html += `<div class="analytics-card" style="margin-bottom:var(--space-sm)"><div class="analytics-stat"><span class="stat-label">${escapeHtml(f.front)}</span><span class="stat-value">${escapeHtml(f.back)}</span></div></div>`;
      });
    }
    $('#quiz-content').innerHTML = html || '<div class="empty-state"><p>Could not generate quiz</p></div>';
    state._quizData = data;
  } catch (err) { toast('Quiz generation failed', 'error'); }
  if (newBtn) newBtn.disabled = false;
  btnLabel(btn, 'Quiz');
}

// ─── Anki Export ──────────────────────────────────────────
async function exportAnki() {
  if (!state.jobId) return;
  try {
    const res = await fetch(`/api/quiz/${state.jobId}/export`);
    const data = await res.json();
    const blob = new Blob([data.csv], { type: 'text/csv' });
    const a = document.createElement('a'); a.href = URL.createObjectURL(blob); a.download = data.filename; a.click();
    toast('Anki file downloaded!', 'success');
  } catch (err) { toast('Anki export failed', 'error'); }
}

// ─── AI Coach ─────────────────────────────────────────────
async function loadCoach() {
  if (!state.jobId) return;
  const btn = $('#btn-coach');
  btnLabel(btn, 'Analyzing...');
  try {
    const res = await fetch(`/api/coach/${state.jobId}`);
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
    showSection('coach-section');
    const grade = escapeHtml(String(data.grade || 'N/A'));
    let html = `<div class="score-ring grade-${grade.toLowerCase().replace(/[^a-z]/g, '')}" style="margin-bottom:var(--space-lg)">${grade}</div>`;
    if (Array.isArray(data.tips)) {
      data.tips.forEach(t => {
        const tip = t.tip || t;
        const cat = t.category || 'general';
        html += `<div class="analytics-card" style="margin-bottom:var(--space-sm)"><div class="analytics-stat"><span class="stat-label">${escapeHtml(cat)}</span><span class="stat-value">${escapeHtml(typeof tip === 'string' ? tip : JSON.stringify(tip))}</span></div></div>`;
      });
    }
    $('#coach-content').innerHTML = html;
  } catch (err) { toast('AI Coach: ' + err.message, 'error'); }
  btnLabel(btn, 'AI Coach');
}

// ─── Reading List ──────────────────────────────────────────
async function loadReadingList() {
  if (!state.jobId) return;
  const btn = $('#btn-reading');
  btnLabel(btn, 'Loading...');
  try {
    const res = await fetch(`/api/reading-list/${state.jobId}`);
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
    showSection('reading-section');
    const list = data.reading_list || [];
    if (!list.length) {
      $('#reading-content').innerHTML = '<div class="empty-state"><p>No reading suggestions generated</p></div>';
    } else {
      $('#reading-content').innerHTML = list.map(r => `<div class="analytics-card" style="margin-bottom:var(--space-sm)"><div class="analytics-card-header"><span class="icon">${r.type==='book'?'📕':r.type==='article'?'📰':r.type==='video'?'🎥':r.type==='course'?'🎓':'📄'}</span><h4>${escapeHtml(r.title)}</h4></div><div class="analytics-stat"><span class="stat-label">Author</span><span class="stat-value">${escapeHtml(r.author||'N/A')}</span></div><div class="analytics-stat"><span class="stat-label">Type</span><span class="stat-value">${escapeHtml(r.type || '')}</span></div>${r.relevance?`<div style="margin-top:var(--space-sm);font-size:0.8rem;color:var(--text-muted)">${escapeHtml(r.relevance)}</div>`:''}${safeHttpUrl(r.url)?`<a href="${escapeHtml(safeHttpUrl(r.url))}" target="_blank" rel="noopener noreferrer" class="concept-link" style="display:block;margin-top:var(--space-sm)">🔗 View Resource →</a>`:''}</div>`).join('');
    }
  } catch (err) { toast('Reading list failed', 'error'); }
  btnLabel(btn, 'Reading');
}

// ─── Follow-up Email ──────────────────────────────────────
async function loadFollowUp() {
  if (!state.jobId) return;
  try {
    const res = await fetch(`/api/export/followup/${state.jobId}`);
    const data = await res.json();
    const email = data.email_draft;
    await navigator.clipboard.writeText(email);
    toast('Follow-up email draft copied to clipboard!', 'success');
  } catch (err) { toast('Follow-up failed', 'error'); }
}

// ─── Chat ─────────────────────────────────────────────────
function setupChat() {
  const input = $('#chat-input'); const sendBtn = $('#chat-send-btn');
  if (!input || !sendBtn) return;
  sendBtn.addEventListener('click', sendChatMessage);
  input.addEventListener('keypress', e => { if (e.key === 'Enter') sendChatMessage(); });
  $('#chat-mic-btn')?.addEventListener('click', toggleVoiceQuestion);
  $$('.chat-lang-btn').forEach(btn => {
    btn.addEventListener('click', () => {
      $$('.chat-lang-btn').forEach(b => b.classList.remove('active'));
      btn.classList.add('active');
      state.chatLanguage = btn.dataset.lang;
    });
  });
}

async function sendChatMessage() {
  const input = $('#chat-input'); const q = input.value.trim();
  if (!q || !state.jobId || state.chatBusy) return;
  input.value = '';
  appendChat('user', q);
  setChatBusy(true);
  const typing = showTypingIndicator();
  try {
    const res = await fetch(`/api/chat/${state.jobId}`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ question: q, language: state.chatLanguage }) });
    if (!res.ok) { const err = await res.json(); throw new Error(typeof err.detail === 'string' ? err.detail : 'Chat request failed'); }
    const data = await res.json();
    typing.remove();
    // Answer with clickable [MM:SS] citation chips that seek the player
    appendChat('assistant', renderAnswerWithCitations(data.answer || 'No answer available'), true);
    if (data.sources?.length) {
      const chips = data.sources.map(s => {
        const secs = typeof s.start === 'number' ? s.start : parseTimeToSeconds((s.time_range || '').split(' - ')[0]);
        return `<button class="ts-chip" onclick="seekVideo(${secs ?? 'null'})" title="Play this part">▸ ${escapeHtml(s.time_range || '')}</button>`;
      }).join(' ');
      appendChat('assistant', `<span class="chat-sources-label">Sources</span> ${chips}`, true);
    }
  } catch (err) {
    typing.remove();
    appendChat('assistant', '⚠️ ' + err.message);
  }
  setChatBusy(false);
}

function setChatBusy(busy) {
  state.chatBusy = busy;
  const btn = $('#chat-send-btn');
  if (btn) { btn.disabled = busy; btn.classList.toggle('busy', busy); }
}

function showTypingIndicator() {
  const c = $('#chat-messages'); const b = document.createElement('div');
  b.className = 'chat-bubble assistant typing-bubble';
  b.innerHTML = '<span class="typing-dot"></span><span class="typing-dot"></span><span class="typing-dot"></span>';
  c.appendChild(b); c.scrollTop = c.scrollHeight;
  return b;
}

function appendChat(role, text, isHtml = false) {
  const c = $('#chat-messages'); const b = document.createElement('div');
  b.className = `chat-bubble ${role}`;
  if (isHtml) b.innerHTML = text; else b.textContent = text;
  c.appendChild(b); c.scrollTop = c.scrollHeight;
}

// ─── Voice Ask (speech-to-text via Whisper) ───────────────
async function toggleVoiceQuestion() {
  const btn = $('#chat-mic-btn');
  if (state.voiceRecording) {
    state.voiceRecorder?.stop();
    return;
  }
  if (!state.jobId) { toast('Process a video first', 'info'); return; }
  try {
    const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    state.voiceChunks = [];
    state.voiceRecorder = new MediaRecorder(stream);
    state.voiceRecorder.ondataavailable = e => state.voiceChunks.push(e.data);
    state.voiceRecorder.onstop = async () => {
      stream.getTracks().forEach(t => t.stop());
      state.voiceRecording = false;
      btn.classList.remove('recording');
      await transcribeVoiceQuestion();
    };
    state.voiceRecorder.start();
    state.voiceRecording = true;
    btn.classList.add('recording');
    toast('Listening... tap the mic again to stop', 'info', 2500);
  } catch (err) {
    toast('Microphone access denied: ' + err.message, 'error');
  }
}

async function transcribeVoiceQuestion() {
  const input = $('#chat-input');
  const blob = new Blob(state.voiceChunks, { type: 'audio/webm' });
  if (blob.size < 2000) { toast('Recording too short — try again', 'info'); return; }
  input.placeholder = 'Transcribing your question...';
  try {
    const fd = new FormData();
    fd.append('file', blob, 'question.webm');
    const res = await fetch('/api/transcribe-audio', { method: 'POST', body: fd });
    if (!res.ok) { const err = await res.json(); throw new Error(err.detail || 'Transcription failed'); }
    const data = await res.json();
    const text = (data.text || '').trim();
    if (!text) { toast('Could not hear anything — try again', 'info'); return; }
    input.value = text;
    sendChatMessage();
  } catch (err) {
    toast('Voice input failed: ' + err.message, 'error');
  } finally {
    input.placeholder = 'Ask a question about the video...';
  }
}

// ─── Export Bar ───────────────────────────────────────────
function setupExport() {
  $('#export-md-btn')?.addEventListener('click', exportMarkdown);
  $('#export-copy-btn')?.addEventListener('click', copyToClipboard);
}

async function exportMarkdown() {
  if (!state.jobId) return;
  try {
    const res = await fetch(`/api/export/${state.jobId}`); const data = await res.json();
    const blob = new Blob([data.markdown], { type: 'text/markdown' });
    const a = document.createElement('a'); a.href = URL.createObjectURL(blob); a.download = data.filename || 'notes.md'; a.click();
    toast('Markdown exported!', 'success');
  } catch (err) { toast('Export failed', 'error'); }
}

async function copyToClipboard() {
  if (!state.jobId) return;
  try {
    const res = await fetch(`/api/export/${state.jobId}`); const data = await res.json();
    await navigator.clipboard.writeText(data.markdown);
    const btn = $('#export-copy-btn'); btnLabel(btn, 'Copied!');
    setTimeout(() => btnLabel(btn, 'Copy to Clipboard'), 2000);
    toast('Copied to clipboard!', 'success');
  } catch (err) { toast('Copy failed', 'error'); }
}

// ─── Keyboard Shortcuts ───────────────────────────────────
function setupKeyboardShortcuts() {
  document.addEventListener('keydown', e => {
    const typing = e.target.matches?.('input, textarea, [contenteditable]');
    if (e.ctrlKey || e.metaKey) {
      if (e.key === 'Enter') { e.preventDefault(); startProcessing(); }
      if (typing) return; // don't hijack Ctrl+E/D/S while the user is typing
      if (e.key === 'e') { e.preventDefault(); exportMarkdown(); }
      if (e.key === 'd') { e.preventDefault(); $('#theme-toggle')?.click(); }
      if (e.key === 's') { e.preventDefault(); openShareModal(); }
    }
    if (e.key === 'Escape') {
      ['share-modal', 'email-modal'].forEach(closeModal); // integrations.js closes its own
    }
  });
}

// ─── Helpers ──────────────────────────────────────────────
function showSection(id) { $(`#${id}`)?.classList.remove('hidden'); }
function hideSection(id) { $(`#${id}`)?.classList.add('hidden'); }
function showError(msg) { $('#error-text').textContent = msg; $('#retry-job')?.classList.add('hidden'); showSection('error-section'); hideSection('processing-section'); }
function showFailure(status) { showError(status.message || 'Processing failed'); $('#retry-job')?.classList.toggle('hidden', !status.can_retry); }
function formatTime(s) { return `${Math.floor(s/60)}:${Math.floor(s%60).toString().padStart(2,'0')}`; }
function escapeHtml(str) { const d = document.createElement('div'); d.textContent = str || ''; return d.innerHTML; }
// Links written by the AI are untrusted (a video's transcript can steer it):
// only plain http(s) URLs may become clickable, never javascript: and friends.
function safeHttpUrl(url) {
  try { const u = new URL(String(url || '')); return (u.protocol === 'https:' || u.protocol === 'http:') ? u.href : ''; }
  catch (e) { return ''; }
}

// Update an icon button's text without destroying its SVG icon
function btnLabel(btn, text) {
  if (!btn) return;
  const label = btn.querySelector('.btn-label');
  if (label) label.textContent = text; else btn.textContent = text;
}

// A highlight: ==text==, no space or "=" just inside the markers, one line.
// Kept free of lookbehind so older Safari can parse it.
const HIGHLIGHT_RE = /==(?=[^\s=])((?:[^=\n]|=(?!=))*?[^\s=])==/g;

function markdownToHtml(md) {
  if (!md) return '';
  // Escape first so LLM output can never inject live HTML (XSS-safe render path)
  return escapeHtml(md)
    .replace(HIGHLIGHT_RE, '<mark>$1</mark>')  // ==text== (same rule as doc_export.HIGHLIGHT)
    .replace(/^### (.+)$/gm, '<h3>$1</h3>').replace(/^## (.+)$/gm, '<h2>$1</h2>').replace(/^# (.+)$/gm, '<h1>$1</h1>')
    .replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>').replace(/\*(.+?)\*/g, '<em>$1</em>')
    .replace(/^- (.+)$/gm, '<li>$1</li>').replace(/(<li>.*<\/li>\n?)+/gs, '<ul>$&</ul>')
    .replace(/^---$/gm, '<hr>').replace(/\n\n/g, '</p><p>').replace(/\n/g, '<br>');
}

// ─── Embedded Video Player (click-to-seek) ────────────────
function extractYouTubeId(url) {
  if (!url) return null;
  const m = url.match(/(?:youtube\.com\/(?:watch\?v=|embed\/|shorts\/)|youtu\.be\/)([A-Za-z0-9_-]{11})/);
  return m ? m[1] : null;
}

function parseTimeToSeconds(t) {
  if (typeof t === 'number') return t;
  if (!t) return null;
  const parts = String(t).trim().split(':').map(Number);
  if (parts.some(isNaN)) return null;
  if (parts.length === 3) return parts[0] * 3600 + parts[1] * 60 + parts[2];
  if (parts.length === 2) return parts[0] * 60 + parts[1];
  return parts[0];
}

function setupVideoPlayer(data) {
  const videoId = extractYouTubeId(data.url);
  const wrap = $('#video-player-wrap');
  if (!wrap) return;
  if (!videoId) { wrap.classList.add('hidden'); state.videoId = null; state.player = null; return; }
  if (state.videoId === videoId && state.player) return;
  state.videoId = videoId;
  state.player = null;
  wrap.classList.remove('hidden');

  const create = () => {
    state.player = new YT.Player('yt-player', {
      videoId,
      playerVars: { rel: 0, modestbranding: 1 },
    });
  };

  if (window.YT && window.YT.Player) { create(); return; }
  window.onYouTubeIframeAPIReady = create;
  if (!document.getElementById('yt-iframe-api')) {
    const s = document.createElement('script');
    s.id = 'yt-iframe-api';
    s.src = 'https://www.youtube.com/iframe_api';
    document.head.appendChild(s);
  }
}

function seekVideo(seconds) {
  if (seconds == null || isNaN(seconds)) return;
  if (state.player && typeof state.player.seekTo === 'function') {
    state.player.seekTo(Math.max(0, Math.floor(seconds)), true);
    if (typeof state.player.playVideo === 'function') state.player.playVideo();
    $('#video-player-wrap')?.scrollIntoView({ behavior: 'smooth', block: 'center' });
  } else if (state.videoId) {
    window.open(`https://youtu.be/${state.videoId}?t=${Math.floor(seconds)}`, '_blank');
  } else {
    toast('Player available for YouTube videos only', 'info');
  }
}
window.seekVideo = seekVideo;

// Turn [12:34]-style citations (or [12:34 - 13:00] ranges) into clickable seek chips
function renderAnswerWithCitations(answer) {
  const safe = escapeHtml(answer);
  const TIME = '\\d{1,2}:\\d{2}(?::\\d{2})?';
  const re = new RegExp(`\\[(${TIME})(?:\\s*[-–]\\s*(${TIME}))?\\]`, 'g');
  return safe.replace(re, (_, start) => {
    const secs = parseTimeToSeconds(start);
    return `<button class="ts-chip" onclick="seekVideo(${secs})" title="Play from ${start}">▸ ${start}</button>`;
  });
}
