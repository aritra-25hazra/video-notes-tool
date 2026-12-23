/* ─────────────────────────────────────────────────────────────
   shared.js — VideoNotes AI browser extension
   Single source of truth for configuration + backend calls.

   Loaded as a CLASSIC script from popup.html / progress.html and
   via importScripts() from the MV3 service worker, so everything
   here must stay dependency-free and side-effect-free.
   ───────────────────────────────────────────────────────────── */

/* The ONE place the backend origin (and therefore the port) is written.
   Everything else — popup, service worker, progress page, README default —
   reads it from here or from chrome.storage.local. */
const VN_DEFAULT_BACKEND = 'http://localhost:8500';

const VN_VERSION = '1.0.0';

const VN_KEYS = {
  backend: 'backendUrl',
  language: 'language',
  job: 'activeJob',
  apiKey: 'apiKey',
};

/* Shown when the server answers 401: the key is missing, wrong or revoked. */
const VN_AUTH_HELP = 'Sign in to VideoNotes AI, open your account menu → "Extension & API keys", create a key and paste it into this extension\'s settings.';

/* Used only when GET /api/languages is unavailable (older server build). */
const VN_FALLBACK_LANGUAGES = [
  { code: 'en', name: 'English', native: 'English', flag: '🇬🇧' },
  { code: 'hi', name: 'Hindi', native: 'हिन्दी', flag: '🇮🇳' },
];

/* Fallback labels for ProcessingStage when the server sends no message. */
const VN_STAGE_LABELS = {
  queued: 'Queued',
  downloading: 'Downloading video',
  extracting_audio: 'Extracting audio',
  transcribing: 'Transcribing',
  generating_notes: 'Generating notes',
  extracting_timestamps: 'Extracting timestamps',
  extracting_actions: 'Extracting action items',
  indexing_rag: 'Indexing for Q&A',
  analyzing: 'Analyzing content',
  reading_slides: 'Reading slides',
  translating: 'Translating',
  completed: 'Done',
  failed: 'Failed',
};

/* ─── Storage ─────────────────────────────────────────────── */

/** Read {backend, language, job, apiKey} from chrome.storage.local.
 *  MV3 service workers are ephemeral: never cache this in a global,
 *  call it fresh on every invocation. */
async function vnLoadSettings() {
  let raw = {};
  try {
    raw = await chrome.storage.local.get([VN_KEYS.backend, VN_KEYS.language, VN_KEYS.job, VN_KEYS.apiKey]);
  } catch (e) {
    raw = {};
  }
  return {
    backend: vnNormalizeBase(raw[VN_KEYS.backend]),
    language: raw[VN_KEYS.language] || 'en',
    job: raw[VN_KEYS.job] || null,
    apiKey: raw[VN_KEYS.apiKey] || '',
  };
}

async function vnSave(patch) {
  try {
    await chrome.storage.local.set(patch);
  } catch (e) {
    /* storage quota / private mode — non-fatal, the session still works */
  }
}

/* ─── URL helpers ─────────────────────────────────────────── */

/** Normalise a user-typed backend URL into a scheme-qualified origin
 *  with no trailing slash. Empty / unparseable input → the default. */
function vnNormalizeBase(value) {
  let u = (value || '').trim();
  if (!u) return VN_DEFAULT_BACKEND;
  if (!/^https?:\/\//i.test(u)) u = 'http://' + u;
  u = u.replace(/\/+$/, '');
  try {
    const parsed = new URL(u);
    return parsed.origin + parsed.pathname.replace(/\/+$/, '');
  } catch (e) {
    return VN_DEFAULT_BACKEND;
  }
}

/** True for a YouTube URL that names one playable video. */
function vnIsYouTubeVideo(raw) {
  let u;
  try {
    u = new URL(raw);
  } catch (e) {
    return false;
  }
  if (u.protocol !== 'http:' && u.protocol !== 'https:') return false;
  const host = u.hostname.replace(/^(www|m|music)\./, '');
  if (host === 'youtu.be') return u.pathname.replace(/\//g, '').length > 0;
  if (host === 'youtube.com' || host === 'youtube-nocookie.com') {
    if (u.pathname === '/watch') return !!u.searchParams.get('v');
    return /^\/(shorts|live|embed)\/[A-Za-z0-9_-]{6,}/.test(u.pathname);
  }
  return false;
}

/** "(3) Some Talk - YouTube" → "Some Talk" */
function vnCleanTitle(title) {
  return (title || '')
    .replace(/^\(\d+\)\s*/, '')
    .replace(/\s*[-–—]\s*YouTube(\s+Music)?\s*$/i, '')
    .trim();
}

function vnStageLabel(status) {
  if (!status) return 'Starting…';
  return status.message || VN_STAGE_LABELS[status.stage] || 'Processing…';
}

/** App URL that renders a finished job. */
function vnResultUrl(base, jobId) {
  return vnNormalizeBase(base) + '/app?job=' + encodeURIComponent(jobId);
}

/* ─── Fetch plumbing ──────────────────────────────────────── */

/** fetch() with a hard AbortController deadline. Throws Error('Timed out').
 *  Every call goes to the backend, so the saved API key rides along. */
async function vnFetch(url, options, timeoutMs) {
  const opts = Object.assign({}, options || {});
  const { apiKey } = await vnLoadSettings();
  if (apiKey) opts.headers = Object.assign({}, opts.headers || {}, { Authorization: 'Bearer ' + apiKey });

  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    return await fetch(url, Object.assign(opts, { signal: controller.signal }));
  } catch (err) {
    if (err && err.name === 'AbortError') throw new Error('Timed out');
    throw new Error('Cannot reach the server');
  } finally {
    clearTimeout(timer);
  }
}

/** Pull FastAPI's {"detail": "..."} out of an error response. */
async function vnErrorDetail(res) {
  if (res.status === 401) return VN_AUTH_HELP;
  try {
    const body = await res.json();
    if (body && typeof body.detail === 'string') return body.detail;
    if (body && body.detail) return JSON.stringify(body.detail);
  } catch (e) {
    /* not JSON */
  }
  return 'Server returned ' + res.status;
}

/* ─── Backend API ─────────────────────────────────────────── */

/** GET /api/health → {ok, version, detail}. Never throws. */
async function vnCheckHealth(base, timeoutMs) {
  try {
    const res = await vnFetch(vnNormalizeBase(base) + '/api/health', { method: 'GET' }, timeoutMs || 2500);
    if (!res.ok) return { ok: false, version: '', detail: 'HTTP ' + res.status };
    const data = await res.json();
    return { ok: data.status === 'healthy', version: data.version || '', detail: data.db || '' };
  } catch (err) {
    return { ok: false, version: '', detail: err.message };
  }
}

/** GET /api/languages → [{code,name,native,flag}]. Falls back to en/hi. */
async function vnFetchLanguages(base) {
  try {
    const res = await vnFetch(vnNormalizeBase(base) + '/api/languages', { method: 'GET' }, 3000);
    if (!res.ok) return VN_FALLBACK_LANGUAGES;
    const data = await res.json();
    if (!Array.isArray(data) || data.length === 0) return VN_FALLBACK_LANGUAGES;
    return data.filter((l) => l && typeof l.code === 'string');
  } catch (err) {
    return VN_FALLBACK_LANGUAGES;
  }
}

/** POST /api/process as multipart/form-data (the endpoint takes Form
 *  fields, not JSON). Resolves to the job_id string, throws Error(detail). */
async function vnSubmitJob(base, videoUrl, language) {
  const form = new FormData();
  form.append('url', videoUrl);
  form.append('language', language || 'en');
  // Content-Type is deliberately unset so the browser adds the boundary.
  const res = await vnFetch(vnNormalizeBase(base) + '/api/process', { method: 'POST', body: form }, 20000);
  if (!res.ok) throw new Error(await vnErrorDetail(res));
  const data = await res.json();
  if (!data || !data.job_id) throw new Error('Server did not return a job id');
  return data.job_id;
}

/** GET /api/status-poll/{job_id} → {job_id, stage, progress, message}. */
async function vnPollOnce(base, jobId) {
  const res = await vnFetch(
    vnNormalizeBase(base) + '/api/status-poll/' + encodeURIComponent(jobId),
    { method: 'GET' },
    8000
  );
  if (res.status === 404) {
    // Permanent: main.py 404s when job_id is absent from its in-memory `jobs`
    // dict, which never repopulates. Tagged so the poll loop stops at once
    // instead of spending its 5 transient-failure budget on it.
    const gone = new Error('Job not found (did the server restart?)');
    gone.vnFatal = true;
    throw gone;
  }
  if (!res.ok) throw new Error(await vnErrorDetail(res));
  return await res.json();
}

/**
 * Poll a job to completion.
 *   onTick(status)  — called on every successful poll
 * Resolves with the terminal status; rejects with an Error on failure,
 * on a hard 404, or after `maxMs`. Transient network blips are tolerated
 * (5 consecutive failures before giving up).
 */
async function vnPollUntilDone(base, jobId, onTick, opts) {
  const cfg = Object.assign({ intervalMs: 1500, maxMs: 45 * 60 * 1000 }, opts || {});
  const deadline = Date.now() + cfg.maxMs;
  let misses = 0;

  while (Date.now() < deadline) {
    let status = null;
    try {
      status = await vnPollOnce(base, jobId);
      misses = 0;
    } catch (err) {
      if (err && err.vnFatal) throw err;
      misses += 1;
      if (misses >= 5) throw err;
    }

    if (status) {
      if (typeof onTick === 'function') onTick(status);
      if (status.stage === 'completed') return status;
      if (status.stage === 'failed') throw new Error(status.message || 'Processing failed');
    }

    await new Promise((r) => setTimeout(r, cfg.intervalMs));
  }
  throw new Error('Gave up waiting for the server');
}

/* ─── Optional host permission ────────────────────────────── */

/**
 * manifest host_permissions only cover http://localhost:8500/*. If the user
 * points the extension at a different host, ask for that origin at runtime.
 * Returns true when the origin is usable (already granted, just granted, or
 * the API is unavailable and we fall back to the server's CORS policy).
 */
async function vnEnsureHostPermission(base) {
  const normalized = vnNormalizeBase(base);
  let origin;
  try {
    origin = new URL(normalized).origin + '/*';
  } catch (e) {
    return false;
  }
  if (!chrome.permissions || !chrome.permissions.request) return true;
  try {
    // request() must be reached while the click's user activation is still
    // live, so it goes FIRST — no awaited API call may precede it. It also
    // doubles as the membership test: an already-granted origin resolves
    // true immediately, with no prompt, so contains() is not needed here.
    return await chrome.permissions.request({ origins: [origin] });
  } catch (e) {
    // No user activation (or the API is unavailable). Fall back to a
    // read-only check, then to the server's own CORS policy.
    try {
      if (chrome.permissions.contains &&
          (await chrome.permissions.contains({ origins: [origin] }))) return true;
    } catch (e2) {
      /* ignore */
    }
    return true;
  }
}
