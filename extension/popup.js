/* ─────────────────────────────────────────────────────────────
   popup.js — VideoNotes AI extension popup
   Depends on shared.js (loaded first, classic script, shared globals).
   ───────────────────────────────────────────────────────────── */

const $ = (id) => document.getElementById(id);

const el = {
  settingsToggle: $('settings-toggle'),
  settings: $('settings'),
  backendUrl: $('backend-url'),
  backendSave: $('backend-save'),
  apiKey: $('api-key'),
  settingsHint: $('settings-hint'),
  dot: $('dot'),
  statusText: $('status-text'),
  recheck: $('recheck'),
  videoCard: $('video-card'),
  videoTitle: $('video-title'),
  videoSub: $('video-sub'),
  language: $('language'),
  generate: $('generate'),
  progress: $('progress'),
  progressLabel: $('progress-label'),
  progressPct: $('progress-pct'),
  barFill: $('bar-fill'),
  progressJob: $('progress-job'),
  cancelWatch: $('cancel-watch'),
  msg: $('msg'),
  openDash: $('open-dash'),
};

/* Popup-local state only. Anything that must survive the popup being
   dismissed lives in chrome.storage.local. */
const state = {
  backend: VN_DEFAULT_BACKEND,
  language: 'en',
  tabUrl: '',
  videoUrl: '',
  healthy: false,
  watching: false,
  abandoned: false,
};

/* ─── Small UI helpers ────────────────────────────────────── */

function setDot(kind, text) {
  el.dot.className = 'dot is-' + kind;
  el.statusText.textContent = text;
}

function showMsg(text, kind) {
  el.msg.textContent = text;
  el.msg.className = 'msg' + (kind ? ' is-' + kind : '');
  el.msg.hidden = false;
}

function clearMsg() {
  el.msg.hidden = true;
  el.msg.textContent = '';
}

function setProgress(status) {
  el.progress.hidden = false;
  const pct = Math.max(0, Math.min(100, Number(status && status.progress) || 0));
  el.barFill.style.width = pct + '%';
  el.progressPct.textContent = pct + '%';
  el.progressLabel.textContent = vnStageLabel(status);
}

function setBusy(busy) {
  el.generate.disabled = busy || !state.videoUrl || !state.healthy;
  el.generate.textContent = busy ? 'Working…' : 'Generate Notes';
  el.language.disabled = busy;
}

/* ─── Server health ───────────────────────────────────────── */

async function refreshHealth() {
  setDot('idle', 'Checking server…');
  const health = await vnCheckHealth(state.backend, 2500);
  state.healthy = health.ok;
  if (health.ok) {
    const host = state.backend.replace(/^https?:\/\//, '');
    setDot('ok', 'Server online · ' + host + (health.version ? ' · v' + health.version : ''));
  } else {
    setDot('bad', 'Server offline — start the backend');
  }
  setBusy(false);
  return health.ok;
}

/* ─── Languages ───────────────────────────────────────────── */

async function loadLanguages() {
  const langs = await vnFetchLanguages(state.backend);
  el.language.textContent = '';
  langs.forEach((lang) => {
    const opt = document.createElement('option');
    opt.value = lang.code;
    const flag = lang.flag ? lang.flag + '  ' : '';
    const native = lang.native && lang.native !== lang.name ? ' · ' + lang.native : '';
    opt.textContent = flag + (lang.name || lang.code) + native;
    el.language.appendChild(opt);
  });

  const wanted = langs.some((l) => l.code === state.language) ? state.language : (langs[0] && langs[0].code) || 'en';
  el.language.value = wanted;
  if (wanted !== state.language) {
    state.language = wanted;
    await vnSave({ [VN_KEYS.language]: wanted });
  }
}

/* ─── Active tab ──────────────────────────────────────────── */

async function readActiveTab() {
  let tab = null;
  try {
    const tabs = await chrome.tabs.query({ active: true, currentWindow: true });
    tab = tabs && tabs[0];
  } catch (e) {
    tab = null;
  }

  state.tabUrl = (tab && tab.url) || '';
  const title = vnCleanTitle(tab && tab.title);

  if (vnIsYouTubeVideo(state.tabUrl)) {
    state.videoUrl = state.tabUrl;
    el.videoCard.classList.remove('is-bad');
    el.videoTitle.textContent = title || 'YouTube video';
    el.videoSub.textContent = state.tabUrl.replace(/^https?:\/\/(www\.)?/, '');
  } else {
    state.videoUrl = '';
    el.videoCard.classList.add('is-bad');
    el.videoTitle.textContent = 'No YouTube video here';
    el.videoSub.textContent = 'Open a youtube.com/watch page, then try again';
  }
  setBusy(false);
}

/* ─── Job lifecycle ───────────────────────────────────────── */

async function watchJob(jobId, backend) {
  state.watching = true;
  state.abandoned = false;
  el.progressJob.textContent = 'job ' + jobId;
  setBusy(true);
  setProgress({ stage: 'queued', progress: 0, message: 'Queued' });

  try {
    await vnPollUntilDone(backend, jobId, (status) => {
      if (!state.abandoned) setProgress(status);
    });
    if (state.abandoned) return;
    setProgress({ stage: 'completed', progress: 100, message: 'Done — opening notes' });
    await vnSave({ [VN_KEYS.job]: null });
    await chrome.tabs.create({ url: vnResultUrl(backend, jobId) });
    window.close();
  } catch (err) {
    if (state.abandoned) return;
    await vnSave({ [VN_KEYS.job]: null });
    el.progress.hidden = true;
    showMsg(err.message || 'Processing failed', 'bad');
  } finally {
    state.watching = false;
    setBusy(false);
  }
}

async function onGenerate() {
  clearMsg();
  if (!state.videoUrl) {
    showMsg('Open a YouTube video page first.', 'bad');
    return;
  }

  setBusy(true);
  setProgress({ stage: 'queued', progress: 0, message: 'Submitting…' });

  let jobId;
  try {
    jobId = await vnSubmitJob(state.backend, state.videoUrl, state.language);
  } catch (err) {
    el.progress.hidden = true;
    setBusy(false);
    showMsg(err.message || 'Could not start the job', 'bad');
    refreshHealth();
    return;
  }

  await vnSave({
    [VN_KEYS.job]: {
      jobId: jobId,
      backend: state.backend,
      url: state.videoUrl,
      title: el.videoTitle.textContent,
      startedAt: Date.now(),
    },
  });

  watchJob(jobId, state.backend);
}

/** Reopening the popup mid-job picks the watch back up. */
async function resumeJob(job) {
  if (!job || !job.jobId) return false;
  if (Date.now() - (job.startedAt || 0) > 60 * 60 * 1000) {
    await vnSave({ [VN_KEYS.job]: null });
    return false;
  }
  const backend = vnNormalizeBase(job.backend || state.backend);
  showMsg('Still working on "' + (job.title || 'your video') + '".', null);
  watchJob(job.jobId, backend);
  return true;
}

/* ─── Settings ────────────────────────────────────────────── */

function toggleSettings() {
  const open = el.settings.hidden;
  el.settings.hidden = !open;
  el.settingsToggle.setAttribute('aria-expanded', String(open));
  if (open) el.backendUrl.focus();
}

async function saveBackend() {
  const next = vnNormalizeBase(el.backendUrl.value);
  el.backendUrl.value = next;

  // Only localhost:8500 is in manifest host_permissions; anything else is
  // requested at runtime. This runs inside a click handler so the request
  // still has a user gesture behind it.
  const granted = await vnEnsureHostPermission(next);
  if (!granted) {
    el.settingsHint.textContent = 'Permission for ' + next + ' was denied.';
    el.settingsHint.className = 'hint is-bad';
    return;
  }

  state.backend = next;
  await vnSave({ [VN_KEYS.backend]: next, [VN_KEYS.apiKey]: el.apiKey.value.trim() });
  el.settingsHint.textContent = 'Saved. Re-checking…';
  el.settingsHint.className = 'hint';

  const ok = await refreshHealth();
  el.settingsHint.textContent = ok ? 'Connected to ' + next : 'Saved, but ' + next + ' is not responding.';
  el.settingsHint.className = 'hint ' + (ok ? 'is-ok' : 'is-bad');
  await loadLanguages();
}

/* ─── Boot ────────────────────────────────────────────────── */

async function init() {
  const saved = await vnLoadSettings();
  state.backend = saved.backend;
  state.language = saved.language;
  el.backendUrl.value = state.backend;
  el.apiKey.value = saved.apiKey;

  el.settingsToggle.addEventListener('click', toggleSettings);
  el.backendSave.addEventListener('click', saveBackend);
  el.backendUrl.addEventListener('keydown', (e) => { if (e.key === 'Enter') saveBackend(); });
  el.apiKey.addEventListener('keydown', (e) => { if (e.key === 'Enter') saveBackend(); });
  el.recheck.addEventListener('click', () => { clearMsg(); refreshHealth(); });
  el.generate.addEventListener('click', onGenerate);
  el.language.addEventListener('change', async () => {
    state.language = el.language.value;
    await vnSave({ [VN_KEYS.language]: state.language });
  });
  el.cancelWatch.addEventListener('click', async () => {
    state.abandoned = true;
    state.watching = false;
    el.progress.hidden = true;
    await vnSave({ [VN_KEYS.job]: null });
    setBusy(false);
    showMsg('Stopped watching. The server keeps processing in the background.', null);
  });
  el.openDash.addEventListener('click', () => {
    chrome.tabs.create({ url: state.backend + '/app' });
  });

  await readActiveTab();
  const healthy = await refreshHealth();
  await loadLanguages();

  if (healthy) await resumeJob(saved.job);
}

document.addEventListener('DOMContentLoaded', init);
